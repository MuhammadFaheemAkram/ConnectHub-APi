"""
MediaService (Phase 6): upload forms, "done", status, and attaching.

    create_upload   a media row (PENDING) + a presigned POST form for the storage
    complete        the phone says "uploaded": the server CHECKS (HEAD) and queues processing
    get             the status and, when READY, the variant URLs (owner only)
    take_for_post / take_for_avatar
                    called INSIDE the post / profile transaction: lock the media
                    row, check owner, purpose, READY, not used yet; mark it attached

WHY THE SERVER ASKS THE STORAGE ON "complete": a phone saying "done" proves
nothing (it may never have uploaded, or uploaded something else). HEAD tells
us the object exists and its real size. The worker then decodes the bytes
themselves (app/domain/images.py).
"""

import uuid
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock, queue
from app.core.config import settings
from app.core.exceptions import (
    BusinessRuleError,
    FileTooLargeError,
    MediaInUseError,
    MediaNotReadyError,
    NotFoundError,
    UploadMissingError,
)
from app.core.rate_limit import Limit, RateLimiter
from app.core.storage import UPLOADS_PREFIX, get_storage, public_url
from app.models import Media, MediaPurpose, MediaStatus, User
from app.schemas.media import MediaResponse, UploadForm, UploadRequest, UploadResponse

MEDIA_NOT_FOUND = "Upload not found."


def media_response(media: Media) -> MediaResponse:
    urls = {}
    for name, variant in (media.variants or {}).items():
        urls[name] = public_url(variant["key"])
    return MediaResponse(
        id=media.id,
        purpose=media.purpose,
        status=media.status,
        width=media.width,
        height=media.height,
        variants=urls,
        failure_reason=media.failure_reason,
    )


class MediaService:
    def __init__(self, db: AsyncSession, viewer: User):
        self.db = db
        self.viewer = viewer

    async def create_upload(self, data: UploadRequest) -> UploadResponse:
        if data.size_bytes > settings.media_max_upload_bytes:
            raise FileTooLargeError(f"Images can be at most {settings.media_max_upload_bytes // (1024 * 1024)} MB.")
        # Each slot costs storage and worker CPU: a per-person hourly budget.
        limit = Limit("media:user", settings.media_uploads_per_hour, window_seconds=3600)
        await RateLimiter(self.db).hit(limit, str(self.viewer.id))

        media_id = uuid.uuid4()
        media = Media(
            id=media_id,
            owner_id=self.viewer.id,
            purpose=data.purpose,
            declared_type=data.content_type,
            declared_bytes=data.size_bytes,
            # The SERVER picks the key: nobody can overwrite another person's file.
            upload_key=f"{UPLOADS_PREFIX}{self.viewer.id}/{media_id}",
        )
        self.db.add(media)
        await self.db.commit()

        seconds = settings.media_upload_minutes * 60
        # The policy's size limit is the DECLARED size, not the global 10 MB: a
        # phone that announced 1 KB can't upload 9 MB (the live check found that
        # the first version only enforced the global limit).
        form = get_storage().upload_form(media.upload_key, data.content_type, data.size_bytes, seconds)
        return UploadResponse(
            media_id=media.id,
            upload=UploadForm(url=form.url, fields=form.fields),
            max_bytes=data.size_bytes,
            expires_at=clock.utc_now() + timedelta(seconds=seconds),
        )

    async def _mine(self, media_id: uuid.UUID, for_update: bool = False) -> Media:
        statement = select(Media).where(Media.id == media_id, Media.owner_id == self.viewer.id)
        if for_update:
            statement = statement.with_for_update().execution_options(populate_existing=True)
        media = (await self.db.scalars(statement)).first()
        if media is None:
            raise NotFoundError(MEDIA_NOT_FOUND)  # someone else's id looks missing too
        return media

    async def complete(self, media_id: uuid.UUID) -> MediaResponse:
        """Idempotent: calling it again on an UPLOADED / READY / FAILED media just returns it."""
        media = await self._mine(media_id, for_update=True)
        if media.status != MediaStatus.PENDING:
            # No rollback before building the answer: rollback() would expire `media`
            # (the MissingGreenlet lesson of Phases 2-5; a test caught it here too).
            # The request's session releases the row lock when it closes.
            return media_response(media)
        stored = await get_storage().head(media.upload_key)
        if stored is None:
            await self.db.rollback()
            raise UploadMissingError("The file hasn't reached the storage yet. Upload it, then call complete.")
        if stored.size > media.declared_bytes:
            # A storage without POST-policy support would let this through: check anyway.
            media.status = MediaStatus.FAILED
            media.failure_reason = "The file is bigger than announced."
            await get_storage().delete([media.upload_key])
            await self.db.commit()
            return media_response(media)
        media.status = MediaStatus.UPLOADED
        media.uploaded_at = clock.utc_now()
        await self.db.commit()
        await queue.enqueue("process_media", str(media.id), job_id=f"media:{media.id}")
        return media_response(media)

    async def get(self, media_id: uuid.UUID) -> MediaResponse:
        return media_response(await self._mine(media_id))

    async def take(self, media_id: uuid.UUID, purpose: MediaPurpose) -> Media:
        """
        Inside the caller's transaction: lock the media row (two posts can't
        both take it), check it, mark it attached. The caller commits.
        """
        media = await self._mine(media_id, for_update=True)
        if media.purpose != purpose:
            raise BusinessRuleError(f"This upload was made for a {media.purpose.value.lower()}, not a {purpose.value.lower()}.")
        if media.status != MediaStatus.READY:
            raise MediaNotReadyError("This image isn't ready yet (or it was rejected). Check GET /media/{id}.")
        if media.attached_at is not None:
            raise MediaInUseError("This image is already used. Upload it again to use it twice.")
        media.attached_at = clock.utc_now()
        return media

    async def release(self, media_id: uuid.UUID | None) -> None:
        """An avatar was replaced: its media is unused again, and the cleanup job will delete it."""
        if media_id is None:
            return
        media = await self.db.get(Media, media_id)
        if media is not None:
            media.attached_at = None
