"""
NOTIFICATION JOBS (Phase 5): activity -> notifications -> pushes.

    process_activity(activity_id)        one outbox row -> grouped notifications
    push_notifications(ids, attempt)     notifications -> FCM messages, one per device
    sweep_activities()     cron, every 10 s   re-enqueue activities never processed
    sweep_pushes()         cron, every 30 s   re-enqueue pushes never sent; expire stale ones
    prune_stale_devices()  cron, nightly      delete devices not seen for DEVICE_STALE_DAYS
    refresh_hashtag_stats() cron, every 10 min  recompute the hashtag search counts (search, not notifications,
                                               but it's the same worker)

WHO GETS NOTIFIED (decided HERE, when the job runs, not when the like happened)
    FOLLOW     the person followed                 (skipped if already unfollowed)
    LIKE       the post's author                   (skipped if already unliked or deleted)
    COMMENT    the post's author                   (skipped if the comment is gone)
    MENTION    everyone mentioned (in a comment: except the post's author, who
               already gets the COMMENT notification for it)
    NEW_POST   every follower with the 🔔 on (set-based: one INSERT ... SELECT,
               even for 40,000 followers)
  and never: yourself, a disabled account, anyone blocked either way, or
  someone who muted the actor.

PUSH OR NOT: the recipient's /settings (push_enabled + the kind's switch).
A group that just pushed waits PUSH_COALESCE_SECONDS before pushing again
(the job re-schedules itself), so 50 quick likes = 1-2 pushes, and the last
one says "Maya and 49 others".

EVERY JOB IS SAFE TO RUN TWICE: activities and pushes are claimed with
FOR UPDATE SKIP LOCKED and a state check (processed_at, push_state), so a
duplicate enqueue finds nothing to do, and two workers never send the same push.
"""

import logging
import uuid
from datetime import timedelta

from sqlalchemy import DateTime, Uuid, and_, case, cast, delete, exists, func, literal, select, text, update
from sqlalchemy.dialects.postgresql import distinct_on, insert

from app.core import clock
from app.core.config import settings
from app.core.metrics import count_push_results
from app.core.push import PushMessage, PushResult, get_sender
from app.domain.push_texts import push_text
from app.models.hashtag_stats import REFRESH_SQL
from app.realtime.emitter import emit_to_user
from app.models import (
    Activity,
    ActivityKind,
    Comment,
    CommentMention,
    Device,
    Follow,
    Mute,
    Notification,
    NotificationActor,
    NotificationKind,
    Post,
    PostLike,
    PostMention,
    PushState,
    User,
    UserSettings,
)
from app.repositories.graph_repository import not_blocked_either_way

logger = logging.getLogger(__name__)

PUSH_CHUNK = 200  # notifications per push job
SWEEP_GRACE_SECONDS = 5
PUSH_SWEEP_GRACE_SECONDS = 30
SWEEP_BATCH = 500

# Which /settings switch allows a push of each kind.
PUSH_SWITCH = {
    NotificationKind.LIKE: UserSettings.push_likes,
    NotificationKind.COMMENT: UserSettings.push_comments,
    NotificationKind.FOLLOW: UserSettings.push_follows,
    NotificationKind.MENTION: UserSettings.push_mentions,
    NotificationKind.NEW_POST: UserSettings.push_new_posts,
}

# Android notification channels (the app creates them in Phase 8B; people can mute each in system settings).
CHANNEL = {
    NotificationKind.LIKE: "likes",
    NotificationKind.COMMENT: "comments",
    NotificationKind.FOLLOW: "follows",
    NotificationKind.MENTION: "mentions",
    NotificationKind.NEW_POST: "new_posts",
}


# =============================================================== activity -> notifications


