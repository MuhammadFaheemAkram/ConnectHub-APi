"""
THE SOCIAL GRAPH (Phase 2): who follows, blocks and mutes whom.

    follows   follower_id -> followee_id    "Sara follows Maya"
              notify_posts                   the 🔔: push me Maya's new posts (Phase 5)
    blocks    blocker_id  -> blocked_id     "Sara blocked Omar": they can't see each other
    mutes     muter_id    -> muted_id       "Sara muted Omar": Sara stops seeing Omar's
                                             posts and notifications; Omar never knows

Each is a "pair" table: the primary key IS the pair, so the same follow can
never be stored twice. That also makes follow idempotent for free:
INSERT ... ON CONFLICT DO NOTHING (app/repositories/graph_repository.py).

THE INDEXES, AND WHY TWO PER FOLLOW
The primary key (follower_id, followee_id) answers "whom does Sara follow?"
(its first column is the follower). "Who follows Maya?" needs the OTHER
direction, so a second index starts with followee_id. Both lists are shown
newest first and paged with a keyset cursor on (created_at, other id), so
each index continues with those columns: the page is read straight from the
index in order, with no sort step (EXPLAIN in PHASE_2_SUMMARY.md).

Kotlin analogy: a Room @Entity with a composite primaryKeys = ["followerId", "followeeId"]
plus @Index(["followeeId", "createdAt", "followerId"]).
"""

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class Follow(Base):
    __tablename__ = "follows"

    __table_args__ = (
        # Following yourself would make every count and feed rule awkward; the
        # database refuses it even if a bug in the code didn't.
        CheckConstraint("follower_id <> followee_id", name="not_self"),
        # "Who follows X?", newest first: WHERE followee_id = X ORDER BY created_at DESC, follower_id DESC
        Index("ix_follows_followers_page", "followee_id", "created_at", "follower_id"),
        # "Whom does X follow?", newest first.
        Index("ix_follows_following_page", "follower_id", "created_at", "followee_id"),
    )

    follower_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    followee_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    # The 🔔 on the profile: on by default (the user asked for new-post
    # notifications from people you follow); switch off per person.
    notify_posts: Mapped[bool] = mapped_column(default=True, server_default="true")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Block(Base):
    __tablename__ = "blocks"

    __table_args__ = (
        CheckConstraint("blocker_id <> blocked_id", name="not_self"),
        # "Has anyone blocked ME?" checks look up by blocked_id.
        Index("ix_blocks_blocked_id", "blocked_id"),
    )

    blocker_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    blocked_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Mute(Base):
    __tablename__ = "mutes"

    __table_args__ = (CheckConstraint("muter_id <> muted_id", name="not_self"),)

    muter_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    muted_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
