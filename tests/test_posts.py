"""
Posts: create (validation, clientId, mentions, hashtags), read, delete,
visibility with blocks, the author's post list.
"""

import asyncio
import uuid

from sqlalchemy import func, select

from app.models import Post, User
from tests.conftest import API, TestSessionLocal, warm_up_pool
from tests.helpers import my_id, new_post, random_id


async def test_create_post(user_client):
    response = await user_client.post(f"{API}/posts", json={"content": "  First post!  "})
    assert response.status_code == 201
    body = response.json()
    assert body["content"] == "First post!"  # trimmed
    assert body["author"]["handle"] == "sara"
    assert body["likeCount"] == 0
    assert body["commentCount"] == 0
    assert body["isMine"] is True
    assert body["isLiked"] is False
    assert body["createdAt"].endswith("Z")
    me = (await user_client.get(f"{API}/me")).json()
    assert me["postsCount"] == 1


async def test_post_length_counts_code_points(user_client):
    """280 code points. "👍🏽" is 2 code points (1 grapheme, 4 UTF-16 units)."""
    exactly = "👍🏽" * 140  # 280 code points
    assert (await user_client.post(f"{API}/posts", json={"content": exactly})).status_code == 201
    one_more = exactly + "!"
    assert (await user_client.post(f"{API}/posts", json={"content": one_more})).status_code == 422
    assert (await user_client.post(f"{API}/posts", json={"content": "   "})).status_code == 422


async def test_image_must_be_https(user_client):
    ok = await user_client.post(f"{API}/posts", json={"content": "pic", "imageUrl": "https://example.com/a.jpg"})
    assert ok.json()["imageUrl"] == "https://example.com/a.jpg"
    bad = await user_client.post(f"{API}/posts", json={"content": "pic", "imageUrl": "http://example.com/a.jpg"})
    assert bad.status_code == 422


async def test_client_id_prevents_double_posts(user_client, db):
    """The answer to the first POST was lost; the app retries with the same clientId."""
    client_id = random_id()
    first = await user_client.post(f"{API}/posts", json={"content": "Once", "clientId": client_id})
    retry = await user_client.post(f"{API}/posts", json={"content": "Once", "clientId": client_id})
    assert first.status_code == 201
    assert retry.status_code == 200
    assert retry.json()["id"] == first.json()["id"]
    assert await db.scalar(select(func.count()).select_from(Post)) == 1
    assert (await user_client.get(f"{API}/me")).json()["postsCount"] == 1


async def test_parallel_retries_still_make_one_post(user_client, db):
    """
    Copies of the same request arriving together: the UNIQUE (author, clientId)
    lets one in, the others land in the savepoint's except-branch and return
    the winner. The pool is warmed first, or the copies never overlap (and
    the test passed even with the savepoint removed: checked).
    """
    await warm_up_pool(connections=5)
    body = {"content": "Twice at once", "clientId": random_id()}
    responses = await asyncio.gather(*[user_client.post(f"{API}/posts", json=body) for _ in range(5)])
    ids = set()
    for response in responses:
        assert response.status_code in (200, 201), response.text
        ids.add(response.json()["id"])
    assert len(ids) == 1
    assert await db.scalar(select(func.count()).select_from(Post)) == 1
    assert (await user_client.get(f"{API}/me")).json()["postsCount"] == 1


async def test_mentions_resolve_to_real_people(user_client, other_client):
    omar = await my_id(other_client)
    post = await new_post(user_client, "Hi @Omar and @nobody_here! #Hello")
    assert post["mentions"] == [{"userId": omar, "handle": "omar"}]  # unknown handles stay plain text


async def test_mentions_follow_a_renamed_handle(user_client, other_client):
    post = await new_post(user_client, "Thanks @omar")
    await other_client.patch(f"{API}/me/profile", json={"handle": "omar_k"})
    again = (await user_client.get(f"{API}/posts/{post['id']}")).json()
    assert again["content"] == "Thanks @omar"  # the text is never rewritten...
    assert again["mentions"][0]["handle"] == "omar_k"  # ...but the link knows the new handle


async def test_hashtag_pages(user_client, other_client):
    await new_post(user_client, "Learning #Kotlin")
    await new_post(other_client, "More #kotlin and #swift")
    await new_post(user_client, "No tags here")
    for written in ("kotlin", "Kotlin", "%23kotlin"):
        items = (await user_client.get(f"{API}/hashtags/{written}/posts")).json()["items"]
        assert [item["content"] for item in items] == ["More #kotlin and #swift", "Learning #Kotlin"]


async def test_delete_own_post(user_client, other_client):
    post = await new_post(user_client)
    assert (await other_client.delete(f"{API}/posts/{post['id']}")).status_code == 403
    assert (await user_client.delete(f"{API}/posts/{post['id']}")).status_code == 204
    assert (await user_client.delete(f"{API}/posts/{post['id']}")).status_code == 204  # retry: still fine
    assert (await user_client.get(f"{API}/posts/{post['id']}")).status_code == 404
    assert (await other_client.delete(f"{API}/posts/{post['id']}")).status_code == 404  # gone for everyone
    assert (await user_client.get(f"{API}/me")).json()["postsCount"] == 0
    async with TestSessionLocal() as session:
        row = await session.get(Post, uuid.UUID(post["id"]))
        assert row.deleted_at is not None  # soft: the row stays for notifications, reports, purge


async def test_blocks_hide_posts_both_ways(user_client, other_client):
    sara_post = await new_post(user_client, "Sara's post")
    omar_post = await new_post(other_client, "Omar's post")
    await user_client.put(f"{API}/users/{await my_id(other_client)}/block")
    assert (await other_client.get(f"{API}/posts/{sara_post['id']}")).status_code == 404
    assert (await user_client.get(f"{API}/posts/{omar_post['id']}")).status_code == 404
    assert (await other_client.put(f"{API}/posts/{sara_post['id']}/like")).status_code == 404


async def test_disabled_authors_posts_disappear(user_client, other_client, frozen_clock):
    post = await new_post(other_client)
    async with TestSessionLocal() as session:
        omar = (await session.scalars(select(User).where(User.handle == "omar"))).one()
        omar.disabled_at = frozen_clock.now()
        await session.commit()
    assert (await user_client.get(f"{API}/posts/{post['id']}")).status_code == 404


async def test_a_persons_posts_newest_first(user_client, other_client):
    omar = await my_id(other_client)
    for number in range(3):
        await new_post(other_client, f"Omar {number}")
    await new_post(user_client, "Sara's")
    body = (await user_client.get(f"{API}/users/{omar}/posts", params={"limit": 2})).json()
    assert [item["content"] for item in body["items"]] == ["Omar 2", "Omar 1"]
    second = (await user_client.get(f"{API}/users/{omar}/posts", params={"cursor": body["nextCursor"]})).json()
    assert [item["content"] for item in second["items"]] == ["Omar 0"]
    profile = (await user_client.get(f"{API}/users/{omar}")).json()
    assert profile["postsCount"] == 3


async def test_unknown_fields_and_ids(user_client):
    assert (await user_client.post(f"{API}/posts", json={"content": "x", "likeCount": 99})).status_code == 422
    assert (await user_client.get(f"{API}/posts/{uuid.uuid4()}")).status_code == 404
