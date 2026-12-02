"""
GraphService: follow, unfollow, block, mute, the lists, and suggestions (Phase 2).

THE SHAPE OF EVERY WRITE HERE

    1. lock both people's rows, in id order      (no deadlocks: graph_repository.py)
    2. check the rules AFTER locking             (a block that committed a moment ago is seen)
    3. change the pair table                     (INSERT ... ON CONFLICT DO NOTHING / DELETE ... RETURNING)
    4. change the counters ONLY if step 3 did something
    5. commit: row and counters together, or neither

Why check AFTER locking: "Sara follows Omar" and "Omar blocks Sara" at the same
moment. If the follow checked for a block before waiting for the lock, it
could see "no block", wait while Omar's block commits (which deletes follows),
then insert its follow: Sara would follow someone who blocked her. Locking
first puts the two in a line, so the second one sees what the first did.

FOLLOW / UNFOLLOW RETURN THE UPDATED PROFILE: the app gets the new button
state AND the new follower count in one response, instead of guessing
("+1" locally) or making a second request.
"""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import content_limits, queue
from app.core.config import settings
from app.core.cursor import Cursor, DEFAULT_PAGE_SIZE
from app.core.exceptions import BlockedError, BusinessRuleError, NotFoundError
from app.models import ActivityKind, User
from app.repositories import Flags, GraphRepository, ListedUser
from app.schemas import Page, ProfileResponse, SuggestedUser, UserSummary
from app.services.activity_log import ActivityLog
from app.services.profile_service import USER_NOT_FOUND_MESSAGE, ProfileService, build_summary


async def enqueue_feed_job(function: str, first_id: uuid.UUID, second_id: uuid.UUID) -> None:
    """
    A unique job id per call (follow, unfollow, follow again within the hour
    must each run: arq would IGNORE a repeated id it still remembers).
    """
    if settings.feed_strategy != "hybrid":
        return  # no timelines to maintain
    await queue.enqueue(function, str(first_id), str(second_id), job_id=f"{function}:{first_id}:{second_id}:{uuid.uuid4()}")


