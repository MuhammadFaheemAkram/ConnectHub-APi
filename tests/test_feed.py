"""
The feeds: everyone vs following, what blocks and mutes hide, stable paging,
and a constant number of queries per page.
"""

from tests.conftest import API, create_many_users, make_client
from tests.helpers import feed_contents, my_id, new_post


async def test_everyone_feed_newest_first(user_client, other_client):
    await new_post(user_client, "one")
    await new_post(other_client, "two")
    await new_post(user_client, "three")
    assert await feed_contents(user_client) == ["three", "two", "one"]


async def test_following_feed_is_followees_plus_me(user_client, other_client, third_client):
    await new_post(other_client, "omar")
    await new_post(third_client, "nadia")
    await new_post(user_client, "sara")
    await user_client.put(f"{API}/users/{await my_id(other_client)}/follow")

    assert await feed_contents(user_client, "following") == ["sara", "omar"]
    assert await feed_contents(user_client, "everyone") == ["sara", "nadia", "omar"]


async def test_mute_quiets_the_feed_but_not_the_profile(user_client, other_client):
    omar = await my_id(other_client)
    post = await new_post(other_client, "omar speaks")
    await user_client.put(f"{API}/users/{omar}/follow")
    await user_client.put(f"{API}/users/{omar}/mute")

    assert await feed_contents(user_client, "everyone") == []
    assert await feed_contents(user_client, "following") == []
    # Opening the post or the profile directly still works.
    assert (await user_client.get(f"{API}/posts/{post['id']}")).status_code == 200
    profile_posts = (await user_client.get(f"{API}/users/{omar}/posts")).json()["items"]
    assert [item["content"] for item in profile_posts] == ["omar speaks"]


async def test_blocks_hide_feeds_both_ways(user_client, other_client):
    await new_post(user_client, "sara")
    await new_post(other_client, "omar")
    await other_client.put(f"{API}/users/{await my_id(user_client)}/block")
    assert await feed_contents(user_client) == ["sara"]
    assert await feed_contents(other_client) == ["omar"]


async def test_deleted_posts_leave_the_feed(user_client):
    keep = await new_post(user_client, "keep")
    gone = await new_post(user_client, "gone")
    await user_client.delete(f"{API}/posts/{gone['id']}")
    assert await feed_contents(user_client) == ["keep"]
    assert keep["id"]


async def test_new_posts_while_scrolling_cause_no_duplicates(user_client, other_client):
    """Page 1, then 3 new posts at the top, then page 2: it continues exactly after page 1."""
    for number in range(5):
        await new_post(other_client, f"old {number}")
    first = (await user_client.get(f"{API}/feed", params={"limit": 2})).json()
    for number in range(3):
        await new_post(other_client, f"new {number}")
    second = (await user_client.get(f"{API}/feed", params={"limit": 2, "cursor": first["nextCursor"]})).json()
    assert [item["content"] for item in first["items"]] == ["old 4", "old 3"]
    assert [item["content"] for item in second["items"]] == ["old 2", "old 1"]


async def test_feed_flags_are_the_viewers(user_client, other_client):
    post = await new_post(other_client, "like me")
    await user_client.put(f"{API}/posts/{post['id']}/like")
    await user_client.put(f"{API}/posts/{post['id']}/bookmark")

    as_sara = (await user_client.get(f"{API}/feed")).json()["items"][0]
    as_omar = (await other_client.get(f"{API}/feed")).json()["items"][0]
    assert (as_sara["isLiked"], as_sara["isBookmarked"], as_sara["isMine"]) == (True, True, False)
    assert (as_omar["isLiked"], as_omar["isBookmarked"], as_omar["isMine"]) == (False, False, True)
    assert as_sara["likeCount"] == as_omar["likeCount"] == 1


async def test_feed_pages_cost_the_same_number_of_queries(user_client, query_counter):
    """
    5 posts or 25, by 25 different authors, each liked and with a mention:
    the same number of SQL statements (no query per post, per author, per flag).
    """
    authors = await create_many_users(25, prefix="author")
    for number, (_, headers) in enumerate(authors):
        async with make_client(headers) as author:
            post = await new_post(author, f"post {number} @sara #topic")
        await user_client.put(f"{API}/posts/{post['id']}/like")

    query_counter.count = 0
    small = await user_client.get(f"{API}/feed", params={"limit": 5})
    small_queries = query_counter.count
    query_counter.count = 0
    large = await user_client.get(f"{API}/feed", params={"limit": 25})
    large_queries = query_counter.count

    assert len(small.json()["items"]) == 5
    assert len(large.json()["items"]) == 25
    assert large.json()["items"][0]["isLiked"] is True
    assert large.json()["items"][0]["mentions"][0]["handle"] == "sara"
    assert small_queries == large_queries
    # the current user, the posts WITH authors, the flags, the mentions
    assert large_queries == 4, query_counter.statements
