"""
Shapes for the Activity screen (Phase 5).

A NOTIFICATION IS DATA, NOT A SENTENCE. The API says:
    {"kind": "LIKE", "actors": [Maya, Omar], "actorCount": 13, "post": {...}}
and the APP writes "Maya Chen, Omar Malik and 11 others liked your post" in
the phone's language, with tappable names. (Pushes are different: the phone
may be asleep, so the server writes their text: app/domain/push_texts.py.)
"""

import uuid
from datetime import datetime

from pydantic import ConfigDict, Field

from app.models import NotificationKind
from app.schemas.common import CamelModel, UtcDateTime
from app.schemas.post import PostAuthor


class NotificationPost(CamelModel):
    """The post a notification is about: enough for a small preview."""

    id: uuid.UUID
    snippet: str
    image_url: str | None


class NotificationComment(CamelModel):
    id: uuid.UUID
    snippet: str


class NotificationResponse(CamelModel):
    id: uuid.UUID
    kind: NotificationKind
    # The newest people in the group (up to 3), newest first, for the avatars.
    actors: list[PostAuthor]
    actor_count: int = Field(description="Everyone in the group; > len(actors) means 'and N others'.")
    post: NotificationPost | None = None
    comment: NotificationComment | None = None
    created_at: UtcDateTime
    # When the group last changed (it moves to the top). The list is sorted by it.
    updated_at: UtcDateTime
    is_read: bool


class UnreadCount(CamelModel):
    count: int


class ReadAllRequest(CamelModel):
    """
    `upTo`: the updatedAt of the newest notification the user has SEEN. Only
    those up to it are marked read, so one that arrived while the list was
    open doesn't get marked read unseen. Leave it out to mark everything.
    """

    model_config = ConfigDict(extra="forbid")

    up_to: datetime | None = None


class ReadAllResponse(CamelModel):
    marked: int
