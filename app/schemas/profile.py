"""
Shapes for people: your own account (GET /me) and other people's public
profiles (GET /users/{id}).

TWO RESPONSES ON PURPOSE
  MeResponse       has `email`: only ever sent to the account's owner.
  ProfileResponse  has NO email: what everyone else may see.
Sending the same "UserDto" everywhere (as both fake APIs did, email included)
is how real apps leak their users' emails. Separate classes make that
mistake impossible: there's no `email` field to forget to hide.

PER-VIEWER FLAGS (Phase 2)
`isFollowing`, `followsYou`, `isBlocked`, `isMuted`, `notifyPosts` describe
how the VIEWER relates to this person: the same profile has different flags
for every reader. They're computed per request (GraphRepository.relationship_flags),
never stored on the user.
"""

import uuid
from typing import Annotated

from pydantic import AfterValidator, BeforeValidator, ConfigDict, Field, StringConstraints, model_validator

from app.domain.handles import handle_problem, normalize_handle
from app.schemas.auth import DisplayName
from app.schemas.common import CamelModel, HttpsUrl, UtcDateTime


def _normalize_handle(value: object) -> object:
    if isinstance(value, str):
        return normalize_handle(value)
    return value


def _check_handle(value: str) -> str:
    problem = handle_problem(value)
    if problem is not None:
        raise ValueError(problem)
    return value


# In: "@Maya_Chen" -> stored and compared as "maya_chen".
Handle = Annotated[str, BeforeValidator(_normalize_handle), AfterValidator(_check_handle)]
Bio = Annotated[str, StringConstraints(strip_whitespace=True, max_length=160)]


class ProfileResponse(CamelModel):
    """A public profile: what anyone logged in may see about a person."""

    id: uuid.UUID
    name: str
    handle: str
    bio: str
    avatar_url: str | None
    followers_count: int
    following_count: int
    posts_count: int
    created_at: UtcDateTime
    # True when this profile is YOUR account (the app shows "Edit profile"
    # instead of "Follow"). Computed per viewer, never stored.
    is_me: bool = False
    is_following: bool = False  # I follow them
    follows_you: bool = False  # they follow me ("Follows you" badge, "Follow back" button)
    is_blocked: bool = False  # I blocked them (the app shows "Unblock")
    is_muted: bool = False  # I muted them
    notify_posts: bool | None = None  # the 🔔 when I follow them; null when I don't


class MeResponse(CamelModel):
    """GET /me: your own account, including the private email."""

    id: uuid.UUID
    email: str
    name: str
    handle: str
    bio: str
    avatar_url: str | None
    followers_count: int
    following_count: int
    posts_count: int
    created_at: UtcDateTime


class ProfileUpdate(CamelModel):
    """
    Body of PATCH /me/profile. Send only what changed:
        {"bio": "Mobile dev"}               -> only the bio changes
        {"avatarUrl": null}                 -> removes the avatar
        {"handle": "@Sara_Codes"}           -> becomes "sara_codes" (409 HANDLE_TAKEN if someone has it)
    `name` and `handle` can't be null (every account has both).
    """

    model_config = ConfigDict(extra="forbid")

    name: DisplayName | None = None
    handle: Handle | None = Field(default=None, examples=["sara_codes"])
    bio: Bio | None = None
    avatar_url: HttpsUrl | None = None
    # Phase 6: an uploaded avatar (READY, purpose AVATAR). Replaces any avatar.
    avatar_media_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def one_avatar_at_most(self):
        if self.avatar_media_id is not None and self.avatar_url is not None:
            raise ValueError("Send avatarUrl OR avatarMediaId, not both")
        return self