class GraphService:
    def __init__(self, db: AsyncSession, viewer: User):
        self.db = db
        self.viewer = viewer
        self.graph = GraphRepository(db)
        self.profiles = ProfileService(db, viewer)

    # --------------------------------------------------------------- follow

    async def follow(self, target_id: uuid.UUID, notify_posts: bool | None) -> ProfileResponse:
        """
        PUT: idempotent. Following someone you already follow changes nothing,
        except the 🔔 if `notifyPosts` was sent.
        """
        if target_id == self.viewer.id:
            raise BusinessRuleError("You can't follow yourself.")
        target = await self.profiles.visible_user(target_id)
        # Phase 8: every follow request counts (also a repeated PUT): follow /
        # unfollow churn is exactly the spam this limit is for.
        await content_limits.check("follow", self.viewer.id)

        await self.graph.lock_users(self.viewer.id, target.id)
        # Re-check the blocks now that we hold the locks (see the docstring).
        if await self.graph.has_blocked(target.id, self.viewer.id):
            await self.db.rollback()
            raise NotFoundError(USER_NOT_FOUND_MESSAGE)  # the same 404 as a missing user
        if await self.graph.has_blocked(self.viewer.id, target.id):
            # Read the handle BEFORE rolling back: rollback() expires every
            # loaded object (even with expire_on_commit=False), and touching
            # target.handle afterwards would need a hidden reload, which
            # async SQLAlchemy can't do (MissingGreenlet; a test found it).
            handle = target.handle
            await self.db.rollback()
            raise BlockedError(f"You blocked @{handle}. Unblock them to follow.")

        wanted_bell = True if notify_posts is None else notify_posts
        created = await self.graph.insert_follow(self.viewer.id, target.id, wanted_bell)
        activities = ActivityLog(self.db)
        if created:
            await self.graph.change_following_count(self.viewer.id, +1)
            await self.graph.change_followers_count(target.id, +1)
            # Phase 5: "Sara started following you", in the same transaction as the follow.
            activities.add(ActivityKind.FOLLOW, actor_id=self.viewer.id, target_user_id=target.id)
        elif notify_posts is not None:
            await self.graph.set_notify_posts(self.viewer.id, target.id, notify_posts)
        await self.db.commit()
        await activities.announce()
        if created:
            # Phase 4: copy their recent posts into my timeline (best effort, after the commit).
            await enqueue_feed_job("backfill_follow", self.viewer.id, target.id)
        return await self._fresh_profile(target)

    async def unfollow(self, target_id: uuid.UUID) -> ProfileResponse:
        """DELETE: idempotent. Not following them already = nothing changes."""
        target = await self.profiles.visible_user(target_id)
        await self.graph.lock_users(self.viewer.id, target.id)
        removed = await self._remove_follow(self.viewer.id, target.id)
        await self.db.commit()
        if removed:
            # Phase 4: reads already ignore their rows; this only frees the space.
            await enqueue_feed_job("prune_author", self.viewer.id, target.id)
        return await self._fresh_profile(target)

    async def _remove_follow(self, follower_id: uuid.UUID, followee_id: uuid.UUID) -> bool:
        """Delete one follow and, only if a row really went, its two counters. Caller holds the locks."""
        if await self.graph.delete_follow(follower_id, followee_id):
            await self.graph.change_following_count(follower_id, -1)
            await self.graph.change_followers_count(followee_id, -1)
            return True
        return False

    async def _fresh_profile(self, target: User) -> ProfileResponse:
        """
        Reload the counters: the UPDATEs ran in SQL, so the User object in
        memory still holds the OLD numbers. refresh() reads the row again.
        """
        await self.db.refresh(target)
        return await self.profiles.profile_of(target)

    # --------------------------------------------------------- block & mute

    async def block(self, target_id: uuid.UUID) -> None:
        """
        Blocking removes the follows in BOTH directions (with their counters):
        after a block neither of you follows the other, and neither can follow
        again until it's lifted. Idempotent.
        """
        if target_id == self.viewer.id:
            raise BusinessRuleError("You can't block yourself.")
        # Not visible_user(): if they blocked you first you may still block them back.
        if await self.profiles.users.get_by_id(target_id) is None:
            raise NotFoundError(USER_NOT_FOUND_MESSAGE)
        await self.graph.lock_users(self.viewer.id, target_id)
        await self.graph.insert_block(self.viewer.id, target_id)
        i_followed = await self._remove_follow(self.viewer.id, target_id)
        they_followed = await self._remove_follow(target_id, self.viewer.id)
        await self.db.commit()
        if i_followed:
            await enqueue_feed_job("prune_author", self.viewer.id, target_id)
        if they_followed:
            await enqueue_feed_job("prune_author", target_id, self.viewer.id)

    async def unblock(self, target_id: uuid.UUID) -> None:
        """Lifting a block does NOT restore the follows it removed (as on Instagram and X)."""
        await self.graph.delete_block(self.viewer.id, target_id)
        await self.db.commit()

    async def mute(self, target_id: uuid.UUID) -> None:
        """Silent: they keep following you and can still see everything. Idempotent."""
        if target_id == self.viewer.id:
            raise BusinessRuleError("You can't mute yourself.")
        await self.profiles.visible_user(target_id)
        await self.graph.insert_mute(self.viewer.id, target_id)
        await self.db.commit()

    async def unmute(self, target_id: uuid.UUID) -> None:
        await self.graph.delete_mute(self.viewer.id, target_id)
        await self.db.commit()

    # ---------------------------------------------------------------- lists

    async def followers(self, user_id: uuid.UUID, cursor: Cursor | None, limit: int) -> Page[UserSummary]:
        await self.profiles.visible_user(user_id)
        rows = await self.graph.followers_page(user_id, self.viewer.id, cursor, limit)
        return await self._page(rows, limit)

    async def following(self, user_id: uuid.UUID, cursor: Cursor | None, limit: int) -> Page[UserSummary]:
        await self.profiles.visible_user(user_id)
        rows = await self.graph.following_page(user_id, self.viewer.id, cursor, limit)
        return await self._page(rows, limit)

    async def my_blocks(self, cursor: Cursor | None, limit: int) -> Page[UserSummary]:
        return await self._page(await self.graph.blocked_page(self.viewer.id, cursor, limit), limit)

    async def my_mutes(self, cursor: Cursor | None, limit: int) -> Page[UserSummary]:
        return await self._page(await self.graph.muted_page(self.viewer.id, cursor, limit), limit)

    async def _page(self, rows: list[ListedUser], limit: int) -> Page[UserSummary]:
        """
        The repository fetched limit + 1 rows. If the extra one came back,
        there IS a next page, and its cursor is the LAST row we return (not
        the extra one: the next page starts after what the user has seen).
        """
        next_cursor = None
        if len(rows) > limit:
            rows = rows[:limit]
            last = rows[-1]
            next_cursor = Cursor(created_at=last.created_at, id=last.user.id).encode()
        users = []
        for row in rows:
            users.append(row.user)
        return Page[UserSummary](items=await self.profiles.summaries_of(users), next_cursor=next_cursor)

    # ----------------------------------------------------------- suggestions

    async def suggestions(self, limit: int = DEFAULT_PAGE_SIZE) -> list[SuggestedUser]:
        """Friends of friends first; popular accounts fill the rest (a new account follows nobody)."""
        found = await self.graph.suggestions(self.viewer.id, limit)
        users = []
        for suggestion in found:
            users.append(suggestion.user)
        if len(found) < limit:
            already = set()
            for user in users:
                already.add(user.id)
            for user in await self.graph.popular_users(self.viewer.id, already, limit - len(found)):
                users.append(user)

        ids = []
        for user in users:
            ids.append(user.id)
        flags = await self.graph.relationship_flags(self.viewer.id, ids)
        results = []
        for index, user in enumerate(users):
            summary = build_summary(user, self.viewer.id, flags.get(user.id, Flags()))
            mutual_count = 0
            followed_by: list[str] = []
            if index < len(found):
                mutual_count = found[index].mutual_count
                followed_by = found[index].followed_by
            results.append(SuggestedUser(**summary.model_dump(), mutual_count=mutual_count, followed_by=followed_by))
        return results
