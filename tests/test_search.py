"""Search: people (typos), posts (full text, prefixes), hashtags (prefixes)."""

import pytest

from app.jobs import notification_jobs
from app.services.search_service import SearchTimeoutError, escape_like, run_with_timeout, to_prefix_tsquery
from tests.conftest import API, TestSessionLocal, bearer, create_user, login, make_client
from tests.helpers import my_id, new_post


async def handles_for(client, q: str) -> list[str]:
    response = await client.get(f"{API}/search/people", params={"q": q})
    assert response.status_code == 200, response.text
    return [item["handle"] for item in response.json()]


async def post_texts_for(client, q: str, **params) -> list[str]:
    response = await client.get(f"{API}/search/posts", params={"q": q, **params})
    assert response.status_code == 200, response.text
    return [item["content"] for item in response.json()["items"]]


@pytest.fixture
async def people(client):
    """A few named people besides Sara (user_client) to search for."""
    await create_user("nadia@example.com", "nadia_khan", name="Nadia Khan")
    await create_user("grace@example.com", "grace_hopper", name="Grace Hopper")
    await create_user("ada@example.com", "ada", name="Ada Lovelace")
    await create_user("nadine@example.com", "nadine", name="Nadine Roy")


# ------------------------------------------------------------------ people


async def test_people_forgives_typos(user_client, people):
    # "nadya" is equally close to "Nadia" and "Nadine" (3 of its 6 trigrams each,
    # word_similarity 0.50 both): both are found, in either order.
    assert set((await handles_for(user_client, "nadya"))[:2]) == {"nadia_khan", "nadine"}
    assert "grace_hopper" in await handles_for(user_client, "hoper")
    assert await handles_for(user_client, "zzzz") == []


async def test_people_by_handle_and_prefix(user_client, people):
    assert (await handles_for(user_client, "@Grace_Hopper"))[0] == "grace_hopper"
    assert "ada" in await handles_for(user_client, "ad")  # short: handle prefix


async def test_people_ranked_by_match_then_popularity(user_client, people, client):
    """Two good matches: the better match first; equal matches: the more-followed first."""
    nadine_tokens = await login(client, "nadine@example.com")
    nadia_tokens = await login(client, "nadia@example.com")
    nadia = await my_id(make_client(bearer(nadia_tokens)))
    async with make_client(bearer(nadine_tokens)) as nadine:
        await nadine.put(f"{API}/users/{nadia}/follow")
    found = await handles_for(user_client, "nadi")
    assert found[:2] == ["nadia_khan", "nadine"]


async def test_people_hides_blocked_and_disabled(user_client, people, client, db, frozen_clock):
    from sqlalchemy import update

    from app.models import User

    grace_tokens = await login(client, "grace@example.com")
    async with make_client(bearer(grace_tokens)) as grace:
        await grace.put(f"{API}/users/{await my_id(user_client)}/block")
    await db.execute(update(User).where(User.handle == "ada").values(disabled_at=frozen_clock.now()))
    await db.commit()
    assert "grace_hopper" not in await handles_for(user_client, "grace")
    assert "ada" not in await handles_for(user_client, "ada")


async def test_people_results_carry_my_flags(user_client, people, client):
    found = (await user_client.get(f"{API}/search/people", params={"q": "nadia"})).json()[0]
    await user_client.put(f"{API}/users/{found['id']}/follow")
    again = (await user_client.get(f"{API}/search/people", params={"q": "nadia"})).json()[0]
    assert again["isFollowing"] is True
    assert "email" not in again


# ------------------------------------------------------------------ posts


