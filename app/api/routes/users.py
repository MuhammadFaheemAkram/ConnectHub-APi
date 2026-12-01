"""
Other people's public profiles (under /api/v1). Login required: ConnectHub
isn't a public website, so profiles aren't readable anonymously.

    GET /users/by-handle/{handle}   "@maya_chen" in a post -> that profile
    GET /users/{userId}             a profile by id

ROUTE ORDER MATTERS: /users/by-handle/... is declared BEFORE /users/{user_id}.
FastAPI tries routes in order, and "by-handle" isn't a UUID: if the {user_id}
route came first, it would answer 422 for every handle lookup.
"""

import uuid

from fastapi import APIRouter

from app.api.deps import ProfileServiceDep
from app.schemas import ProfileResponse

router = APIRouter(prefix="/users", tags=["Users"])


@router.get("/by-handle/{handle}", response_model=ProfileResponse)
async def read_profile_by_handle(handle: str, service: ProfileServiceDep):
    """Case doesn't matter, and a leading `@` is fine: `@Maya_Chen` = `maya_chen`. **404** unknown."""
    return await service.get_profile_by_handle(handle)


@router.get("/{user_id}", response_model=ProfileResponse)
async def read_profile(user_id: uuid.UUID, service: ProfileServiceDep):
    """A public profile (no email). `isMe` is true for your own. **404** unknown or disabled."""
    return await service.get_profile(user_id)
