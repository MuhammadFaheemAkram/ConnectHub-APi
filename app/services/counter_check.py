"""
COUNTER RECONCILIATION: do the stored counters still match the real rows?

    users.followers_count  = count(follows WHERE followee_id = user)        Phase 2
    users.following_count  = count(follows WHERE follower_id = user)        Phase 2
    users.posts_count      = count(posts   WHERE author_id = user, live)    Phase 3
    posts.like_count       = count(post_likes WHERE post_id = post)         Phase 3
    posts.comment_count    = count(comments WHERE post_id = post, live)     Phase 3

Every write changes the row and its counter in ONE transaction, so they
should never drift. "Should" is the reason this check exists. Drift comes
from things the transaction can't see: a script that inserts rows directly,
a manual fix in psql, restoring one table from a backup, a bulk delete job.
Every system with stored counters runs a check like this; finding drift is
an ALERT (a bug somewhere), not just a cleanup.

    find_drift(db)        read-only: one query per table, GROUP BY counts
    repair(db, drifts)    fixes them one row at a time, safely (see below)

Run it:  python -m scripts.reconcile_counters [--fix]
"""

import uuid
from dataclasses import dataclass

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Comment, Follow, Post, PostLike, User


@dataclass(frozen=True)
class Drift:
    """One counter on one row that disagrees with the rows it counts."""

    table: str  # "users" | "posts"
    row_id: uuid.UUID
    label: str  # "@maya_chen" or "post 3f2a..." (for people reading the report)
    field: str  # e.g. "followers_count"
    stored: int
    actual: int


def _counts(group_column, *conditions):
    """SELECT <group column> AS row_id, count(*) AS n FROM ... GROUP BY <group column>, as a subquery."""
    statement = select(group_column.label("row_id"), func.count().label("n"))
    for condition in conditions:
        statement = statement.where(condition)
    return statement.group_by(group_column).subquery()


async def find_drift(db: AsyncSession) -> list[Drift]:
    """
    For each table, ONE query: LEFT JOIN the stored counters to GROUP BY
    counts of the real rows, keep the rows where any number differs.
    One pass over each table, whatever the number of users or posts.
    """
    drifts: list[Drift] = []

    followers = _counts(Follow.followee_id)
    following = _counts(Follow.follower_id)
    posts = _counts(Post.author_id, Post.deleted_at.is_(None))
    user_fields = [
        ("followers_count", User.followers_count, func.coalesce(followers.c.n, 0)),
        ("following_count", User.following_count, func.coalesce(following.c.n, 0)),
        ("posts_count", User.posts_count, func.coalesce(posts.c.n, 0)),
    ]
    columns = [User.id, User.handle]
    differs = []
    for _, stored, actual in user_fields:
        columns.append(stored)
        columns.append(actual)
        differs.append(stored != actual)
    statement = (
        select(*columns)
        .outerjoin(followers, followers.c.row_id == User.id)
        .outerjoin(following, following.c.row_id == User.id)
        .outerjoin(posts, posts.c.row_id == User.id)
        .where(or_(*differs))
        .order_by(User.handle)
    )
    for row in await db.execute(statement):
        user_id, handle = row[0], row[1]
        for index, (name, _, _) in enumerate(user_fields):
            stored, actual = row[2 + 2 * index], row[3 + 2 * index]
            if stored != actual:
                drifts.append(Drift("users", user_id, f"@{handle}", name, stored, actual))

    likes = _counts(PostLike.post_id)
    comments = _counts(Comment.post_id, Comment.deleted_at.is_(None))
    actual_likes = func.coalesce(likes.c.n, 0)
    actual_comments = func.coalesce(comments.c.n, 0)
    statement = (
        select(Post.id, Post.like_count, actual_likes, Post.comment_count, actual_comments)
        .outerjoin(likes, likes.c.row_id == Post.id)
        .outerjoin(comments, comments.c.row_id == Post.id)
        .where((Post.like_count != actual_likes) | (Post.comment_count != actual_comments))
    )
    for post_id, stored_likes, real_likes, stored_comments, real_comments in await db.execute(statement):
        label = f"post {str(post_id)[:8]}"
        if stored_likes != real_likes:
            drifts.append(Drift("posts", post_id, label, "like_count", stored_likes, real_likes))
        if stored_comments != real_comments:
            drifts.append(Drift("posts", post_id, label, "comment_count", stored_comments, real_comments))
    return drifts


async def repair(db: AsyncSession, drifts: list[Drift]) -> None:
    """
    Fix each drifted ROW in its OWN short transaction:

        1. lock the row (FOR NO KEY UPDATE)
        2. count again
        3. write the counts; commit

    Why lock first: every write that changes these counters takes the same
    row lock BEFORE inserting its row (follows lock both users, likes and
    comments lock the post). While we hold the lock no such write can be
    half-done, so the count is exact, and a write that was waiting adds its
    +1 to the corrected number. Without the lock, a like committing between
    our COUNT and our UPDATE would be lost: the repair would CREATE drift.

    (posts_count is changed under the AUTHOR's row lock: a new post updates
    users.posts_count, which locks that row.)

    One transaction per row keeps every lock short.
    """
    done: set[tuple[str, uuid.UUID]] = set()
    for drift in drifts:
        key = (drift.table, drift.row_id)
        if key in done:
            continue
        done.add(key)
        if drift.table == "users":
            await _repair_user(db, drift.row_id)
        else:
            await _repair_post(db, drift.row_id)
        await db.commit()


async def _repair_user(db: AsyncSession, user_id: uuid.UUID) -> None:
    await db.execute(select(User.id).where(User.id == user_id).with_for_update(key_share=True))
    followers = await db.scalar(select(func.count()).select_from(Follow).where(Follow.followee_id == user_id))
    following = await db.scalar(select(func.count()).select_from(Follow).where(Follow.follower_id == user_id))
    posts = await db.scalar(
        select(func.count()).select_from(Post).where(Post.author_id == user_id, Post.deleted_at.is_(None))
    )
    await db.execute(
        update(User)
        .where(User.id == user_id)
        .values(followers_count=followers, following_count=following, posts_count=posts)
    )


async def _repair_post(db: AsyncSession, post_id: uuid.UUID) -> None:
    await db.execute(select(Post.id).where(Post.id == post_id).with_for_update(key_share=True))
    likes = await db.scalar(select(func.count()).select_from(PostLike).where(PostLike.post_id == post_id))
    comments = await db.scalar(
        select(func.count()).select_from(Comment).where(Comment.post_id == post_id, Comment.deleted_at.is_(None))
    )
    await db.execute(update(Post).where(Post.id == post_id).values(like_count=likes, comment_count=comments))
