"""
The `users` table: every account, which is also a PUBLIC PROFILE.

    email       private: only the owner sees it (GET /me), never other people
    name        "Maya Chen": shown everywhere, NOT unique (people share names)
    handle      "maya_chen": unique, used in @mentions and profile links
    bio         up to 160 characters
    avatar_url  a PROPERTY (Phase 6): the uploaded avatar's URL (from avatar_key)
                if there is one, else the external https:// link the person set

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

import uuid
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING

from sqlalchemy import Boolean, CheckConstraint, Computed, DateTime, Enum, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.models.user_settings import UserSettings


class DisabledReason(StrEnum):
    """
    Phase 8: WHY disabled_at is set. Every query already hides disabled
    accounts (feeds, search, profiles, notifications, chat), so one column
    makes a person disappear everywhere at once; the reason only changes
    what happens next.
    """

    SUSPENDED = "SUSPENDED"  # a moderator did it; an admin can reinstate the account
    DELETING = "DELETING"  # the person asked to delete it; the delete_account job is removing everything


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
        # Phase 5: people search that forgives typos ("nadya" finds "Nadia Khan").
        # pg_trgm splits text into 3-letter pieces. A GiST index on them can
        # return the CLOSEST names first (a "KNN" ordering, `<->>`), so the
        # search reads ~200 candidates instead of scoring every match
        # (app/services/search_service.py; measured in PHASE_5_SUMMARY.md).
        Index(
            "ix_users_search_trgm",
            "search_name",
            postgresql_using="gist",
            postgresql_ops={"search_name": "gist_trgm_ops"},
        ),
    )

    # Stored lower-case (the schema normalizes it), so UNIQUE is enough to stop
    # "Ali@x.com" and "ali@x.com" from both registering. 320 = max email length.
    email: Mapped[str] = mapped_column(String(320), unique=True)
    name: Mapped[str] = mapped_column(String(50))
    # unique=True creates the index every "@handle" lookup uses.
    handle: Mapped[str] = mapped_column(String(30), unique=True)
    bio: Mapped[str] = mapped_column(String(160), default="", server_default="")
    # The column is still called avatar_url (Phase 1); in Python it's the
    # EXTERNAL link, and `avatar_url` below is what every response shows.
    external_avatar_url: Mapped[str | None] = mapped_column("avatar_url", String(500))
    # Phase 6: storage keys of the uploaded avatar (copied from media.variants at attach time).
    avatar_key: Mapped[str | None] = mapped_column(String(200))
    avatar_small_key: Mapped[str | None] = mapped_column(String(200))
    avatar_media_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("media.id", ondelete="SET NULL", use_alter=True))

    # Phase 2: kept in step with `follows` in the same transaction.
    followers_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    following_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Phase 3: live (not deleted) posts.
    posts_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    # Phase 5: what people search: "Nadia Khan nadia_khan". GENERATED by
    # PostgreSQL from name and handle (always in step, never written by us).
    search_name: Mapped[str] = mapped_column(
        String(81), Computed("name || ' ' || handle", persisted=True), deferred=True
    )

    # NEVER the password itself, only its Argon2 hash (app/core/security.py).
    hashed_password: Mapped[str] = mapped_column(String(255))

    # A disabled account can't use the API (403), but its data is kept.
    # (Phase 8: moderation and account deletion build on this.)
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    disabled_reason: Mapped[DisabledReason | None] = mapped_column(Enum(DisabledReason, name="disabled_reason"))

    # Phase 8: may use /admin (the moderation queue). Set with scripts/make_admin.py.
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")

    # One-to-one. lazy="raise": async code must load it on purpose
    # (selectinload / a separate query), never by accident.
    settings: Mapped["UserSettings"] = relationship(back_populates="user", lazy="raise")

    @property
    def is_active(self) -> bool:
        return self.disabled_at is None

    @property
    def avatar_url(self) -> str | None:
        """
        What responses show (Pydantic reads it like a column): the uploaded
        avatar if there is one, else the external link. Built at response time
        from the key, so changing MEDIA_PUBLIC_BASE_URL (a CDN) changes every URL.
        """
        if self.avatar_key is not None:
            from app.core.storage import public_url

            return public_url(self.avatar_key)
        return self.external_avatar_url

    def __repr__(self) -> str:
        return f"<User @{self.handle}>"
