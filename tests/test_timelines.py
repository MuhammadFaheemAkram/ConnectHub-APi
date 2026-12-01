"""
The fan-out jobs one by one, what the API enqueues, the sweeper and the
trim, "N new posts", and the hybrid page's query count.
"""

import uuid
from datetime import timedelta

import pytest

from sqlalchemy import func, select, update

from app.core.config import settings
from app.jobs import feed_jobs
from app.models import FanoutStatus, Post, Timeline
from tests.conftest import API, TestSessionLocal, create_many_users, make_client
from tests.helpers import feed_contents, my_id, new_post

CTX = {"sessions": TestSessionLocal}


@pytest.fixture(autouse=True)
def hybrid_strategy(monkeypatch):
    """These tests are about timelines: run them with FEED_STRATEGY=hybrid (the default is read)."""
    monkeypatch.setattr(settings, "feed_strategy", "hybrid")


async def timeline_owners(post_id: str) -> set[str]:
    async with TestSessionLocal() as db:
        rows = await db.scalars(select(Timeline.user_id).where(Timeline.post_id == uuid.UUID(post_id)))
        owners = set()
        for user_id in rows:
            owners.add(str(user_id))
        return owners


async def status_of(post_id: str) -> FanoutStatus:
    async with TestSessionLocal() as db:
        return (await db.get(Post, uuid.UUID(post_id))).fanout_status


async def test_creating_a_post_enqueues_its_fanout(user_client, recorded_jobs):
    post = await new_post(user_client)
    assert recorded_jobs.only("fanout_post") == [("fanout_post", (post["id"],))]


async def test_fanout_copies_to_followers_and_author(user_client, other_client, third_client, recorded_jobs):
    sara = await my_id(user_client)
    await other_client.put(f"{API}/users/{sara}/follow")
    await third_client.put(f"{API}/users/{sara}/follow")
    recorded_jobs.jobs.clear()  # the follows' backfills aren't the point here
    post = await new_post(user_client, "to my followers")
    assert await status_of(post["id"]) == FanoutStatus.PENDING

    await recorded_jobs.run_all()
    assert await status_of(post["id"]) == FanoutStatus.DONE
    assert await timeline_owners(post["id"]) == {sara, await my_id(other_client), await my_id(third_client)}

    again = await feed_jobs.fanout_post(CTX, post["id"])  # a retried job
    assert again == "nothing to do"


async def test_a_post_shows_once_before_and_after_its_fanout(user_client, other_client, recorded_jobs):
    """PENDING: pulled at read time. DONE: from the timeline. Never both, never neither."""
    await user_client.put(f"{API}/users/{await my_id(other_client)}/follow")
    await new_post(other_client, "fresh")
    assert await feed_contents(user_client, "following") == ["fresh"]  # before the job
    await recorded_jobs.run_all()
    assert await feed_contents(user_client, "following") == ["fresh"]  # after the job


async def test_celebrities_are_skipped_and_pulled(user_client, other_client, recorded_jobs, monkeypatch):
    monkeypatch.setattr(settings, "feed_fanout_threshold", 1)
    await user_client.put(f"{API}/users/{await my_id(other_client)}/follow")  # Omar: 1 follower = "celebrity"
    post = await new_post(other_client, "famous words")
    await recorded_jobs.run_all()
    assert await status_of(post["id"]) == FanoutStatus.SKIPPED
    assert await timeline_owners(post["id"]) == set()
    assert await feed_contents(user_client, "following") == ["famous words"]  # pulled


async def test_a_post_deleted_before_its_fanout_is_never_copied(user_client, recorded_jobs):
    post = await new_post(user_client)
    await user_client.delete(f"{API}/posts/{post['id']}")
    await recorded_jobs.run_all()
    assert await status_of(post["id"]) == FanoutStatus.DONE
    assert await timeline_owners(post["id"]) == set()


