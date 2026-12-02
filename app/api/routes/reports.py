"""
Reporting (Phase 8): any logged-in person. See app/services/report_service.py.

    POST /reports {targetType: POST|COMMENT|USER|MESSAGE, targetId, reason, details?}
        201 the new report · 200 you had already reported it (still open)
        404 you can't see the target · 422 your own content · 429 too many reports
"""

from fastapi import APIRouter, Response, status

from app.api.deps import ReportServiceDep
from app.schemas.report import ReportCreate, ReportResponse

router = APIRouter(prefix="/reports", tags=["Safety"])


@router.post("", response_model=ReportResponse, status_code=status.HTTP_201_CREATED)
async def create_report(body: ReportCreate, service: ReportServiceDep, response: Response):
    """
    Apps: after reporting a post, comment or person, offer to BLOCK them too
    (PUT /users/{id}/block): a report takes time, a block works at once.
    """
    report, created = await service.create(body)
    if not created:
        response.status_code = status.HTTP_200_OK
    return report
