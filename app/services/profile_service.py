"""
ProfileService: your own account (PATCH /me/profile) and other people's
public profiles (GET /users/...), with the viewer's flags (Phase 2).

WHO MAY SEE A PROFILE (visible_user)
  - missing or disabled account          -> 404
  - the person BLOCKED YOU               -> 404, exactly like a missing account:
                                            a blocked user mustn't learn they were blocked
  - YOU blocked the person               -> visible, with isBlocked = true,
                                            so your app can show "Unblock"
Every Phase 2+ feature that starts from a person (follow, lists, later posts,
chat) goes through visible_user(), so the block rule lives in ONE place.
"""

import uuid

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db_errors import violated_constraint
from app.core.exceptions import HandleTakenError, NotFoundError
from app.domain.handles import normalize_handle
from app.models import MediaPurpose, User
from app.repositories import Flags, GraphRepository, UserRepository
from app.schemas import ProfileResponse, ProfileUpdate, UserSummary
from app.services.media_service import MediaService

HANDLE_TAKEN_MESSAGE = "This handle is already taken."
USER_NOT_FOUND_MESSAGE = "User not found."


def build_profile(user: User, viewer_id: uuid.UUID, flags: Flags) -> ProfileResponse:
    profile = ProfileResponse.model_validate(user)
    profile.is_me = user.id == viewer_id
    profile.is_following = flags.is_following
    profile.follows_you = flags.follows_you
    profile.is_blocked = flags.is_blocked
    profile.is_muted = flags.is_muted
    profile.notify_posts = flags.notify_posts
    return profile


def build_summary(user: User, viewer_id: uuid.UUID, flags: Flags) -> UserSummary:
    summary = UserSummary.model_validate(user)
    summary.is_me = user.id == viewer_id
    summary.is_following = flags.is_following
    summary.follows_you = flags.follows_you
    return summary


class ProfileService:
    def __init__(self, db: AsyncSession, viewer: User):
        self.db = db
        self.viewer = viewer
        self.users = UserRepository(db)
        self.graph = GraphRepository(db)

    # ------------------------------------------------------- other people

    async def visible_user(self, user_id: uuid.UUID) -> User:
        """The person, if the viewer may see them; otherwise 404 (see the module docstring)."""
        user = await self.users.get_by_id(user_id)
        if user is None or not user.is_active:
            raise NotFoundError(USER_NOT_FOUND_MESSAGE)
        if user.id != self.viewer.id and await self.graph.has_blocked(user.id, self.viewer.id):
            raise NotFoundError(USER_NOT_FOUND_MESSAGE)
        return user

    async def get_profile(self, user_id: uuid.UUID) -> ProfileResponse:
        user = await self.visible_user(user_id)
        return await self.profile_of(user)

    async def get_profile_by_handle(self, handle: str) -> ProfileResponse:
        """'@Maya_Chen', 'maya_chen' and 'MAYA_CHEN' all find the same person."""
        user = await self.users.get_by_handle(normalize_handle(handle))
        if user is None:
            raise NotFoundError(USER_NOT_FOUND_MESSAGE)
        user = await self.visible_user(user.id)
        return await self.profile_of(user)

    async def profile_of(self, user: User) -> ProfileResponse:
        """The profile with the viewer's flags (one extra query)."""
        flags = await self.graph.relationship_flags(self.viewer.id, [user.id])
        return build_profile(user, self.viewer.id, flags.get(user.id, Flags()))

    async def summaries_of(self, users: list[User]) -> list[UserSummary]:
        """
        Rows for a list, with the viewer's flags for ALL of them from ONE
        query (relationship_flags), whatever the page size: no N+1.
        """
        ids = []
        for user in users:
            ids.append(user.id)
        flags = await self.graph.relationship_flags(self.viewer.id, ids)
        summaries = []
        for user in users:
            summaries.append(build_summary(user, self.viewer.id, flags.get(user.id, Flags())))
        return summaries

    # --------------------------------------------------------- my account

    async def update_my_profile(self, data: ProfileUpdate) -> User:
        """
        Only the fields that were SENT change (exclude_unset). `null` clears
        the avatar; for name and handle `null` is ignored (both are required).
        """
        user = self.viewer
        changes = data.model_dump(exclude_unset=True)

        if changes.get("name") is not None:
            user.name = changes["name"]
        if "bio" in changes:
            user.bio = changes["bio"] or ""
        if "avatar_url" in changes:
            # An external link (or null) replaces an uploaded avatar too.
            await MediaService(self.db, user).release(user.avatar_media_id)
            user.external_avatar_url = changes["avatar_url"]
            user.avatar_key = None
            user.avatar_small_key = None
            user.avatar_media_id = None
        if changes.get("avatar_media_id") is not None:
            # Phase 6: an uploaded avatar. The previous one is released (the
            # cleanup job deletes it); take() checks owner, purpose and READY.
            media = await MediaService(self.db, user).take(changes["avatar_media_id"], MediaPurpose.AVATAR)
            await MediaService(self.db, user).release(user.avatar_media_id)
            user.avatar_media_id = media.id
            user.avatar_key = media.variants["avatar"]["key"]
            user.avatar_small_key = media.variants["small"]["key"]
            user.external_avatar_url = None

        new_handle = changes.get("handle")
        if new_handle is not None and new_handle != user.handle:
            # A friendly early answer for the common case...
            if await self.users.get_by_handle(new_handle) is not None:
                raise HandleTakenError(HANDLE_TAKEN_MESSAGE)
            user.handle = new_handle

        # ...and the UNIQUE index for the race (two people claiming the same
        # handle in the same instant): the loser gets the same 409.
        try:
            await self.db.commit()
        except IntegrityError as error:
            await self.db.rollback()
            if violated_constraint(error) == "uq_users_handle":
                raise HandleTakenError(HANDLE_TAKEN_MESSAGE)
            raise
        return user
