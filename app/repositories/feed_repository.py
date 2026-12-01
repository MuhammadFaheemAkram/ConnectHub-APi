"""
FeedRepository: the FOLLOWING feed (Phase 4): fan-out on read per author
(the default, read_ids_page), and the hybrid with precomputed timelines.

Phase 3 built it with ONE query at read time ("fan-out on read"):

    posts WHERE author_id IN (whom I follow) ORDER BY created_at DESC LIMIT 21

Phase 4 measured that on 50,000 users / 2 million posts (PHASE_4_SUMMARY.md)
and adds the two classic alternatives:

  FAN-OUT ON WRITE   when someone posts, a job copies the post into every
                     follower's `timelines` rows; reading = one index range.
  HYBRID             fan-out on write for ordinary authors, but authors with
                     >= FEED_FANOUT_THRESHOLD followers are never copied
                     (one post = 20,000 rows); their posts are PULLED at read.

HOW A PAGE IS BUILT HERE (following_ids_page)

    my authors   = the people I follow + me, minus disabled, blocked (either
                   way) and muted accounts                 (one small set)

    part A       timeline rows:  WHERE user_id = me AND author_id IN my authors
                 (posts that were fanned out to me)        -> ix_timelines_page
    part B       PULLED posts:   for EACH of my authors, their newest posts that
                 are NOT fanned out (celebrities' posts, and fresh posts whose
                 fan-out job hasn't run yet)               -> ix_posts_author_pull
                 (a LATERAL join: "for each author, the top 21")

    page         A UNION ALL B, newest first, LIMIT 21

A post is in exactly one of the parts (fanout_status DONE = A, otherwise B),
so nothing is shown twice. Checking "author_id IN my authors" at read time
makes an unfollow, a block or a mute take effect immediately, before any
cleanup job runs.

RETENTION: timeline rows are kept FEED_TIMELINE_RETENTION_DAYS. A page older
than that horizon is built at read time (older_ids_page: B without the
status filter), and the service glues the two when a page crosses it.
"""

import uuid
from datetime import datetime

from sqlalchemy import Uuid, and_, literal, select, text, true, tuple_, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cursor import Cursor
from app.models import FanoutStatus, Follow, Post, Timeline, User
from app.repositories.graph_repository import not_blocked_either_way
from app.repositories.post_repository import PostRow, not_muted


def my_authors(viewer_id: uuid.UUID):
    """
    The authors whose posts belong in my following feed, as a subquery:
    the people I follow + me, live accounts only, no blocks, no mutes.

        SELECT u.id FROM (SELECT followee_id FROM follows WHERE follower_id = :me
                          UNION ALL SELECT :me) c
        JOIN users u ON u.id = c.author_id
        WHERE u.disabled_at IS NULL AND no block AND no mute

    START FROM MY FOLLOWS, THEN LOOK UP EACH USER BY PRIMARY KEY.
    The first version said WHERE users.id = :me OR users.id IN (my follows):
    PostgreSQL can't answer "this id OR one of those" with one index lookup,
    so it read ALL 50,000 users to keep 87 of them (a Seq Scan, 6 ms on the
    benchmark database: most of a page's time). EXPLAIN found it; see
    PHASE_4_SUMMARY.md. Kotlin analogy: iterating a 50,000-item list to
    filter by a Set, instead of looking up the Set's 87 keys in a Map.
    """
    followees = select(Follow.followee_id.label("author_id")).where(Follow.follower_id == viewer_id)
    me = select(literal(viewer_id, Uuid()).label("author_id"))
    candidates = union_all(followees, me).subquery("candidates")
    return (
        select(User.id.label("author_id"))
        .join(candidates, candidates.c.author_id == User.id)
        .where(
            User.disabled_at.is_(None),
            not_blocked_either_way(viewer_id, User.id),
            not_muted(viewer_id, User.id),
        )
        .subquery("my_authors")
    )


def before_cursor(created_column, id_column, cursor: Cursor | None):
    """(created, id) < cursor, or no condition on page 1."""
    if cursor is None:
        return true()
    return tuple_(created_column, id_column) < tuple_(cursor.created_at, cursor.id)


def pulled_posts(authors, cursor: Cursor | None, limit: int, *conditions):
    """
    For EACH author: their newest `limit` live posts matching `conditions`.

        SELECT p.id, p.created_at
        FROM my_authors a
        CROSS JOIN LATERAL (
            SELECT id, created_at FROM posts
            WHERE author_id = a.author_id AND deleted_at IS NULL AND <conditions> AND (created_at, id) < cursor
            ORDER BY created_at DESC, id DESC
            LIMIT :limit
        ) p

    LATERAL = "run this subquery once per row of the left side, and it may use
    that row's columns" (here a.author_id). Each run is a short backward scan
    of one author's slice of an index, so the cost grows with the NUMBER of
    authors, not with how many posts exist. (Kotlin: authors.flatMap { top21(it) }.)
    """
    per_author = (
        select(Post.id.label("post_id"), Post.created_at.label("created_at"))
        .where(
            Post.author_id == authors.c.author_id,
            Post.deleted_at.is_(None),
            before_cursor(Post.created_at, Post.id, cursor),
            *conditions,
        )
        .order_by(Post.created_at.desc(), Post.id.desc())
        .limit(limit)
        .lateral("per_author")
    )
    return select(per_author.c.post_id, per_author.c.created_at).select_from(authors).join(per_author, true())