async def test_unfollow_hides_at_once_and_the_prune_frees_space(user_client, other_client, recorded_jobs):
    omar = await my_id(other_client)
    sara = await my_id(user_client)
    await user_client.put(f"{API}/users/{omar}/follow")
    post = await new_post(other_client, "omar's")
    await recorded_jobs.run_all()
    assert sara in await timeline_owners(post["id"])

    await user_client.delete(f"{API}/users/{omar}/follow")
    assert recorded_jobs.names("fanout_post", "backfill_follow", "prune_author") == ["prune_author"]
    assert await feed_contents(user_client, "following") == []  # BEFORE the prune runs
    await recorded_jobs.run_all()
    assert sara not in await timeline_owners(post["id"])


async def test_prune_keeps_rows_if_followed_again(user_client, other_client, recorded_jobs):
    omar = await my_id(other_client)
    await user_client.put(f"{API}/users/{omar}/follow")
    post = await new_post(other_client)
    await recorded_jobs.run_all()
    await user_client.delete(f"{API}/users/{omar}/follow")
    await user_client.put(f"{API}/users/{omar}/follow")  # changed their mind before the prune ran
    await recorded_jobs.run_all()
    assert await my_id(user_client) in await timeline_owners(post["id"])


async def test_backfill_after_a_follow(user_client, other_client, recorded_jobs):
    """Eventual consistency, on purpose: older fanned-out posts arrive when the backfill job runs."""
    omar = await my_id(other_client)
    await new_post(other_client, "before you followed")
    await recorded_jobs.run_all()  # fanned out to Omar's (zero) followers

    await user_client.put(f"{API}/users/{omar}/follow")
    assert recorded_jobs.names("fanout_post", "backfill_follow", "prune_author") == ["backfill_follow"]
    assert await feed_contents(user_client, "following") == []  # not yet...
    await recorded_jobs.run_all()
    assert await feed_contents(user_client, "following") == ["before you followed"]  # ...now


async def test_block_prunes_both_directions(user_client, other_client, recorded_jobs):
    omar = await my_id(other_client)
    sara = await my_id(user_client)
    await user_client.put(f"{API}/users/{omar}/follow")
    await other_client.put(f"{API}/users/{sara}/follow")
    recorded_jobs.jobs.clear()
    await user_client.put(f"{API}/users/{omar}/block")
    assert sorted(recorded_jobs.only("prune_author")) == sorted([("prune_author", (sara, omar)), ("prune_author", (omar, sara))])


async def test_sweeper_requeues_only_old_pending_posts(user_client, recorded_jobs, frozen_clock):
    sara = await my_id(user_client)
    now = frozen_clock.now()
    async with TestSessionLocal() as db:
        stuck = Post(author_id=uuid.UUID(sara), content="enqueue was lost", created_at=now - timedelta(minutes=2))
        fresh = Post(author_id=uuid.UUID(sara), content="just posted", created_at=now - timedelta(seconds=1))
        done = Post(
            author_id=uuid.UUID(sara), content="done", created_at=now - timedelta(minutes=5), fanout_status=FanoutStatus.DONE
        )
        db.add_all([stuck, fresh, done])
        await db.commit()
    count = await feed_jobs.sweep_pending_fanouts({"sessions": TestSessionLocal, "redis": recorded_jobs})
    assert count == 1
    assert recorded_jobs.only("fanout_post") == [("fanout_post", (str(stuck.id),))]


async def test_trim_deletes_only_old_rows(user_client, frozen_clock, monkeypatch):
    monkeypatch.setattr(settings, "feed_timeline_retention_days", 30)
    sara = uuid.UUID(await my_id(user_client))
    now = frozen_clock.now()
    async with TestSessionLocal() as db:
        old = Post(author_id=sara, content="old", created_at=now - timedelta(days=40))
        recent = Post(author_id=sara, content="recent", created_at=now - timedelta(days=2))
        db.add_all([old, recent])
        await db.flush()
        for post in (old, recent):
            db.add(Timeline(user_id=sara, post_id=post.id, author_id=sara, created_at=post.created_at))
        await db.commit()
    assert await feed_jobs.trim_timelines(CTX) == 1
    async with TestSessionLocal() as db:
        assert await db.scalar(select(func.count()).select_from(Timeline)) == 1


