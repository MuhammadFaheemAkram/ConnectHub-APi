"""
NOTIFICATIONS (Phase 5): from "Maya liked your post" happening to a row in
your Activity screen and a push on your phone.

    activities            THE OUTBOX. One row per thing that happened, written
                          in the SAME transaction as the thing itself (the like,
                          the follow, the comment, the post). "If the like is
                          saved, the fact that it must be announced is saved too."
    notifications         THE INBOX. What each person sees in Activity, GROUPED:
                          "Maya and 12 others liked your post" is ONE row.
    notification_actors   who is in each group (one row per person, once), so
                          like -> unlike -> like by Maya counts her once and
                          pushes once.

WHY AN OUTBOX AND NOT "SEND THE PUSH FROM THE REQUEST"?
The request must not wait for Firebase (slow, sometimes down), and it must
not lose the notification if the server dies right after COMMIT. A row in
the same transaction can't be lost; the worker turns it into notifications
and pushes later (app/jobs/notification_jobs.py). Evently built this by
hand; Momentum used it for its pushes; here it feeds two steps: activity ->
notifications -> pushes, each with a sweeper as a safety net.

GROUPING: ONE OPEN GROUP PER PERSON AND KEY
    like:<post id>      "Maya and 12 others liked your post"
    comment:<post id>   "Maya and 2 others commented on your post"
    follow              "Maya and 3 others started following you"
    mention:<id>, new_post:<post id>   never grouped (each one is its own row)
A PARTIAL UNIQUE index on (recipient_id, group_key) WHERE read_at IS NULL
allows one UNREAD row per group. New likes join it. Once you've read it,
the next like starts a new group (a new row, a new push).

PUSH STATE (push_state): should this notification reach a phone?
    PENDING    yes, not sent yet (the sweeper re-enqueues lost ones)
    SENT       FCM accepted it for at least one device
    SKIPPED    no: the person's settings, no device, or coalesced (see below)
    FAILED     every attempt failed
    EXPIRED    too late to be useful (a "liked your post" push 2 hours late is noise)
COALESCING: a busy group pushes at most once per PUSH_COALESCE_SECONDS; the
device shows ONE notification per group anyway (Android `tag`, iOS
`apns-collapse-id`), updated in place.
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import BigInteger, DateTime, Enum, ForeignKey, Identity, Index, Integer, String, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, UUIDPrimaryKeyMixin


class ActivityKind(StrEnum):
    FOLLOW = "FOLLOW"  # actor followed target_user
    LIKE = "LIKE"  # actor liked post
    COMMENT = "COMMENT"  # actor commented (comment) on post
    MENTION = "MENTION"  # actor mentioned people in post (or comment): see post_mentions / comment_mentions
    NEW_POST = "NEW_POST"  # actor published post: tell followers who switched the 🔔 on


class NotificationKind(StrEnum):
    FOLLOW = "FOLLOW"
    LIKE = "LIKE"
    COMMENT = "COMMENT"
    MENTION = "MENTION"
    NEW_POST = "NEW_POST"


class PushState(StrEnum):
    PENDING = "PENDING"
    SENT = "SENT"
    SKIPPED = "SKIPPED"
    FAILED = "FAILED"
    EXPIRED = "EXPIRED"


class Activity(Base):
    __tablename__ = "activities"

    __table_args__ = (
        # The sweeper's "not processed yet" scan stays tiny.
        Index("ix_activities_unprocessed", "created_at", postgresql_where=text("processed_at IS NULL")),
    )

    # BIGINT identity: an ever-growing sequence is fine for an internal queue
    # (never exposed to clients), and cheaper than a UUID.
    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    kind: Mapped[ActivityKind] = mapped_column(Enum(ActivityKind, name="activity_kind"))
    actor_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    target_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    post_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("posts.id", ondelete="CASCADE"))
    comment_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("comments.id", ondelete="CASCADE"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Notification(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "notifications"

    __table_args__ = (
        # The Activity screen: newest-updated first, keyset-paged.
        Index("ix_notifications_page", "recipient_id", "updated_at", "id"),
        # One OPEN (unread) group per person and key: new actors join it.
        Index(
            "uq_notifications_open_group",
            "recipient_id",
            "group_key",
            unique=True,
            postgresql_where=text("read_at IS NULL"),
        ),
        # The unread badge: count only unread rows.
        Index("ix_notifications_unread", "recipient_id", postgresql_where=text("read_at IS NULL")),
        # The push sweeper: pending pushes only.
        Index("ix_notifications_push_pending", "created_at", postgresql_where=text("push_state = 'PENDING'")),
    )

    recipient_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    kind: Mapped[NotificationKind] = mapped_column(Enum(NotificationKind, name="notification_kind"))
    group_key: Mapped[str] = mapped_column(String(100))
    post_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("posts.id", ondelete="CASCADE"))
    # COMMENT: the newest comment in the group; MENTION in a comment: that comment.
    comment_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("comments.id", ondelete="CASCADE"))
    actor_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Moves when someone joins the group: the list is sorted by it.
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    push_state: Mapped[PushState] = mapped_column(
        Enum(PushState, name="push_state"), default=PushState.SKIPPED, server_default=PushState.SKIPPED.value
    )
    # When it was last pushed (coalescing); how many attempts the current push took.
    pushed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    push_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class NotificationActor(Base):
    """Who is in a group. The primary key makes "Maya again" a no-op (ON CONFLICT DO NOTHING)."""

    __tablename__ = "notification_actors"

    __table_args__ = (
        # The newest actors of a group (the 1-3 avatars and "Maya and ...").
        Index("ix_notification_actors_latest", "notification_id", "created_at"),
    )

    notification_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("notifications.id", ondelete="CASCADE"), primary_key=True
    )
    actor_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
