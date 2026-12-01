"""
Blocks and mutes: what each one hides, from whom, and the follow/block race.
"""

import asyncio

from sqlalchemy import func, select

from app.models import Follow, User
from app.repositories.graph_repository import GraphRepository
from tests.conftest import API, TestSessionLocal


async def my_id(client) -> str:
    return (await client.get(f"{API}/me")).json()["id"]


async def counts(handle: str) -> tuple[int, int]:
    async with TestSessionLocal() as session:
        user = (await session.scalars(select(User).where(User.handle == handle))).one()
        return user.followers_count, user.following_count


async def test_block_removes_follows_both_ways(user_client, other_client):
    sara = await my_id(user_client)
    omar = await my_id(other_client)
    await user_client.put(f"{API}/users/{omar}/follow")
    await other_client.put(f"{API}/users/{sara}/follow")

    response = await user_client.put(f"{API}/users/{omar}/block")
    assert response.status_code == 204
    assert await counts("sara") == (0, 0)
    assert await counts("omar") == (0, 0)
    async with TestSessionLocal() as session:
        assert await session.scalar(select(func.count()).select_from(Follow)) == 0


async def test_the_blocked_person_sees_nothing(user_client, other_client):
    sara = await my_id(user_client)
    await user_client.put(f"{API}/users/{await my_id(other_client)}/block")  # Sara blocks Omar

    # To Omar, Sara looks exactly like a missing account.
    assert (await other_client.get(f"{API}/users/{sara}")).status_code == 404
    assert (await other_client.get(f"{API}/users/by-handle/sara")).status_code == 404
    assert (await other_client.get(f"{API}/users/{sara}/followers")).status_code == 404
    assert (await other_client.put(f"{API}/users/{sara}/follow")).status_code == 404


async def test_the_blocker_sees_the_profile_with_unblock(user_client, other_client):
    omar = await my_id(other_client)
    await user_client.put(f"{API}/users/{omar}/block")
    profile = (await user_client.get(f"{API}/users/{omar}")).json()
    assert profile["isBlocked"] is True

    again = await user_client.put(f"{API}/users/{omar}/follow")
    assert again.status_code == 409
    assert again.json()["code"] == "BLOCKED"


async def test_unblock_does_not_restore_follows(user_client, other_client):
    omar = await my_id(other_client)
    await user_client.put(f"{API}/users/{omar}/follow")
    await user_client.put(f"{API}/users/{omar}/block")
    await user_client.delete(f"{API}/users/{omar}/block")

    profile = (await user_client.get(f"{API}/users/{omar}")).json()
    assert profile["isBlocked"] is False
    assert profile["isFollowing"] is False
    assert (await user_client.put(f"{API}/users/{omar}/follow")).status_code == 200


async def test_block_is_idempotent_and_mutual_blocks_work(user_client, other_client):
    sara = await my_id(user_client)
    omar = await my_id(other_client)
    assert (await user_client.put(f"{API}/users/{omar}/block")).status_code == 204
    assert (await user_client.put(f"{API}/users/{omar}/block")).status_code == 204
    # Omar can block back even though Sara is invisible to him.
    assert (await other_client.put(f"{API}/users/{sara}/block")).status_code == 204
    assert (await user_client.put(f"{API}/users/{sara}/block")).status_code == 422  # yourself


async def test_blocked_people_vanish_from_other_lists(user_client, other_client, third_client):
    """Sara blocked Nadia: on Omar's followers list Sara doesn't see Nadia, but Omar still does."""
    omar = await my_id(other_client)
    nadia = await my_id(third_client)
    await third_client.put(f"{API}/users/{omar}/follow")
    await user_client.put(f"{API}/users/{omar}/follow")
    await user_client.put(f"{API}/users/{nadia}/block")

    seen_by_sara = (await user_client.get(f"{API}/users/{omar}/followers")).json()["items"]
    seen_by_omar = (await other_client.get(f"{API}/users/{omar}/followers")).json()["items"]
    assert [item["handle"] for item in seen_by_sara] == ["sara"]
    assert {item["handle"] for item in seen_by_omar} == {"sara", "nadia"}


async def test_blocks_and_mutes_lists(user_client, other_client, third_client):
    omar = await my_id(other_client)
    nadia = await my_id(third_client)
    await user_client.put(f"{API}/users/{omar}/block")
    await user_client.put(f"{API}/users/{nadia}/mute")

    blocks = (await user_client.get(f"{API}/me/blocks")).json()
    mutes = (await user_client.get(f"{API}/me/mutes")).json()
    assert [item["handle"] for item in blocks["items"]] == ["omar"]
    assert [item["handle"] for item in mutes["items"]] == ["nadia"]

    await user_client.delete(f"{API}/users/{nadia}/mute")
    assert (await user_client.get(f"{API}/me/mutes")).json()["items"] == []


async def test_mute_is_silent(user_client, other_client):
    """Muting changes nothing for the muted person: follows stay, the profile stays visible."""
    sara = await my_id(user_client)
    omar = await my_id(other_client)
    await other_client.put(f"{API}/users/{sara}/follow")
    await user_client.put(f"{API}/users/{omar}/mute")
    assert (await user_client.put(f"{API}/users/{omar}/mute")).status_code == 204  # idempotent

    seen_by_omar = (await other_client.get(f"{API}/users/{sara}")).json()
    assert seen_by_omar["isFollowing"] is True
    assert "isMuted" in seen_by_omar and seen_by_omar["isMuted"] is False  # Omar's OWN flag
    assert (await user_client.get(f"{API}/users/{omar}")).json()["isMuted"] is True
    assert (await user_client.put(f"{API}/users/{sara}/mute")).status_code == 422


async def test_follow_racing_a_block_never_survives_it(user_client, other_client, monkeypatch):
    """
    Omar blocks Sara while Sara follows Omar. The block takes the locks first
    and holds them for a moment (the pause). Sara's follow passed its early
    visibility check before the block existed, then waits for the locks.

    Because the follow RE-CHECKS the blocks after locking, it sees Omar's
    block and answers 404; no follow row survives. Checked: without the
    re-check, the follow is inserted after the block committed, and Sara ends
    up following someone who blocked her.
    """
    sara = await my_id(user_client)
    omar = await my_id(other_client)
    original = GraphRepository.lock_users
    calls = {"count": 0}

    async def first_locker_pauses(self, first_id, second_id):
        await original(self, first_id, second_id)
        calls["count"] = calls["count"] + 1
        if calls["count"] == 1:
            await asyncio.sleep(0.3)

    monkeypatch.setattr(GraphRepository, "lock_users", first_locker_pauses)

    async def sara_follows_a_moment_later():
        await asyncio.sleep(0.05)
        return await user_client.put(f"{API}/users/{omar}/follow")

    block, follow = await asyncio.gather(
        other_client.put(f"{API}/users/{sara}/block"),
        sara_follows_a_moment_later(),
    )
    assert block.status_code == 204
    assert follow.status_code == 404
    async with TestSessionLocal() as session:
        assert await session.scalar(select(func.count()).select_from(Follow)) == 0
    assert await counts("omar") == (0, 0)
