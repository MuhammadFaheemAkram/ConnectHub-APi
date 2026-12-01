"""
GraphRepository: every query about follows, blocks and mutes (Phase 2).

Three ideas carry this file:

1. LOCK THE TWO PEOPLE IN A FIXED ORDER (lock_users)
   A follow changes two rows in `users`: my following_count and your
   followers_count. Two people following EACH OTHER at the same moment:

       Sara follows Omar:  UPDATE Sara ...  (locks Sara)   then UPDATE Omar ... (waits for Omar)
       Omar follows Sara:  UPDATE Omar ...  (locks Omar)   then UPDATE Sara ... (waits for Sara)

   Each waits for the other forever: a DEADLOCK. PostgreSQL notices after
   deadlock_timeout (1 s), kills one transaction, and that user gets a 500.
   The classic fix: take the locks in ONE global order (by user id, here),
   before changing anything. Then both transactions try Omar-or-Sara-first in
   the SAME order; one simply waits for the other. tests/test_follows.py
   forces the bad interleaving and fails if this ordering is removed.

   FOR NO KEY UPDATE, not FOR UPDATE: inserting a follow checks its foreign
   keys, which takes a KEY SHARE lock on both users. FOR UPDATE conflicts
   with KEY SHARE (every follow of a popular person would also wait on
   unrelated follows' FK checks); FOR NO KEY UPDATE doesn't, and it's exactly
   the lock a plain UPDATE of a non-key column takes anyway.

2. COUNTERS CHANGE IN THE DATABASE: `SET followers_count = followers_count + 1`.
   Reading the number into Python, adding 1, and writing it back would LOSE
   updates when two follows run at once (both read 41, both write 42).

3. ONE QUERY PER PAGE FOR THE VIEWER'S FLAGS (relationship_flags): a list of
   20 people needs "do I follow each of them? do they follow me?". Asking per
   person is the N+1 problem (1 query for the page + 20 for the flags); here
   it's 1 + 1, whatever the page size. tests/test_follow_lists.py counts the
   queries to prove it.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, delete, exists, func, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import aggregate_order_by, insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement

from app.core.cursor import Cursor
from app.models import Block, Follow, Mute, User


@dataclass(frozen=True)
class Flags:
    """How the VIEWER relates to one person. Never stored: computed per request."""

    is_following: bool = False
    follows_you: bool = False
    is_blocked: bool = False  # I blocked them
    is_muted: bool = False  # I muted them
    notify_posts: bool | None = None  # the 🔔, only when I follow them


@dataclass(frozen=True)
class ListedUser:
    """A person on a page, plus the sort key of their row (for the next cursor)."""

    user: User
    created_at: datetime


@dataclass(frozen=True)
class Suggestion:
    user: User
    mutual_count: int
    followed_by: list[str]  # up to 2 handles of people I follow who follow them


def not_blocked_either_way(viewer_id: uuid.UUID, other_id_column) -> ColumnElement[bool]:
    """
    SQL condition: no block between the viewer and the person in `other_id_column`,
    in EITHER direction. Used in every list: if either of you blocked the
    other, you don't appear to each other anywhere.
    """
    return ~exists().where(
        or_(
            and_(Block.blocker_id == viewer_id, Block.blocked_id == other_id_column),
            and_(Block.blocker_id == other_id_column, Block.blocked_id == viewer_id),
        )
    )


class GraphRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    # ---------------------------------------------------------------- locks

    async def lock_users(self, first_id: uuid.UUID, second_id: uuid.UUID) -> None:
        """
        Lock both users' rows until commit, ALWAYS in id order (see 1. above).
        ORDER BY id makes PostgreSQL lock them one by one in that order.
        """
        statement = (
            select(User.id)
            .where(User.id.in_([first_id, second_id]))
            .order_by(User.id)
            .with_for_update(key_share=True)  # = FOR NO KEY UPDATE (read=False + key_share=True)
        )
        await self.db.execute(statement)

    # -------------------------------------------------------------- follows

    async def get_follow(self, follower_id: uuid.UUID, followee_id: uuid.UUID) -> Follow | None:
        return await self.db.get(Follow, (follower_id, followee_id), populate_existing=True)

    async def insert_follow(self, follower_id: uuid.UUID, followee_id: uuid.UUID, notify_posts: bool) -> bool:
        """
        INSERT ... ON CONFLICT DO NOTHING RETURNING: True only if a NEW row
        was created. A second "follow" of the same person inserts nothing, so
        the counters are only changed once: the API's PUT is idempotent.
        """
        statement = (
            insert(Follow)
            .values(follower_id=follower_id, followee_id=followee_id, notify_posts=notify_posts)
            .on_conflict_do_nothing(index_elements=[Follow.follower_id, Follow.followee_id])
            .returning(Follow.follower_id)
        )
        inserted = await self.db.scalar(statement)
        return inserted is not None

    async def set_notify_posts(self, follower_id: uuid.UUID, followee_id: uuid.UUID, notify_posts: bool) -> None:
        statement = (
            update(Follow)
            .where(Follow.follower_id == follower_id, Follow.followee_id == followee_id)
            .values(notify_posts=notify_posts)
        )
        await self.db.execute(statement)

    async def delete_follow(self, follower_id: uuid.UUID, followee_id: uuid.UUID) -> bool:
        """True if a row was actually deleted (so the counters go down exactly once)."""
        statement = (
            delete(Follow)
            .where(Follow.follower_id == follower_id, Follow.followee_id == followee_id)
            .returning(Follow.follower_id)
        )
        deleted = await self.db.scalar(statement)
        return deleted is not None

    async def change_following_count(self, user_id: uuid.UUID, delta: int) -> None:
        """following_count = following_count + delta, computed BY POSTGRESQL (no lost updates)."""
        statement = update(User).where(User.id == user_id).values(following_count=User.following_count + delta)
        await self.db.execute(statement)

    async def change_followers_count(self, user_id: uuid.UUID, delta: int) -> None:
        statement = update(User).where(User.id == user_id).values(followers_count=User.followers_count + delta)
        await self.db.execute(statement)

    # ------------------------------------------------------- blocks & mutes

    async def has_blocked(self, blocker_id: uuid.UUID, blocked_id: uuid.UUID) -> bool:
        statement = select(exists().where(Block.blocker_id == blocker_id, Block.blocked_id == blocked_id))
        return bool(await self.db.scalar(statement))

    async def blocked_either_way(self, first_id: uuid.UUID, second_id: uuid.UUID) -> bool:
        """Has either of the two blocked the other? (One query.)"""
        statement = select(
            exists().where(
                or_(
                    and_(Block.blocker_id == first_id, Block.blocked_id == second_id),
                    and_(Block.blocker_id == second_id, Block.blocked_id == first_id),
                )
            )
        )
        return bool(await self.db.scalar(statement))

    async def insert_block(self, blocker_id: uuid.UUID, blocked_id: uuid.UUID) -> bool:
        statement = (
            insert(Block)
            .values(blocker_id=blocker_id, blocked_id=blocked_id)
            .on_conflict_do_nothing(index_elements=[Block.blocker_id, Block.blocked_id])
            .returning(Block.blocker_id)
        )
        return (await self.db.scalar(statement)) is not None

    async def delete_block(self, blocker_id: uuid.UUID, blocked_id: uuid.UUID) -> None:
        await self.db.execute(delete(Block).where(Block.blocker_id == blocker_id, Block.blocked_id == blocked_id))

    async def insert_mute(self, muter_id: uuid.UUID, muted_id: uuid.UUID) -> None:
        statement = (
            insert(Mute)
            .values(muter_id=muter_id, muted_id=muted_id)
            .on_conflict_do_nothing(index_elements=[Mute.muter_id, Mute.muted_id])
        )
        await self.db.execute(statement)

    async def delete_mute(self, muter_id: uuid.UUID, muted_id: uuid.UUID) -> None:
        await self.db.execute(delete(Mute).where(Mute.muter_id == muter_id, Mute.muted_id == muted_id))

    # ---------------------------------------------------------------- flags

    async def relationship_flags(self, viewer_id: uuid.UUID, user_ids: list[uuid.UUID]) -> dict[uuid.UUID, Flags]:
        """
        The viewer's flags for MANY people in ONE query:

            SELECT u.id,
                   (SELECT f.notify_posts FROM follows f WHERE f.follower_id = :me AND f.followee_id = u.id),
                   EXISTS (SELECT 1 FROM follows f WHERE f.follower_id = u.id AND f.followee_id = :me),
                   EXISTS (SELECT 1 FROM blocks ...), EXISTS (SELECT 1 FROM mutes ...)
            FROM users u WHERE u.id IN (...)

        Each sub-select is one primary-key lookup per person: cheap. The
        "do I follow them" column returns notify_posts (NULL = not following),
        so one sub-select answers two questions.
        """
        if not user_ids:
            return {}
        my_follow = (
            select(Follow.notify_posts)
            .where(Follow.follower_id == viewer_id, Follow.followee_id == User.id)
            .scalar_subquery()
        )
        follows_me = exists().where(Follow.follower_id == User.id, Follow.followee_id == viewer_id)
        i_blocked = exists().where(Block.blocker_id == viewer_id, Block.blocked_id == User.id)
        i_muted = exists().where(Mute.muter_id == viewer_id, Mute.muted_id == User.id)
        statement = select(User.id, my_follow, follows_me, i_blocked, i_muted).where(User.id.in_(user_ids))

        flags = {}
        for user_id, notify_posts, follows_you, is_blocked, is_muted in await self.db.execute(statement):
            flags[user_id] = Flags(
                is_following=notify_posts is not None,
                follows_you=follows_you,
                is_blocked=is_blocked,
                is_muted=is_muted,
                notify_posts=notify_posts,
            )
        return flags

    # ---------------------------------------------------------------- pages

    async def followers_page(
        self, user_id: uuid.UUID, viewer_id: uuid.UUID, cursor: Cursor | None, limit: int
    ) -> list[ListedUser]:
        """People who follow `user_id`, newest follow first. Uses ix_follows_followers_page."""
        return await self._page(
            person_column=Follow.follower_id,
            owner_column=Follow.followee_id,
            owner_id=user_id,
            viewer_id=viewer_id,
            cursor=cursor,
            limit=limit,
        )

    async def following_page(
        self, user_id: uuid.UUID, viewer_id: uuid.UUID, cursor: Cursor | None, limit: int
    ) -> list[ListedUser]:
        """People `user_id` follows, newest first. Uses ix_follows_following_page."""
        return await self._page(
            person_column=Follow.followee_id,
            owner_column=Follow.follower_id,
            owner_id=user_id,
            viewer_id=viewer_id,
            cursor=cursor,
            limit=limit,
        )

    async def _page(self, person_column, owner_column, owner_id, viewer_id, cursor, limit) -> list[ListedUser]:
        """
        SELECT users.*, follows.created_at
        FROM follows JOIN users ON users.id = <person column>
        WHERE <owner column> = :owner
          AND users.disabled_at IS NULL
          AND no block between the viewer and that person
          AND (follows.created_at, <person column>) < (:cursor_time, :cursor_id)    -- only after page 1
        ORDER BY follows.created_at DESC, <person column> DESC
        LIMIT :limit + 1                -- the extra row says "there is a next page"
        """
        statement = (
            select(User, Follow.created_at)
            .join(Follow, person_column == User.id)
            .where(
                owner_column == owner_id,
                User.disabled_at.is_(None),
                not_blocked_either_way(viewer_id, User.id),
            )
            .order_by(Follow.created_at.desc(), person_column.desc())
            .limit(limit + 1)
        )
        if cursor is not None:
            statement = statement.where(tuple_(Follow.created_at, person_column) < tuple_(cursor.created_at, cursor.id))
        rows = []
        for user, created_at in await self.db.execute(statement):
            rows.append(ListedUser(user=user, created_at=created_at))
        return rows

    async def blocked_page(self, viewer_id: uuid.UUID, cursor: Cursor | None, limit: int) -> list[ListedUser]:
        """People I blocked, most recent first (Settings → Blocked accounts)."""
        statement = (
            select(User, Block.created_at)
            .join(Block, Block.blocked_id == User.id)
            .where(Block.blocker_id == viewer_id)
            .order_by(Block.created_at.desc(), Block.blocked_id.desc())
            .limit(limit + 1)
        )
        if cursor is not None:
            statement = statement.where(tuple_(Block.created_at, Block.blocked_id) < tuple_(cursor.created_at, cursor.id))
        rows = []
        for user, created_at in await self.db.execute(statement):
            rows.append(ListedUser(user=user, created_at=created_at))
        return rows

    async def muted_page(self, viewer_id: uuid.UUID, cursor: Cursor | None, limit: int) -> list[ListedUser]:
        """People I muted, most recent first."""
        statement = (
            select(User, Mute.created_at)
            .join(Mute, Mute.muted_id == User.id)
            .where(Mute.muter_id == viewer_id)
            .order_by(Mute.created_at.desc(), Mute.muted_id.desc())
            .limit(limit + 1)
        )
        if cursor is not None:
            statement = statement.where(tuple_(Mute.created_at, Mute.muted_id) < tuple_(cursor.created_at, cursor.id))
        rows = []
        for user, created_at in await self.db.execute(statement):
            rows.append(ListedUser(user=user, created_at=created_at))
        return rows

    # ----------------------------------------------------------- suggestions

    async def suggestions(self, viewer_id: uuid.UUID, limit: int) -> list[Suggestion]:
        """
        "PEOPLE YOU MAY KNOW": friends of friends, in ONE query.

            my_follows   = whom I follow
            candidates   = whom THEY follow, counted: 3 of my people follow Ada -> mutual 3
            minus        me, people I already follow, disabled accounts, blocks either way
            order by     mutual count, then popularity (followers_count)

        A new account follows nobody, so friends-of-friends is empty: the
        service fills the rest with popular accounts (the "cold start").
        """
        me_follows = select(Follow.followee_id).where(Follow.follower_id == viewer_id)
        via = Follow.__table__.alias("via")  # my followee -> their followee
        mine = Follow.__table__.alias("mine")  # me -> my followee
        via_user = User.__table__.alias("via_user")  # who connects us (for "Followed by ...")

        candidates = (
            select(
                via.c.followee_id.label("user_id"),
                func.count().label("mutual_count"),
                # The 2 best-known people in common, for "Followed by @maya_chen and 2 others".
                # array_agg(handle ORDER BY followers_count DESC, handle)
                func.array_agg(
                    aggregate_order_by(via_user.c.handle, via_user.c.followers_count.desc(), via_user.c.handle)
                ).label("followed_by"),
            )
            .select_from(mine)
            .join(via, via.c.follower_id == mine.c.followee_id)
            .join(via_user, via_user.c.id == via.c.follower_id)
            .where(
                mine.c.follower_id == viewer_id,
                via.c.followee_id != viewer_id,
                via.c.followee_id.not_in(me_follows),
            )
            .group_by(via.c.followee_id)
            .subquery()
        )
        statement = (
            select(User, candidates.c.mutual_count, candidates.c.followed_by)
            .join(candidates, candidates.c.user_id == User.id)
            .where(User.disabled_at.is_(None), not_blocked_either_way(viewer_id, User.id))
            .order_by(candidates.c.mutual_count.desc(), User.followers_count.desc(), User.id)
            .limit(limit)
        )
        results = []
        for user, mutual_count, followed_by in await self.db.execute(statement):
            results.append(Suggestion(user=user, mutual_count=mutual_count, followed_by=list(followed_by[:2])))
        return results

    async def popular_users(self, viewer_id: uuid.UUID, exclude: set[uuid.UUID], limit: int) -> list[User]:
        """Cold start: the most-followed accounts I don't follow yet."""
        me_follows = select(Follow.followee_id).where(Follow.follower_id == viewer_id)
        statement = (
            select(User)
            .where(
                User.id != viewer_id,
                User.id.not_in(me_follows),
                User.disabled_at.is_(None),
                not_blocked_either_way(viewer_id, User.id),
            )
            .order_by(User.followers_count.desc(), User.id)
            .limit(limit)
        )
        if exclude:
            statement = statement.where(User.id.not_in(exclude))
        return list(await self.db.scalars(statement))

