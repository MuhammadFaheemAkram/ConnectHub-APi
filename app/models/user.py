"""
The `users` table: every account, which is also a PUBLIC PROFILE.

    email       private: only the owner sees it (GET /me), never other people
    name        "Maya Chen": shown everywhere, NOT unique (people share names)
    handle      "maya_chen": unique, used in @mentions and profile links
    bio         up to 160 characters
    avatar_url  an https:// URL for now; Phase 6 replaces it with uploads

THE HANDLE
----------
A handle is the person's stable, unique public name. Rules (app/domain/handles.py):
  - 3 to 30 characters: lower-case letters, digits and underscores;
  - stored LOWER-CASE, always. "@Maya_Chen" and "@maya_chen" are the same
    person, so we normalize on the way in and a plain UNIQUE index is enough
    (no case-insensitive index or citext needed);
  - generated at sign-up from the name, so sign-up stays name + email +
    password (as both apps have it); the user can change it later.

STORED COUNTERS (Phase 2)
followers_count / following_count are copies of "how many rows in `follows`".
Counting on every profile view (SELECT count(*) ... for a person with 2
million followers) is too slow, so the follow transaction changes the row
AND the counters together (app/repositories/graph_repository.py), and
scripts/reconcile_counters.py checks that they still agree.
posts_count (Phase 3) works the same way with `posts` (live ones only).
"""

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, DateTime, Integer, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.models.user_settings import UserSettings


class User(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "users"

    __table_args__ = (
        # The DATABASE also enforces the handle format, so no code path (a
        # script, a future admin tool) can store "Maya Chen!" by mistake.
        # `~` is PostgreSQL's regular-expression match.
        CheckConstraint("handle ~ '^[a-z0-9_]{3,30}$'", name="handle_format"),
        # A counter below zero means a bug decremented twice: fail loudly.
        CheckConstraint("followers_count >= 0", name="followers_count_not_negative"),
        CheckConstraint("following_count >= 0", name="following_count_not_negative"),
        CheckConstraint("posts_count >= 0", name="posts_count_not_negative"),
    )

    # Stored lower-case (the schema normalizes it), so UNIQUE is enough to stop
    # "Ali@x.com" and "ali@x.com" from both registering. 320 = max email length.
    email: Mapped[str] = mapped_column(String(320), unique=True)
    name: Mapped[str] = mapped_column(String(50))
    # unique=True creates the index every "@handle" lookup uses.
    handle: Mapped[str] = mapped_column(String(30), unique=True)
    bio: Mapped[str] = mapped_column(String(160), default="", server_default="")
    avatar_url: Mapped[str | None] = mapped_column(String(500))

    # Phase 2: kept in step with `follows` in the same transaction.
    followers_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    following_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Phase 3: live (not deleted) posts.
    posts_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    # NEVER the password itself, only its Argon2 hash (app/core/security.py).
    hashed_password: Mapped[str] = mapped_column(String(255))

    # A disabled account can't use the API (403), but its data is kept.
    # (Phase 8: moderation and account deletion build on this.)
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # One-to-one. lazy="raise": async code must load it on purpose
    # (selectinload / a separate query), never by accident.
    settings: Mapped["UserSettings"] = relationship(back_populates="user", lazy="raise")

    @property
    def is_active(self) -> bool:
        return self.disabled_at is None

    def __repr__(self) -> str:
        return f"<User @{self.handle}>"
