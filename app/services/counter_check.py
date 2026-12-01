"""
COUNTER RECONCILIATION: do the stored counters still match the real rows?

    users.followers_count  should equal  SELECT count(*) FROM follows WHERE followee_id = user
    users.following_count  should equal  SELECT count(*) FROM follows WHERE follower_id = user

Every follow changes the row and the counters in ONE transaction, so they
should never drift. "Should" is the reason this check exists. Drift comes
from things the transaction can't see:
  - a bug in a new code path (a script that inserts follows directly);
  - a manual fix in psql that forgot the counters;
  - restoring one table from a backup;
  - a future "delete account" job that deletes follows in bulk (Phase 8).
Every system with stored counters (Instagram, X, Reddit) runs a check like
this; finding drift is an ALERT (a bug somewhere), not just a cleanup.

    find_drift(db)          one read-only query over all users
    repair(db, user_ids)    fixes them one at a time, safely (see below)

Run it:  python -m scripts.reconcile_counters [--fix]
"""

import uuid
from dataclasses import dataclass

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Follow, User


@dataclass(frozen=True)
class Drift:
    user_id: uuid.UUID
    handle: str
    stored_followers: int
    actual_followers: int
    stored_following: int
    actual_following: int


async def find_drift(db: AsyncSession) -> list[Drift]:
    """
    SELECT u.id, ..., coalesce(fr.n, 0), coalesce(fg.n, 0)
    FROM users u
    LEFT JOIN (SELECT followee_id, count(*) n FROM follows GROUP BY followee_id) fr ON ...
    LEFT JOIN (SELECT follower_id, count(*) n FROM follows GROUP BY follower_id) fg ON ...
    WHERE the stored numbers differ from the counted ones

    Two GROUP BYs over `follows` (each a scan of an index) instead of two
    COUNT sub-queries per user: one pass, whatever the number of users.
    """
    follower_counts = (
        select(Follow.followee_id.label("user_id"), func.count().label("n")).group_by(Follow.followee_id).subquery()
    )
    following_counts = (
        select(Follow.follower_id.label("user_id"), func.count().label("n")).group_by(Follow.follower_id).subquery()
    )
    actual_followers = func.coalesce(follower_counts.c.n, 0)
    actual_following = func.coalesce(following_counts.c.n, 0)
    statement = (
        select(User.id, User.handle, User.followers_count, actual_followers, User.following_count, actual_following)
        .outerjoin(follower_counts, follower_counts.c.user_id == User.id)
        .outerjoin(following_counts, following_counts.c.user_id == User.id)
        .where((User.followers_count != actual_followers) | (User.following_count != actual_following))
        .order_by(User.handle)
    )
    drifts = []
    for row in await db.execute(statement):
        drifts.append(Drift(*row))
    return drifts


async def repair(db: AsyncSession, user_ids: list[uuid.UUID]) -> None:
    """
    Fix each user in its OWN short transaction:

        1. lock the user's row (FOR NO KEY UPDATE)
        2. count their follows
        3. write the counts; commit

    Why lock first: a follow changing this user's counters takes the same
    row lock (GraphRepository.lock_users) BEFORE inserting its row. So while
    we hold the lock, no follow involving this user can be half-done: the
    count we take is exact, and the follow that was waiting adds its +1 to
    the corrected number. Without the lock, a follow committing between our
    COUNT and our UPDATE would be lost from the counter: the repair would
    CREATE drift.

    One transaction per user keeps every lock short; repairing 10,000 users
    in one transaction would hold 10,000 row locks and stall their follows.
    """
    for user_id in user_ids:
        await db.execute(select(User.id).where(User.id == user_id).with_for_update(key_share=True))
        followers = await db.scalar(select(func.count()).select_from(Follow).where(Follow.followee_id == user_id))
        following = await db.scalar(select(func.count()).select_from(Follow).where(Follow.follower_id == user_id))
        await db.execute(
            update(User).where(User.id == user_id).values(followers_count=followers, following_count=following)
        )
        await db.commit()
