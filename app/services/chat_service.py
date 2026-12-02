"""
ChatService (Phase 7): the DATABASE side of chat. It doesn't know about
sockets: app/realtime/ delivers what this service saved.

    open_direct(other)            find or create THE conversation between two people
    send(conversation, ...)       number the message (seq) and store it, exactly once
    history(conversation, ...)    afterSeq (catch-up, oldest first) / beforeSeq (scrolling up)
    mark_delivered / mark_read    move my positions forward (never backward)
    conversations(...)            my chat list, newest activity first, with unread counts

WHO MAY TALK TO WHOM
Anyone may message anyone (open DMs, like most social apps), unless either
of them blocked the other: then the conversation can't be opened, and
sending into an existing one answers 409 BLOCKED. A MUTE (user or
conversation) still delivers messages; it only silences pushes.
"""

import uuid
from dataclasses import dataclass

from sqlalchemy import and_, func, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock, content_limits
from app.core.cursor import Cursor
from app.core.db_errors import violated_constraint
from app.core.exceptions import BlockedError, BusinessRuleError, NotFoundError
from app.models import Conversation, ConversationKind, ConversationMember, Message, User
from app.repositories.graph_repository import GraphRepository, not_blocked_either_way
from app.schemas import Page
from app.schemas.chat import ConversationResponse, MessageResponse
from app.services.post_service import author_of
from app.services.profile_service import ProfileService

CONVERSATION_NOT_FOUND = "Conversation not found."
HISTORY_MAX = 100


def message_response(message: Message, viewer_id: uuid.UUID) -> MessageResponse:
    return MessageResponse(
        id=message.id,
        conversation_id=message.conversation_id,
        seq=message.seq,
        sender_id=message.sender_id,
        client_message_id=message.client_message_id,
        text=message.text,
        created_at=message.created_at,
        is_mine=message.sender_id == viewer_id,
    )


@dataclass(frozen=True)
class Sent:
    message: Message
    created: bool  # False = a resend of a message already stored
    recipient_ids: list[uuid.UUID]


def direct_key(first: uuid.UUID, second: uuid.UUID) -> str:
    """The same key whoever opens the chat: the two ids, smaller first."""
    low, high = sorted([str(first), str(second)])
    return f"{low}:{high}"


