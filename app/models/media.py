"""
MEDIA (Phase 6): one row per uploaded image, from "may I upload?" to "ready".

    PENDING     the API handed out an upload form; the phone is (maybe) uploading
    UPLOADED    the phone said "done" and the file IS in storage: waiting for the worker
    READY       the worker checked it and made the variants: it can be attached
    FAILED      not an image we accept (wrong type, too many pixels, broken file)

    purpose     AVATAR (square, 400 + 96 px) or POST (fits 1600 px + a 480 px thumbnail)
    upload_key  uploads/<owner>/<id>: the phone's raw file (PRIVATE, deleted after processing)
    variants    {"large": {"key": "media/<id>/large.jpg", "width": 1600, "height": 1067, "bytes": 231004}, ...}
    attached_at set when a post or an avatar starts using it

WHY A ROW BEFORE THE UPLOAD: the server decides the key (a phone can't
overwrite someone else's file), remembers who may complete it, and a cleanup
job can find uploads that were started and never used (attached_at IS NULL).

Posts and users don't point at this row to SHOW an image: they copy the
variant KEYS when the image is attached (posts.image_key, users.avatar_key),
so a feed page needs no join. URLs are built from keys at response time, so
moving to a CDN changes one setting (MEDIA_PUBLIC_BASE_URL), not every row.
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import BigInteger, DateTime, Enum, ForeignKey, Index, Integer, String, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, UUIDPrimaryKeyMixin


class MediaPurpose(StrEnum):
    AVATAR = "AVATAR"
    POST = "POST"


class MediaStatus(StrEnum):
    PENDING = "PENDING"
    UPLOADED = "UPLOADED"
    READY = "READY"
    FAILED = "FAILED"


class Media(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "media"

    __table_args__ = (
        # The cleanup job: media nobody uses.
        Index("ix_media_unattached", "created_at", postgresql_where=text("attached_at IS NULL")),
    )

    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    purpose: Mapped[MediaPurpose] = mapped_column(Enum(MediaPurpose, name="media_purpose"))
    status: Mapped[MediaStatus] = mapped_column(
        Enum(MediaStatus, name="media_status"), default=MediaStatus.PENDING, server_default=MediaStatus.PENDING.value
    )
    # What the phone SAID it would upload (checked again against the real bytes).
    declared_type: Mapped[str] = mapped_column(String(50))
    declared_bytes: Mapped[int] = mapped_column(BigInteger)
    upload_key: Mapped[str] = mapped_column(String(200))
    # Filled by the worker.
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    variants: Mapped[dict | None] = mapped_column(JSONB)
    failure_reason: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    uploaded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ready_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attached_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    def all_keys(self) -> list[str]:
        """Every object this media owns in storage (for deletion)."""
        keys = [self.upload_key]
        for variant in (self.variants or {}).values():
            keys.append(variant["key"])
        return keys
