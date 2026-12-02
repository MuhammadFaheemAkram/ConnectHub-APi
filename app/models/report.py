"""
REPORTS (Phase 8): "this post / comment / person / message breaks the rules".

    reports   one row per (reporter, target) while it is OPEN
              target_type + target_id    what was reported (no foreign key: four tables)
              target_owner_id            who wrote it (or the person, for USER): the account
                                         a moderator may suspend, and the deletion job's hook
              reason + details           the reporter's words (details: up to 500 characters)
              status                     OPEN -> RESOLVED
              resolution                 DISMISSED | CONTENT_REMOVED | USER_SUSPENDED | TARGET_DELETED

ONE OPEN REPORT PER PERSON AND TARGET: a PARTIAL UNIQUE index on
(reporter_id, target_type, target_id) WHERE status = 'OPEN'. Tapping
"Report" twice changes nothing (the second call returns the same report),
so one angry person can't inflate a post's report count. After a moderator
resolves it, a NEW report is possible (the content may have been edited,
or it happens again).

A MODERATOR RESOLVES A TARGET, NOT A ROW: resolving one report closes every
open report about the same thing, with the same resolution
(app/services/report_service.py).

WHY target_type + target_id AND NO FOREIGN KEY: a report points into one of
four tables. Four nullable FKs would work too; one polymorphic pair keeps
the queries simple, and the deletion job closes reports whose target is
gone (TARGET_DELETED).
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import DateTime, Enum, ForeignKey, Index, String, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, UUIDPrimaryKeyMixin

MAX_REPORT_DETAILS = 500


class ReportTarget(StrEnum):
    POST = "POST"
    COMMENT = "COMMENT"
    USER = "USER"
    MESSAGE = "MESSAGE"  # only a member of the chat can report it, and not their own message


class ReportReason(StrEnum):
    """The usual list of app-store-reviewed social apps (the apps show them translated)."""

    SPAM = "SPAM"
    HARASSMENT = "HARASSMENT"
    HATE = "HATE"
    NUDITY = "NUDITY"
    VIOLENCE = "VIOLENCE"
    SELF_HARM = "SELF_HARM"
    IMPERSONATION = "IMPERSONATION"
    OTHER = "OTHER"


class ReportStatus(StrEnum):
    OPEN = "OPEN"
    RESOLVED = "RESOLVED"


class ReportResolution(StrEnum):
    DISMISSED = "DISMISSED"  # nothing wrong
    CONTENT_REMOVED = "CONTENT_REMOVED"  # the post / comment was deleted by a moderator
    USER_SUSPENDED = "USER_SUSPENDED"  # the author's account was suspended
    TARGET_DELETED = "TARGET_DELETED"  # the author deleted their account (the deletion job)


class Report(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "reports"

    __table_args__ = (
        Index(
            "uq_reports_open_per_reporter",
            "reporter_id",
            "target_type",
            "target_id",
            unique=True,
            postgresql_where=text("status = 'OPEN'"),
        ),
        # The moderation queue: open reports, oldest first.
        Index("ix_reports_open_queue", "created_at", "id", postgresql_where=text("status = 'OPEN'")),
        # "How many open reports does this target have?" and resolving a whole target.
        Index("ix_reports_target", "target_type", "target_id"),
        Index("ix_reports_target_owner", "target_owner_id"),
    )

    reporter_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    target_type: Mapped[ReportTarget] = mapped_column(Enum(ReportTarget, name="report_target"))
    target_id: Mapped[uuid.UUID]
    target_owner_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    reason: Mapped[ReportReason] = mapped_column(Enum(ReportReason, name="report_reason"))
    details: Mapped[str] = mapped_column(String(MAX_REPORT_DETAILS), default="", server_default="")
    status: Mapped[ReportStatus] = mapped_column(
        Enum(ReportStatus, name="report_status"), default=ReportStatus.OPEN, server_default=ReportStatus.OPEN.value
    )
    resolution: Mapped[ReportResolution | None] = mapped_column(Enum(ReportResolution, name="report_resolution"))
    resolved_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    resolution_note: Mapped[str] = mapped_column(String(500), default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
