"""Every request/response shape, importable as `from app.schemas import ...`."""

from app.schemas.auth import RefreshRequest, TokenResponse, UserRegister
from app.schemas.device import DeviceRegister, DeviceResponse
from app.schemas.graph import FollowRequest, Page, SuggestedUser, UserSummary
from app.schemas.health import HealthResponse, ReadyResponse
from app.schemas.post import (
    CommentCreate,
    CommentResponse,
    FeedScope,
    Mention,
    NewPostsCount,
    PostAuthor,
    PostCreate,
    PostResponse,
)
from app.schemas.profile import MeResponse, ProfileResponse, ProfileUpdate
from app.schemas.settings import SettingsResponse, SettingsUpdate

__all__ = [
    "CommentCreate",
    "CommentResponse",
    "DeviceRegister",
    "DeviceResponse",
    "FeedScope",
    "FollowRequest",
    "HealthResponse",
    "MeResponse",
    "Mention",
    "NewPostsCount",
    "Page",
    "PostAuthor",
    "PostCreate",
    "PostResponse",
    "ProfileResponse",
    "ProfileUpdate",
    "ReadyResponse",
    "RefreshRequest",
    "SettingsResponse",
    "SettingsUpdate",
    "SuggestedUser",
    "TokenResponse",
    "UserRegister",
    "UserSummary",
]