async def process_activity(ctx: dict, activity_id: int) -> str:
    async with ctx["sessions"]() as db:
        # SKIP LOCKED: if another worker is on this activity right now, leave it to them.
        statement = select(Activity).where(Activity.id == activity_id).with_for_update(skip_locked=True)
        activity = (await db.scalars(statement)).first()
        if activity is None or activity.processed_at is not None:
            return "nothing to do"
        now = clock.utc_now()
        told = []  # who got a new or updated notification (for the live badge)
        if activity.kind == ActivityKind.NEW_POST:
            to_push = await _notify_bell_followers(db, activity, now)
        else:
            to_push = []
            for recipient_id, kind, group_key, comment_id in await _recipients(db, activity):
                notification_id = await _join_group(
                    db, recipient_id, kind, group_key, activity.post_id, comment_id, activity.actor_id, now
                )
                told.append(recipient_id)
                if notification_id is not None:
                    to_push.append(notification_id)
        # Processed in the SAME transaction as the notifications it produced.
        activity.processed_at = now
        await db.commit()
        counts = await _unread_counts(db, told)
    await enqueue_pushes(ctx, to_push)
    # Phase 7: the Activity badge updates LIVE on open apps ("notification:new"
    # over the socket, through Redis: the worker holds no sockets itself).
    # Not for NEW_POST: a big account's post would mean 40,000 events at once;
    # those badges refresh when the app opens.
    for recipient_id in told:
        await emit_to_user(recipient_id, "notification:new", {"unreadCount": counts.get(recipient_id, 0)})
    return f"{len(to_push)} to push"


