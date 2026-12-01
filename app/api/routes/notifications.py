"""
The Activity screen (under /api/v1). Phase 5.

    GET  /notifications                      newest-updated first (?cursor=&limit=)
    GET  /notifications/unread-count         the badge
    POST /notifications/{id}/read            one (idempotent)
    POST /notifications/read-all {upTo?}     everything you've seen

Read state lives on the SERVER now (both fake apps kept it on the phone), so
reading on the iPhone clears the badge on the Android tablet too.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Body, Depends, status

from app.api.deps import CurrentUser, DbSession, PageQuery
from app.schemas import Page
from app.schemas.notification import NotificationResponse, ReadAllRequest, ReadAllResponse, UnreadCount
from app.services.notification_service import NotificationService

router = APIRouter(prefix="/notifications", tags=["Notifications"])


async def get_notification_service(db: DbSession, user: CurrentUser) -> NotificationService:
    return NotificationService(db, user)


NotificationServiceDep = Annotated[NotificationService, Depends(get_notification_service)]


@router.get("", response_model=Page[NotificationResponse])
async def list_notifications(page: PageQuery, service: NotificationServiceDep):
    """Grouped: one row for "Maya and 12 others liked your post". The app writes the sentence."""
    return await service.list(page.cursor, page.limit)


@router.get("/unread-count", response_model=UnreadCount)
async def unread_count(service: NotificationServiceDep):
    return UnreadCount(count=await service.unread_count())


@router.post("/{notification_id}/read", status_code=status.HTTP_204_NO_CONTENT)
async def mark_read(notification_id: uuid.UUID, service: NotificationServiceDep):
    """Reading a group closes it: the next like starts a new notification (and a new push)."""
    await service.mark_read(notification_id)


@router.post("/read-all", response_model=ReadAllResponse)
async def read_all(service: NotificationServiceDep, body: ReadAllRequest | None = Body(default=None)):
    """Send `upTo` = the newest `updatedAt` on screen, so nothing that arrived meanwhile is marked unseen."""
    up_to = None
    if body is not None:
        up_to = body.up_to
    return ReadAllResponse(marked=await service.read_all(up_to))
