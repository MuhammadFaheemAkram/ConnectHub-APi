"""
Your own account (under /api/v1):

    GET    /me                            your account (with your email)
    PATCH  /me/profile                    name, @handle, bio, avatar
    GET    /me/devices                    the installations you're logged in on
    PUT    /me/devices/{installationId}   register / update this installation (+ push token)
    DELETE /me/devices/{installationId}   stop pushes to it (logout does this too)
    GET    /me/blocks                     people you blocked   (?cursor=&limit=)
    GET    /me/mutes                      people you muted     (?cursor=&limit=)
    GET    /me/suggestions                "people you may know"
    GET    /me/bookmarks                  your saved posts, most recently saved first (Phase 3)
    POST   /me/deletion {password}        delete your account and everything in it (Phase 8): 202
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, status
from pydantic import Field

from app.api.deps import (
    AccountServiceDep,
    CurrentUser,
    DeviceServiceDep,
    GraphServiceDep,
    PageQuery,
    PostServiceDep,
    ProfileServiceDep,
)
from app.schemas.common import CamelModel
from app.schemas import (
    DeviceRegister,
    DeviceResponse,
    MeResponse,
    Page,
    PostResponse,
    ProfileUpdate,
    SuggestedUser,
    UserSummary,
)

router = APIRouter(prefix="/me", tags=["Me"])


@router.get("", response_model=MeResponse)
async def read_me(user: CurrentUser):
    """The logged-in account, including the email (only you ever see it)."""
    return user


@router.patch("/profile", response_model=MeResponse)
async def update_profile(body: ProfileUpdate, service: ProfileServiceDep):
    """
    Send only what changed. `handle` accepts `@Sara_Codes` and stores `sara_codes`.
    `avatarUrl` must be https:// (or null to remove it).

    **409** `HANDLE_TAKEN` · **422** a reserved or invalid handle, a bad URL, a bio over 160 characters.
    """
    return await service.update_my_profile(body)


@router.get("/devices", response_model=list[DeviceResponse])
async def list_devices(service: DeviceServiceDep):
    """Where you're logged in, most recently seen first."""
    return await service.list()


@router.put("/devices/{installation_id}", response_model=DeviceResponse)
async def register_device(installation_id: uuid.UUID, body: DeviceRegister, service: DeviceServiceDep):
    """
    Call after login, whenever FCM gives the app a new token, and on app start
    (at most daily). Idempotent: the same call twice leaves one row.
    A token already registered by ANOTHER installation moves here.
    """
    return await service.register(installation_id, body)


@router.delete("/devices/{installation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_device(installation_id: uuid.UUID, service: DeviceServiceDep):
    """Stop pushes to that installation. Always 204 (also for ids that aren't yours)."""
    await service.remove(installation_id)


@router.get("/blocks", response_model=Page[UserSummary])
async def my_blocks(page: PageQuery, service: GraphServiceDep):
    """Settings → Blocked accounts, most recent first."""
    return await service.my_blocks(page.cursor, page.limit)


@router.get("/mutes", response_model=Page[UserSummary])
async def my_mutes(page: PageQuery, service: GraphServiceDep):
    """Settings → Muted accounts, most recent first."""
    return await service.my_mutes(page.cursor, page.limit)


@router.get("/suggestions", response_model=list[SuggestedUser])
async def suggestions(service: GraphServiceDep, limit: Annotated[int, Query(ge=1, le=50)] = 20):
    """
    Friends of friends, the most shared connections first ("Followed by @maya_chen
    and 2 others"); popular accounts fill the list when you follow few people.
    """
    return await service.suggestions(limit)


@router.get("/bookmarks", response_model=Page[PostResponse])
async def my_bookmarks(page: PageQuery, service: PostServiceDep):
    """Saved posts, most recently saved first. Deleted posts drop out."""
    return await service.my_bookmarks(page.cursor, page.limit)


class DeletionRequest(CamelModel):
    password: str = Field(min_length=1, max_length=128, description="Your password, again (a stolen phone or token isn't enough).")


@router.post("/deletion", status_code=status.HTTP_202_ACCEPTED)
async def delete_my_account(body: DeletionRequest, service: AccountServiceDep):
    """
    Deletes your account: from now on nobody sees you, your posts, comments,
    likes or chats, and you are logged out on every device. The data itself
    is removed by a background job within moments (202 Accepted).

    Removed: profile, posts (with their images), comments, likes, bookmarks,
    follows (counters fixed), blocks, mutes, notifications, chats, devices,
    sessions, settings, uploads. Your @handle becomes free again.

    **401** wrong password. This can't be undone.
    """
    await service.request_deletion(body.password)

