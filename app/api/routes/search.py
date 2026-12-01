"""
Search (under /api/v1). Phase 5.

    GET /search/people?q=&limit=            names and @handles, typos forgiven (pg_trgm)
    GET /search/posts?q=&cursor=&limit=     words in posts, newest first (full text)
    GET /search/hashtags?q=&limit=          "#and" -> android (12 posts), android_dev (3)

Three endpoints rather than one /search?type=...: each returns a different
shape, and a typed endpoint per shape is simpler for Retrofit / URLSession
than one response that changes with a parameter. Recent searches stay on
the phone (they're private and need no server).
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.api.deps import CurrentUser, DbSession, PageQuery
from app.schemas import Page, PostResponse, UserSummary
from app.schemas.search import HashtagResult
from app.services.search_service import SearchService

router = APIRouter(prefix="/search", tags=["Search"])

SearchText = Annotated[str, Query(min_length=1, max_length=100, description="What the person typed.")]
TopLimit = Annotated[int, Query(ge=1, le=50)]


async def get_search_service(db: DbSession, user: CurrentUser) -> SearchService:
    return SearchService(db, user)


SearchServiceDep = Annotated[SearchService, Depends(get_search_service)]


@router.get("/people", response_model=list[UserSummary])
async def search_people(q: SearchText, service: SearchServiceDep, limit: TopLimit = 20):
    """The best matches first (no paging: nobody scrolls to result 300 of a name search)."""
    return await service.people(q, limit)


@router.get("/posts", response_model=Page[PostResponse])
async def search_posts(q: SearchText, page: PageQuery, service: SearchServiceDep):
    """Every word must appear; the last one may be unfinished ("offline cac" finds "offline cache")."""
    return await service.posts(q, page.cursor, page.limit)


@router.get("/hashtags", response_model=list[HashtagResult])
async def search_hashtags(q: SearchText, service: SearchServiceDep, limit: TopLimit = 20):
    """Tags starting with `q` (with or without '#'), the most used first."""
    results = []
    for tag, count in await service.hashtags(q, limit):
        results.append(HashtagResult(tag=tag, post_count=count))
    return results
