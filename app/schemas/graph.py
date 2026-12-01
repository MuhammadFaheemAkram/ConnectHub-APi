"""
Shapes for the social graph (Phase 2): pages of people, suggestions, the follow body.

EVERY LIST IS A PAGE
    {"items": [...], "nextCursor": "MjAyNi0xMi0w..."}     more to load: send ?cursor=<nextCursor>
    {"items": [...], "nextCursor": null}                   the end

The apps' Paging 3 / "Load more" code only has to remember `nextCursor`.
(Why cursors and not page numbers: app/core/cursor.py.)
"""

import uuid
from typing import Generic, TypeVar

from pydantic import ConfigDict, Field

from app.schemas.common import CamelModel

T = TypeVar("T")


class Page(CamelModel, Generic[T]):
    items: list[T]
    next_cursor: str | None = Field(description="Send it back as ?cursor= for the next page; null = no more.")


class UserSummary(CamelModel):
    """
    A person in a list (followers, following, blocked, suggestions): enough for
    a row with an avatar, a name and a Follow / Following button.
    """

    id: uuid.UUID
    name: str
    handle: str
    bio: str
    avatar_url: str | None
    is_me: bool = False
    is_following: bool = False
    follows_you: bool = False


class SuggestedUser(UserSummary):
    """"People you may know": who, and why ("Followed by @maya_chen and 2 others")."""

    mutual_count: int = Field(description="How many people you follow also follow them (0 = a popular account).")
    followed_by: list[str] = Field(description="Up to 2 handles of people you follow who follow them.")


class FollowRequest(CamelModel):
    """
    Optional body of PUT /users/{id}/follow. Without a body: follow with the 🔔 on.
    PUT on someone you already follow just sets the 🔔: {"notifyPosts": false}.
    """

    model_config = ConfigDict(extra="forbid")

    notify_posts: bool = True
