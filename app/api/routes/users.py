"""
Other people (under /api/v1). Login required: ConnectHub isn't a public
website, so profiles aren't readable anonymously.

    GET    /users/by-handle/{handle}      "@maya_chen" in a post -> that profile
    GET    /users/{userId}                a profile, with YOUR flags (isFollowing, followsYou, ...)
    PUT    /users/{userId}/follow         follow (idempotent); body {notifyPosts} sets the 🔔
    DELETE /users/{userId}/follow         unfollow (idempotent)
    GET    /users/{userId}/followers      who follows them   (?cursor=&limit=)
    GET    /users/{userId}/following      whom they follow   (?cursor=&limit=)
    GET    /users/{userId}/posts          their posts, newest first (Phase 3)
    PUT    /users/{userId}/block          block (removes follows both ways)
    DELETE /users/{userId}/block          unblock
    PUT    /users/{userId}/mute           mute (silent)
    DELETE /users/{userId}/mute           unmute

ROUTE ORDER MATTERS: /users/by-handle/... is declared BEFORE /users/{user_id}.
FastAPI tries routes in order, and "by-handle" isn't a UUID: if the {user_id}
route came first, it would answer 422 for every handle lookup.

WHY PUT / DELETE FOR FOLLOW (and not POST /follow + POST /unfollow)?
PUT and DELETE are idempotent by definition: doing them twice leaves the same
state as once. A phone on a bad network RETRIES; a retried "POST /follow"
toggle (the Android fake API's likePost was a toggle) would unfollow again.
"""

import uuid

from fastapi import APIRouter, Body, status

from app.api.deps import GraphServiceDep, PageQuery, PostServiceDep, ProfileServiceDep
from app.schemas import FollowRequest, Page, PostResponse, ProfileResponse, UserSummary

router = APIRouter(prefix="/users", tags=["Users"])


@router.get("/by-handle/{handle}", response_model=ProfileResponse)
async def read_profile_by_handle(handle: str, service: ProfileServiceDep):
    """Case doesn't matter, and a leading `@` is fine: `@Maya_Chen` = `maya_chen`. **404** unknown."""
    return await service.get_profile_by_handle(handle)


@router.get("/{user_id}", response_model=ProfileResponse)
async def read_profile(user_id: uuid.UUID, service: ProfileServiceDep):
    """
    A public profile (no email) with the counts and YOUR flags.
    **404** unknown, disabled, or this person blocked you (they all look the same).
    """
    return await service.get_profile(user_id)


@router.put("/{user_id}/follow", response_model=ProfileResponse)
async def follow(user_id: uuid.UUID, service: GraphServiceDep, body: FollowRequest | None = Body(default=None)):
    """
    Follow; returns their profile with the new counts. Already following: only
    `notifyPosts` (if sent) changes. **409** `BLOCKED` you blocked them ·
    **422** yourself · **404** not visible.
    """
    notify_posts = None
    if body is not None:
        notify_posts = body.notify_posts
    return await service.follow(user_id, notify_posts)


@router.delete("/{user_id}/follow", response_model=ProfileResponse)
async def unfollow(user_id: uuid.UUID, service: GraphServiceDep):
    """Unfollow; returns their profile with the new counts. Not following = no change."""
    return await service.unfollow(user_id)


@router.get("/{user_id}/followers", response_model=Page[UserSummary])
async def followers(user_id: uuid.UUID, page: PageQuery, service: GraphServiceDep):
    """Newest follower first. People you've blocked (or who blocked you) are left out."""
    return await service.followers(user_id, page.cursor, page.limit)


@router.get("/{user_id}/following", response_model=Page[UserSummary])
async def following(user_id: uuid.UUID, page: PageQuery, service: GraphServiceDep):
    """Newest first. People you've blocked (or who blocked you) are left out."""
    return await service.following(user_id, page.cursor, page.limit)


@router.get("/{user_id}/posts", response_model=Page[PostResponse])
async def user_posts(user_id: uuid.UUID, page: PageQuery, service: PostServiceDep):
    """Their posts (the profile's Posts tab). Muting doesn't hide them here: you came to their profile."""
    return await service.posts_by(user_id, page.cursor, page.limit)


@router.put("/{user_id}/block", status_code=status.HTTP_204_NO_CONTENT)
async def block(user_id: uuid.UUID, service: GraphServiceDep):
    """
    You stop seeing each other everywhere; the follows between you are removed
    (and stay removed after an unblock). Idempotent.
    """
    await service.block(user_id)


@router.delete("/{user_id}/block", status_code=status.HTTP_204_NO_CONTENT)
async def unblock(user_id: uuid.UUID, service: GraphServiceDep):
    await service.unblock(user_id)


@router.put("/{user_id}/mute", status_code=status.HTTP_204_NO_CONTENT)
async def mute(user_id: uuid.UUID, service: GraphServiceDep):
    """Their posts and notifications stop reaching you (Phases 3-5). They aren't told."""
    await service.mute(user_id)


@router.delete("/{user_id}/mute", status_code=status.HTTP_204_NO_CONTENT)
async def unmute(user_id: uuid.UUID, service: GraphServiceDep):
    await service.unmute(user_id)
