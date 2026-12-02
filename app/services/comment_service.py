"""
CommentService: a post's comments (Phase 3).

    list(post)      oldest first (a conversation reads top to bottom), cursor forward
    add(post, ...)  201; a retried clientId returns the first comment (200)
    delete(id)      soft delete by the COMMENT's author OR the POST's author
                    (you moderate the conversation under your own post)

The fake APIs only deleted comments on the phone; now the server decides,
and `canDelete` in every comment tells the app whether to show "Delete".

comment_count on the post changes in the same transaction as the comment,
with the post row locked first (like a like).
"""

import uuid

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock, content_limits
from app.core.cursor import Cursor
from app.core.db_errors import violated_constraint
from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError
from app.domain.text_entities import find_mentions
from app.models import ActivityKind, Comment, User
from app.repositories import CommentRow, PostRepository
from app.schemas import CommentCreate, CommentResponse, Page
from app.services.activity_log import ActivityLog
from app.services.post_service import POST_NOT_FOUND_MESSAGE, PostService, author_of, mentions_from

COMMENT_NOT_FOUND_MESSAGE = "Comment not found."


class CommentService:
    def __init__(self, db: AsyncSession, viewer: User):
        self.db = db
        self.viewer = viewer
        self.posts = PostRepository(db)
        self.post_service = PostService(db, viewer)

    async def _responses(self, rows: list[CommentRow], post_author_id: uuid.UUID) -> list[CommentResponse]:
        """All comments of a page plus their mentions in ONE extra query."""
        ids = []
        for row in rows:
            ids.append(row.comment.id)
        mentions = await self.posts.mentions_for_comments(ids)
        responses = []
        for row in rows:
            is_mine = row.comment.author_id == self.viewer.id
            responses.append(
                CommentResponse(
                    id=row.comment.id,
                    post_id=row.comment.post_id,
                    author=author_of(row.author),
                    text=row.comment.text,
                    created_at=row.comment.created_at,
                    is_mine=is_mine,
                    can_delete=is_mine or post_author_id == self.viewer.id,
                    mentions=mentions_from(mentions.get(row.comment.id, [])),
                )
            )
        return responses

    async def list(self, post_id: uuid.UUID, cursor: Cursor | None, limit: int) -> Page[CommentResponse]:
        post, _ = await self.post_service.visible_post(post_id)
        rows = await self.posts.comments_page(post_id, self.viewer.id, cursor, limit)
        next_cursor = None
        if len(rows) > limit:
            rows = rows[:limit]
            last = rows[-1].comment
            next_cursor = Cursor(created_at=last.created_at, id=last.id).encode()
        return Page[CommentResponse](items=await self._responses(rows, post.author_id), next_cursor=next_cursor)

    async def add(self, post_id: uuid.UUID, data: CommentCreate) -> tuple[CommentResponse, bool]:
        post, _ = await self.post_service.visible_post(post_id)
        post_author_id = post.author_id

        if data.client_id is not None:
            existing = await self.posts.find_comment_by_client_id(self.viewer.id, data.client_id)
            if existing is not None:
                return await self._replayed(existing, post_author_id), False
        await content_limits.check("comment", self.viewer.id)  # Phase 8

        locked = await self.posts.lock_post(post_id)
        if locked is None or locked.is_deleted:  # deleted while we waited for the lock
            await self.db.rollback()
            raise NotFoundError(POST_NOT_FOUND_MESSAGE)

        comment = Comment(post_id=post_id, author_id=self.viewer.id, text=data.text, client_id=data.client_id)
        try:
            async with self.db.begin_nested():
                self.db.add(comment)
                await self.db.flush()
        except IntegrityError as error:
            if violated_constraint(error) != "uq_comments_author_client_id":
                raise
            # The savepoint undid the INSERT; no full rollback (see PostService.create).
            existing = await self.posts.find_comment_by_client_id(self.viewer.id, data.client_id)
            return await self._replayed(existing, post_author_id), False

        await self.db.refresh(comment)
        mentioned = await self.posts.users_by_handles(find_mentions(data.text))
        await self.posts.save_comment_mentions(comment, mentioned)
        await self.posts.change_comment_count(post_id, +1)
        # Phase 5: tell the post's author, and the people mentioned (same transaction).
        activities = ActivityLog(self.db)
        activities.add(ActivityKind.COMMENT, actor_id=self.viewer.id, post_id=post_id, comment_id=comment.id)
        if mentioned:
            activities.add(ActivityKind.MENTION, actor_id=self.viewer.id, post_id=post_id, comment_id=comment.id)
        await self.db.commit()
        await activities.announce()
        responses = await self._responses([CommentRow(comment=comment, author=self.viewer)], post_author_id)
        return responses[0], True

    async def _replayed(self, existing: Comment, post_author_id: uuid.UUID) -> CommentResponse:
        if existing.is_deleted:
            raise ConflictError("A comment with this clientId was created and then deleted.")
        responses = await self._responses([CommentRow(comment=existing, author=self.viewer)], post_author_id)
        return responses[0]

    async def delete(self, comment_id: uuid.UUID) -> None:
        """
        Allowed for the comment's author and the post's author; others get 403
        (if they can see the post) or 404. Already deleted: quiet 204 (retries).
        """
        comment = await self.posts.get_comment(comment_id)
        if comment is None:
            raise NotFoundError(COMMENT_NOT_FOUND_MESSAGE)
        post_id = comment.post_id
        post, _ = await self.post_service.visible_post(post_id)
        if self.viewer.id not in (comment.author_id, post.author_id):
            raise ForbiddenError("You can delete your own comments, or comments on your own posts.")
        if comment.is_deleted:
            return

        await self.posts.lock_post(post_id)  # the post row first: comment_count changes
        comment = await self.posts.get_comment(comment_id)  # re-read under the lock
        if comment.is_deleted:  # someone (the other allowed person) deleted it meanwhile
            await self.db.rollback()
            return
        comment.deleted_at = clock.utc_now()
        await self.posts.change_comment_count(post_id, -1)
        await self.db.commit()