class ChatService:
    def __init__(self, db: AsyncSession, viewer: User):
        self.db = db
        self.viewer = viewer
        self.viewer_id = viewer.id  # kept: some paths roll back, which expires `viewer`
        self.graph = GraphRepository(db)

    # ------------------------------------------------------------ conversations

    async def open_direct(self, other_id: uuid.UUID) -> ConversationResponse:
        if other_id == self.viewer_id:
            raise BusinessRuleError("You can't open a chat with yourself.")
        other = await ProfileService(self.db, self.viewer).visible_user(other_id)  # 404 if they blocked me
        if await self.graph.has_blocked(self.viewer_id, other.id):
            raise BlockedError(f"You blocked @{other.handle}. Unblock them to send messages.")

        key = direct_key(self.viewer_id, other.id)
        # INSERT ... ON CONFLICT DO NOTHING: two people opening the chat at the
        # same moment both end up in the ONE conversation the unique key allows.
        created_id = await self.db.scalar(
            insert(Conversation)
            .values(id=uuid.uuid4(), kind=ConversationKind.DIRECT, direct_key=key)
            .on_conflict_do_nothing(index_elements=[Conversation.direct_key])
            .returning(Conversation.id)
        )
        if created_id is not None:
            for user_id in (self.viewer_id, other.id):
                self.db.add(ConversationMember(conversation_id=created_id, user_id=user_id))
        await self.db.commit()
        conversation_id = await self.db.scalar(select(Conversation.id).where(Conversation.direct_key == key))
        return await self.get(conversation_id)

    async def _membership(self, conversation_id: uuid.UUID) -> tuple[Conversation, ConversationMember, ConversationMember]:
        """(conversation, my member row, the other person's member row); 404 if I'm not in it."""
        conversation = await self.db.get(Conversation, conversation_id)
        if conversation is None:
            raise NotFoundError(CONVERSATION_NOT_FOUND)
        members = list(
            await self.db.scalars(select(ConversationMember).where(ConversationMember.conversation_id == conversation_id))
        )
        mine = None
        theirs = None
        for member in members:
            if member.user_id == self.viewer_id:
                mine = member
            else:
                theirs = member
        if mine is None or theirs is None:
            raise NotFoundError(CONVERSATION_NOT_FOUND)
        return conversation, mine, theirs

    async def other_member_id(self, conversation_id: uuid.UUID) -> uuid.UUID:
        _, _, theirs = await self._membership(conversation_id)
        return theirs.user_id

    async def _hidden(self, other_id: uuid.UUID) -> bool:
        """A chat disappears when either person blocked the other, or the other account is disabled (Phase 8)."""
        other = await self.db.get(User, other_id)
        if other is None or not other.is_active:
            return True
        return await self.graph.blocked_either_way(self.viewer_id, other_id)

    async def get(self, conversation_id: uuid.UUID) -> ConversationResponse:
        conversation, mine, theirs = await self._membership(conversation_id)
        if await self._hidden(theirs.user_id):
            raise NotFoundError(CONVERSATION_NOT_FOUND)
        page = await self._responses([conversation_id])
        return page[0]

    async def conversations(self, cursor: Cursor | None, limit: int) -> Page[ConversationResponse]:
        """
        My chats, most recent activity first. Hidden: chats with someone
        blocked (either way), and with disabled accounts (Phase 8: suspended,
        or being deleted).
        """
        other = ConversationMember.__table__.alias("other")
        statement = (
            select(Conversation.id, Conversation.last_activity_at)
            .join(ConversationMember, ConversationMember.conversation_id == Conversation.id)
            .join(other, and_(other.c.conversation_id == Conversation.id, other.c.user_id != self.viewer_id))
            .join(User, User.id == other.c.user_id)
            .where(
                ConversationMember.user_id == self.viewer_id,
                User.disabled_at.is_(None),
                not_blocked_either_way(self.viewer_id, other.c.user_id),
            )
            .order_by(Conversation.last_activity_at.desc(), Conversation.id.desc())
            .limit(limit + 1)
        )
        if cursor is not None:
            statement = statement.where(
                tuple_(Conversation.last_activity_at, Conversation.id) < tuple_(cursor.created_at, cursor.id)
            )
        rows = list(await self.db.execute(statement))
        next_cursor = None
        if len(rows) > limit:
            rows = rows[:limit]
            next_cursor = Cursor(created_at=rows[-1][1], id=rows[-1][0]).encode()
        ids = []
        for conversation_id, _ in rows:
            ids.append(conversation_id)
        return Page[ConversationResponse](items=await self._responses(ids), next_cursor=next_cursor)

    async def _responses(self, conversation_ids: list[uuid.UUID]) -> list[ConversationResponse]:
        """
        A page of chats in 3 queries: the conversations with BOTH member rows
        and the other person, then each one's newest message (joined on
        seq = last_seq: one index lookup each).
        """
        if not conversation_ids:
            return []
        mine = ConversationMember.__table__.alias("mine")
        other = ConversationMember.__table__.alias("other")
        statement = (
            select(Conversation, mine.c.last_read_seq, mine.c.muted, other.c.last_delivered_seq, other.c.last_read_seq, User)
            .join(mine, and_(mine.c.conversation_id == Conversation.id, mine.c.user_id == self.viewer_id))
            .join(other, and_(other.c.conversation_id == Conversation.id, other.c.user_id != self.viewer_id))
            .join(User, User.id == other.c.user_id)
            .where(Conversation.id.in_(conversation_ids))
        )
        found = {}
        for row in await self.db.execute(statement):
            found[row[0].id] = row
        last_messages = {}
        statement = select(Message).join(
            Conversation, and_(Conversation.id == Message.conversation_id, Conversation.last_seq == Message.seq)
        ).where(Conversation.id.in_(conversation_ids))
        for message in await self.db.scalars(statement):
            last_messages[message.conversation_id] = message

        responses = []
        for conversation_id in conversation_ids:
            conversation, my_read, muted, their_delivered, their_read, participant = found[conversation_id]
            last = last_messages.get(conversation_id)
            responses.append(
                ConversationResponse(
                    id=conversation.id,
                    participant=author_of(participant),
                    last_message=message_response(last, self.viewer_id) if last is not None else None,
                    unread_count=max(0, conversation.last_seq - my_read),
                    last_activity_at=conversation.last_activity_at,
                    muted=muted,
                    their_delivered_seq=their_delivered,
                    their_read_seq=their_read,
                )
            )
        return responses

    async def unread_conversations(self) -> int:
        """
        How many chats have something I haven't read (the Chats badge).
        Only chats the list shows (Phase 8 fix: a hidden chat with a blocked
        or disabled person no longer keeps the badge up forever).
        """
        other = ConversationMember.__table__.alias("other")
        statement = (
            select(func.count())
            .select_from(ConversationMember)
            .join(Conversation, Conversation.id == ConversationMember.conversation_id)
            .join(other, and_(other.c.conversation_id == Conversation.id, other.c.user_id != self.viewer_id))
            .join(User, User.id == other.c.user_id)
            .where(
                ConversationMember.user_id == self.viewer_id,
                Conversation.last_seq > ConversationMember.last_read_seq,
                User.disabled_at.is_(None),
                not_blocked_either_way(self.viewer_id, other.c.user_id),
            )
        )
        return await self.db.scalar(statement)

    async def set_muted(self, conversation_id: uuid.UUID, muted: bool) -> None:
        await self._membership(conversation_id)
        await self.db.execute(
            update(ConversationMember)
            .where(ConversationMember.conversation_id == conversation_id, ConversationMember.user_id == self.viewer_id)
            .values(muted=muted)
        )
        await self.db.commit()

    # ------------------------------------------------------------ messages

    async def send(self, conversation_id: uuid.UUID, client_message_id: uuid.UUID, text: str) -> Sent:
        """
        1. a resend? (same sender + clientMessageId) -> the stored message, nothing new
        2. a block between the two? -> 409 BLOCKED
        3. lock the conversation row, seq = last_seq + 1, insert, move last_seq
        4. my own message counts as read and delivered for me
        """
        _, _, theirs = await self._membership(conversation_id)
        recipient_id = theirs.user_id
        existing = await self._by_client_id(client_message_id)
        if existing is not None:
            return Sent(message=existing, created=False, recipient_ids=[recipient_id])
        # Phase 8: counted AFTER the resend check (a retry is not a new message).
        await content_limits.check("message", self.viewer_id)
        if await self._hidden(recipient_id):
            raise BlockedError("You can't send messages in this conversation.")

        # THE LOCK: two messages sent at the same moment must not both read
        # last_seq = 7 and both become 8. The second waits here until the
        # first commits, then reads 8 and becomes 9.
        conversation = (
            await self.db.scalars(
                select(Conversation)
                .where(Conversation.id == conversation_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).one()
        seq = conversation.last_seq + 1
        now = clock.utc_now()
        message = Message(
            conversation_id=conversation_id, seq=seq, sender_id=self.viewer_id, client_message_id=client_message_id, text=text
        )
        try:
            async with self.db.begin_nested():  # a parallel resend of the same message may win the race
                self.db.add(message)
                await self.db.flush()
        except IntegrityError as error:
            if violated_constraint(error) != "uq_messages_sender_client_id":
                raise
            # The savepoint undid our insert; the transaction (and our lock) is still fine.
            existing = await self._by_client_id(client_message_id)
            await self.db.commit()
            return Sent(message=existing, created=False, recipient_ids=[recipient_id])
        conversation.last_seq = seq
        conversation.last_activity_at = now
        await self.db.execute(
            update(ConversationMember)
            .where(ConversationMember.conversation_id == conversation_id, ConversationMember.user_id == self.viewer_id)
            .values(last_read_seq=seq, last_delivered_seq=seq)
        )
        await self.db.commit()
        await self.db.refresh(message)  # created_at from PostgreSQL
        return Sent(message=message, created=True, recipient_ids=[recipient_id])

    async def _by_client_id(self, client_message_id: uuid.UUID) -> Message | None:
        statement = select(Message).where(Message.sender_id == self.viewer_id, Message.client_message_id == client_message_id)
        return (await self.db.scalars(statement)).first()

    async def history(
        self, conversation_id: uuid.UUID, after_seq: int | None, before_seq: int | None, limit: int
    ) -> list[MessageResponse]:
        """
        afterSeq: CATCH-UP after being offline: the messages after the newest I have, oldest first.
        beforeSeq: SCROLLING UP: the page before the oldest on screen (returned oldest first too).
        Neither: the newest page. Both are index ranges on (conversation_id, seq).
        """
        await self._membership(conversation_id)
        limit = min(limit, HISTORY_MAX)
        statement = select(Message).where(Message.conversation_id == conversation_id)
        if after_seq is not None:
            statement = statement.where(Message.seq > after_seq).order_by(Message.seq).limit(limit)
            messages = list(await self.db.scalars(statement))
        else:
            if before_seq is not None:
                statement = statement.where(Message.seq < before_seq)
            statement = statement.order_by(Message.seq.desc()).limit(limit)
            messages = list(await self.db.scalars(statement))
            messages.reverse()
        responses = []
        for message in messages:
            responses.append(message_response(message, self.viewer_id))
        return responses

    async def mark_delivered(self, conversation_id: uuid.UUID, seq: int) -> tuple[int, int, uuid.UUID] | None:
        """My phone has everything up to seq. Returns (delivered, read, other person) if it moved, else None."""
        return await self._move(conversation_id, seq, read=False)

    async def mark_read(self, conversation_id: uuid.UUID, seq: int) -> tuple[int, int, uuid.UUID] | None:
        """I've seen everything up to seq (which implies delivered)."""
        return await self._move(conversation_id, seq, read=True)

    async def _move(self, conversation_id, seq, read: bool):
        """
        Positions only move FORWARD (greatest(old, new)), and never past the
        newest message: a late or repeated receipt can't undo a newer one.
        """
        conversation, mine, theirs = await self._membership(conversation_id)
        target = min(seq, conversation.last_seq)
        values = {"last_delivered_seq": func.greatest(ConversationMember.last_delivered_seq, target)}
        if read:
            values["last_read_seq"] = func.greatest(ConversationMember.last_read_seq, target)
        before = (mine.last_delivered_seq, mine.last_read_seq)
        result = await self.db.execute(
            update(ConversationMember)
            .where(ConversationMember.conversation_id == conversation_id, ConversationMember.user_id == self.viewer_id)
            .values(**values)
            .returning(ConversationMember.last_delivered_seq, ConversationMember.last_read_seq)
        )
        delivered, read_seq = result.one()
        other_id = theirs.user_id
        await self.db.commit()
        if (delivered, read_seq) == before:
            return None
        return delivered, read_seq, other_id
