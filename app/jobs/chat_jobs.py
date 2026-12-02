"""
CHAT PUSH (Phase 7): the FCM side of the delivery rule (app/realtime/delivery.py).

    chat_push_fallback(message_id)
        enqueued for every message: NOW if the recipient was offline, in
        CHAT_ACK_TIMEOUT_SECONDS if they were online.

For each recipient:
    their phone confirmed it (last_delivered_seq >= seq)   -> nothing: the socket did its job
    already pushed (last_pushed_seq >= seq)                -> nothing: a duplicate job
    conversation muted, sender muted/blocked, account off,
    or push / message pushes switched off in /settings     -> nothing
    otherwise                                              -> FCM: title = sender, body = the text,
                                                              collapse key = the conversation
The COLLAPSE key "chat:<conversation>" makes a burst of messages replace each
other on the lock screen (one notification per chat, showing the latest),
the way messaging apps behave. No row in the Activity list: chats have their
own unread counts.
"""

import logging
import uuid

from sqlalchemy import and_, func, select, update

from app.core.config import settings
from app.core.metrics import count_push_results
from app.core.push import PushMessage, get_sender
from app.domain.push_texts import snippet
from app.jobs.notification_jobs import _eligible
from app.models import Conversation, ConversationMember, Device, Message, Notification, User, UserSettings

logger = logging.getLogger(__name__)


async def chat_push_fallback(ctx: dict, message_id: str, attempt: int = 1) -> str:
    async with ctx["sessions"]() as db:
        message = await db.get(Message, uuid.UUID(message_id))
        if message is None:
            return "gone"
        statement = (
            select(ConversationMember)
            .where(ConversationMember.conversation_id == message.conversation_id, ConversationMember.user_id != message.sender_id)
            .with_for_update(skip_locked=True)
        )
        members = list(await db.scalars(statement))
        sender = await db.get(User, message.sender_id)

        messages = []
        owner = {}
        for member in members:
            if member.last_delivered_seq >= message.seq:
                continue  # delivered over the socket in time
            if member.last_pushed_seq >= message.seq or member.muted:
                continue
            if member.user_id not in await _eligible(db, message.sender_id, [member.user_id]):
                continue  # blocked, muted the sender, or disabled
            allowed = await db.scalar(
                select(and_(UserSettings.push_enabled, UserSettings.push_messages)).where(UserSettings.user_id == member.user_id)
            )
            if not allowed:
                continue
            badge = await _badge(db, member.user_id)
            tokens = list(await db.scalars(select(Device.push_token).where(Device.user_id == member.user_id, Device.push_token.is_not(None))))
            for token in tokens:
                messages.append(
                    PushMessage(
                        token=token,
                        title=sender.name,
                        body=snippet(message.text),
                        data={
                            "type": "MESSAGE",
                            "conversationId": str(message.conversation_id),
                            "messageId": str(message.id),
                            "seq": str(message.seq),
                            "senderId": str(message.sender_id),
                        },
                        collapse_key=f"chat:{message.conversation_id}",
                        channel_id="messages",
                        badge=badge,
                    )
                )
                owner[token] = member

        sender_service = ctx.get("push") or get_sender()
        results = await sender_service.send(messages) if messages else []
        count_push_results("chat", results)  # Phase 8: Prometheus
        pushed_members = set()
        retry = False
        dead = []
        for result in results:
            if result.ok:
                pushed_members.add(owner[result.token].user_id)
            elif result.retry:
                retry = True
            if result.dead_token:
                dead.append(result.token)
        if dead:
            await db.execute(update(Device).where(Device.push_token.in_(dead)).values(push_token=None))
        for member in members:
            if member.user_id in pushed_members:
                member.last_pushed_seq = max(member.last_pushed_seq, message.seq)
        await db.commit()

    if retry and not pushed_members and attempt < settings.push_max_attempts:
        await ctx["redis"].enqueue_job(
            "chat_push_fallback",
            message_id,
            attempt + 1,
            _job_id=f"chatpush:{message_id}:{attempt + 1}",
            _defer_by=min(300, 5 * 2 ** (attempt - 1)),
        )
    return f"{len(messages)} push(es) for message {message.seq}"


async def _badge(db, user_id: uuid.UUID) -> int:
    """The iOS app badge: unread chats + unread Activity notifications."""
    chats = await db.scalar(
        select(func.count())
        .select_from(ConversationMember)
        .join(Conversation, Conversation.id == ConversationMember.conversation_id)
        .where(ConversationMember.user_id == user_id, Conversation.last_seq > ConversationMember.last_read_seq)
    )
    notifications = await db.scalar(
        select(func.count()).select_from(Notification).where(Notification.recipient_id == user_id, Notification.read_at.is_(None))
    )
    return chats + notifications
