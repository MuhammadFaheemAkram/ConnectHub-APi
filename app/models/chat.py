"""
CHAT (Phase 7): conversations, their members, and numbered messages.

    conversations         one row per conversation; DIRECT = exactly two people
                          direct_key "<smaller id>:<bigger id>" UNIQUE: one chat per pair
                          last_seq   the number of the newest message
    conversation_members  per person: how far they've READ, how far their phone
                          has RECEIVED (delivered), how far we've PUSHED, muted?
    messages              seq = 1, 2, 3 ... PER CONVERSATION (UNIQUE), plus the
                          phone's client_message_id (UNIQUE per sender)

WHY A SEQUENCE NUMBER PER CONVERSATION (and not just created_at)?
  - ORDER: two messages in the same millisecond still have a clear order.
  - CATCH-UP: a phone back online asks "everything after seq 41" - one index
    range, nothing missed, nothing twice (timestamps can tie or go backwards).
  - RECEIPTS AND UNREAD COUNTS are just numbers: unread = last_seq - last_read_seq,
    "seen" = the other member's last_read_seq >= my message's seq.
  The number is assigned under a lock on the conversation row (no two messages
  get the same seq; tests/test_chat.py sends 20 at once).

WHY client_message_id? The phone makes it BEFORE sending and keeps the
message in its outbox until the server confirms. If the answer is lost and it
sends again, UNIQUE (sender_id, client_message_id) returns the first message
instead of storing a second (the same idea as posts' clientId, Phase 3).
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Enum, ForeignKey, Index, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, UUIDPrimaryKeyMixin

MAX_MESSAGE_LENGTH = 2000


class ConversationKind(StrEnum):
    DIRECT = "DIRECT"  # GROUP could come later: members already live in their own table


class Conversation(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "conversations"

    kind: Mapped[ConversationKind] = mapped_column(Enum(ConversationKind, name="conversation_kind"))
    # Two people, one chat: "find or create" can't make two (UNIQUE + ON CONFLICT).
    direct_key: Mapped[str | None] = mapped_column(String(80), unique=True)
    last_seq: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Moves with every message: the chat list is sorted by it.
    last_activity_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ConversationMember(Base):
    __tablename__ = "conversation_members"

    __table_args__ = (Index("ix_conversation_members_user", "user_id"),)

    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    # Everything up to this seq: read on screen / received by one of my phones / pushed to my phones.
    last_read_seq: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    last_delivered_seq: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    last_pushed_seq: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    muted: Mapped[bool] = mapped_column(default=False, server_default="false")
    joined_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Message(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "messages"

    __table_args__ = (
        UniqueConstraint("conversation_id", "seq", name="uq_messages_conversation_seq"),
        UniqueConstraint("sender_id", "client_message_id", name="uq_messages_sender_client_id"),
        CheckConstraint(f"char_length(text) BETWEEN 1 AND {MAX_MESSAGE_LENGTH}", name="text_length"),
    )

    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"))
    seq: Mapped[int] = mapped_column(BigInteger)
    sender_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    client_message_id: Mapped[uuid.UUID]
    text: Mapped[str] = mapped_column(String(MAX_MESSAGE_LENGTH))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
