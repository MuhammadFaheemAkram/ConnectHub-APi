"""
ACCOUNT DELETION (Phase 8): the job behind POST /me/deletion.

    delete_account(user_id)     enqueued by the request; also by the sweeper
    sweep_deletions()           cron, every 5 minutes: accounts still DELETING
                                10+ minutes later get a new job (the first one
                                was lost or crashed)

By the time this runs, the account is already invisible everywhere
(disabled_at, app/services/account_service.py). The job removes the data.

WHY NOT JUST "DELETE FROM users WHERE id = X"?
Every table points at users with ON DELETE CASCADE, so one statement WOULD
remove all the rows. But it would leave other people's STORED COUNTERS
wrong, and hold locks for a long time:
  - Maya liked 3,000 posts: 3,000 authors' like_count would still include her;
  - she followed 500 people: their followers_count would still include her;
  - one giant transaction locks every row it touches until the very end.
So the job first undoes her effect on OTHER people's rows, in BATCHES of
DELETION_BATCH_SIZE, each its own short transaction:

    1. her likes        -> lock those posts (id order), delete the likes, like_count - n
    2. her comments     -> lock those posts, delete the comments, comment_count - n (live ones)
    3. her follows      -> lock those people (id order), delete, followers_count - 1
       her followers    -> lock them, delete, following_count - 1
    4. notification groups she is in ("Maya and 3 others") -> actor_count - 1,
       groups left with nobody are deleted
    5. open reports about her            -> resolved: TARGET_DELETED
    6. her uploads in object storage     -> deleted (S3 objects aren't rows: no cascade)
    7. her chats                         -> deleted, both sides (see below)
    8. her posts                         -> deleted, in batches (each cascades its likes,
                                            comments, bookmarks, hashtags, timeline rows)
    9. the user row                      -> the CASCADE removes what's left (settings,
                                            sessions, devices, blocks, mutes, bookmarks,
                                            notifications, media rows): nothing counted

LOCK ORDER: the same as the request paths (the post or user row FIRST,
always in id order), so the job can't deadlock with someone liking or
following at the same moment.

IDEMPOTENT: every step deletes "what is still there", so a crash halfway
just means the next run continues. A safety check refuses to touch an
account that isn't DELETING (never a suspended or active one).

CHATS: a direct chat is deleted for BOTH people. The other person's copy
(already on their phone) stays in the app's cache; the server keeps
nothing of the deleted account. (Instagram instead keeps the chat with an
anonymous "Instagram user"; that needs a tombstone account. A future option.)
"""

import logging
import uuid
from collections import Counter
from datetime import timedelta

from sqlalchemy import and_, delete, select, update

from app.core import clock
from app.core.config import settings
from app.core.storage import get_storage
from app.models import (
    Comment,
    Conversation,
    ConversationMember,
    DisabledReason,
    Follow,
    Media,
    Notification,
    NotificationActor,
    Post,
    PostLike,
    Report,
    ReportResolution,
    ReportStatus,
    User,
)

logger = logging.getLogger(__name__)


async def delete_account(ctx: dict, user_id: str) -> str:
    account_id = uuid.UUID(user_id)
    sessions = ctx["sessions"]
    batch = settings.deletion_batch_size
    async with sessions() as db:
        user = await db.get(User, account_id)
        if user is None:
            return "already deleted"
        if user.disabled_reason != DisabledReason.DELETING:
            logger.error("delete_account refused: %s is not DELETING", account_id)
            return "refused: not marked for deletion"

    done = Counter()
    async with sessions() as db:
        done["likes"] = await _likes(db, account_id, batch)
        done["comments"] = await _comments(db, account_id, batch)
        done["following"] = await _following(db, account_id, batch)
        done["followers"] = await _followers(db, account_id, batch)
        done["notification groups"] = await _notification_groups(db, account_id, batch)
        done["reports closed"] = await _close_reports(db, account_id)
        done["files"] = await _files(db, account_id, ctx.get("storage") or get_storage())
        done["chats"] = await _chats(db, account_id, batch)
        done["posts"] = await _posts(db, account_id, batch)
        await db.execute(delete(User).where(User.id == account_id))
        await db.commit()
    summary = ", ".join(f"{count} {name}" for name, count in done.items())
    logger.info("Account %s deleted: %s", account_id, summary)
    return summary


async def _lock_posts(db, post_ids) -> None:
    """The post rows first, in id order: the order likes and comments use."""
    if post_ids:
        await db.execute(
            select(Post.id).where(Post.id.in_(post_ids)).order_by(Post.id).with_for_update(key_share=True)
        )


async def _lock_users(db, user_ids) -> None:
    if user_ids:
        await db.execute(
            select(User.id).where(User.id.in_(user_ids)).order_by(User.id).with_for_update(key_share=True)
        )


async def _likes(db, account_id, batch) -> int:
    total = 0
    while True:
        post_ids = list(await db.scalars(select(PostLike.post_id).where(PostLike.user_id == account_id).limit(batch)))
        if not post_ids:
            return total
        await _lock_posts(db, post_ids)
        removed = list(
            await db.scalars(
                delete(PostLike)
                .where(PostLike.user_id == account_id, PostLike.post_id.in_(post_ids))
                .returning(PostLike.post_id)
            )
        )
        for post_id in sorted(removed):
            await db.execute(update(Post).where(Post.id == post_id).values(like_count=Post.like_count - 1))
        await db.commit()
        total = total + len(removed)


