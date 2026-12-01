"""
Shapes for posts and comments (Phase 3).

A POST CARD, AS THE APPS DRAW IT
    author (avatar, name, @handle) · time · text · optional image
    ♥ likeCount   💬 commentCount   🔖
plus the VIEWER's flags: isLiked, isBookmarked, isMine (shows "Delete").
Both apps' Post models already have exactly these fields; ids become UUIDs
and createdAt an ISO-8601 UTC string (each phone shows "2h ago" in its own zone).

CHARACTER COUNTING: 280 "characters" = 280 Unicode CODE POINTS (Python's
len(), PostgreSQL's char_length). The phones must count the same way:
    Kotlin  text.codePointCount(0, text.length)    (NOT text.length: UTF-16 units)
    Swift   text.unicodeScalars.count              (NOT text.count: grapheme clusters)
"👍🏽" is 1 grapheme, 2 code points, 4 UTF-16 units: three different answers
to "how long is this?". The server picks one and says so.
"""

import uuid
from enum import StrEnum
from typing import Annotated

from pydantic import ConfigDict, Field, StringConstraints, model_validator

from app.models.post import MAX_COMMENT_LENGTH, MAX_POST_LENGTH
from app.schemas.common import CamelModel, HttpsUrl, UtcDateTime

PostText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_POST_LENGTH)]
CommentText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_COMMENT_LENGTH)]


class FeedScope(StrEnum):
    EVERYONE = "everyone"  # every live post, newest first (what both apps show today)
    FOLLOWING = "following"  # people you follow + your own posts (Phase 4 measures how to build it)


class PostAuthor(CamelModel):
    """What a card needs about the author. (The full profile is GET /users/{id}.)"""

    id: uuid.UUID
    name: str
    handle: str
    avatar_url: str | None


class Mention(CamelModel):
    """An @handle in the text that is a real person: the app makes it a link to user_id."""

    user_id: uuid.UUID
    handle: str


class PostResponse(CamelModel):
    id: uuid.UUID
    author: PostAuthor
    content: str
    # Phase 6: an uploaded image's "large" variant (or, for older posts, an external link).
    image_url: str | None
    # The small variant, for grids and notification rows (an external link: the same URL).
    thumbnail_url: str | None = None
    # Known for uploaded images: the app sizes the card BEFORE the image loads (no jumping feed).
    image_width: int | None = None
    image_height: int | None = None
    created_at: UtcDateTime
    like_count: int
    comment_count: int
    is_liked: bool = False
    is_bookmarked: bool = False
    is_mine: bool = False
    mentions: list[Mention] = []


class PostCreate(CamelModel):
    model_config = ConfigDict(extra="forbid")

    content: PostText = Field(examples=["Shipping the offline feed today #android"])
    image_url: HttpsUrl | None = Field(default=None, description="An external https:// image link (instead of an upload).")
    media_id: uuid.UUID | None = Field(default=None, description="Phase 6: an uploaded image (READY, purpose POST).")
    client_id: uuid.UUID | None = Field(
        default=None,
        description="A random UUID the app makes for THIS post. A retry with the same clientId "
        "returns the first post instead of creating a second one.",
    )


    @model_validator(mode="after")
    def one_image_at_most(self):
        if self.image_url is not None and self.media_id is not None:
            raise ValueError("Send imageUrl OR mediaId, not both")
        return self


class CommentResponse(CamelModel):
    id: uuid.UUID
    post_id: uuid.UUID
    author: PostAuthor
    text: str
    created_at: UtcDateTime
    is_mine: bool = False
    # You may delete your own comments AND any comment on your own post.
    can_delete: bool = False
    mentions: list[Mention] = []


class CommentCreate(CamelModel):
    model_config = ConfigDict(extra="forbid")

    text: CommentText = Field(examples=["Great point, @maya_chen!"])
    client_id: uuid.UUID | None = Field(default=None, description="Same idea as for posts: no double comments on retry.")


class NewPostsCount(CamelModel):
    """GET /feed/new-count: the "↑ 12 new posts" pill. `hasMore` = more than `count` (show "99+")."""

    count: int
    has_more: bool

