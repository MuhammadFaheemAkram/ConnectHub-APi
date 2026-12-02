"""
Moderation (Phase 8): accounts with is_admin only (403 for everyone else).
Used from Swagger or a small internal tool; the phone apps have no admin screens.

    GET  /admin/reports?status=OPEN|RESOLVED     the queue (OPEN oldest first, RESOLVED newest first)
    POST /admin/reports/{id}/resolve             {action: DISMISS|REMOVE_CONTENT|SUSPEND_USER, note?}
                                                 closes EVERY open report about the same target
    POST /admin/users/{id}/suspend               without a report (e.g. a spam wave found in the logs)
    POST /admin/users/{id}/reinstate             undo a suspension: everything reappears

Make someone an admin:  python -m scripts.make_admin someone@example.com
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, status

from app.api.deps import AdminAccountServiceDep, ModerationServiceDep, PageQuery
from app.models import ReportStatus
from app.schemas.graph import Page
from app.schemas.report import AdminReportResponse, ResolveRequest, ResolveResponse

router = APIRouter(prefix="/admin", tags=["Admin"])


@router.get("/reports", response_model=Page[AdminReportResponse])
async def list_reports(
    service: ModerationServiceDep,
    page: PageQuery,
    report_status: Annotated[ReportStatus, Query(alias="status")] = ReportStatus.OPEN,
):
    return await service.queue(report_status, page.cursor, page.limit)


@router.post("/reports/{report_id}/resolve", response_model=ResolveResponse)
async def resolve_report(report_id: uuid.UUID, body: ResolveRequest, service: ModerationServiceDep):
    return await service.resolve(report_id, body)


@router.post("/users/{user_id}/suspend", status_code=status.HTTP_204_NO_CONTENT)
async def suspend_user(user_id: uuid.UUID, service: AdminAccountServiceDep):
    await service.suspend(user_id)


@router.post("/users/{user_id}/reinstate", status_code=status.HTTP_204_NO_CONTENT)
async def reinstate_user(user_id: uuid.UUID, service: AdminAccountServiceDep):
    await service.reinstate(user_id)
