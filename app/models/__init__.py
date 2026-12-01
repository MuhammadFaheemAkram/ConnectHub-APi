"""
All models in one place. Importing this package registers every table on
Base.metadata, which Alembic and the tests need.
"""

from app.models.base import Base
from app.models.device import Device
from app.models.enums import Language, Platform
from app.models.graph import Block, Follow, Mute
from app.models.post import Bookmark, Comment, CommentMention, Post, PostHashtag, PostLike, PostMention
from app.models.rate_limit import RateLimitCounter
from app.models.refresh_token import RefreshToken
from app.models.user import User
from app.models.user_settings import UserSettings

__all__ = [
    "Base",
    "Block",
    "Bookmark",
    "Comment",
    "CommentMention",
    "Device",
    "Follow",
    "Language",
    "Mute",
    "Platform",
    "Post",
    "PostHashtag",
    "PostLike",
    "PostMention",
    "RateLimitCounter",
    "RefreshToken",
    "User",
    "UserSettings",
]
