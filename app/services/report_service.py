"""
REPORTS AND MODERATION (Phase 8).

REPORTING (any user)
    POST /reports {targetType, targetId, reason, details?}
  - You can only report what you can SEE: the same visibility rules as
    reading it (404 otherwise), so reports can't be used to probe for
    hidden posts or blocked people.
  - Not your own content (422).
  - A MESSAGE: only by the other member of that chat (moderators then read
    that one message: the reporter chose to show it to them).
  - Twice = once: the open report is returned (200 instead of 201).
  - Rate limited (content limit "report").
  The reporter never learns the outcome's details (common practice: it
  would tell them who was suspended, and invite arguing with moderators).

MODERATING (is_admin)
    GET  /admin/reports?status=OPEN      oldest first, with a preview of the content as it is NOW
    POST /admin/reports/{id}/resolve     {action: DISMISS | REMOVE_CONTENT | SUSPEND_USER, note}
  A decision is about the TARGET: every open report about the same post
  (comment, person, message) is closed with it, so ten people reporting
  one post cost the moderator one decision.
  REMOVE_CONTENT soft-deletes a post or comment, with the same counter
  changes as the author's own delete. SUSPEND_USER disables the author's
  account (app/services/account_service.py).
"""

import uuid
from dataclasses import dataclass

from sqlalchemy import func, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock, content_limits
from app.core.cursor import Cursor
from app.core.exceptions import BusinessRuleError, ConflictError, NotFoundError
from app.core.metrics import REPORTS
from app.models import (
    Comment,
    DisabledReason,
    Message,
    Post,
    Report,
    ReportResolution,
    ReportStatus,
    ReportTarget,
    User,
)
from app.repositories import GraphRepository
from app.repositories.post_repository import PostRepository
from app.schemas.graph import Page
from app.schemas.report import (
    AdminReportResponse,
    ModerationAction,
    ReportCreate,
    ReportedContent,
    ReportedPerson,
    ReportResponse,
    ResolveRequest,
    ResolveResponse,
)
from app.services import account_service
from app.services.chat_service import ChatService
from app.services.post_service import PostService
from app.services.profile_service import ProfileService

REPORT_NOT_FOUND = "Report not found."


class ReportService:
    def __init__(self, db: AsyncSession, viewer: User):
        self.db = db
        self.viewer = viewer
        self.viewer_id = viewer.id

    async def create(self, body: ReportCreate) -> tuple[ReportResponse, bool]:
        """(the report, created?). False = you had already reported it (still open)."""
        await content_limits.check("report", self.viewer_id)
        owner_id = await self._owner_of_visible_target(body.target_type, body.target_id)
        if owner_id == self.viewer_id:
            raise BusinessRuleError("You can't report your own content.")

        # ON CONFLICT on the PARTIAL unique index: the WHERE must be repeated
        # (index_where), or PostgreSQL can't tell which index is meant.
        statement = (
            insert(Report)
            .values(
                reporter_id=self.viewer_id,
                target_type=body.target_type,
                target_id=body.target_id,
                target_owner_id=owner_id,
                reason=body.reason,
                details=body.details.strip(),
            )
            .on_conflict_do_nothing(
                index_elements=["reporter_id", "target_type", "target_id"],
                index_where=text("status = 'OPEN'"),
            )
            .returning(Report.id)
        )
        new_id = await self.db.scalar(statement)
        created = new_id is not None
        if created:
            report = await self.db.get(Report, new_id)
        else:
            report = await self.db.scalar(
                select(Report).where(
                    Report.reporter_id == self.viewer_id,
                    Report.target_type == body.target_type,
                    Report.target_id == body.target_id,
                    Report.status == ReportStatus.OPEN,
                )
            )
        response = ReportResponse.model_validate(report)
        await self.db.commit()
        if created:
            REPORTS.labels(body.target_type.value).inc()
        return response, created

    async def _owner_of_visible_target(self, target_type: ReportTarget, target_id: uuid.UUID) -> uuid.UUID:
        """The author (or the person) behind the target; 404 when the reporter can't see it."""
        if target_type == ReportTarget.POST:
            post, author = await PostService(self.db, self.viewer).visible_post(target_id)
            return author.id
        if target_type == ReportTarget.COMMENT:
            comment = await self.db.get(Comment, target_id)
            if comment is None or comment.deleted_at is not None:
                raise NotFoundError("Comment not found.")
            await PostService(self.db, self.viewer).visible_post(comment.post_id)
            author = await self.db.get(User, comment.author_id)
            hidden = not author.is_active
            if not hidden and author.id != self.viewer_id:
                hidden = await GraphRepository(self.db).blocked_either_way(self.viewer_id, author.id)
            if hidden:
                raise NotFoundError("Comment not found.")
            return author.id
        if target_type == ReportTarget.USER:
            user = await ProfileService(self.db, self.viewer).visible_user(target_id)
            return user.id
        # MESSAGE: you must be in that chat (404 otherwise, like reading it).
        message = await self.db.get(Message, target_id)
        if message is None:
            raise NotFoundError("Message not found.")
        await ChatService(self.db, self.viewer).other_member_id(message.conversation_id)
        return message.sender_id


