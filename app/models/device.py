"""
The `devices` table: one row per APP INSTALLATION that is logged in.

    installation_id  a UUID the app generates ONCE, on its first launch, and
                     keeps (Android: DataStore; iOS: UserDefaults). It names
                     "this copy of the app on this phone".
    user_id          who is logged in there right now
    platform         ANDROID | IOS
    push_token       the FCM registration token (Phase 5 sends to it); NULL
                     until the app has one or the user denied notifications
    app_version, os_version, locale, time_zone
                     what support and push formatting need to know
    last_seen_at     the last time the app checked in (PUT); Phase 5 prunes
                     devices that haven't been seen for a long time

WHY "INSTALLATION" AND NOT "PUSH TOKEN" AS THE KEY?
An FCM token CHANGES: after a reinstall, after restoring a backup, sometimes
just because Firebase rotates it. The installation id stays the same for the
life of the install, so a token change is an UPDATE of the same row, not a
new device every few weeks (and a dead token left behind, still "valid").

THE RULES THAT MAKE PUSH SAFE (tests/test_devices.py proves each one)
  1. A user can have MANY devices (phone + tablet): one row each.
  2. A device belongs to ONE user at a time. When someone else logs in on the
     same phone, the row moves to them (and the previous user's session there
     ends: app/services/auth_service.py).
  3. A push token belongs to ONE installation. If a token shows up on a new
     installation (an app reinstall restored from a backup), the old row
     loses it. Otherwise one phone could get every notification twice, or
     the previous owner's notifications.
  4. Logging out deletes the row: no more pushes to that phone.

Android analogy: the same idea as WorkManager's unique work name: a stable
key so repeated registrations replace instead of piling up.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Enum, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin
from app.models.enums import Platform


class Device(TimestampMixin, Base):
    __tablename__ = "devices"

    installation_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    platform: Mapped[Platform] = mapped_column(Enum(Platform, name="platform"))

    # UNIQUE: rule 3 above, enforced by the database too. PostgreSQL allows
    # many NULLs in a unique column, so devices without a token are fine.
    # FCM tokens are about 160 characters; 512 leaves room.
    push_token: Mapped[str | None] = mapped_column(String(512), unique=True)

    app_version: Mapped[str | None] = mapped_column(String(32))
    os_version: Mapped[str | None] = mapped_column(String(32))
    locale: Mapped[str | None] = mapped_column(String(35))
    time_zone: Mapped[str | None] = mapped_column(String(64))

    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    def __repr__(self) -> str:
        return f"<Device {self.platform} {self.installation_id}>"
