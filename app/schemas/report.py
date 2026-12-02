"""
Shapes for reports and moderation (Phase 8).

    POST /reports                         {targetType, targetId, reason, details?}  -> 201 (200 if already reported)
    GET  /admin/reports?status=OPEN       the moderation queue, oldest first
    POST /admin/reports/{id}/resolve      {action, note?}   closes EVERY open report about that target
    POST /admin/users/{id}/suspend | reinstate
"""

import uuid
from enum import StrEnum

from pydantic import Field

from app.models.report import MAX_REPORT_DETAILS, ReportReason, ReportResolution, ReportStatus, ReportTarget
from app.schemas.common import CamelModel, UtcDateTime


class ReportCreate(CamelModel):
    target_type: ReportTarget
    target_id: uuid.UUID
    reason: ReportReason
    details: str = Field(default="", max_length=MAX_REPORT_DETAILS, description="Optional, the reporter's own words.")


class ReportResponse(CamelModel):
    """What the reporter gets back: enough for "Thanks, we'll review it" (never the outcome's details)."""

    id: uuid.UUID
    target_type: ReportTarget
    target_id: uuid.UUID
    reason: ReportReason
    status: ReportStatus
    created_at: UtcDateTime


class ReportedPerson(CamelModel):
    """A person in the moderation queue. Includes disabled accounts (moderators must see them)."""

    id: uuid.UUID
    name: str
    handle: str
    disabled_reason: str | None = None


class ReportedContent(CamelModel):
    """
    A preview of what was reported, as it is NOW. exists=false: it was deleted
    meanwhile (by its author, or another moderator); the text is then empty.
    """

    exists: bool
    text: str = ""
    is_deleted: bool = False


class AdminReportResponse(CamelModel):
    id: uuid.UUID
    target_type: ReportTarget
    target_id: uuid.UUID
    reason: ReportReason
    details: str
    status: ReportStatus
    resolution: ReportResolution | None
    resolution_note: str
    created_at: UtcDateTime
    resolved_at: UtcDateTime | None
    reporter: ReportedPerson | None
    target_owner: ReportedPerson | None
    content: ReportedContent
    open_reports_for_target: int = Field(description="Open reports about the same thing (the queue's priority signal).")


class ModerationAction(StrEnum):
    DISMISS = "DISMISS"  # nothing wrong
    REMOVE_CONTENT = "REMOVE_CONTENT"  # delete the post / comment (not for USER or MESSAGE)
    SUSPEND_USER = "SUSPEND_USER"  # suspend the author (or the reported person)


class ResolveRequest(CamelModel):
    action: ModerationAction
    note: str = Field(default="", max_length=500, description="For the moderators' records; never shown to users.")


class ResolveResponse(CamelModel):
    resolution: ReportResolution
    resolved_reports: int = Field(description="How many open reports about this target were closed.")
