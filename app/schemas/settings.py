"""
GET / PATCH /settings: the account's language and push preferences.
(The theme is per device and stays on the phone: app/models/user_settings.py.)
"""

from pydantic import ConfigDict

from app.models.enums import Language
from app.schemas.common import CamelModel


class SettingsResponse(CamelModel):
    language: Language
    push_enabled: bool
    push_likes: bool
    push_comments: bool
    push_follows: bool
    push_mentions: bool
    push_new_posts: bool
    push_messages: bool


class SettingsUpdate(CamelModel):
    """
    Send only what changed: {"pushLikes": false}. A field sent as null is
    ignored (every setting always has a value), so the apps can send a
    one-field PATCH, as in Evently and Momentum.
    """

    model_config = ConfigDict(extra="forbid")

    language: Language | None = None
    push_enabled: bool | None = None
    push_likes: bool | None = None
    push_comments: bool | None = None
    push_follows: bool | None = None
    push_mentions: bool | None = None
    push_new_posts: bool | None = None
    push_messages: bool | None = None
