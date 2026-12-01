"""
Shapes for uploads (Phase 6).

THE UPLOAD, FROM THE PHONE'S SIDE
  1. POST /media/uploads {purpose, contentType, sizeBytes}
        -> {mediaId, upload: {url, fields}, maxBytes, expiresAt}
  2. POST <upload.url> as multipart/form-data: every `fields` entry, THEN the
     file as "file" (the storage reads the policy before the bytes). 204 = stored.
  3. POST /media/{mediaId}/complete -> status UPLOADED; the worker takes it from there
  4. GET /media/{mediaId} until status READY (usually well under a second), or FAILED
  5. POST /posts {content, mediaId} / PATCH /me/profile {avatarMediaId}
Android: OkHttp MultipartBody; iOS: URLSession with a multipart body. Convert
HEIC photos to JPEG on the phone first (UIImage.jpegData): HEIC isn't accepted.
"""

import uuid
from typing import Literal

from pydantic import ConfigDict, Field

from app.models.media import MediaPurpose, MediaStatus
from app.schemas.common import CamelModel, UtcDateTime

AcceptedType = Literal["image/jpeg", "image/png", "image/webp"]


class UploadRequest(CamelModel):
    model_config = ConfigDict(extra="forbid")

    purpose: MediaPurpose
    content_type: AcceptedType
    size_bytes: int = Field(
        ge=1, description="The file's exact size. Over 10 MB: 413 here. The storage refuses a file bigger than this."
    )


class UploadForm(CamelModel):
    url: str
    # Sent as form fields BEFORE the file. Opaque to the app: copy them as they are.
    fields: dict[str, str]


class UploadResponse(CamelModel):
    media_id: uuid.UUID
    upload: UploadForm
    max_bytes: int
    expires_at: UtcDateTime


class MediaResponse(CamelModel):
    id: uuid.UUID
    purpose: MediaPurpose
    status: MediaStatus
    width: int | None = None
    height: int | None = None
    # name -> URL, e.g. {"large": "...", "thumb": "..."} or {"avatar": "...", "small": "..."}
    variants: dict[str, str] = {}
    failure_reason: str | None = None
