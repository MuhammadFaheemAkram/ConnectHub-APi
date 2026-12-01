"""
PostRepository: every query about posts, likes, bookmarks, comments, mentions
and hashtags (Phase 3).

WHO MAY SEE A POST (visible_posts_condition): the same rule in every query
    the post isn't deleted
    the author's account isn't disabled
    no block between the viewer and the author, in either direction
Feeds also leave out authors the viewer MUTED. Opening a muted person's post
or profile directly still works: muting only quiets your feed.

A PAGE OF POSTS IN A CONSTANT NUMBER OF QUERIES
    1. the posts, WITH their authors (one JOIN)          feed_page, author_posts_page, ...
    2. the viewer's likes and bookmarks for all of them  post_flags        (one query)
    3. their mentions, for all of them                   mentions_for_posts (one query)
3 queries for 5 posts or 50 (tests/test_feed.py counts them).
"""

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, delete, exists, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement

from app.core.cursor import Cursor
from app.models import (
    Bookmark,
    Comment,
    CommentMention,
    Follow,
    Mute,
    Post,
    PostHashtag,
    PostLike,
    PostMention,
    User,
)
from app.repositories.graph_repository import ListedUser, not_blocked_either_way


@dataclass(frozen=True)
class PostRow:
    """A post and its author (loaded together), plus the sort key of its list (for the cursor)."""

    post: Post
    author: User
    sort_time: datetime


@dataclass(frozen=True)
class CommentRow:
    comment: Comment
    author: User


def visible_posts_condition(viewer_id: uuid.UUID) -> ColumnElement[bool]:
    """WHERE ... for "the viewer may see this post" (expects posts JOIN users AS the author)."""
    return and_(
        Post.deleted_at.is_(None),
        User.disabled_at.is_(None),
        not_blocked_either_way(viewer_id, Post.author_id),
    )


def not_muted(viewer_id: uuid.UUID, author_column) -> ColumnElement[bool]:
    return ~exists().where(Mute.muter_id == viewer_id, Mute.muted_id == author_column)


def newer_first_page(statement, created_column, id_column, cursor: Cursor | None, limit: int):
    """ORDER BY created DESC, id DESC + the keyset condition + LIMIT n + 1 (see app/core/cursor.py)."""
    if cursor is not None:
        statement = statement.where(tuple_(created_column, id_column) < tuple_(cursor.created_at, cursor.id))
    return statement.order_by(created_column.desc(), id_column.desc()).limit(limit + 1)


class PostRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    # ----------------------------------------------------------- one post

    async def get_with_author(self, post_id: uuid.UUID) -> tuple[Post, User] | None:
        statement = select(Post, User).join(User, User.id == Post.author_id).where(Post.id == post_id)
        row = (await self.db.execute(statement)).first()
        if row is None:
            return None
        return row[0], row[1]

    async def lock_post(self, post_id: uuid.UUID) -> Post | None:
        """
        Lock the post row until commit (FOR NO KEY UPDATE, as in Phase 2) and
        return its CURRENT state (populate_existing). Likes and comments lock
        the post first, then check it isn't deleted: a delete that committed
        while we waited is seen.
        """
        statement = (
            select(Post)
            .where(Post.id == post_id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
        return (await self.db.scalars(statement)).first()

    async def find_by_client_id(self, author_id: uuid.UUID, client_id: uuid.UUID) -> Post | None:
        statement = select(Post).where(Post.author_id == author_id, Post.client_id == client_id)
        return (await self.db.scalars(statement)).first()

    # ----------------------------------------------------------- pages

    async def feed_page(
        self, viewer_id: uuid.UUID, following_only: bool, cursor: Cursor | None, limit: int
    ) -> list[PostRow]:
        """
        everyone:   every visible post, minus muted authors
        following:  only authors I follow, plus my own posts (a home timeline shows what you posted)
        This is "fan-out on READ": the following feed is computed when it's
        asked for. Phase 4 measures it against precomputed timelines.
        """
        statement = (
            select(Post, User)
            .join(User, User.id == Post.author_id)
            .where(visible_posts_condition(viewer_id), not_muted(viewer_id, Post.author_id))
        )
        if following_only:
            followees = select(Follow.followee_id).where(Follow.follower_id == viewer_id)
            statement = statement.where(or_(Post.author_id.in_(followees), Post.author_id == viewer_id))
        statement = newer_first_page(statement, Post.created_at, Post.id, cursor, limit)
        return await self._post_rows(statement)

    async def author_posts_page(
        self, author_id: uuid.UUID, viewer_id: uuid.UUID, cursor: Cursor | None, limit: int
    ) -> list[PostRow]:
        """One person's posts, newest first (their profile). Uses ix_posts_author_feed."""
        statement = (
            select(Post, User)
            .join(User, User.id == Post.author_id)
            .where(Post.author_id == author_id, visible_posts_condition(viewer_id))
        )
        statement = newer_first_page(statement, Post.created_at, Post.id, cursor, limit)
        return await self._post_rows(statement)

    async def hashtag_page(self, tag: str, viewer_id: uuid.UUID, cursor: Cursor | None, limit: int) -> list[PostRow]:
        """Newest visible posts with #tag (ix_post_hashtags_page gives them in order)."""
        statement = (
            select(Post, User)
            .join(PostHashtag, PostHashtag.post_id == Post.id)
            .join(User, User.id == Post.author_id)
            .where(PostHashtag.tag == tag, visible_posts_condition(viewer_id))
        )
        statement = newer_first_page(statement, PostHashtag.created_at, PostHashtag.post_id, cursor, limit)
        return await self._post_rows(statement)

    async def bookmarks_page(self, viewer_id: uuid.UUID, cursor: Cursor | None, limit: int) -> list[PostRow]:
        """
        My saved posts, most recently SAVED first (the cursor uses the bookmark's
        time, not the post's). Posts deleted since, or by people I'm now blocked
        with, quietly drop out.
        """
        statement = (
            select(Post, User, Bookmark.created_at)
            .join(Bookmark, Bookmark.post_id == Post.id)
            .join(User, User.id == Post.author_id)
            .where(Bookmark.user_id == viewer_id, visible_posts_condition(viewer_id))
        )
        statement = newer_first_page(statement, Bookmark.created_at, Bookmark.post_id, cursor, limit)
        rows = []
        for post, author, saved_at in await self.db.execute(statement):
            rows.append(PostRow(post=post, author=author, sort_time=saved_at))
        return rows

    async def _post_rows(self, statement) -> list[PostRow]:
        rows = []
        for post, author in await self.db.execute(statement):
            rows.append(PostRow(post=post, author=author, sort_time=post.created_at))
        return rows

    async def likers_page(
        self, post_id: uuid.UUID, viewer_id: uuid.UUID, cursor: Cursor | None, limit: int
    ) -> list[ListedUser]:
        """Who liked a post, newest like first, without blocked or disabled people."""
        statement = (
            select(User, PostLike.created_at)
            .join(PostLike, PostLike.user_id == User.id)
            .where(
                PostLike.post_id == post_id,
                User.disabled_at.is_(None),
                not_blocked_either_way(viewer_id, User.id),
            )
        )
        statement = newer_first_page(statement, PostLike.created_at, PostLike.user_id, cursor, limit)
        rows = []
        for user, created_at in await self.db.execute(statement):
            rows.append(ListedUser(user=user, created_at=created_at))
        return rows

    # ----------------------------------------------------------- batched extras

    async def post_flags(self, viewer_id: uuid.UUID, post_ids: list[uuid.UUID]) -> dict[uuid.UUID, tuple[bool, bool]]:
        """{post id: (liked by me, bookmarked by me)} for many posts in ONE query (two EXISTS per post)."""
        if not post_ids:
            return {}
        liked = exists().where(PostLike.post_id == Post.id, PostLike.user_id == viewer_id)
        saved = exists().where(Bookmark.post_id == Post.id, Bookmark.user_id == viewer_id)
        statement = select(Post.id, liked, saved).where(Post.id.in_(post_ids))
        flags = {}
        for post_id, is_liked, is_bookmarked in await self.db.execute(statement):
            flags[post_id] = (is_liked, is_bookmarked)
        return flags

    async def mentions_for_posts(self, post_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[tuple[uuid.UUID, str]]]:
        """{post id: [(user id, CURRENT handle), ...]} in ONE query. Renamed people link correctly."""
        result: dict[uuid.UUID, list[tuple[uuid.UUID, str]]] = {}
        if not post_ids:
            return result
        statement = (
            select(PostMention.post_id, User.id, User.handle)
            .join(User, User.id == PostMention.user_id)
            .where(PostMention.post_id.in_(post_ids))
            .order_by(User.handle)
        )
        for post_id, user_id, handle in await self.db.execute(statement):
            result.setdefault(post_id, []).append((user_id, handle))
        return result

    async def mentions_for_comments(self, comment_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[tuple[uuid.UUID, str]]]:
        result: dict[uuid.UUID, list[tuple[uuid.UUID, str]]] = {}
        if not comment_ids:
            return result
        statement = (
            select(CommentMention.comment_id, User.id, User.handle)
            .join(User, User.id == CommentMention.user_id)
            .where(CommentMention.comment_id.in_(comment_ids))
            .order_by(User.handle)
        )
        for comment_id, user_id, handle in await self.db.execute(statement):
            result.setdefault(comment_id, []).append((user_id, handle))
        return result

    # ----------------------------------------------------------- writes

    async def users_by_handles(self, handles: list[str]) -> list[User]:
        """The live accounts among these handles (one query). Unknown handles are just text."""
        if not handles:
            return []
        statement = select(User).where(User.handle.in_(handles), User.disabled_at.is_(None))
        return list(await self.db.scalars(statement))

    async def save_post_entities(self, post: Post, mentioned: list[User], tags: list[str]) -> None:
        for user in mentioned:
            self.db.add(PostMention(post_id=post.id, user_id=user.id))
        for tag in tags:
            self.db.add(PostHashtag(post_id=post.id, tag=tag, created_at=post.created_at))
        await self.db.flush()

    async def save_comment_mentions(self, comment: Comment, mentioned: list[User]) -> None:
        for user in mentioned:
            self.db.add(CommentMention(comment_id=comment.id, user_id=user.id))
        await self.db.flush()

    async def change_posts_count(self, user_id: uuid.UUID, delta: int) -> None:
        await self.db.execute(update(User).where(User.id == user_id).values(posts_count=User.posts_count + delta))

    async def change_like_count(self, post_id: uuid.UUID, delta: int) -> None:
        await self.db.execute(update(Post).where(Post.id == post_id).values(like_count=Post.like_count + delta))

    async def change_comment_count(self, post_id: uuid.UUID, delta: int) -> None:
        await self.db.execute(update(Post).where(Post.id == post_id).values(comment_count=Post.comment_count + delta))

    async def insert_like(self, post_id: uuid.UUID, user_id: uuid.UUID) -> bool:
        """True only if this like is NEW (ON CONFLICT DO NOTHING RETURNING): a retried like counts once."""
        statement = (
            insert(PostLike)
            .values(post_id=post_id, user_id=user_id)
            .on_conflict_do_nothing(index_elements=[PostLike.post_id, PostLike.user_id])
            .returning(PostLike.post_id)
        )
        return (await self.db.scalar(statement)) is not None

    async def delete_like(self, post_id: uuid.UUID, user_id: uuid.UUID) -> bool:
        statement = (
            delete(PostLike).where(PostLike.post_id == post_id, PostLike.user_id == user_id).returning(PostLike.post_id)
        )
        return (await self.db.scalar(statement)) is not None

    async def insert_bookmark(self, post_id: uuid.UUID, user_id: uuid.UUID) -> None:
        statement = (
            insert(Bookmark)
            .values(post_id=post_id, user_id=user_id)
            .on_conflict_do_nothing(index_elements=[Bookmark.user_id, Bookmark.post_id])
        )
        await self.db.execute(statement)

    async def delete_bookmark(self, post_id: uuid.UUID, user_id: uuid.UUID) -> None:
        await self.db.execute(delete(Bookmark).where(Bookmark.post_id == post_id, Bookmark.user_id == user_id))

    # ----------------------------------------------------------- comments

    async def comments_page(
        self, post_id: uuid.UUID, viewer_id: uuid.UUID, cursor: Cursor | None, limit: int
    ) -> list[CommentRow]:
        """
        A post's comments, OLDEST first (a conversation reads top to bottom),
        so the keyset goes FORWARD: (created_at, id) > cursor. Comments by
        people blocked with the viewer, or muted by the viewer, are left out.
        """
        statement = (
            select(Comment, User)
            .join(User, User.id == Comment.author_id)
            .where(
                Comment.post_id == post_id,
                Comment.deleted_at.is_(None),
                User.disabled_at.is_(None),
                not_blocked_either_way(viewer_id, Comment.author_id),
                not_muted(viewer_id, Comment.author_id),
            )
            .order_by(Comment.created_at, Comment.id)
            .limit(limit + 1)
        )
        if cursor is not None:
            statement = statement.where(tuple_(Comment.created_at, Comment.id) > tuple_(cursor.created_at, cursor.id))
        rows = []
        for comment, author in await self.db.execute(statement):
            rows.append(CommentRow(comment=comment, author=author))
        return rows

    async def get_comment(self, comment_id: uuid.UUID) -> Comment | None:
        return await self.db.get(Comment, comment_id, populate_existing=True)

    async def find_comment_by_client_id(self, author_id: uuid.UUID, client_id: uuid.UUID) -> Comment | None:
        statement = select(Comment).where(Comment.author_id == author_id, Comment.client_id == client_id)
        return (await self.db.scalars(statement)).first()
