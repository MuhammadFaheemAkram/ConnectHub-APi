"""
Feeds (under /api/v1). Phase 3.

    GET /feed?scope=everyone|following&cursor=&limit=     the home feed
    GET /feed/new-count?scope=&sinceId=                   "↑ 12 new posts" (Phase 4)
    GET /hashtags/{tag}/posts?cursor=&limit=              newest posts with #tag

`everyone` is what both apps show today (every post, newest first).
`following` is the new tab: people you follow plus your own posts.
Both leave out people you muted or are blocked with.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Query

from app.api.deps import PageQuery, PostServiceDep
from app.schemas import FeedScope, NewPostsCount, Page, PostResponse

router = APIRouter(tags=["Feed"])


@router.get("/feed", response_model=Page[PostResponse])
async def feed(
    page: PageQuery,
    service: PostServiceDep,
    scope: Annotated[FeedScope, Query()] = FeedScope.EVERYONE,
):
    """Newest first. Keep `nextCursor` for "load more"; pull-to-refresh starts again without a cursor."""
    return await service.feed(scope == FeedScope.FOLLOWING, page.cursor, page.limit)


@router.get("/feed/new-count", response_model=NewPostsCount)
async def new_posts_count(
    since_id: Annotated[uuid.UUID, Query(alias="sinceId", description="The id of the newest post the app shows.")],
    service: PostServiceDep,
    scope: Annotated[FeedScope, Query()] = FeedScope.EVERYONE,
):
    """
    How many posts arrived above `sinceId` in this feed (stops at 99: `hasMore`
    means "99+"). Poll it while the feed is open, e.g. every 30-60 s, and show
    a "new posts" pill; tapping it reloads page 1.
    """
    count, has_more = await service.new_count(scope == FeedScope.FOLLOWING, since_id)
    return NewPostsCount(count=count, has_more=has_more)


@router.get("/hashtags/{tag}/posts", response_model=Page[PostResponse])
async def hashtag_posts(tag: str, page: PageQuery, service: PostServiceDep):
    """`Android`, `android` and `%23android` (#android) are the same tag."""
    return await service.hashtag(tag, page.cursor, page.limit)
