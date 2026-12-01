"""
BOTH FEED STRATEGIES MUST SHOW EXACTLY WHAT THE SIMPLE QUERY SHOWS.

Phase 3's following feed is one obvious query (fan-out on read). Phase 4's
hybrid builds the same feed from three sources: timeline rows, posts pulled
at read time, and an older-than-retention read path. Three sources = three
chances to show a post twice, miss one, or put one in the wrong order.

So: build random WORLDS (people, follows, posts over 60 days, deletions,
mutes, blocks, a disabled account, celebrities above the threshold, some
fan-outs done and some still pending, follows and unfollows AFTER fan-out),
then for every person read EVERY page of the hybrid feed with a random page
size and compare it with the simple query's full answer. Like Momentum's
"SQL streaks == Python streaks", one implementation checks the other.
"""

import random
from datetime import timedelta

import pytest
from sqlalchemy import select, update

from app.core.config import settings
from app.core.security import create_access_token
from app.jobs import feed_jobs
from app.models import Block, FanoutStatus, Follow, Mute, Post, User, UserSettings
from app.repositories.post_repository import PostRepository
from tests.conftest import API, TestSessionLocal, make_client, shared_password_hash

PEOPLE = 12


async def build_world(seed: int, now) -> list[User]:
    rng = random.Random(seed)
    password_hash = await shared_password_hash()
    async with TestSessionLocal() as db:
        people = []
        for number in range(PEOPLE):
            user = User(email=f"w{number}@example.com", name=f"W {number}", handle=f"w_{number}", hashed_password=password_hash)
            db.add(user)
            people.append(user)
        await db.flush()
        for user in people:
            db.add(UserSettings(user_id=user.id))

        pairs = set()
        for follower in people:
            for followee in rng.sample(people, rng.randint(0, PEOPLE - 1)):
                if followee.id != follower.id:
                    pairs.add((follower.id, followee.id))
        for follower_id, followee_id in pairs:
            db.add(Follow(follower_id=follower_id, followee_id=followee_id))
        await db.flush()
        # Counters matter: the fan-out job reads followers_count against the threshold.
        for user in people:
            count = 0
            for _, followee_id in pairs:
                if followee_id == user.id:
                    count = count + 1
            user.followers_count = count

        posts = []
        for number in range(rng.randint(30, 70)):
            author = rng.choice(people)
            created = now - timedelta(minutes=rng.randint(1, 60 * 24 * 60))  # within 60 days
            post = Post(author_id=author.id, content=f"post {number}", created_at=created)
            db.add(post)
            posts.append(post)
        await db.commit()
    return people, posts, pairs, rng


async def shake_world(people, posts, pairs, rng, now) -> None:
    """Fan out a random subset (with the current threshold), then change the world AFTER."""
    ctx = {"sessions": TestSessionLocal}
    for post in rng.sample(posts, int(len(posts) * 0.7)):
        await feed_jobs.fanout_post(ctx, str(post.id))

    async with TestSessionLocal() as db:
        # Deletions (some fanned out, some not).
        for post in rng.sample(posts, 5):
            await db.execute(update(Post).where(Post.id == post.id).values(deleted_at=now))
        # A mute and a disabled account.
        muter, muted = rng.sample(people, 2)
        db.add(Mute(muter_id=muter.id, muted_id=muted.id))
        disabled = rng.choice(people)
        await db.execute(update(User).where(User.id == disabled.id).values(disabled_at=now))
        # A block (which removes follows both ways, as the API does).
        blocker, blocked = rng.sample(people, 2)
        db.add(Block(blocker_id=blocker.id, blocked_id=blocked.id))
        for follower_id, followee_id in [(blocker.id, blocked.id), (blocked.id, blocker.id)]:
            follow = await db.get(Follow, (follower_id, followee_id))
            if follow is not None:
                await db.delete(follow)
        # Unfollows WITHOUT the prune job: reads must ignore the stale timeline rows.
        existing = list(pairs)
        for follower_id, followee_id in rng.sample(existing, min(4, len(existing))):
            follow = await db.get(Follow, (follower_id, followee_id))
            if follow is not None:
                await db.delete(follow)
        # New follows WITH the backfill job (as the API enqueues it).
        new_follows = []
        for _ in range(4):
            follower, followee = rng.sample(people, 2)
            if (follower.id, followee.id) in new_follows:
                continue
            if await db.get(Follow, (follower.id, followee.id)) is None:
                db.add(Follow(follower_id=follower.id, followee_id=followee.id))
                new_follows.append((follower.id, followee.id))
        await db.commit()
    for follower_id, followee_id in new_follows:
        await feed_jobs.backfill_follow(ctx, str(follower_id), str(followee_id))


async def hybrid_pages(user, page_size: int) -> list[str]:
    headers = {"Authorization": f"Bearer {create_access_token(user.id)}"}
    seen = []
    cursor = None
    async with make_client(headers) as client:
        while True:
            params = {"scope": "following", "limit": page_size}
            if cursor is not None:
                params["cursor"] = cursor
            response = await client.get(f"{API}/feed", params=params)
            if response.status_code == 403:  # the disabled person can't read anything
                return None
            body = response.json()
            for item in body["items"]:
                seen.append(item["id"])
            cursor = body["nextCursor"]
            if cursor is None:
                return seen


async def simple_answer(user) -> list[str]:
    async with TestSessionLocal() as db:
        rows = await PostRepository(db).feed_page(user.id, following_only=True, cursor=None, limit=10_000)
    ids = []
    for row in rows:
        ids.append(str(row.post.id))
    return ids


@pytest.mark.parametrize("strategy", ["read-per-author", "read-global", "hybrid"])
@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5, 6, 7, 8])
async def test_feed_strategies_equal_the_simple_query(client, seed, strategy, monkeypatch, frozen_clock):
    rng_settings = random.Random(seed * 1000)
    # Different worlds stress different paths: everyone a celebrity (pure
    # read), nobody (pure write), or a mix; a short retention puts many posts
    # below the horizon (the older-than-retention path).
    monkeypatch.setattr(settings, "feed_fanout_threshold", rng_settings.choice([0, 3, 5, 1000]))
    monkeypatch.setattr(settings, "feed_timeline_retention_days", rng_settings.choice([10, 30, 365]))
    if strategy == "hybrid":
        monkeypatch.setattr(settings, "feed_strategy", "hybrid")
    else:
        monkeypatch.setattr(settings, "feed_strategy", "read")
        # The adaptive switch, forced to one side: everyone below / above it.
        monkeypatch.setattr(settings, "feed_per_author_below", 10**9 if strategy == "read-per-author" else 0)
    now = frozen_clock.now()

    people, posts, pairs, rng = await build_world(seed, now)
    await shake_world(people, posts, pairs, rng, now)

    statuses = set()
    async with TestSessionLocal() as db:
        for post in await db.scalars(select(Post)):
            statuses.add(post.fanout_status)
    compared = 0
    for user in people:
        expected = await simple_answer(user)
        actual = await hybrid_pages(user, page_size=rng.randint(1, 7))
        if actual is None:
            continue
        assert actual == expected, f"{strategy}, seed {seed}, @{user.handle}"
        compared = compared + 1
    assert compared >= PEOPLE - 1
    # The world really mixed both sources (unless the threshold made it all one kind).
    assert FanoutStatus.PENDING in statuses
