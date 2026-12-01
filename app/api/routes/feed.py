"""
Feeds (under /api/v1). Phase 3.

    GET /feed?scope=everyone|following&cursor=&limit=     the home feed
    GET /hashtags/{tag}/posts?cursor=&limit=              newest posts with #tag

`everyone` is what both apps show today (every post, newest first).
`following` is the new tab: people you follow plus your own posts.
Both leave out people you muted or are blocked with.
"""

from typing import Annotated

from fastapi import APIRouter, Query

from app.api.deps import PageQuery, PostServiceDep
from app.schemas import FeedScope, Page, PostResponse

router = APIRouter(tags=["Feed"])


@router.get("/feed", response_model=Page[PostResponse])
async def feed(
    page: PageQuery,
    service: PostServiceDep,
    scope: Annotated[FeedScope, Query()] = FeedScope.EVERYONE,
):
    """Newest first. Keep `nextCursor` for "load more"; pull-to-refresh starts again without a cursor."""
    return await service.feed(scope == FeedScope.FOLLOWING, page.cursor, page.limit)


@router.get("/hashtags/{tag}/posts", response_model=Page[PostResponse])
async def hashtag_posts(tag: str, page: PageQuery, service: PostServiceDep):
    """`Android`, `android` and `%23android` (#android) are the same tag."""
    return await service.hashtag(tag, page.cursor, page.limit)
