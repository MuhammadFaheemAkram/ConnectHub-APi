"""
PostService: create, read and delete posts; likes and bookmarks; the feeds;
a person's posts; #hashtag pages (Phase 3).

WRITES THAT CHANGE A COUNTER on the post (like / unlike) follow Phase 2's shape:

    1. lock the post row (FOR NO KEY UPDATE)
    2. check it AFTER locking (not deleted meanwhile)
    3. INSERT ... ON CONFLICT DO NOTHING / DELETE ... RETURNING
    4. change the counter only if step 3 changed a row
    5. commit

Only ONE counter row changes (the post's like_count), so there's no lock
order to get wrong here. A viral post is still a HOT ROW: every like waits
for the previous one's lock. Phase 4 measures that and the alternatives.

LIKE / BOOKMARK RETURN THE UPDATED POST, so the app shows the real new count
(someone else may have liked it a second ago) instead of guessing +1.
"""

import uuid

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.core.cursor import Cursor
from app.core.db_errors import violated_constraint
from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError
from app.domain.text_entities import find_hashtags, find_mentions, normalize_tag
from app.models import Post, User
from app.repositories import ListedUser, PostRepository, PostRow
from app.schemas import Mention, Page, PostAuthor, PostCreate, PostResponse, UserSummary
from app.services.profile_service import ProfileService

POST_NOT_FOUND_MESSAGE = "Post not found."


def author_of(user: User) -> PostAuthor:
    return PostAuthor(id=user.id, name=user.name, handle=user.handle, avatar_url=user.avatar_url)


def mentions_from(pairs: list[tuple[uuid.UUID, str]]) -> list[Mention]:
    mentions = []
    for user_id, handle in pairs:
        mentions.append(Mention(user_id=user_id, handle=handle))
    return mentions