async def test_new_posts_count(user_client, other_client, third_client):
    await user_client.put(f"{API}/users/{await my_id(other_client)}/follow")
    newest_seen = await new_post(other_client, "seen")
    await new_post(other_client, "new 1")
    await new_post(third_client, "new 2 (not followed)")
    await new_post(other_client, "new 3")

    following = (await user_client.get(f"{API}/feed/new-count", params={"scope": "following", "sinceId": newest_seen["id"]})).json()
    everyone = (await user_client.get(f"{API}/feed/new-count", params={"sinceId": newest_seen["id"]})).json()
    assert following == {"count": 2, "hasMore": False}
    assert everyone == {"count": 3, "hasMore": False}


async def test_new_posts_count_stops_at_99(user_client, other_client, frozen_clock):
    seen = await new_post(user_client, "seen")
    sara = uuid.UUID(await my_id(user_client))
    async with TestSessionLocal() as db:
        base = (await db.get(Post, uuid.UUID(seen["id"]))).created_at
        for number in range(120):
            db.add(Post(author_id=sara, content=f"burst {number}", created_at=base + timedelta(seconds=number + 1)))
        await db.commit()
    body = (await user_client.get(f"{API}/feed/new-count", params={"sinceId": seen["id"]})).json()
    assert body == {"count": 99, "hasMore": True}


async def test_hybrid_page_costs_the_same_for_any_size(user_client, query_counter, recorded_jobs):
    authors = await create_many_users(25, prefix="author")
    for _, headers in authors:
        async with make_client(headers) as author:
            await new_post(author, "hello @sara")
    for author_id, _ in authors:
        await user_client.put(f"{API}/users/{author_id}/follow")
    await recorded_jobs.run_all()
    async with TestSessionLocal() as db:  # half of them fanned out, half still pending (pulled)
        await db.execute(update(Post).where(Post.content == "hello @sara", Post.id.in_(
            select(Post.id).where(Post.content == "hello @sara").limit(12))).values(fanout_status=FanoutStatus.PENDING))
        await db.commit()

    query_counter.count = 0
    small = await user_client.get(f"{API}/feed", params={"scope": "following", "limit": 5})
    small_queries = query_counter.count
    query_counter.count = 0
    large = await user_client.get(f"{API}/feed", params={"scope": "following", "limit": 25})
    large_queries = query_counter.count
    assert len(small.json()["items"]) == 5
    assert len(large.json()["items"]) == 25
    assert small_queries == large_queries
    # the current user, the ids (timeline + pulled), the older part (this world is
    # small: the recent part runs out), the rows, the flags, the mentions
    assert large_queries <= 6, query_counter.statements


async def test_read_strategy_writes_nothing_in_the_background(user_client, other_client, recorded_jobs, monkeypatch, frozen_clock):
    """FEED_STRATEGY=read: no fan-out, no backfill, no prune; the sweeper leaves PENDING posts alone."""
    monkeypatch.setattr(settings, "feed_strategy", "read")
    omar = await my_id(other_client)
    await user_client.put(f"{API}/users/{omar}/follow")
    await new_post(other_client, "read me")
    await user_client.delete(f"{API}/users/{omar}/follow")
    assert recorded_jobs.only("fanout_post", "backfill_follow", "prune_author") == []
    async with TestSessionLocal() as db:
        db.add(Post(author_id=uuid.UUID(omar), content="old pending", created_at=frozen_clock.now() - timedelta(minutes=5)))
        await db.commit()
    assert await feed_jobs.sweep_pending_fanouts({"sessions": TestSessionLocal, "redis": recorded_jobs}) == 0


async def test_fanout_skips_posts_older_than_the_retention(user_client, frozen_clock):
    """After switching read -> hybrid, old PENDING posts aren't copied: those pages are read-time anyway."""
    sara = uuid.UUID(await my_id(user_client))
    async with TestSessionLocal() as db:
        old = Post(author_id=sara, content="last year", created_at=frozen_clock.now() - timedelta(days=400))
        db.add(old)
        await db.commit()
    assert await feed_jobs.fanout_post(CTX, str(old.id)) == "older than the retention"
    assert await status_of(str(old.id)) == FanoutStatus.SKIPPED

