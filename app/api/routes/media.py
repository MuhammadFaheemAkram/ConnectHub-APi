"""
Image uploads (under /api/v1). Phase 6. The whole flow is in app/schemas/media.py.

    POST /media/uploads            "I want to upload a 2.3 MB JPEG for a post" -> an upload form
    POST /media/{mediaId}/complete "it's uploaded" -> checked, queued for processing
    GET  /media/{mediaId}          PENDING / UPLOADED / READY (+ URLs) / FAILED (+ why)
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, status

from app.api.deps import CurrentUser, DbSession
from app.schemas.media import MediaResponse, UploadRequest, UploadResponse
from app.services.media_service import MediaService

router = APIRouter(prefix="/media", tags=["Media"])


async def get_media_service(db: DbSession, user: CurrentUser) -> MediaService:
    return MediaService(db, user)


MediaServiceDep = Annotated[MediaService, Depends(get_media_service)]


@router.post("/uploads", response_model=UploadResponse, status_code=status.HTTP_201_CREATED)
async def create_upload(body: UploadRequest, service: MediaServiceDep):
    """
    JPEG, PNG or WebP, up to 10 MB. The form is valid for 15 minutes; the
    storage itself refuses bigger files or another Content-Type.
    **413** `FILE_TOO_LARGE` · **429** more than 60 uploads an hour.
    """
    return await service.create_upload(body)


@router.post("/{media_id}/complete", response_model=MediaResponse, status_code=status.HTTP_202_ACCEPTED)
async def complete_upload(media_id: uuid.UUID, service: MediaServiceDep):
    """**409** `UPLOAD_MISSING` if the file isn't in the storage. Calling it twice is fine."""
    return await service.complete(media_id)


@router.get("/{media_id}", response_model=MediaResponse)
async def read_media(media_id: uuid.UUID, service: MediaServiceDep):
    """Your own uploads only. Poll until READY (or FAILED, with `failureReason`)."""
    return await service.get(media_id)