async def force_custom_plan(db: AsyncSession) -> None:
    """
    THE GENERIC-PLAN FLIP (found on the benchmark database).
    asyncpg prepares each statement once per connection and reuses it. For a
    prepared statement PostgreSQL plans the first 5 executions with the real
    values ("custom plans"), then may switch to ONE "generic" plan that works
    without knowing the values. For the hybrid query that generic plan was
    bad: the same reader's page went from 18 ms to 150-290 ms at the 6th run,
    and every later reader on that connection inherited it.
    SET LOCAL plan_cache_mode = force_custom_plan (for this transaction only)
    makes PostgreSQL plan with the real values every time: ~0.5 ms of
    planning, against a 10x slowdown. The per-author read didn't flip
    (measured), so only the hybrid pays for this.
    """
    await db.execute(text("SET LOCAL plan_cache_mode = force_custom_plan"))


class FeedRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def following_ids_page(
        self, viewer_id: uuid.UUID, cursor: Cursor | None, limit: int, horizon: datetime
    ) -> list[tuple[uuid.UUID, datetime]]:
        """The newest (post id, created_at) pairs at or after `horizon`: timeline rows + pulled posts."""
        await force_custom_plan(self.db)
        authors = my_authors(viewer_id)
        fetch = limit + 1

        part_a = (
            select(Timeline.post_id.label("post_id"), Timeline.created_at.label("created_at"))
            .join(Post, Post.id == Timeline.post_id)
            .where(
                Timeline.user_id == viewer_id,
                Timeline.author_id.in_(select(authors.c.author_id)),
                Timeline.created_at >= horizon,
                Post.deleted_at.is_(None),
                before_cursor(Timeline.created_at, Timeline.post_id, cursor),
            )
            .order_by(Timeline.created_at.desc(), Timeline.post_id.desc())
            .limit(fetch)
        )
        part_b = pulled_posts(
            authors, cursor, fetch, Post.fanout_status != FanoutStatus.DONE, Post.created_at >= horizon
        )
        both = union_all(part_a, part_b).subquery("both_parts")
        statement = (
            select(both.c.post_id, both.c.created_at)
            .order_by(both.c.created_at.desc(), both.c.post_id.desc())
            .limit(fetch)
        )
        return await self._pairs(statement)

    async def read_ids_page(
        self, viewer_id: uuid.UUID, cursor: Cursor | None, limit: int
    ) -> list[tuple[uuid.UUID, datetime]]:
        """
        THE DEFAULT (FEED_STRATEGY=read): fan-out on READ, per author.
        For each person I follow, their newest live posts (LATERAL), merged.

        Why not Phase 3's single "posts WHERE author_id IN (...)" query? It
        walks the GLOBAL newest-first index and skips everyone I don't follow.
        Fine when my people post a lot; but for a reader who follows a few
        quiet accounts it walks almost the whole index: 260-430 ms on the
        benchmark database, against 3.5 ms for this per-author version
        (PHASE_4_SUMMARY.md). The per-author cost grows with how many people
        I follow, never with how many posts exist.
        """
        return await self._read_path(viewer_id, cursor, limit)

    async def older_ids_page(
        self, viewer_id: uuid.UUID, cursor: Cursor | None, limit: int, horizon: datetime
    ) -> list[tuple[uuid.UUID, datetime]]:
        """Hybrid pages older than the timeline horizon: the read path, below the horizon."""
        return await self._read_path(viewer_id, cursor, limit, Post.created_at < horizon)

    async def _read_path(self, viewer_id, cursor, limit, *conditions) -> list[tuple[uuid.UUID, datetime]]:
        authors = my_authors(viewer_id)
        pulled = pulled_posts(authors, cursor, limit + 1, *conditions).subquery("read_path")
        statement = (
            select(pulled.c.post_id, pulled.c.created_at)
            .order_by(pulled.c.created_at.desc(), pulled.c.post_id.desc())
            .limit(limit + 1)
        )
        return await self._pairs(statement)

    async def _pairs(self, statement) -> list[tuple[uuid.UUID, datetime]]:
        pairs = []
        for post_id, created_at in await self.db.execute(statement):
            pairs.append((post_id, created_at))
        return pairs

    async def load_rows(self, ids: list[uuid.UUID]) -> list[PostRow]:
        """The posts with their authors, in the order of `ids` (one query)."""
        if not ids:
            return []
        statement = select(Post, User).join(User, User.id == Post.author_id).where(Post.id.in_(ids))
        by_id = {}
        for post, author in await self.db.execute(statement):
            by_id[post.id] = PostRow(post=post, author=author, sort_time=post.created_at)
        rows = []
        for post_id in ids:
            if post_id in by_id:
                rows.append(by_id[post_id])
        return rows

    async def count_newer(self, viewer_id: uuid.UUID, following_only: bool, since: Cursor, cap: int) -> int:
        """
        "N new posts" since the newest post the app shows. Counting at read
        time is cheap here whatever the strategy: only posts NEWER than
        `since` are touched (usually a handful), and we stop at cap + 1.
        """
        newer = tuple_(Post.created_at, Post.id) > tuple_(since.created_at, since.id)
        if following_only:
            authors = my_authors(viewer_id)
            per_author = (
                select(Post.id)
                .where(Post.author_id == authors.c.author_id, Post.deleted_at.is_(None), newer)
                .limit(cap + 1)
                .lateral("per_author")
            )
            candidates = select(per_author.c.id).select_from(authors).join(per_author, true()).limit(cap + 1)
        else:
            candidates = (
                select(Post.id)
                .join(User, User.id == Post.author_id)
                .where(
                    newer,
                    Post.deleted_at.is_(None),
                    User.disabled_at.is_(None),
                    and_(not_blocked_either_way(viewer_id, Post.author_id), not_muted(viewer_id, Post.author_id)),
                )
                .limit(cap + 1)
            )
        found = await self.db.scalars(candidates)
        return len(list(found))
