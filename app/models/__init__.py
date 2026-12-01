"""
All models in one place. Importing this package registers every table on
Base.metadata, which Alembic and the tests need.
"""

from app.models.base import Base
from app.models.chat import Conversation, ConversationKind, ConversationMember, Message
from app.models.device import Device
from app.models.enums import Language, Platform
from app.models.graph import Block, Follow, Mute
from app.models.media import Media, MediaPurpose, MediaStatus
from app.models.notification import (
    Activity,
    ActivityKind,
    Notification,
    NotificationActor,
    NotificationKind,
    PushState,
)
from app.models.post import (
    Bookmark,
    Comment,
    CommentMention,
    FanoutStatus,
    Post,
    PostHashtag,
    PostLike,
    PostMention,
)
from app.models.rate_limit import RateLimitCounter
from app.models.refresh_token import RefreshToken
from app.models.timeline import Timeline
from app.models.user import User
from app.models.user_settings import UserSettings

__all__ = [
    "Activity",
    "ActivityKind",
    "Base",
    "Block",
    "Bookmark",
    "Comment",
    "Conversation",
    "ConversationKind",
    "ConversationMember",
    "CommentMention",
    "Device",
    "FanoutStatus",
    "Follow",
    "Language",
    "Media",
    "MediaPurpose",
    "MediaStatus",
    "Message",
    "Mute",
    "Notification",
    "NotificationActor",
    "NotificationKind",
    "Platform",
    "Post",
    "PostHashtag",
    "PostLike",
    "PostMention",
    "PushState",
    "RateLimitCounter",
    "RefreshToken",
    "Timeline",
    "User",
    "UserSettings",
]
