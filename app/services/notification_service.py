"""
NotificationService: the Activity screen (Phase 5).

    list            newest-updated first (a group that just got a new like
                    moves to the top), keyset-paged on (updated_at, id)
    unread_count    the badge
    mark_read       one notification (idempotent); reading a group CLOSES it:
                    the next like starts a new group and a new push
    read_all        everything up to what the user has seen

A page is built in a constant number of queries: the notifications, their
newest 3 visible actors (one window-function query), and the posts and
comments they point to.

WHAT IS HIDDEN AT READ TIME: notifications about a deleted post or comment,
and actors who are now blocked (either way) or disabled. If nobody visible
is left in a group, the whole notification is hidden.
"""

import uuid
from datetime import UTC

from sqlalchemy import func, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.core.cursor import Cursor
from app.core.storage import public_url
from app.domain.push_texts import snippet
from app.models import Comment, Notification, NotificationActor, Post, User
from app.repositories.graph_repository import not_blocked_either_way
from app.schemas import Page
from app.schemas.notification import NotificationComment, NotificationPost, NotificationResponse
from app.schemas.post import PostAuthor

ACTORS_SHOWN = 3


class NotificationService:
    def __init__(self, db: AsyncSession, viewer: User):
        self.db = db
        self.viewer = viewer

    async def list(self, cursor: Cursor | None, limit: int) -> Page[NotificationResponse]:
        statement = select(Notification).where(Notification.recipient_id == self.viewer.id)
        if cursor is not None:
            statement = statement.where(
                tuple_(Notification.updated_at, Notification.id) < tuple_(cursor.created_at, cursor.id)
            )
        statement = statement.order_by(Notification.updated_at.desc(), Notification.id.desc()).limit(limit + 1)
        rows = list(await self.db.scalars(statement))

        next_cursor = None
        if len(rows) > limit:
            rows = rows[:limit]
            # The cursor follows what the app SAW (even if some rows are hidden below).
            next_cursor = Cursor(created_at=rows[-1].updated_at, id=rows[-1].id).encode()

        notification_ids = []
        post_ids = set()
        comment_ids = set()
        for row in rows:
            notification_ids.append(row.id)
            if row.post_id is not None:
                post_ids.add(row.post_id)
            if row.comment_id is not None:
                comment_ids.add(row.comment_id)
        actors = await self._newest_actors(notification_ids)
        posts = await self._posts(post_ids)
        comments = await self._comments(comment_ids)

        items = []
        for row in rows:
            if row.post_id is not None and row.post_id not in posts:
                continue  # the post was deleted (or its author is hidden from me)
            if row.comment_id is not None and row.comment_id not in comments:
                continue
            shown = actors.get(row.id, [])
            if not shown:
                continue  # everyone in the group is now blocked or disabled
            items.append(
                NotificationResponse(
                    id=row.id,
                    kind=row.kind,
                    actors=shown,
                    actor_count=row.actor_count,
                    post=posts.get(row.post_id),
                    comment=comments.get(row.comment_id),
                    created_at=row.created_at,
                    updated_at=row.updated_at,
                    is_read=row.read_at is not None,
                )
            )
        return Page[NotificationResponse](items=items, next_cursor=next_cursor)

    async def _newest_actors(self, notification_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[PostAuthor]]:
        """
        The 3 newest visible actors of EVERY group on the page, in one query:

            SELECT * FROM (
              SELECT na.notification_id, u.*, row_number() OVER (
                       PARTITION BY na.notification_id ORDER BY na.created_at DESC) AS position
              FROM notification_actors na JOIN users u ON ...
              WHERE na.notification_id IN (...) AND <visible>
            ) WHERE position <= 3

        A WINDOW FUNCTION numbers the rows inside each group without collapsing
        them (GROUP BY would). Kotlin: groupBy { it.notificationId }.mapValues { it.value.take(3) },
        done by the database.
        """
        if not notification_ids:
            return {}
        position = (
            func.row_number()
            .over(partition_by=NotificationActor.notification_id, order_by=NotificationActor.created_at.desc())
            .label("position")
        )
        ranked = (
            select(
                NotificationActor.notification_id,
                User.id,
                User.name,
                User.handle,
                User.external_avatar_url,
                User.avatar_key,
                position,
            )
            .join(User, User.id == NotificationActor.actor_id)
            .where(
                NotificationActor.notification_id.in_(notification_ids),
                User.disabled_at.is_(None),
                not_blocked_either_way(self.viewer.id, User.id),
            )
            .subquery()
        )
        statement = (
            select(
                ranked.c.notification_id,
                ranked.c.id,
                ranked.c.name,
                ranked.c.handle,
                ranked.c.external_avatar_url,  # labelled by the Python attribute, not the column name
                ranked.c.avatar_key,
            )
            .where(ranked.c.position <= ACTORS_SHOWN)
            .order_by(ranked.c.notification_id, ranked.c.position)
        )
        result: dict[uuid.UUID, list[PostAuthor]] = {}
        for notification_id, user_id, name, handle, external_avatar, avatar_key in await self.db.execute(statement):
            avatar = public_url(avatar_key) if avatar_key is not None else external_avatar
            result.setdefault(notification_id, []).append(
                PostAuthor(id=user_id, name=name, handle=handle, avatar_url=avatar)
            )
        return result

    async def _posts(self, post_ids: set[uuid.UUID]) -> dict[uuid.UUID, NotificationPost]:
        if not post_ids:
            return {}
        statement = (
            select(Post.id, Post.content, Post.image_url, Post.thumb_key)
            .join(User, User.id == Post.author_id)
            .where(Post.id.in_(post_ids), Post.deleted_at.is_(None), User.disabled_at.is_(None))
        )
        posts = {}
        for post_id, content, image_url, thumb_key in await self.db.execute(statement):
            # An uploaded image: its small variant (a notification row shows a thumbnail).
            image = public_url(thumb_key) if thumb_key is not None else image_url
            posts[post_id] = NotificationPost(id=post_id, snippet=snippet(content), image_url=image)
        return posts

    async def _comments(self, comment_ids: set[uuid.UUID]) -> dict[uuid.UUID, NotificationComment]:
        if not comment_ids:
            return {}
        statement = select(Comment.id, Comment.text).where(Comment.id.in_(comment_ids), Comment.deleted_at.is_(None))
        comments = {}
        for comment_id, text_value in await self.db.execute(statement):
            comments[comment_id] = NotificationComment(id=comment_id, snippet=snippet(text_value))
        return comments

    async def unread_count(self) -> int:
        statement = (
            select(func.count())
            .select_from(Notification)
            .where(Notification.recipient_id == self.viewer.id, Notification.read_at.is_(None))
        )
        return await self.db.scalar(statement)

    async def mark_read(self, notification_id: uuid.UUID) -> None:
        """Only your own; already read or not yours: nothing happens (204 either way)."""
        await self.db.execute(
            update(Notification)
            .where(
                Notification.id == notification_id,
                Notification.recipient_id == self.viewer.id,
                Notification.read_at.is_(None),
            )
            .values(read_at=clock.utc_now())
        )
        await self.db.commit()

    async def read_all(self, up_to) -> int:
        statement = update(Notification).where(
            Notification.recipient_id == self.viewer.id, Notification.read_at.is_(None)
        )
        if up_to is not None:
            if up_to.tzinfo is None:
                up_to = up_to.replace(tzinfo=UTC)
            statement = statement.where(Notification.updated_at <= up_to)
        result = await self.db.execute(statement.values(read_at=clock.utc_now()))
        await self.db.commit()
        return result.rowcount