async def _unread_counts(db, user_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    if not user_ids:
        return {}
    statement = (
        select(Notification.recipient_id, func.count())
        .where(Notification.recipient_id.in_(user_ids), Notification.read_at.is_(None))
        .group_by(Notification.recipient_id)
    )
    counts = {}
    for user_id, count in await db.execute(statement):
        counts[user_id] = count
    return counts


async def _recipients(db, activity: Activity) -> list[tuple]:
    """(recipient, kind, group key, comment id) for FOLLOW / LIKE / COMMENT / MENTION, re-checked NOW."""
    candidates = []
    if activity.kind == ActivityKind.FOLLOW:
        if await db.get(Follow, (activity.actor_id, activity.target_user_id)) is None:
            return []  # unfollowed before we got here: no "started following you"
        candidates.append((activity.target_user_id, NotificationKind.FOLLOW, "follow", None))
    else:
        post = await db.get(Post, activity.post_id)
        if post is None or post.is_deleted:
            return []
        if activity.kind == ActivityKind.LIKE:
            if await db.get(PostLike, (post.id, activity.actor_id)) is None:
                return []  # unliked meanwhile
            candidates.append((post.author_id, NotificationKind.LIKE, f"like:{post.id}", None))
        elif activity.kind == ActivityKind.COMMENT:
            comment = await db.get(Comment, activity.comment_id)
            if comment is None or comment.is_deleted:
                return []
            candidates.append((post.author_id, NotificationKind.COMMENT, f"comment:{post.id}", comment.id))
        elif activity.kind == ActivityKind.MENTION:
            if activity.comment_id is not None:
                comment = await db.get(Comment, activity.comment_id)
                if comment is None or comment.is_deleted:
                    return []
                mentioned = select(CommentMention.user_id).where(CommentMention.comment_id == comment.id)
                group_key = f"mention:{comment.id}"
            else:
                mentioned = select(PostMention.user_id).where(PostMention.post_id == post.id)
                group_key = f"mention:{post.id}"
            for (user_id,) in await db.execute(mentioned):
                if activity.comment_id is not None and user_id == post.author_id:
                    continue  # the post's author gets the COMMENT notification for this comment
                candidates.append((user_id, NotificationKind.MENTION, group_key, activity.comment_id))

    ids = []
    for candidate in candidates:
        ids.append(candidate[0])
    allowed = await _eligible(db, activity.actor_id, ids)
    kept = []
    for candidate in candidates:
        if candidate[0] in allowed:
            kept.append(candidate)
    return kept


async def _eligible(db, actor_id: uuid.UUID, recipient_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    """Who may be told about something `actor_id` did (one query): not yourself, live, no blocks, not muted."""
    if not recipient_ids:
        return set()
    muted_the_actor = exists().where(Mute.muter_id == User.id, Mute.muted_id == actor_id)
    statement = select(User.id).where(
        User.id.in_(recipient_ids),
        User.id != actor_id,
        User.disabled_at.is_(None),
        not_blocked_either_way(actor_id, User.id),
        ~muted_the_actor,
    )
    allowed = set()
    for (user_id,) in await db.execute(statement):
        allowed.add(user_id)
    return allowed


async def _wants_push(db, recipient_id: uuid.UUID, kind: NotificationKind) -> bool:
    statement = select(and_(UserSettings.push_enabled, PUSH_SWITCH[kind])).where(UserSettings.user_id == recipient_id)
    return bool(await db.scalar(statement))


async def _join_group(db, recipient_id, kind, group_key, post_id, comment_id, actor_id, now) -> uuid.UUID | None:
    """
    Add `actor_id` to the recipient's OPEN group for `group_key`, creating it if needed:

        INSERT INTO notifications (...) VALUES (...)
        ON CONFLICT (recipient_id, group_key) WHERE read_at IS NULL     -- the open group exists
        DO UPDATE SET comment_id = coalesce(new comment, old comment)  -- touch it, get its id
        RETURNING id

        INSERT INTO notification_actors VALUES (group, actor) ON CONFLICT DO NOTHING RETURNING ...

    A NEW actor: count + 1, move it to the top (updated_at), and maybe push.
    The SAME actor again (like, unlike, like): nothing changes, no push.
    Returns the id to push, or None.
    """
    statement = insert(Notification).values(
        id=uuid.uuid4(),
        recipient_id=recipient_id,
        kind=kind,
        group_key=group_key,
        post_id=post_id,
        comment_id=comment_id,
        actor_count=0,
        created_at=now,
        updated_at=now,
        push_state=PushState.SKIPPED,
    )
    statement = statement.on_conflict_do_update(
        index_elements=[Notification.recipient_id, Notification.group_key],
        index_where=Notification.read_at.is_(None),
        set_={"comment_id": func.coalesce(statement.excluded.comment_id, Notification.comment_id)},
    ).returning(Notification.id)
    notification_id = await db.scalar(statement)

    added = await db.scalar(
        insert(NotificationActor)
        .values(notification_id=notification_id, actor_id=actor_id, created_at=now)
        .on_conflict_do_nothing()
        .returning(NotificationActor.actor_id)
    )
    if added is None:
        return None

    wants_push = await _wants_push(db, recipient_id, kind)
    values = {"actor_count": Notification.actor_count + 1, "updated_at": now}
    if wants_push:
        values["push_state"] = PushState.PENDING
        values["push_attempts"] = 0
    await db.execute(update(Notification).where(Notification.id == notification_id).values(**values))
    if wants_push:
        return notification_id
    return None


async def _notify_bell_followers(db, activity: Activity, now) -> list[uuid.UUID]:
    """
    NEW_POST: one notification per follower with the 🔔 on, in ONE statement:

        INSERT INTO notifications (...)
        SELECT gen_random_uuid(), f.follower_id, 'NEW_POST', 'new_post:<post>', ...,
               CASE WHEN settings allow THEN 'PENDING' ELSE 'SKIPPED' END
        FROM follows f JOIN users u ... JOIN user_settings s ...
        WHERE f.followee_id = <author> AND f.notify_posts AND <live, no blocks, not muted>
        ON CONFLICT DO NOTHING
        RETURNING id, push_state

    40,000 followers = one INSERT ... SELECT (milliseconds per thousand rows),
    not 40,000 round trips from Python.
    """
    post = await db.get(Post, activity.post_id)
    if post is None or post.is_deleted:
        return []
    group_key = f"new_post:{post.id}"
    allowed = and_(UserSettings.push_enabled, UserSettings.push_new_posts)
    state = cast(
        case((allowed, PushState.PENDING.value), else_=PushState.SKIPPED.value), Notification.__table__.c.push_state.type
    )
    muted_the_actor = exists().where(Mute.muter_id == Follow.follower_id, Mute.muted_id == activity.actor_id)
    followers = (
        select(
            func.gen_random_uuid(),
            Follow.follower_id,
            cast(literal(NotificationKind.NEW_POST.value), Notification.__table__.c.kind.type),
            literal(group_key),
            literal(post.id, Uuid()),
            literal(1),
            literal(now, DateTime(timezone=True)),
            literal(now, DateTime(timezone=True)),
            state,
        )
        .join(User, User.id == Follow.follower_id)
        .join(UserSettings, UserSettings.user_id == Follow.follower_id)
        .where(
            Follow.followee_id == activity.actor_id,
            Follow.notify_posts.is_(True),
            User.disabled_at.is_(None),
            not_blocked_either_way(activity.actor_id, Follow.follower_id),
            ~muted_the_actor,
        )
    )
    statement = (
        insert(Notification)
        .from_select(
            ["id", "recipient_id", "kind", "group_key", "post_id", "actor_count", "created_at", "updated_at", "push_state"],
            followers,
        )
        .on_conflict_do_nothing(
            index_elements=[Notification.recipient_id, Notification.group_key],
            index_where=Notification.read_at.is_(None),
        )
        .returning(Notification.id, Notification.push_state)
    )
    to_push = []
    created = 0
    for notification_id, push_state in await db.execute(statement):
        created = created + 1
        if push_state == PushState.PENDING:
            to_push.append(notification_id)
    if created:
        actors = select(Notification.id, literal(activity.actor_id, Uuid()), literal(now, DateTime(timezone=True))).where(
            Notification.group_key == group_key, Notification.kind == NotificationKind.NEW_POST
        )
        await db.execute(
            insert(NotificationActor)
            .from_select(["notification_id", "actor_id", "created_at"], actors)
            .on_conflict_do_nothing()
        )
    return to_push


async def enqueue_pushes(ctx: dict, notification_ids: list[uuid.UUID]) -> None:
    for start in range(0, len(notification_ids), PUSH_CHUNK):
        chunk = []
        for notification_id in notification_ids[start : start + PUSH_CHUNK]:
            chunk.append(str(notification_id))
        await ctx["redis"].enqueue_job("push_notifications", chunk, 1, _job_id=f"push:{chunk[0]}:{uuid.uuid4()}")


# =============================================================== notifications -> pushes


async def push_notifications(ctx: dict, notification_ids: list[str], attempt: int = 1) -> str:
    ids = []
    for value in notification_ids:
        ids.append(uuid.UUID(value))
    now = clock.utc_now()
    coalesce = timedelta(seconds=settings.push_coalesce_seconds)
    expiry = timedelta(minutes=settings.push_expiry_minutes)
    deferred: list[tuple[uuid.UUID, float]] = []
    retry_ids: list[uuid.UUID] = []

    async with ctx["sessions"]() as db:
        statement = (
            select(Notification)
            .where(Notification.id.in_(ids), Notification.push_state == PushState.PENDING)
            .with_for_update(skip_locked=True)
        )
        notifications = list(await db.scalars(statement))
        if not notifications:
            return "nothing to do"

        ready = []
        for notification in notifications:
            if now - notification.updated_at > expiry:
                notification.push_state = PushState.EXPIRED
            elif notification.pushed_at is not None and now - notification.pushed_at < coalesce:
                wait = (coalesce - (now - notification.pushed_at)).total_seconds()
                deferred.append((notification.id, wait))
            else:
                ready.append(notification)

        messages, owner = await _build_messages(db, ready)
        sender = ctx.get("push") or get_sender()
        results: list[PushResult] = await sender.send(messages) if messages else []
        count_push_results("notification", results)  # Phase 8: Prometheus

        dead_tokens = []
        outcome: dict[uuid.UUID, list[PushResult]] = {}
        for result in results:
            outcome.setdefault(owner[result.token], []).append(result)
            if result.dead_token:
                dead_tokens.append(result.token)
        if dead_tokens:
            # Gone for good (uninstalled, expired, wrong project): never send to them again.
            await db.execute(update(Device).where(Device.push_token.in_(dead_tokens)).values(push_token=None))
            logger.info("Removed %s dead push token(s)", len(dead_tokens))

        for notification in ready:
            answers = outcome.get(notification.id, [])
            if not answers:
                notification.push_state = PushState.SKIPPED  # no device with a token
                continue
            delivered = False
            temporary = False
            for answer in answers:
                if answer.ok:
                    delivered = True
                if answer.retry:
                    temporary = True
            if delivered:
                notification.push_state = PushState.SENT
                notification.pushed_at = now
                notification.push_attempts = 0
            elif temporary and attempt < settings.push_max_attempts:
                notification.push_attempts = attempt
                retry_ids.append(notification.id)  # stays PENDING
            elif temporary:
                notification.push_state = PushState.FAILED
            else:
                # Every device answered "dead token" or a permanent error.
                all_dead = True
                for answer in answers:
                    if not answer.dead_token:
                        all_dead = False
                notification.push_state = PushState.SKIPPED if all_dead else PushState.FAILED
        await db.commit()

    for notification_id, wait in deferred:
        # One deferred job per notification at a time: arq ignores a job id it already has.
        await ctx["redis"].enqueue_job(
            "push_notifications", [str(notification_id)], 1, _job_id=f"push-later:{notification_id}", _defer_by=wait
        )
    if retry_ids:
        backoff = min(300, 5 * 2 ** (attempt - 1))  # 5, 10, 20, 40 s ... up to 5 minutes
        chunk = []
        for notification_id in retry_ids:
            chunk.append(str(notification_id))
        await ctx["redis"].enqueue_job(
            "push_notifications", chunk, attempt + 1, _job_id=f"push-retry:{chunk[0]}:{attempt}", _defer_by=backoff
        )
    return f"{len(messages)} message(s), {len(deferred)} deferred, {len(retry_ids)} to retry"


async def _build_messages(db, notifications: list[Notification]) -> tuple[list[PushMessage], dict[str, uuid.UUID]]:
    """
    Everything the texts need, for ALL notifications of the batch, in a few
    queries (not per notification): languages, devices, the newest actor's
    name, the post or comment text, unread counts (the iOS badge).
    """
    if not notifications:
        return [], {}
    notification_ids = []
    recipient_ids = set()
    post_ids = set()
    comment_ids = set()
    for notification in notifications:
        notification_ids.append(notification.id)
        recipient_ids.add(notification.recipient_id)
        if notification.post_id is not None:
            post_ids.add(notification.post_id)
        if notification.comment_id is not None:
            comment_ids.add(notification.comment_id)

    languages = {}
    for user_id, language in await db.execute(
        select(UserSettings.user_id, UserSettings.language).where(UserSettings.user_id.in_(recipient_ids))
    ):
        languages[user_id] = language.value

    devices: dict[uuid.UUID, list[str]] = {}
    for user_id, token in await db.execute(
        select(Device.user_id, Device.push_token).where(Device.user_id.in_(recipient_ids), Device.push_token.is_not(None))
    ):
        devices.setdefault(user_id, []).append(token)

    # DISTINCT ON: the newest actor of each group, in one query.
    newest_actor = {}
    statement = (
        select(NotificationActor.notification_id, User.name)
        .join(User, User.id == NotificationActor.actor_id)
        .where(NotificationActor.notification_id.in_(notification_ids))
        .order_by(NotificationActor.notification_id, NotificationActor.created_at.desc())
        .ext(distinct_on(NotificationActor.notification_id))
    )
    for notification_id, name in await db.execute(statement):
        newest_actor[notification_id] = name

    texts = {}
    if post_ids:
        for post_id, content in await db.execute(select(Post.id, Post.content).where(Post.id.in_(post_ids))):
            texts[post_id] = content
    if comment_ids:
        for comment_id, comment_text in await db.execute(select(Comment.id, Comment.text).where(Comment.id.in_(comment_ids))):
            texts[comment_id] = comment_text

    unread = {}
    statement = (
        select(Notification.recipient_id, func.count())
        .where(Notification.recipient_id.in_(recipient_ids), Notification.read_at.is_(None))
        .group_by(Notification.recipient_id)
    )
    for user_id, count in await db.execute(statement):
        unread[user_id] = count

    messages = []
    owner: dict[str, uuid.UUID] = {}
    for notification in notifications:
        body_source = None
        if notification.comment_id is not None:
            body_source = texts.get(notification.comment_id)
        elif notification.post_id is not None:
            body_source = texts.get(notification.post_id)
        title, body = push_text(
            notification.kind,
            languages.get(notification.recipient_id, "en"),
            newest_actor.get(notification.id, "Someone"),
            max(0, notification.actor_count - 1),
            body_source,
        )
        data = {"type": notification.kind.value, "notificationId": str(notification.id), "groupKey": notification.group_key}
        if notification.post_id is not None:
            data["postId"] = str(notification.post_id)
        if notification.comment_id is not None:
            data["commentId"] = str(notification.comment_id)
        for token in devices.get(notification.recipient_id, []):
            messages.append(
                PushMessage(
                    token=token,
                    title=title,
                    body=body,
                    data=data,
                    collapse_key=notification.group_key,
                    channel_id=CHANNEL[notification.kind],
                    badge=unread.get(notification.recipient_id, 0),
                )
            )
            owner[token] = notification.id
    return messages, owner


# =============================================================== safety nets


async def sweep_activities(ctx: dict) -> int:
    """Activities still unprocessed a few seconds after creation (a lost enqueue): enqueue again."""
    cutoff = clock.utc_now() - timedelta(seconds=SWEEP_GRACE_SECONDS)
    async with ctx["sessions"]() as db:
        statement = (
            select(Activity.id)
            .where(Activity.processed_at.is_(None), Activity.created_at < cutoff)
            .order_by(Activity.created_at)
            .limit(SWEEP_BATCH)
        )
        activity_ids = list(await db.scalars(statement))
    for activity_id in activity_ids:
        await ctx["redis"].enqueue_job("process_activity", activity_id, _job_id=f"activity:{activity_id}")
    return len(activity_ids)


async def sweep_pushes(ctx: dict) -> int:
    """
    PENDING pushes: too old -> EXPIRED (a stale push is noise); waiting more
    than 30 s -> enqueue again (a lost enqueue, or a worker that died mid-job).
    """
    now = clock.utc_now()
    async with ctx["sessions"]() as db:
        await db.execute(
            update(Notification)
            .where(
                Notification.push_state == PushState.PENDING,
                Notification.updated_at < now - timedelta(minutes=settings.push_expiry_minutes),
            )
            .values(push_state=PushState.EXPIRED)
        )
        statement = (
            select(Notification.id)
            .where(
                Notification.push_state == PushState.PENDING,
                Notification.updated_at < now - timedelta(seconds=PUSH_SWEEP_GRACE_SECONDS),
            )
            .limit(SWEEP_BATCH)
        )
        pending = list(await db.scalars(statement))
        await db.commit()
    await enqueue_pushes(ctx, pending)
    return len(pending)


async def prune_stale_devices(ctx: dict) -> int:
    """
    Devices that haven't checked in for DEVICE_STALE_DAYS: the app was
    probably uninstalled without FCM telling us yet. Firebase's own advice:
    treat tokens unused for about a month as stale.
    """
    cutoff = clock.utc_now() - timedelta(days=settings.device_stale_days)
    async with ctx["sessions"]() as db:
        result = await db.execute(delete(Device).where(Device.last_seen_at < cutoff))
        await db.commit()
    return result.rowcount


async def refresh_hashtag_stats(ctx: dict) -> str:
    """Every 10 minutes: recompute the hashtag counts (app/models/hashtag_stats.py)."""
    async with ctx["sessions"]() as db:
        await db.execute(text(REFRESH_SQL))
        await db.commit()
    return "refreshed"

