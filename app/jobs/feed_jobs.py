"""
FEED JOBS (Phase 4): the background work that keeps `timelines` filled.

    fanout_post(post_id)                     copy a new post into its followers' timelines
    backfill_follow(follower_id, followee_id)  after a follow: copy the followee's recent posts in
    prune_author(user_id, author_id)         after an unfollow/block: remove that author's rows
    sweep_pending_fanouts()      cron, every 10 s   re-enqueue posts whose fan-out never ran
    trim_timelines()             cron, nightly      delete rows older than the retention

Every job is SAFE TO RUN TWICE (arq retries after a crash or a cancel):
inserts use ON CONFLICT DO NOTHING, deletes are naturally repeatable, and
fanout_post re-checks the post's status under a lock.

AND NONE OF THEM IS NEEDED FOR CORRECTNESS. The read side (feed_repository.py)
pulls every post that isn't fanned out, and re-checks follows, blocks and
mutes on every read. If the worker is down, the feed is still right, just
built more at read time. Jobs make reads cheap; they never decide what you see.

`ctx` comes from arq: ctx["sessions"] is the session factory (app/jobs/worker.py),
ctx["redis"] can enqueue more jobs.
"""

import logging
import uuid
from datetime import timedelta

from sqlalchemy import DateTime, Uuid, delete, literal, select, tuple_, union_all
from sqlalchemy.dialects.postgresql import insert

from app.core import clock
from app.core.config import settings
from app.models import FanoutStatus, Follow, Post, Timeline, User

logger = logging.getLogger(__name__)

SWEEP_GRACE_SECONDS = 5  # a post this fresh is probably still in the queue: leave it
SWEEP_BATCH = 500
TRIM_BATCH = 10_000


async def fanout_post(ctx: dict, post_id: str) -> str:
    """
    One INSERT ... SELECT writes a row for every follower (+ the author):

        INSERT INTO timelines (user_id, post_id, author_id, created_at)
        SELECT follower_id, :post, :author, :created FROM follows WHERE followee_id = :author
        UNION ALL SELECT :author, :post, :author, :created
        ON CONFLICT DO NOTHING

    and the status becomes DONE in the SAME transaction. That matters: the
    read side shows a post from timelines only if DONE and pulls it only if
    not DONE; flipping both at one commit means no reader ever sees it twice
    or not at all. (Authors are below the threshold, so this is at most
    FEED_FANOUT_THRESHOLD rows: one transaction is fine.)
    """
    async with ctx["sessions"]() as db:
        post = (
            await db.scalars(select(Post).where(Post.id == uuid.UUID(post_id)).with_for_update())
        ).first()
        if post is None or post.fanout_status != FanoutStatus.PENDING:
            return "nothing to do"
        if post.deleted_at is not None:
            post.fanout_status = FanoutStatus.DONE  # nothing to copy; never pull it either
            await db.commit()
            return "deleted"
        horizon = clock.utc_now() - timedelta(days=settings.feed_timeline_retention_days)
        if post.created_at < horizon:
            # Older than the retention (e.g. after switching from FEED_STRATEGY=read):
            # those pages are built at read time anyway, so copying would only waste rows.
            post.fanout_status = FanoutStatus.SKIPPED
            await db.commit()
            return "older than the retention"

        followers_count = await db.scalar(select(User.followers_count).where(User.id == post.author_id))
        if followers_count >= settings.feed_fanout_threshold:
            post.fanout_status = FanoutStatus.SKIPPED  # a celebrity: readers pull it
            await db.commit()
            return f"skipped ({followers_count} followers)"

        # literal(value, type): a constant column in the SELECT. The TYPE matters:
        # without it asyncpg sends the UUID as text and PostgreSQL refuses to
        # put text into a uuid column (a test caught it).
        post_id = literal(post.id, Uuid())
        author_id = literal(post.author_id, Uuid())
        created_at = literal(post.created_at, DateTime(timezone=True))
        followers = select(Follow.follower_id, post_id, author_id, created_at).where(
            Follow.followee_id == post.author_id
        )
        author_self = select(author_id, post_id, author_id, created_at)
        statement = (
            insert(Timeline)
            .from_select(["user_id", "post_id", "author_id", "created_at"], union_all(followers, author_self))
            .on_conflict_do_nothing()
        )
        result = await db.execute(statement)
        post.fanout_status = FanoutStatus.DONE
        await db.commit()
        return f"fanned out to {result.rowcount} timeline(s)"