class PostService:
    def __init__(self, db: AsyncSession, viewer: User):
        self.db = db
        self.viewer = viewer
        self.posts = PostRepository(db)
        self.profiles = ProfileService(db, viewer)

    # ------------------------------------------------------------ building

    async def build_responses(self, rows: list[PostRow]) -> list[PostResponse]:
        """
        Cards for a list of posts in TWO extra queries, whatever the count:
        the viewer's likes/bookmarks, and the mentions. (No N+1.)
        """
        ids = []
        for row in rows:
            ids.append(row.post.id)
        flags = await self.posts.post_flags(self.viewer.id, ids)
        mentions = await self.posts.mentions_for_posts(ids)

        responses = []
        for row in rows:
            is_liked, is_bookmarked = flags.get(row.post.id, (False, False))
            responses.append(
                PostResponse(
                    id=row.post.id,
                    author=author_of(row.author),
                    content=row.post.content,
                    image_url=row.post.image_url,
                    created_at=row.post.created_at,
                    like_count=row.post.like_count,
                    comment_count=row.post.comment_count,
                    is_liked=is_liked,
                    is_bookmarked=is_bookmarked,
                    is_mine=row.post.author_id == self.viewer.id,
                    mentions=mentions_from(mentions.get(row.post.id, [])),
                )
            )
        return responses

    async def build_page(self, rows: list[PostRow], limit: int) -> Page[PostResponse]:
        """limit + 1 rows came back? There's a next page; its cursor is the last row we SHOW."""
        next_cursor = None
        if len(rows) > limit:
            rows = rows[:limit]
            last = rows[-1]
            next_cursor = Cursor(created_at=last.sort_time, id=last.post.id).encode()
        return Page[PostResponse](items=await self.build_responses(rows), next_cursor=next_cursor)

    async def response_for(self, post_id: uuid.UUID) -> PostResponse:
        post, author = await self.visible_post(post_id)
        responses = await self.build_responses([PostRow(post=post, author=author, sort_time=post.created_at)])
        return responses[0]

    # ------------------------------------------------------------ visibility

    async def visible_post(self, post_id: uuid.UUID) -> tuple[Post, User]:
        """
        The post and its author, or 404 when: missing, deleted, the author is
        disabled, or the viewer and the author are blocked in EITHER
        direction. (The same answer for all of them: no hints.)
        """
        found = await self.posts.get_with_author(post_id)
        if found is None:
            raise NotFoundError(POST_NOT_FOUND_MESSAGE)
        post, author = found
        if post.is_deleted or not author.is_active:
            raise NotFoundError(POST_NOT_FOUND_MESSAGE)
        if author.id != self.viewer.id and await self.profiles.graph.blocked_either_way(self.viewer.id, author.id):
            raise NotFoundError(POST_NOT_FOUND_MESSAGE)
        return post, author

    # ------------------------------------------------------------ create / delete

    async def create(self, data: PostCreate) -> tuple[PostResponse, bool]:
        """
        Returns (post, created). created=False means "this clientId was
        already used": the FIRST post comes back (200) and nothing new is made.
        """
        if data.client_id is not None:
            existing = await self.posts.find_by_client_id(self.viewer.id, data.client_id)
            if existing is not None:
                return await self._replayed(existing), False

        post = Post(author_id=self.viewer.id, content=data.content, image_url=data.image_url, client_id=data.client_id)
        try:
            # SAVEPOINT: two retries of the same post arriving TOGETHER both
            # pass the check above; the UNIQUE (author_id, client_id) lets one in.
            async with self.db.begin_nested():
                self.db.add(post)
                await self.db.flush()
        except IntegrityError as error:
            if violated_constraint(error) != "uq_posts_author_client_id":
                raise
            # The SAVEPOINT already undid the failed INSERT; the transaction
            # is healthy. NOT db.rollback(): that would also expire
            # self.viewer, and the next `self.viewer.id` would need a hidden
            # reload (MissingGreenlet; a test caught it).
            existing = await self.posts.find_by_client_id(self.viewer.id, data.client_id)
            return await self._replayed(existing), False

        await self.db.refresh(post)  # created_at comes from PostgreSQL (server_default)
        mentioned = await self.posts.users_by_handles(find_mentions(data.content))
        await self.posts.save_post_entities(post, mentioned, find_hashtags(data.content))
        await self.posts.change_posts_count(self.viewer.id, +1)
        await self.db.commit()
        return await self.response_for(post.id), True

    async def _replayed(self, existing: Post) -> PostResponse:
        if existing.is_deleted:
            raise ConflictError("A post with this clientId was created and then deleted.")
        return await self.response_for(existing.id)

    async def delete(self, post_id: uuid.UUID) -> None:
        """
        Soft delete, by the author only. Deleting an already-deleted post of
        yours is a quiet success (204): the app may retry.
        """
        post = await self.posts.lock_post(post_id)
        if post is None:
            raise NotFoundError(POST_NOT_FOUND_MESSAGE)
        # Read what we need BEFORE any rollback (rollback expires the object: Phase 2's lesson).
        is_mine = post.author_id == self.viewer.id
        already_deleted = post.is_deleted
        if not is_mine:
            # No rollback here: we only read before raising, and the request's
            # session rolls back (and releases the lock) when it closes.
            if already_deleted:
                raise NotFoundError(POST_NOT_FOUND_MESSAGE)
            await self.visible_post(post_id)  # 404 if they can't even see it...
            raise ForbiddenError("You can only delete your own posts.")  # ...403 if they can
        if already_deleted:
            await self.db.rollback()
            return
        post.deleted_at = clock.utc_now()
        await self.posts.change_posts_count(self.viewer.id, -1)
        await self.db.commit()

    # ------------------------------------------------------------ likes & bookmarks

    async def like(self, post_id: uuid.UUID) -> PostResponse:
        await self.visible_post(post_id)
        post = await self._lock_alive(post_id)
        if await self.posts.insert_like(post.id, self.viewer.id):
            await self.posts.change_like_count(post.id, +1)
        await self.db.commit()
        return await self.response_for(post_id)

    async def unlike(self, post_id: uuid.UUID) -> PostResponse:
        await self.visible_post(post_id)
        post = await self._lock_alive(post_id)
        if await self.posts.delete_like(post.id, self.viewer.id):
            await self.posts.change_like_count(post.id, -1)
        await self.db.commit()
        return await self.response_for(post_id)

    async def _lock_alive(self, post_id: uuid.UUID) -> Post:
        """Lock, then check: a delete that committed while we waited for the lock is seen here."""
        post = await self.posts.lock_post(post_id)
        if post is None or post.is_deleted:
            await self.db.rollback()
            raise NotFoundError(POST_NOT_FOUND_MESSAGE)
        return post

    async def bookmark(self, post_id: uuid.UUID) -> PostResponse:
        """Private (nobody is told, no counter). Idempotent."""
        await self.visible_post(post_id)
        await self.posts.insert_bookmark(post_id, self.viewer.id)
        await self.db.commit()
        return await self.response_for(post_id)

    async def unbookmark(self, post_id: uuid.UUID) -> PostResponse:
        await self.visible_post(post_id)
        await self.posts.delete_bookmark(post_id, self.viewer.id)
        await self.db.commit()
        return await self.response_for(post_id)

    # ------------------------------------------------------------ lists

    async def feed(self, following_only: bool, cursor: Cursor | None, limit: int) -> Page[PostResponse]:
        return await self.build_page(await self.posts.feed_page(self.viewer.id, following_only, cursor, limit), limit)

    async def posts_by(self, user_id: uuid.UUID, cursor: Cursor | None, limit: int) -> Page[PostResponse]:
        await self.profiles.visible_user(user_id)
        return await self.build_page(await self.posts.author_posts_page(user_id, self.viewer.id, cursor, limit), limit)

    async def hashtag(self, tag: str, cursor: Cursor | None, limit: int) -> Page[PostResponse]:
        rows = await self.posts.hashtag_page(normalize_tag(tag), self.viewer.id, cursor, limit)
        return await self.build_page(rows, limit)

    async def my_bookmarks(self, cursor: Cursor | None, limit: int) -> Page[PostResponse]:
        return await self.build_page(await self.posts.bookmarks_page(self.viewer.id, cursor, limit), limit)

    async def likers(self, post_id: uuid.UUID, cursor: Cursor | None, limit: int) -> Page[UserSummary]:
        await self.visible_post(post_id)
        rows: list[ListedUser] = await self.posts.likers_page(post_id, self.viewer.id, cursor, limit)
        next_cursor = None
        if len(rows) > limit:
            rows = rows[:limit]
            next_cursor = Cursor(created_at=rows[-1].created_at, id=rows[-1].user.id).encode()
        users = []
        for row in rows:
            users.append(row.user)
        return Page[UserSummary](items=await self.profiles.summaries_of(users), next_cursor=next_cursor)
