"""
Follow / unfollow: idempotency, counters, the 🔔, and the two concurrency
problems of Phase 2 (lost counter updates, and deadlocks on mutual follows).
"""

import asyncio

from sqlalchemy import func, select, text

from app.models import Follow, User
from app.repositories.graph_repository import GraphRepository
from tests.conftest import API, TestSessionLocal, create_many_users, make_client


async def my_id(client) -> str:
    return (await client.get(f"{API}/me")).json()["id"]


async def test_follow_returns_the_updated_profile(user_client, other_client):
    omar = await my_id(other_client)
    response = await user_client.put(f"{API}/users/{omar}/follow")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["isFollowing"] is True
    assert body["followersCount"] == 1
    assert body["notifyPosts"] is True  # the 🔔 is on by default
    assert body["followsYou"] is False

    me = (await user_client.get(f"{API}/me")).json()
    assert me["followingCount"] == 1


async def test_follow_and_unfollow_are_idempotent(user_client, other_client):
    omar = await my_id(other_client)
    await user_client.put(f"{API}/users/{omar}/follow")
    again = await user_client.put(f"{API}/users/{omar}/follow")
    assert again.json()["followersCount"] == 1  # a retried follow isn't counted twice

    gone = await user_client.delete(f"{API}/users/{omar}/follow")
    assert gone.json()["isFollowing"] is False
    assert gone.json()["followersCount"] == 0
    gone_again = await user_client.delete(f"{API}/users/{omar}/follow")
    assert gone_again.status_code == 200
    assert gone_again.json()["followersCount"] == 0  # never below zero
    assert (await user_client.get(f"{API}/me")).json()["followingCount"] == 0


async def test_follows_you_and_follow_back(user_client, other_client):
    sara = await my_id(user_client)
    omar = await my_id(other_client)
    await other_client.put(f"{API}/users/{sara}/follow")

    profile = (await user_client.get(f"{API}/users/{omar}")).json()
    assert profile["followsYou"] is True  # the app shows "Follow back"
    assert profile["isFollowing"] is False

    back = (await user_client.put(f"{API}/users/{omar}/follow")).json()
    assert back["isFollowing"] is True
    assert back["followsYou"] is True


async def test_the_bell_can_be_switched_without_changing_counts(user_client, other_client):
    omar = await my_id(other_client)
    assert (await user_client.get(f"{API}/users/{omar}")).json()["notifyPosts"] is None  # not following

    first = await user_client.put(f"{API}/users/{omar}/follow", json={"notifyPosts": False})
    assert first.json()["notifyPosts"] is False
    switched = await user_client.put(f"{API}/users/{omar}/follow", json={"notifyPosts": True})
    assert switched.json()["notifyPosts"] is True
    assert switched.json()["followersCount"] == 1

    # A plain PUT (no body) on an existing follow leaves the bell alone.
    await user_client.put(f"{API}/users/{omar}/follow", json={"notifyPosts": False})
    plain = await user_client.put(f"{API}/users/{omar}/follow")
    assert plain.json()["notifyPosts"] is False


async def test_follow_rules(user_client):
    sara = await my_id(user_client)
    myself = await user_client.put(f"{API}/users/{sara}/follow")
    assert myself.status_code == 422
    unknown = await user_client.put(f"{API}/users/00000000-0000-0000-0000-000000000000/follow")
    assert unknown.status_code == 404
    extra = await user_client.put(f"{API}/users/{sara}/follow", json={"notifyPosts": True, "x": 1})
    assert extra.status_code == 422


async def test_my_profile_says_is_me_and_has_counts(user_client, other_client):
    sara = await my_id(user_client)
    await other_client.put(f"{API}/users/{sara}/follow")
    mine = (await user_client.get(f"{API}/users/{sara}")).json()
    assert mine["isMe"] is True
    assert mine["followersCount"] == 1


# ---------------------------------------------------------------- concurrency


async def test_a_hundred_people_follow_at_once_and_none_is_lost(user_client):
    """
    THE HOT ROW. 100 follows of Sara at the same moment. Two independent
    things keep the count right:
      1. each follow locks Sara's row first (lock_users), so they run one
         after another: the price of a stored counter;
      2. `followers_count + 1` is computed BY POSTGRESQL, on the latest value.
    Either one alone is enough (checked). With BOTH removed (no lock, and a
    Python read-modify-write: read the count, add 1, write it back) this
    test ended with followers_count = 35: 65 follows read the same old
    number and overwrote each other. The classic LOST UPDATE.
    """
    sara = await my_id(user_client)
    fans = await create_many_users(100)

    async def follow_as(headers):
        async with make_client(headers) as fan:
            return await fan.put(f"{API}/users/{sara}/follow")

    tasks = []
    for _, headers in fans:
        tasks.append(follow_as(headers))
    responses = await asyncio.gather(*tasks)
    for response in responses:
        assert response.status_code == 200, response.text

    profile = (await user_client.get(f"{API}/users/{sara}")).json()
    assert profile["followersCount"] == 100
    async with TestSessionLocal() as session:
        rows = await session.scalar(select(func.count()).select_from(Follow))
    assert rows == 100


async def test_mutual_follows_at_the_same_moment_do_not_deadlock(user_client, other_client, monkeypatch):
    """
    Sara follows Omar while Omar follows Sara. Each follow updates TWO user
    rows. Without a fixed lock order:

        Sara's request: UPDATE sara (locked) ... pause ... UPDATE omar (waits for Omar's request)
        Omar's request: UPDATE omar (locked) ... pause ... UPDATE sara (waits for Sara's request)

    PostgreSQL detects the cycle after deadlock_timeout (1 s) and kills one:
    a 500 for that user. The pause below forces exactly that interleaving.
    With lock_users() taking both rows in id order FIRST, the second request
    just waits for the first. Checked: removing lock_users() makes this test
    fail with a 500 (asyncpg DeadlockDetectedError in the log).
    """
    sara = await my_id(user_client)
    omar = await my_id(other_client)
    original = GraphRepository.change_following_count

    async def slow_change(self, user_id, delta):
        await original(self, user_id, delta)
        await asyncio.sleep(0.2)  # the other request runs its first UPDATE now

    monkeypatch.setattr(GraphRepository, "change_following_count", slow_change)

    results = await asyncio.gather(
        user_client.put(f"{API}/users/{omar}/follow"),
        other_client.put(f"{API}/users/{sara}/follow"),
    )
    assert results[0].status_code == 200, results[0].text
    assert results[1].status_code == 200, results[1].text

    async with TestSessionLocal() as session:
        counts = {}
        for user in await session.scalars(select(User)):
            counts[user.handle] = (user.followers_count, user.following_count)
    assert counts == {"sara": (1, 1), "omar": (1, 1)}


async def test_counters_never_go_negative_even_if_the_code_tried(db):
    """The CHECK constraints are the last line of defence against a double decrement."""
    users = await create_many_users(1)
    try:
        await db.execute(text(f"UPDATE users SET followers_count = -1 WHERE id = '{users[0][0]}'"))
        await db.commit()
        raised = False
    except Exception as error:  # IntegrityError (check violation)
        raised = "followers_count_not_negative" in str(error)
        await db.rollback()
    assert raised
