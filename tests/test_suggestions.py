"""
"People you may know" (friends of friends + popular accounts) and the
counter reconciliation (app/services/counter_check.py).
"""

from sqlalchemy import text

from app.services.counter_check import find_drift, repair
from tests.conftest import API, TestSessionLocal, logged_in_client


async def my_id(client) -> str:
    return (await client.get(f"{API}/me")).json()["id"]


async def test_friends_of_friends_ranked_by_mutual_count(client, user_client, other_client, third_client):
    """
    Sara follows Omar and Nadia. Omar follows Ada and Grace; Nadia follows Ada.
    Ada is followed by 2 of Sara's people, Grace by 1: Ada first.
    """
    ada, ada_id = await logged_in_client(client, "ada@example.com", "ada")
    grace, grace_id = await logged_in_client(client, "grace@example.com", "grace")
    await ada.aclose()
    await grace.aclose()
    omar = await my_id(other_client)
    nadia = await my_id(third_client)

    await user_client.put(f"{API}/users/{omar}/follow")
    await user_client.put(f"{API}/users/{nadia}/follow")
    await other_client.put(f"{API}/users/{ada_id}/follow")
    await other_client.put(f"{API}/users/{grace_id}/follow")
    await third_client.put(f"{API}/users/{ada_id}/follow")

    suggestions = (await user_client.get(f"{API}/me/suggestions")).json()
    handles = [item["handle"] for item in suggestions]
    assert handles[:2] == ["ada", "grace"]
    assert suggestions[0]["mutualCount"] == 2
    assert set(suggestions[0]["followedBy"]) == {"omar", "nadia"}
    assert suggestions[1]["mutualCount"] == 1
    # Never yourself, never someone you already follow.
    assert "sara" not in handles
    assert "omar" not in handles
    assert "nadia" not in handles


async def test_new_accounts_get_popular_people(client, user_client, other_client, third_client):
    """Nobody to start from (follows nobody): the most-followed accounts, mutualCount 0."""
    omar = await my_id(other_client)
    sara = await my_id(user_client)
    await third_client.put(f"{API}/users/{omar}/follow")
    await user_client.put(f"{API}/users/{omar}/follow")  # Omar: 2 followers
    await third_client.put(f"{API}/users/{sara}/follow")  # Sara: 1 follower

    newcomer, _ = await logged_in_client(client, "new@example.com", "newcomer")
    async with newcomer:
        suggestions = (await newcomer.get(f"{API}/me/suggestions", params={"limit": 2})).json()
    assert [item["handle"] for item in suggestions] == ["omar", "sara"]
    assert suggestions[0]["mutualCount"] == 0
    assert suggestions[0]["followedBy"] == []


async def test_blocked_people_are_never_suggested(user_client, other_client, third_client):
    nadia = await my_id(third_client)
    omar = await my_id(other_client)
    await user_client.put(f"{API}/users/{omar}/follow")
    await other_client.put(f"{API}/users/{nadia}/follow")
    await third_client.put(f"{API}/users/{await my_id(user_client)}/block")  # Nadia blocked Sara

    handles = [item["handle"] for item in (await user_client.get(f"{API}/me/suggestions")).json()]
    assert "nadia" not in handles


# ------------------------------------------------------------- reconciliation


async def test_no_drift_after_normal_use(user_client, other_client, third_client):
    omar = await my_id(other_client)
    await user_client.put(f"{API}/users/{omar}/follow")
    await third_client.put(f"{API}/users/{omar}/follow")
    await third_client.delete(f"{API}/users/{omar}/follow")
    async with TestSessionLocal() as session:
        assert await find_drift(session) == []


async def test_drift_is_found_and_repaired(user_client, other_client):
    """Someone 'fixed' data in psql and forgot the counters: the check finds it, repair() puts it right."""
    omar = await my_id(other_client)
    await user_client.put(f"{API}/users/{omar}/follow")
    async with TestSessionLocal() as session:
        await session.execute(text("UPDATE users SET followers_count = 7 WHERE handle = 'omar'"))
        await session.execute(text("DELETE FROM follows"))  # bypasses the counters entirely
        await session.commit()

        drifts = await find_drift(session)
        by_handle = {}
        for drift in drifts:
            by_handle[drift.handle] = drift
        assert set(by_handle) == {"omar", "sara"}
        assert (by_handle["omar"].stored_followers, by_handle["omar"].actual_followers) == (7, 0)
        assert (by_handle["sara"].stored_following, by_handle["sara"].actual_following) == (1, 0)

        await session.rollback()
        await repair(session, [drift.user_id for drift in drifts])
        assert await find_drift(session) == []

    profile = (await user_client.get(f"{API}/users/{omar}")).json()
    assert profile["followersCount"] == 0
