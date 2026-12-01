"""
The `user_settings` table: ONE row per user, created with the account.

    language        "en" | "es" | "fr" | "de": the app's language, and (Phase 5)
                    the language of this user's push notifications
    push_enabled    the master switch for push notifications
    push_likes ... push_messages
                    one switch per kind of push (Phase 5 reads them)

WHAT IS NOT HERE: the theme (dark mode, dynamic colors). That's a choice per
DEVICE (dark on the phone, light on the tablet), so it stays in DataStore /
UserDefaults, as in Evently and Momentum.

PUSH PREFERENCES ARE AN ACCOUNT SETTING, NOT A DEVICE SETTING
Turning off "likes" on the iPhone should stop like pushes on the Android
tablet too, so the switches live on the server. (The OS can still block
notifications per device; that's the phone's business.)

The primary key IS the user id: one row per user, enforced for free.
"""

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import Enum, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin
from app.models.enums import Language

if TYPE_CHECKING:
    from app.models.user import User


class UserSettings(TimestampMixin, Base):
    __tablename__ = "user_settings"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)

    # values_callable: store the enum's VALUES ("en"), not its names ("EN").
    language: Mapped[Language] = mapped_column(
        Enum(Language, name="language", values_callable=lambda enum: [member.value for member in enum]),
        default=Language.EN,
        server_default=Language.EN.value,
    )

    push_enabled: Mapped[bool] = mapped_column(default=True, server_default="true")
    push_likes: Mapped[bool] = mapped_column(default=True, server_default="true")
    push_comments: Mapped[bool] = mapped_column(default=True, server_default="true")
    push_follows: Mapped[bool] = mapped_column(default=True, server_default="true")
    push_mentions: Mapped[bool] = mapped_column(default=True, server_default="true")
    push_new_posts: Mapped[bool] = mapped_column(default=True, server_default="true")
    push_messages: Mapped[bool] = mapped_column(default=True, server_default="true")

    user: Mapped["User"] = relationship(back_populates="settings", lazy="raise")