async def backfill_follow(ctx: dict, follower_id: str, followee_id: str) -> str:
    """
    Sara just followed Maya: copy Maya's latest FEED_BACKFILL_POSTS fanned-out
    posts (within the retention) into Sara's timeline. Maya's NOT-fanned-out
    posts don't need it: they're pulled at read time anyway.
    Until this runs, Sara's feed misses Maya's older DONE posts for a moment
    (eventual consistency); her NEW posts appear normally.
    """
    follower = uuid.UUID(follower_id)
    followee = uuid.UUID(followee_id)
    async with ctx["sessions"]() as db:
        still_following = await db.get(Follow, (follower, followee))
        if still_following is None:
            return "not following anymore"
        horizon = clock.utc_now() - timedelta(days=settings.feed_timeline_retention_days)
        recent = (
            select(literal(follower, Uuid()), Post.id, Post.author_id, Post.created_at)
            .where(
                Post.author_id == followee,
                Post.deleted_at.is_(None),
                Post.fanout_status == FanoutStatus.DONE,
                Post.created_at >= horizon,
            )
            .order_by(Post.created_at.desc())
            .limit(settings.feed_backfill_posts)
        )
        statement = (
            insert(Timeline)
            .from_select(["user_id", "post_id", "author_id", "created_at"], recent)
            .on_conflict_do_nothing()
        )
        result = await db.execute(statement)
        await db.commit()
        return f"copied {result.rowcount} post(s)"


async def prune_author(ctx: dict, user_id: str, author_id: str) -> str:
    """
    After an unfollow or a block: delete the author's rows from the user's
    timeline. Only to save space: reads already ignore them (they re-check
    follows). If the user followed again meanwhile, keep them.
    """
    user = uuid.UUID(user_id)
    author = uuid.UUID(author_id)
    async with ctx["sessions"]() as db:
        if await db.get(Follow, (user, author)) is not None:
            return "following again: kept"
        result = await db.execute(delete(Timeline).where(Timeline.user_id == user, Timeline.author_id == author))
        await db.commit()
        return f"removed {result.rowcount} row(s)"


async def sweep_pending_fanouts(ctx: dict) -> int:
    """
    THE SAFETY NET for a lost enqueue (Redis down when the post was created,
    or the API died between COMMIT and enqueue): every 10 s, PENDING posts
    older than a few seconds are enqueued again. The job id "fanout:<id>"
    makes a duplicate harmless (arq ignores an id it already has), and
    fanout_post itself does nothing for a post that is no longer PENDING.
    """
    cutoff = clock.utc_now() - timedelta(seconds=SWEEP_GRACE_SECONDS)
    if settings.feed_strategy != "hybrid":
        return 0  # fan-out on read: nothing is ever copied, PENDING posts are simply read
    async with ctx["sessions"]() as db:
        statement = (
            select(Post.id)
            .where(Post.fanout_status == FanoutStatus.PENDING, Post.created_at < cutoff)
            .order_by(Post.created_at)
            .limit(SWEEP_BATCH)
        )
        post_ids = list(await db.scalars(statement))
    for post_id in post_ids:
        await ctx["redis"].enqueue_job("fanout_post", str(post_id), _job_id=f"fanout:{post_id}")
    if post_ids:
        logger.info("Sweeper re-enqueued %s pending fan-out(s)", len(post_ids))
    return len(post_ids)


async def trim_timelines(ctx: dict) -> int:
    """
    Nightly: delete timeline rows older than the retention, in batches of
    10,000 (each its own short transaction, so no long locks and no huge
    WAL burst). Older pages are built at read time.
    """
    horizon = clock.utc_now() - timedelta(days=settings.feed_timeline_retention_days)
    total = 0
    while True:
        async with ctx["sessions"]() as db:
            batch = (
                select(Timeline.user_id, Timeline.post_id).where(Timeline.created_at < horizon).limit(TRIM_BATCH)
            )
            keys = []
            for user_id, post_id in await db.execute(batch):
                keys.append((user_id, post_id))
            if not keys:
                return total
            await db.execute(delete(Timeline).where(tuple_(Timeline.user_id, Timeline.post_id).in_(keys)))
            await db.commit()
            total = total + len(keys)
