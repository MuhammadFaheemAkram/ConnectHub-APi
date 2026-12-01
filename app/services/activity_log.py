"""
Recording activities (Phase 5): the WRITE side of the notification outbox.

Every service that does something people should hear about calls:

    log = ActivityLog(db)
    log.add(ActivityKind.LIKE, actor_id=me, post_id=post)   # BEFORE commit: same transaction
    await db.commit()
    await log.announce()                                     # AFTER commit: "worker, look at these"

add() puts the row in the session, so it commits (or rolls back) together
with the like. announce() enqueues one job per activity, best effort: if
Redis is down, the worker's sweeper finds unprocessed activities within
seconds (app/jobs/notification_jobs.py). Nothing here ever talks to Firebase.
"""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import queue
from app.models import Activity, ActivityKind


class ActivityLog:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.pending: list[Activity] = []

    def add(
        self,
        kind: ActivityKind,
        actor_id: uuid.UUID,
        target_user_id: uuid.UUID | None = None,
        post_id: uuid.UUID | None = None,
        comment_id: uuid.UUID | None = None,
    ) -> None:
        activity = Activity(
            kind=kind, actor_id=actor_id, target_user_id=target_user_id, post_id=post_id, comment_id=comment_id
        )
        self.db.add(activity)
        self.pending.append(activity)

    async def announce(self) -> None:
        """Call AFTER the commit: the ids exist now, and the worker will find the rows."""
        for activity in self.pending:
            await queue.enqueue("process_activity", activity.id, job_id=f"activity:{activity.id}")
        self.pending = []
