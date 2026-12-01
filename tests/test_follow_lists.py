"""
Followers / following lists: keyset cursors, stable paging while the list
changes, the viewer's flags, and the N+1 check.
"""

from app.core.cursor import Cursor
from tests.conftest import API, create_many_users, make_client


async def my_id(client) -> str:
    return (await client.get(f"{API}/me")).json()["id"]


async def follow_with_all(people, target_id):
    for _, headers in people:
        async with make_client(headers) as person:
            response = await person.put(f"{API}/users/{target_id}/follow")
            assert response.status_code == 200


async def read_all_pages(client, url: str, limit: int) -> list[list[str]]:
    """Every page's handles, following nextCursor until it's null."""
    pages = []
    cursor = None
    while True:
        params = {"limit": limit}
        if cursor is not None:
            params["cursor"] = cursor
        body = (await client.get(url, params=params)).json()
        handles = []
        for item in body["items"]:
            handles.append(item["handle"])
        pages.append(handles)
        cursor = body["nextCursor"]
        if cursor is None:
            return pages


async def test_followers_newest_first_in_pages(user_client):
    sara = await my_id(user_client)
    fans = await create_many_users(5)
    await follow_with_all(fans, sara)  # fan_0 first ... fan_4 last

    pages = await read_all_pages(user_client, f"{API}/users/{sara}/followers", limit=2)
    assert pages == [["fan_4", "fan_3"], ["fan_2", "fan_1"], ["fan_0"]]


async def test_an_exact_last_page_ends_with_a_null_cursor(user_client):
    """4 followers, pages of 2: the second page must say "no more" (limit + 1 trick)."""
    sara = await my_id(user_client)
    await follow_with_all(await create_many_users(4), sara)
    pages = await read_all_pages(user_client, f"{API}/users/{sara}/followers", limit=2)
    assert len(pages) == 2


async def test_new_follows_while_scrolling_cause_no_duplicates(user_client):
    """
    THE REASON FOR CURSORS. Page 1 is loaded; 3 new people follow; page 2 is
    loaded. With OFFSET 2, page 2 would start at what was item 0 and show 3
    people from page 1 AGAIN. With the cursor, page 2 continues exactly after
    the last person seen.
    """
    sara = await my_id(user_client)
    await follow_with_all(await create_many_users(5, prefix="old"), sara)

    first = (await user_client.get(f"{API}/users/{sara}/followers", params={"limit": 2})).json()
    await follow_with_all(await create_many_users(3, prefix="new"), sara)  # arrive at the TOP
    second = (await user_client.get(
        f"{API}/users/{sara}/followers", params={"limit": 2, "cursor": first["nextCursor"]}
    )).json()

    first_handles = [item["handle"] for item in first["items"]]
    second_handles = [item["handle"] for item in second["items"]]
    assert first_handles == ["old_4", "old_3"]
    assert second_handles == ["old_2", "old_1"]  # no repeats, nothing skipped


async def test_unfollows_while_scrolling_skip_nothing(user_client):
    """The opposite case: with OFFSET, someone unfollowing on page 1 shifts everyone up and one is never shown."""
    sara = await my_id(user_client)
    fans = await create_many_users(5)
    await follow_with_all(fans, sara)

    first = (await user_client.get(f"{API}/users/{sara}/followers", params={"limit": 2})).json()
    _, fan_4_headers = fans[4]
    async with make_client(fan_4_headers) as fan_4:  # on page 1, leaves
        await fan_4.delete(f"{API}/users/{sara}/follow")
    second = (await user_client.get(
        f"{API}/users/{sara}/followers", params={"limit": 2, "cursor": first["nextCursor"]}
    )).json()
    assert [item["handle"] for item in second["items"]] == ["fan_2", "fan_1"]


async def test_following_list_and_flags(user_client, other_client, third_client):
    sara = await my_id(user_client)
    omar = await my_id(other_client)
    nadia = await my_id(third_client)
    await other_client.put(f"{API}/users/{sara}/follow")
    await other_client.put(f"{API}/users/{nadia}/follow")
    await user_client.put(f"{API}/users/{nadia}/follow")  # Sara follows Nadia

    # Sara looks at whom Omar follows: herself and Nadia.
    body = (await user_client.get(f"{API}/users/{omar}/following")).json()
    by_handle = {}
    for item in body["items"]:
        by_handle[item["handle"]] = item
    assert set(by_handle) == {"sara", "nadia"}
    assert by_handle["sara"]["isMe"] is True
    assert by_handle["nadia"]["isFollowing"] is True  # SARA's flag, not Omar's
    assert by_handle["nadia"]["followsYou"] is False
    assert "email" not in by_handle["nadia"]


async def test_bad_paging_input(user_client):
    sara = await my_id(user_client)
    url = f"{API}/users/{sara}/followers"
    bad_cursor = await user_client.get(url, params={"cursor": "not-a-real-cursor!"})
    assert bad_cursor.status_code == 422
    assert bad_cursor.json()["code"] == "INVALID_CURSOR"
    assert (await user_client.get(url, params={"limit": 51})).status_code == 422
    assert (await user_client.get(url, params={"limit": 0})).status_code == 422


def test_cursor_round_trip():
    from datetime import UTC, datetime
    import uuid

    original = Cursor(created_at=datetime(2026, 12, 1, 9, 30, 0, 123456, tzinfo=UTC), id=uuid.uuid4())
    assert Cursor.decode(original.encode()) == original


async def test_lists_have_no_n_plus_one(user_client, query_counter):
    """
    The number of SQL statements for a page must NOT grow with the page
    size: the viewer's flags for all rows come from one query
    (relationship_flags). A per-row lookup would make the 15-row page cost
    12 more queries than the 3-row page.
    """
    sara = await my_id(user_client)
    await follow_with_all(await create_many_users(15), sara)
    url = f"{API}/users/{sara}/followers"

    query_counter.count = 0
    small = await user_client.get(url, params={"limit": 3})
    small_queries = query_counter.count

    query_counter.count = 0
    large = await user_client.get(url, params={"limit": 15})
    large_queries = query_counter.count

    assert len(small.json()["items"]) == 3
    assert len(large.json()["items"]) == 15
    assert small_queries == large_queries
    # current user + visible_user (user + block check) + the page + the flags
    assert large_queries <= 5, query_counter.statements
