"""
The `refresh_tokens` table: one row per refresh token ever issued.
Carried over from Momentum, plus ONE new column: `installation_id`.

    login                      -> token A   (a new FAMILY = one logged-in device)
    refresh with A             -> token B   (A is revoked, A.replaced_by = B)
    refresh with B             -> token C   ...
    logout                     -> the whole family is revoked

ROTATION + REUSE DETECTION (see Momentum / SpendWise 8A for the full story):
an old token presented again = someone is replaying it, so the whole family
is revoked and that device must log in again.

NEW: WHICH DEVICE IS THIS SESSION?
The app sends `X-Installation-ID` at login (a UUID it generated once, on its
first launch). The session (family) remembers it, so that ending the session
can also forget that device's PUSH TOKEN (app/models/device.py). Without
this link, a logged-out phone would keep receiving the old user's
notifications: a privacy bug every social app must avoid.

Only the SHA-256 HASH of the token is stored (see app/core/security.py).
"""

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.models.user import User


class RefreshToken(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "refresh_tokens"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)

    # unique=True also creates the index every refresh uses to find its row.
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)

    # All tokens descended from one login share a family id.
    family_id: Mapped[uuid.UUID] = mapped_column(index=True)

    # NEW: the app installation this login happened on (NULL = unknown, e.g. Swagger).
    installation_id: Mapped[uuid.UUID | None] = mapped_column(index=True)

    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    # Set when the token was used (rotated), or when its family was revoked.
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # The token that replaced this one at rotation (an audit trail).
    replaced_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("refresh_tokens.id", ondelete="SET NULL")
    )

    user: Mapped["User"] = relationship(lazy="raise")

    def __repr__(self) -> str:
        return f"<RefreshToken family={self.family_id} revoked={self.revoked_at is not None}>"
