"""
Posts, likes, bookmarks and comments (under /api/v1). Phase 3.

    POST   /posts                      create (201; 200 = a retry with the same clientId)
    GET    /posts/{postId}             one post with YOUR flags
    DELETE /posts/{postId}             delete your own post (soft)
    PUT    /posts/{postId}/like        like     (idempotent) -> the updated post
    DELETE /posts/{postId}/like        unlike   (idempotent) -> the updated post
    GET    /posts/{postId}/likes       who liked it (?cursor=&limit=)
    PUT    /posts/{postId}/bookmark    save     (private)    -> the updated post
    DELETE /posts/{postId}/bookmark    unsave
    GET    /posts/{postId}/comments    oldest first (?cursor=&limit=)
    POST   /posts/{postId}/comments    add (201; 200 = a retry with the same clientId)
    DELETE /comments/{commentId}       yours, or any on your post

Like and bookmark are PUT/DELETE, never a toggle: a retried toggle undoes
itself (the Android fake's likePost toggled).
"""

import uuid

from fastapi import APIRouter, Response, status

from app.api.deps import CommentServiceDep, PageQuery, PostServiceDep
from app.schemas import CommentCreate, CommentResponse, Page, PostCreate, PostResponse, UserSummary

router = APIRouter(tags=["Posts"])


@router.post("/posts", response_model=PostResponse, status_code=status.HTTP_201_CREATED)
async def create_post(body: PostCreate, response: Response, service: PostServiceDep):
    """
    `content`: 1-280 characters (Unicode code points), trimmed. `@handles` of
    real people come back in `mentions`; `#tags` become searchable.
    Send a fresh `clientId` (UUID) per post: a retry returns **200** with the
    first post instead of posting twice.
    """
    post, created = await service.create(body)
    if not created:
        response.status_code = status.HTTP_200_OK
    return post


@router.get("/posts/{post_id}", response_model=PostResponse)
async def read_post(post_id: uuid.UUID, service: PostServiceDep):
    """**404** missing, deleted, or between you and someone blocked."""
    return await service.response_for(post_id)


@router.delete("/posts/{post_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_post(post_id: uuid.UUID, service: PostServiceDep):
    """Your own posts only (**403** otherwise). Deleting it again: 204."""
    await service.delete(post_id)


@router.put("/posts/{post_id}/like", response_model=PostResponse)
async def like(post_id: uuid.UUID, service: PostServiceDep):
    return await service.like(post_id)


@router.delete("/posts/{post_id}/like", response_model=PostResponse)
async def unlike(post_id: uuid.UUID, service: PostServiceDep):
    return await service.unlike(post_id)


@router.get("/posts/{post_id}/likes", response_model=Page[UserSummary])
async def likers(post_id: uuid.UUID, page: PageQuery, service: PostServiceDep):
    """Newest like first, with your Follow flags for each person."""
    return await service.likers(post_id, page.cursor, page.limit)


@router.put("/posts/{post_id}/bookmark", response_model=PostResponse)
async def bookmark(post_id: uuid.UUID, service: PostServiceDep):
    """Private: nobody is told, nothing is counted."""
    return await service.bookmark(post_id)


@router.delete("/posts/{post_id}/bookmark", response_model=PostResponse)
async def unbookmark(post_id: uuid.UUID, service: PostServiceDep):
    return await service.unbookmark(post_id)


@router.get("/posts/{post_id}/comments", response_model=Page[CommentResponse])
async def list_comments(post_id: uuid.UUID, page: PageQuery, service: CommentServiceDep):
    """Oldest first. Comments by people you blocked or muted (or who blocked you) are left out."""
    return await service.list(post_id, page.cursor, page.limit)


@router.post("/posts/{post_id}/comments", response_model=CommentResponse, status_code=status.HTTP_201_CREATED)
async def add_comment(post_id: uuid.UUID, body: CommentCreate, response: Response, service: CommentServiceDep):
    """`text`: 1-500 characters. A retry with the same `clientId` returns **200** with the first comment."""
    comment, created = await service.add(post_id, body)
    if not created:
        response.status_code = status.HTTP_200_OK
    return comment


@router.delete("/comments/{comment_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_comment(comment_id: uuid.UUID, service: CommentServiceDep):
    """Your own comment, or any comment on your post (**403** otherwise)."""
    await service.delete(comment_id)