@dataclass
class _Targets:
    posts: dict
    comments: dict
    messages: dict
    users: dict


class ModerationService:
    def __init__(self, db: AsyncSession, admin: User):
        self.db = db
        self.admin = admin
        self.admin_id = admin.id

    # ------------------------------------------------------------ the queue

    async def queue(self, status: ReportStatus, cursor: Cursor | None, limit: int) -> Page[AdminReportResponse]:
        """OPEN: oldest first (fair: nothing waits forever). RESOLVED: newest first (recent decisions)."""
        statement = select(Report).where(Report.status == status)
        if status == ReportStatus.OPEN:
            if cursor is not None:
                statement = statement.where(tuple_(Report.created_at, Report.id) > (cursor.created_at, cursor.id))
            statement = statement.order_by(Report.created_at, Report.id)
        else:
            if cursor is not None:
                statement = statement.where(tuple_(Report.created_at, Report.id) < (cursor.created_at, cursor.id))
            statement = statement.order_by(Report.created_at.desc(), Report.id.desc())
        reports = list(await self.db.scalars(statement.limit(limit + 1)))
        next_cursor = None
        if len(reports) > limit:
            reports = reports[:limit]
            next_cursor = Cursor(created_at=reports[-1].created_at, id=reports[-1].id).encode()
        items = await self._responses(reports)
        await self.db.rollback()  # read-only
        return Page[AdminReportResponse](items=items, next_cursor=next_cursor)

    async def _responses(self, reports: list[Report]) -> list[AdminReportResponse]:
        """Everything the page needs in a fixed number of queries (one per kind), whatever the page size."""
        targets = await self._load_targets(reports)
        open_counts = await self._open_counts(reports)
        person_ids = set()
        for report in reports:
            person_ids.add(report.reporter_id)
            if report.target_owner_id is not None:
                person_ids.add(report.target_owner_id)
        people = {}
        if person_ids:
            people = {user.id: user for user in await self.db.scalars(select(User).where(User.id.in_(person_ids)))}

        items = []
        for report in reports:
            items.append(
                AdminReportResponse(
                    id=report.id,
                    target_type=report.target_type,
                    target_id=report.target_id,
                    reason=report.reason,
                    details=report.details,
                    status=report.status,
                    resolution=report.resolution,
                    resolution_note=report.resolution_note,
                    created_at=report.created_at,
                    resolved_at=report.resolved_at,
                    reporter=_person(people.get(report.reporter_id)),
                    target_owner=_person(people.get(report.target_owner_id)),
                    content=_content(report, targets),
                    open_reports_for_target=open_counts.get((report.target_type, report.target_id), 0),
                )
            )
        return items

    async def _load_targets(self, reports: list[Report]) -> _Targets:
        wanted: dict[ReportTarget, set] = {kind: set() for kind in ReportTarget}
        for report in reports:
            wanted[report.target_type].add(report.target_id)
        targets = _Targets(posts={}, comments={}, messages={}, users={})
        for kind, model, into in (
            (ReportTarget.POST, Post, targets.posts),
            (ReportTarget.COMMENT, Comment, targets.comments),
            (ReportTarget.MESSAGE, Message, targets.messages),
            (ReportTarget.USER, User, targets.users),
        ):
            if wanted[kind]:
                for row in await self.db.scalars(select(model).where(model.id.in_(wanted[kind]))):
                    into[row.id] = row
        return targets

    async def _open_counts(self, reports: list[Report]) -> dict:
        if not reports:
            return {}
        keys = {(report.target_type, report.target_id) for report in reports}
        statement = (
            select(Report.target_type, Report.target_id, func.count())
            .where(Report.status == ReportStatus.OPEN, tuple_(Report.target_type, Report.target_id).in_(keys))
            .group_by(Report.target_type, Report.target_id)
        )
        return {(kind, target_id): count for kind, target_id, count in await self.db.execute(statement)}

    # ------------------------------------------------------------ decisions

    async def resolve(self, report_id: uuid.UUID, body: ResolveRequest) -> ResolveResponse:
        # Lock the report: two moderators deciding at the same moment -> the
        # second one waits, then sees it RESOLVED (409).
        report = await self.db.get(Report, report_id, with_for_update=True)
        if report is None:
            raise NotFoundError(REPORT_NOT_FOUND)
        if report.status != ReportStatus.OPEN:
            raise ConflictError("This report was already resolved.")
        target_type = report.target_type
        target_id = report.target_id
        owner_id = report.target_owner_id

        suspended = None
        if body.action == ModerationAction.DISMISS:
            resolution = ReportResolution.DISMISSED
        elif body.action == ModerationAction.REMOVE_CONTENT:
            if target_type not in (ReportTarget.POST, ReportTarget.COMMENT):
                raise BusinessRuleError("Only posts and comments can be removed. Suspend the account instead.")
            await self._remove(target_type, target_id)
            resolution = ReportResolution.CONTENT_REMOVED
        else:
            if owner_id is None:
                raise ConflictError("That account no longer exists.")
            if owner_id == self.admin_id:
                raise ConflictError("You can't suspend your own account.")
            owner = await self.db.get(User, owner_id, with_for_update=True)
            if owner.disabled_reason is None:
                await account_service.disable(self.db, owner_id, DisabledReason.SUSPENDED)
                suspended = owner_id
            resolution = ReportResolution.USER_SUSPENDED

        result = await self.db.execute(
            update(Report)
            .where(Report.target_type == target_type, Report.target_id == target_id, Report.status == ReportStatus.OPEN)
            .values(
                status=ReportStatus.RESOLVED,
                resolution=resolution,
                resolved_by_id=self.admin_id,
                resolved_at=clock.utc_now(),
                resolution_note=body.note.strip(),
            )
        )
        await self.db.commit()
        if suspended is not None:
            await account_service.after_disable(suspended, DisabledReason.SUSPENDED)
        return ResolveResponse(resolution=resolution, resolved_reports=result.rowcount)

    async def _remove(self, target_type: ReportTarget, target_id: uuid.UUID) -> None:
        """A moderator's delete: the same soft delete and counter change as the author's own."""
        posts = PostRepository(self.db)
        now = clock.utc_now()
        if target_type == ReportTarget.POST:
            post = await posts.lock_post(target_id)
            if post is not None and post.deleted_at is None:
                post.deleted_at = now
                await posts.change_posts_count(post.author_id, -1)
            return
        comment = await self.db.get(Comment, target_id)
        if comment is None:
            return
        await posts.lock_post(comment.post_id)  # the post row first (comment_count), as everywhere
        comment = await posts.get_comment(target_id)  # re-read under the lock
        if comment.deleted_at is None:
            comment.deleted_at = now
            await posts.change_comment_count(comment.post_id, -1)


def _person(user: User | None) -> ReportedPerson | None:
    if user is None:
        return None
    reason = user.disabled_reason.value if user.disabled_reason is not None else None
    return ReportedPerson(id=user.id, name=user.name, handle=user.handle, disabled_reason=reason)


def _content(report: Report, targets: _Targets) -> ReportedContent:
    if report.target_type == ReportTarget.POST:
        post = targets.posts.get(report.target_id)
        if post is None:
            return ReportedContent(exists=False)
        return ReportedContent(exists=True, text=post.content, is_deleted=post.deleted_at is not None)
    if report.target_type == ReportTarget.COMMENT:
        comment = targets.comments.get(report.target_id)
        if comment is None:
            return ReportedContent(exists=False)
        return ReportedContent(exists=True, text=comment.text, is_deleted=comment.deleted_at is not None)
    if report.target_type == ReportTarget.MESSAGE:
        message = targets.messages.get(report.target_id)
        if message is None:
            return ReportedContent(exists=False)
        return ReportedContent(exists=True, text=message.text)
    user = targets.users.get(report.target_id)
    if user is None:
        return ReportedContent(exists=False)
    return ReportedContent(exists=True, text=f"{user.name} (@{user.handle}): {user.bio}")
