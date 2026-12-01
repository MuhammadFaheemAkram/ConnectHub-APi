"""
TIMELINES (Phase 4): precomputed home feeds, "fan-out on WRITE".

    timelines   user_id, post_id, author_id, created_at     PK (user_id, post_id)

When Maya posts, a background job copies ONE ROW per follower into this
table ("Maya's post belongs in Sara's feed", "...in Omar's feed", ...),
plus one for Maya herself. Reading Sara's following feed is then a single
index range: WHERE user_id = sara ORDER BY created_at DESC LIMIT 21. No
matter how many people Sara follows, that read costs the same.

THE PRICE: one post by someone with 20,000 followers = 20,000 rows written.
That's why authors above FEED_FANOUT_THRESHOLD followers are not fanned out
at all: their posts are pulled when a follower reads (the "hybrid", as
Twitter famously did). PHASE_4_SUMMARY.md has the measurements that chose
the threshold.

WHAT A TIMELINE ROW DOESN'T DECIDE
The row only says "this post was meant for this feed". Whether the reader
may see it is checked at READ time, every time: the post isn't deleted, the
author isn't disabled, blocked or muted, and the reader STILL follows the
author. So an unfollow, a block or a delete takes effect at once; the job
that removes the stale rows only saves space.

created_at is COPIED from the post so the feed is one index range on
(user_id, created_at, post_id) without joining posts to sort.
Rows older than FEED_TIMELINE_RETENTION_DAYS are deleted nightly; pages
that old are built at read time instead.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class Timeline(Base):
    __tablename__ = "timelines"

    __table_args__ = (Index("ix_timelines_page", "user_id", "created_at", "post_id"),)

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    post_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("posts.id", ondelete="CASCADE"), primary_key=True)
    # Kept so "remove Maya's posts from Sara's timeline" (after an unfollow) needs no join.
    author_id: Mapped[uuid.UUID]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
