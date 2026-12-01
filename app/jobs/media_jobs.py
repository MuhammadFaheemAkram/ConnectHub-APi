"""
MEDIA JOBS (Phase 6).

    process_media(media_id)   cron-less: enqueued by POST /media/{id}/complete
    cleanup_media()           cron, hourly: delete uploads nobody attached

process_media, step by step:
    1. claim the row (FOR UPDATE SKIP LOCKED, status UPLOADED): a duplicate job does nothing
    2. download the phone's file from uploads/... (private)
    3. make_variants in a THREAD: decoding and resizing is CPU work; on the
       event loop it would stall every other job of this worker
    4. upload the variants to media/<id>/... (public, cached "forever": a new
       image is a new id, so a URL's bytes never change)
    5. delete the original: it may still contain GPS EXIF, and nobody needs it
    6. READY + the variants in the same commit
  A file that isn't an acceptable image -> FAILED with a reason the app can
  show, and the original is deleted too.
"""

import asyncio
import logging
import uuid
from datetime import timedelta

from sqlalchemy import or_, select

from app.core import clock
from app.core.config import settings
from app.core.storage import PUBLIC_PREFIX, get_storage
from app.domain.images import JPEG, ImageRejected, make_variants
from app.models import Media, MediaStatus

logger = logging.getLogger(__name__)

CLEANUP_BATCH = 200


async def process_media(ctx: dict, media_id: str) -> str:
    storage = ctx.get("storage") or get_storage()
    async with ctx["sessions"]() as db:
        statement = (
            select(Media)
            .where(Media.id == uuid.UUID(media_id), Media.status == MediaStatus.UPLOADED)
            .with_for_update(skip_locked=True)
        )
        media = (await db.scalars(statement)).first()
        if media is None:
            return "nothing to do"

        original = await storage.get(media.upload_key)
        try:
            variants = await asyncio.to_thread(make_variants, original, media.purpose, settings.media_max_pixels)
        except ImageRejected as rejected:
            media.status = MediaStatus.FAILED
            media.failure_reason = str(rejected)
            await storage.delete([media.upload_key])
            await db.commit()
            logger.info("Upload %s rejected: %s", media_id, rejected)
            return f"rejected: {rejected}"

        stored = {}
        for variant in variants:
            key = f"{PUBLIC_PREFIX}{media.id}/{variant.name}.jpg"
            await storage.put(key, variant.data, JPEG)
            stored[variant.name] = {"key": key, "width": variant.width, "height": variant.height, "bytes": len(variant.data)}
        await storage.delete([media.upload_key])

        main = variants[0]  # "large" for posts, "avatar" for avatars
        media.variants = stored
        media.width = main.width
        media.height = main.height
        media.status = MediaStatus.READY
        media.ready_at = clock.utc_now()
        await db.commit()
        return f"ready: {len(variants)} variant(s)"


async def cleanup_media(ctx: dict) -> int:
    """
    Hourly: media created more than MEDIA_UNATTACHED_HOURS ago that nothing
    uses (never attached, or a replaced avatar): delete their objects, then
    their rows. Also FAILED ones (their original is already gone).
    """
    storage = ctx.get("storage") or get_storage()
    cutoff = clock.utc_now() - timedelta(hours=settings.media_unattached_hours)
    removed = 0
    async with ctx["sessions"]() as db:
        statement = (
            select(Media)
            .where(Media.attached_at.is_(None), or_(Media.created_at < cutoff, Media.status == MediaStatus.FAILED))
            .limit(CLEANUP_BATCH)
            .with_for_update(skip_locked=True)
        )
        for media in await db.scalars(statement):
            await storage.delete(media.all_keys())  # deleting a missing key is not an error in S3
            await db.delete(media)
            removed = removed + 1
        await db.commit()
    return removed
