"""
ProfileService: your own account (GET /me, PATCH /me/profile) and other
people's public profiles (GET /users/...).

Phase 2 adds counters, "do I follow them?" and blocks: a blocked person's
profile becomes a 404 for the blocker AND the blocked.
"""

import uuid

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db_errors import violated_constraint
from app.core.exceptions import HandleTakenError, NotFoundError
from app.domain.handles import normalize_handle
from app.models import User
from app.repositories import UserRepository
from app.schemas import ProfileResponse, ProfileUpdate

HANDLE_TAKEN_MESSAGE = "This handle is already taken."
USER_NOT_FOUND_MESSAGE = "User not found."


class ProfileService:
    def __init__(self, db: AsyncSession, viewer: User):
        self.db = db
        self.viewer = viewer
        self.users = UserRepository(db)

    # ------------------------------------------------------- other people

    async def get_profile(self, user_id: uuid.UUID) -> ProfileResponse:
        user = await self.users.get_by_id(user_id)
        return self._visible_profile(user)

    async def get_profile_by_handle(self, handle: str) -> ProfileResponse:
        """'@Maya_Chen', 'maya_chen' and 'MAYA_CHEN' all find the same person."""
        user = await self.users.get_by_handle(normalize_handle(handle))
        return self._visible_profile(user)

    def _visible_profile(self, user: User | None) -> ProfileResponse:
        # A disabled account looks exactly like a missing one: 404, no hint.
        if user is None or not user.is_active:
            raise NotFoundError(USER_NOT_FOUND_MESSAGE)
        profile = ProfileResponse.model_validate(user)
        profile.is_me = user.id == self.viewer.id
        return profile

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
            user.avatar_url = changes["avatar_url"]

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