async def test_posts_by_words_and_unfinished_last_word(user_client, other_client):
    await new_post(other_client, "Offline caching on Android #android")
    await new_post(other_client, "Caching layers on iOS")
    await new_post(other_client, "Nothing to see here")
    assert await post_texts_for(user_client, "offline") == ["Offline caching on Android #android"]
    assert await post_texts_for(user_client, "cach") == ["Caching layers on iOS", "Offline caching on Android #android"]
    assert await post_texts_for(user_client, "caching ios") == ["Caching layers on iOS"]  # every word
    assert await post_texts_for(user_client, "#android") == ["Offline caching on Android #android"]


async def test_post_search_is_safe_with_any_input(user_client, other_client):
    await new_post(other_client, "Learning C and Rust")
    for weird in ["C++ & (rust)!", "' OR 1=1 --", ":*:*", "!!!", "\\"]:
        response = await user_client.get(f"{API}/search/posts", params={"q": weird})
        assert response.status_code == 200, weird
    assert await post_texts_for(user_client, "C++ & (rust)!") == ["Learning C and Rust"]


async def test_post_search_respects_blocks_mutes_and_deletes(user_client, other_client, third_client):
    await new_post(other_client, "omar talks kotlin")
    await new_post(third_client, "nadia talks kotlin")
    gone = await new_post(user_client, "sara talks kotlin")
    await user_client.delete(f"{API}/posts/{gone['id']}")
    await user_client.put(f"{API}/users/{await my_id(other_client)}/mute")
    await third_client.put(f"{API}/users/{await my_id(user_client)}/block")
    assert await post_texts_for(user_client, "kotlin") == []


async def test_post_search_pages(user_client, other_client):
    for number in range(5):
        await new_post(other_client, f"kotlin tip {number}")
    first = (await user_client.get(f"{API}/search/posts", params={"q": "kotlin", "limit": 2})).json()
    second = (await user_client.get(f"{API}/search/posts", params={"q": "kotlin", "limit": 2, "cursor": first["nextCursor"]})).json()
    assert [item["content"] for item in first["items"]] == ["kotlin tip 4", "kotlin tip 3"]
    assert [item["content"] for item in second["items"]] == ["kotlin tip 2", "kotlin tip 1"]


# ------------------------------------------------------------------ hashtags


async def test_hashtag_prefixes_with_live_counts(user_client, other_client):
    await new_post(other_client, "#android one")
    await new_post(other_client, "#android two #android_dev")
    gone = await new_post(other_client, "#android three")
    await other_client.delete(f"{API}/posts/{gone['id']}")
    await new_post(other_client, "#ios")
    # The counts come from a materialized view: nothing until the worker refreshes it.
    assert (await user_client.get(f"{API}/search/hashtags", params={"q": "and"})).json() == []
    await notification_jobs.refresh_hashtag_stats({"sessions": TestSessionLocal})
    body = (await user_client.get(f"{API}/search/hashtags", params={"q": "#And"})).json()
    assert body == [{"tag": "android", "postCount": 2}, {"tag": "android_dev", "postCount": 1}]
    assert (await user_client.get(f"{API}/search/hashtags", params={"q": "%"})).json() == []  # not a wildcard


# ------------------------------------------------------------------ helpers


def test_tsquery_building():
    assert to_prefix_tsquery("Offline  cache!") == "offline & cache:*"
    assert to_prefix_tsquery("C++ & (rust)") == "c & rust:*"
    assert to_prefix_tsquery("!!!") is None
    assert to_prefix_tsquery("Straße") == "strasse:*"


def test_like_escaping():
    assert escape_like("50%_off") == "50\\%\\_off"


async def test_search_needs_text(user_client):
    assert (await user_client.get(f"{API}/search/people", params={"q": ""})).status_code == 422
    assert (await user_client.get(f"{API}/search/posts")).status_code == 422


async def test_a_slow_search_is_cancelled(db):
    """The safety net: PostgreSQL cancels the statement and the API answers 503 SEARCH_TIMEOUT."""
    from sqlalchemy import text

    with pytest.raises(SearchTimeoutError):
        await run_with_timeout(db, text("SELECT pg_sleep(1)"), milliseconds=50)

