"""
POSTS AND WHAT PEOPLE DO WITH THEM (Phase 3).

    posts          id, author_id, content (1-280), image_url, client_id,
                   like_count, comment_count, created_at, deleted_at
    post_likes     (post_id, user_id)       one like per person per post
    bookmarks      (user_id, post_id)       private: only you see your bookmarks
    comments       id, post_id, author_id, text (1-500), client_id, created_at, deleted_at
    post_mentions  (post_id, user_id)       "@maya_chen" in a post, resolved to Maya's id
    comment_mentions (comment_id, user_id)
    post_hashtags  (post_id, tag)           "#android" -> tag "android" (+ created_at copied for paging)

SOFT DELETE (deleted_at) FOR POSTS AND COMMENTS
A deleted post disappears from every API answer at once, but the row stays
for a while:
  - notifications and reports point at it (Phases 5 and 8);
  - a post with 50,000 likes and 3,000 comments would make DELETE cascade
    through 53,000 rows inside a user's request; a background job purges later;
  - moderation may need to see what was removed.
Every query filters `deleted_at IS NULL`, and the indexes used by the feeds
are PARTIAL (WHERE deleted_at IS NULL), so deleted rows don't even take
space in them.

CLIENT_ID: NO DOUBLE POSTS
A phone on a bad network sends "create post", the post IS created, the
answer is lost, the phone retries: two identical posts. The app sends a
random `clientId` (UUID) with each new post; UNIQUE (author_id, client_id)
makes the retry find the first post instead of creating a second
(app/services/post_service.py). Chat messages get the same idea in Phase 7.

COUNTERS like_count / comment_count / users.posts_count: stored, changed in
the same transaction as the row, checked by the reconciler (as in Phase 2).

FAN-OUT STATUS (Phase 4): has this post been copied into its followers'
timelines? (app/models/timeline.py)
    PENDING   just created; the fan-out job hasn't run yet
    DONE      copied: readers find it in their timeline rows
    SKIPPED   not copied, on purpose: the author is a "celebrity" (too many followers)
A reader's following feed = their timeline rows + every NOT-DONE post by the
people they follow (pulled at read time). So a post is in exactly one of
the two places, and a fresh post is visible before its fan-out has run.
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    CheckConstraint,
    Computed,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, UUIDPrimaryKeyMixin

MAX_POST_LENGTH = 280
MAX_COMMENT_LENGTH = 500

# Partial-index condition shared by every "live rows only" index.
ALIVE = text("deleted_at IS NULL")


class FanoutStatus(StrEnum):
    PENDING = "PENDING"
    DONE = "DONE"
    SKIPPED = "SKIPPED"


class Post(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "posts"

    __table_args__ = (
        CheckConstraint(f"char_length(content) BETWEEN 1 AND {MAX_POST_LENGTH}", name="content_length"),
        CheckConstraint("like_count >= 0", name="like_count_not_negative"),
        CheckConstraint("comment_count >= 0", name="comment_count_not_negative"),
        UniqueConstraint("author_id", "client_id", name="uq_posts_author_client_id"),
        # The global feed: newest live posts first.
        Index("ix_posts_feed", "created_at", "id", postgresql_where=ALIVE),
        # One person's posts (their profile) and the read-time part of the following feed.
        Index("ix_posts_author_feed", "author_id", "created_at", "id", postgresql_where=ALIVE),
        # Phase 4: the posts a reader must PULL (not in timelines): small for
        # ordinary authors (only fresh PENDING posts), all posts of celebrities.
        Index(
            "ix_posts_author_pull",
            "author_id",
            "created_at",
            "id",
            postgresql_where=text("deleted_at IS NULL AND fanout_status <> 'DONE'"),
        ),
        # Phase 4: the sweeper's "PENDING for too long" scan stays tiny.
        Index("ix_posts_fanout_pending", "created_at", postgresql_where=text("fanout_status = 'PENDING'")),
        # Phase 5: full-text search on live posts.
        Index("ix_posts_search", "search_vector", postgresql_using="gin", postgresql_where=ALIVE),
    )

    author_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    # char_length counts CHARACTERS (Unicode code points), not bytes: "é" is 1, "👍🏽" is 2.
    content: Mapped[str] = mapped_column(String(MAX_POST_LENGTH))
    # An EXTERNAL https:// image link (Phases 3-5; still accepted). Uploaded
    # images (Phase 6) use the keys below; the response picks the right one.
    image_url: Mapped[str | None] = mapped_column(String(500))
    media_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("media.id", ondelete="SET NULL"))
    image_key: Mapped[str | None] = mapped_column(String(200))
    thumb_key: Mapped[str | None] = mapped_column(String(200))
    # Known BEFORE the image loads: the app reserves the right height, no jumping feed.
    image_width: Mapped[int | None] = mapped_column(Integer)
    image_height: Mapped[int | None] = mapped_column(Integer)
    client_id: Mapped[uuid.UUID | None]
    like_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    comment_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fanout_status: Mapped[FanoutStatus] = mapped_column(
        Enum(FanoutStatus, name="fanout_status"),
        default=FanoutStatus.PENDING,
        server_default=FanoutStatus.PENDING.value,
    )
    # Phase 5: FULL-TEXT SEARCH. A GENERATED column: PostgreSQL computes it from
    # `content` on every insert/update (we never write it), and a GIN index
    # makes "posts containing these words" an index lookup. The 'simple'
    # configuration splits words and lower-cases them, without language-specific
    # stemming ("running" stays "running"): ConnectHub posts are in many languages.
    # The migration raises its STATISTICS target to 10,000 (see PHASE_5_SUMMARY.md:
    # with the default, a rare word typed as a prefix took 3.9 s instead of 0.09 ms).
    search_vector: Mapped[str] = mapped_column(
        TSVECTOR, Computed("to_tsvector('simple', content)", persisted=True), deferred=True
    )

    @property
    def is_deleted(self) -> bool:
        return self.deleted_at is not None


class PostLike(Base):
    __tablename__ = "post_likes"

    __table_args__ = (
        # "Who liked this post", newest first (GET /posts/{id}/likes).
        Index("ix_post_likes_page", "post_id", "created_at", "user_id"),
    )

    post_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("posts.id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Bookmark(Base):
    __tablename__ = "bookmarks"

    __table_args__ = (
        # My bookmarks, most recently saved first.
        Index("ix_bookmarks_page", "user_id", "created_at", "post_id"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    post_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("posts.id", ondelete="CASCADE"), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Comment(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "comments"

    __table_args__ = (
        CheckConstraint(f"char_length(text) BETWEEN 1 AND {MAX_COMMENT_LENGTH}", name="text_length"),
        UniqueConstraint("author_id", "client_id", name="uq_comments_author_client_id"),
        # A post's comments, OLDEST first (a conversation reads top to bottom).
        Index("ix_comments_page", "post_id", "created_at", "id", postgresql_where=ALIVE),
    )

    post_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("posts.id", ondelete="CASCADE"))
    author_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    text: Mapped[str] = mapped_column(String(MAX_COMMENT_LENGTH))
    client_id: Mapped[uuid.UUID | None]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    @property
    def is_deleted(self) -> bool:
        return self.deleted_at is not None


class PostMention(Base):
    """Who a post mentions. Phase 5 notifies them; the API returns them so the app can link each @handle."""

    __tablename__ = "post_mentions"

    post_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("posts.id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True, index=True)


class CommentMention(Base):
    __tablename__ = "comment_mentions"

    comment_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("comments.id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True, index=True)


class PostHashtag(Base):
    """
    "#Android" in a post -> one row with tag "android". created_at is COPIED
    from the post so "newest posts with #android" is one index range
    (tag, created_at, post_id) without joining posts to sort.
    """

    __tablename__ = "post_hashtags"

    __table_args__ = (Index("ix_post_hashtags_page", "tag", "created_at", "post_id"),)

    post_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("posts.id", ondelete="CASCADE"), primary_key=True)
    tag: Mapped[str] = mapped_column(String(50), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
