"""
Likes and bookmarks: idempotency, counters under load, the like/delete race,
who liked, and private bookmarks.
"""

import asyncio
import uuid

from sqlalchemy import func, select

from app.models import Post, PostLike
from app.repositories.post_repository import PostRepository
from tests.conftest import API, TestSessionLocal, create_many_users, make_client
from tests.helpers import my_id, new_post


async def test_like_and_unlike_are_idempotent(user_client, other_client):
    post = await new_post(other_client)
    liked = await user_client.put(f"{API}/posts/{post['id']}/like")
    again = await user_client.put(f"{API}/posts/{post['id']}/like")
    assert liked.json()["likeCount"] == 1
    assert again.json()["likeCount"] == 1  # a retried like isn't counted twice
    assert again.json()["isLiked"] is True

    unliked = await user_client.delete(f"{API}/posts/{post['id']}/like")
    unliked_again = await user_client.delete(f"{API}/posts/{post['id']}/like")
    assert unliked.json()["likeCount"] == 0
    assert unliked_again.json()["likeCount"] == 0
    assert unliked_again.json()["isLiked"] is False


async def test_fifty_people_like_at_once(user_client):
    """A small viral moment: 50 likes in parallel, none lost (Phase 4 measures much bigger)."""
    post = await new_post(user_client)
    fans = await create_many_users(50)

    async def like_as(headers):
        async with make_client(headers) as fan:
            return await fan.put(f"{API}/posts/{post['id']}/like")

    responses = await asyncio.gather(*[like_as(headers) for _, headers in fans])
    for response in responses:
        assert response.status_code == 200
    final = (await user_client.get(f"{API}/posts/{post['id']}")).json()
    assert final["likeCount"] == 50


async def test_like_racing_a_delete_is_refused(user_client, other_client, monkeypatch):
    """
    Omar deletes his post while Sara likes it. The delete takes the post's
    lock first and holds it a moment; Sara's like passed its early check
    (the post existed), then waits for the lock. Because the like checks the
    post AGAIN after locking (_lock_alive), it sees the delete: 404, and no
    like is counted on a deleted post. Checked: without that second check the
    like answers 200 and like_count goes up on a post nobody can see.
    """
    post = await new_post(other_client)
    original = PostRepository.lock_post
    calls = {"count": 0}

    async def first_lock_pauses(self, post_id):
        locked = await original(self, post_id)
        calls["count"] = calls["count"] + 1
        if calls["count"] == 1:
            await asyncio.sleep(0.3)
        return locked

    monkeypatch.setattr(PostRepository, "lock_post", first_lock_pauses)

    async def like_a_moment_later():
        await asyncio.sleep(0.05)
        return await user_client.put(f"{API}/posts/{post['id']}/like")

    deleted, liked = await asyncio.gather(other_client.delete(f"{API}/posts/{post['id']}"), like_a_moment_later())
    assert deleted.status_code == 204
    assert liked.status_code == 404
    # The status code alone isn't proof: without the re-check the like is
    # SAVED and then building the response fails with 404 (a first version
    # of this test passed that way). Look at the rows.
    async with TestSessionLocal() as session:
        likes = await session.scalar(select(func.count()).select_from(PostLike))
        stored = await session.get(Post, uuid.UUID(post["id"]))
    assert likes == 0
    assert stored.like_count == 0


async def test_who_liked(user_client, other_client, third_client):
    post = await new_post(user_client)
    await other_client.put(f"{API}/posts/{post['id']}/like")
    await third_client.put(f"{API}/posts/{post['id']}/like")
    await user_client.put(f"{API}/users/{await my_id(third_client)}/follow")

    body = (await user_client.get(f"{API}/posts/{post['id']}/likes")).json()
    assert [item["handle"] for item in body["items"]] == ["nadia", "omar"]  # newest like first
    assert body["items"][0]["isFollowing"] is True


async def test_bookmarks_are_private_and_listed_by_save_time(user_client, other_client):
    older = await new_post(other_client, "older post")
    newer = await new_post(other_client, "newer post")
    await user_client.put(f"{API}/posts/{newer['id']}/bookmark")
    saved = await user_client.put(f"{API}/posts/{older['id']}/bookmark")  # saved LAST
    assert saved.json()["isBookmarked"] is True

    mine = (await user_client.get(f"{API}/me/bookmarks")).json()["items"]
    assert [item["content"] for item in mine] == ["older post", "newer post"]  # by save time
    # Omar sees his post without Sara's bookmark flag, and has no bookmarks himself.
    assert (await other_client.get(f"{API}/posts/{older['id']}")).json()["isBookmarked"] is False
    assert (await other_client.get(f"{API}/me/bookmarks")).json()["items"] == []

    await other_client.delete(f"{API}/posts/{older['id']}")  # deleted posts drop out
    mine = (await user_client.get(f"{API}/me/bookmarks")).json()["items"]
    assert [item["content"] for item in mine] == ["newer post"]

    removed = await user_client.delete(f"{API}/posts/{newer['id']}/bookmark")
    assert removed.json()["isBookmarked"] is False