async def _comments(db, account_id, batch) -> int:
    total = 0
    while True:
        rows = list(await db.execute(select(Comment.id, Comment.post_id).where(Comment.author_id == account_id).limit(batch)))
        if not rows:
            return total
        await _lock_posts(db, {post_id for _, post_id in rows})
        removed = list(
            await db.execute(
                delete(Comment)
                .where(Comment.id.in_([comment_id for comment_id, _ in rows]))
                .returning(Comment.post_id, Comment.deleted_at)
            )
        )
        # Only LIVE comments are in comment_count (a soft-deleted one was already subtracted).
        live = Counter(post_id for post_id, deleted_at in removed if deleted_at is None)
        for post_id in sorted(live):
            await db.execute(
                update(Post).where(Post.id == post_id).values(comment_count=Post.comment_count - live[post_id])
            )
        await db.commit()
        total = total + len(removed)


async def _following(db, account_id, batch) -> int:
    """People she follows lose a follower."""
    total = 0
    while True:
        followee_ids = list(await db.scalars(select(Follow.followee_id).where(Follow.follower_id == account_id).limit(batch)))
        if not followee_ids:
            return total
        await _lock_users(db, followee_ids)
        removed = list(
            await db.scalars(
                delete(Follow)
                .where(Follow.follower_id == account_id, Follow.followee_id.in_(followee_ids))
                .returning(Follow.followee_id)
            )
        )
        if removed:
            await db.execute(
                update(User).where(User.id.in_(removed)).values(followers_count=User.followers_count - 1)
            )
        await db.commit()
        total = total + len(removed)


async def _followers(db, account_id, batch) -> int:
    """People who followed her now follow one fewer."""
    total = 0
    while True:
        follower_ids = list(await db.scalars(select(Follow.follower_id).where(Follow.followee_id == account_id).limit(batch)))
        if not follower_ids:
            return total
        await _lock_users(db, follower_ids)
        removed = list(
            await db.scalars(
                delete(Follow)
                .where(Follow.followee_id == account_id, Follow.follower_id.in_(follower_ids))
                .returning(Follow.follower_id)
            )
        )
        if removed:
            await db.execute(
                update(User).where(User.id.in_(removed)).values(following_count=User.following_count - 1)
            )
        await db.commit()
        total = total + len(removed)


async def _notification_groups(db, account_id, batch) -> int:
    """"Maya and 3 others liked your post" -> "3 others"; a group of only Maya disappears."""
    total = 0
    while True:
        ids = list(
            await db.scalars(
                select(NotificationActor.notification_id).where(NotificationActor.actor_id == account_id).limit(batch)
            )
        )
        if not ids:
            return total
        # The notification rows first (the worker's grouping locks them too).
        await db.execute(
            select(Notification.id).where(Notification.id.in_(ids)).order_by(Notification.id).with_for_update()
        )
        await db.execute(
            delete(NotificationActor).where(
                NotificationActor.actor_id == account_id, NotificationActor.notification_id.in_(ids)
            )
        )
        await db.execute(
            update(Notification).where(Notification.id.in_(ids)).values(actor_count=Notification.actor_count - 1)
        )
        await db.execute(delete(Notification).where(Notification.id.in_(ids), Notification.actor_count <= 0))
        await db.commit()
        total = total + len(ids)


async def _close_reports(db, account_id) -> int:
    result = await db.execute(
        update(Report)
        .where(Report.target_owner_id == account_id, Report.status == ReportStatus.OPEN)
        .values(
            status=ReportStatus.RESOLVED,
            resolution=ReportResolution.TARGET_DELETED,
            resolved_at=clock.utc_now(),
            resolution_note="The account was deleted by its owner.",
        )
    )
    await db.commit()
    return result.rowcount


async def _files(db, account_id, storage) -> int:
    """Her uploads (post images, avatars, unfinished uploads): objects in storage."""
    keys = []
    for media in await db.scalars(select(Media).where(Media.owner_id == account_id)):
        keys.extend(media.all_keys())
    await db.rollback()
    for start in range(0, len(keys), 1000):  # S3 DeleteObjects takes up to 1,000 keys
        await storage.delete(keys[start : start + 1000])
    return len(keys)


async def _chats(db, account_id, batch) -> int:
    total = 0
    while True:
        ids = list(
            await db.scalars(
                select(ConversationMember.conversation_id).where(ConversationMember.user_id == account_id).limit(batch)
            )
        )
        if not ids:
            return total
        await db.execute(delete(Conversation).where(Conversation.id.in_(ids)))  # members + messages cascade
        await db.commit()
        total = total + len(ids)


async def _posts(db, account_id, batch) -> int:
    total = 0
    while True:
        ids = list(await db.scalars(select(Post.id).where(Post.author_id == account_id).limit(batch)))
        if not ids:
            return total
        await db.execute(delete(Post).where(Post.id.in_(ids)))
        await db.commit()
        total = total + len(ids)


async def sweep_deletions(ctx: dict) -> int:
    """
    Accounts still DELETING 10 minutes after the request: their job was lost
    (Redis down when it was enqueued) or crashed. Enqueue them again. The job
    id has the 10-minute slot in it: arq remembers finished job ids for an
    hour, and the same id would be ignored.
    """
    now = clock.utc_now()
    async with ctx["sessions"]() as db:
        ids = list(
            await db.scalars(
                select(User.id).where(
                    and_(
                        User.disabled_reason == DisabledReason.DELETING,
                        User.disabled_at < now - timedelta(minutes=10),
                    )
                )
            )
        )
    slot = int(now.timestamp()) // 600
    for account_id in ids:
        await ctx["redis"].enqueue_job("delete_account", str(account_id), _job_id=f"delete-account:{account_id}:{slot}")
    return len(ids)

