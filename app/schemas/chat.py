"""
Shapes for chat (Phase 7): REST bodies AND Socket.IO payloads (the same
validation for both ways of sending).

SOCKET EVENTS (app/realtime/server.py)
  phone -> server
    message:send      {conversationId, clientMessageId, text}   ack: {ok, message} | {ok: false, error}
    message:delivered {conversationId, seq}   "my phone has everything up to seq"
    read              {conversationId, seq}   "I've seen everything up to seq"
    typing            {conversationId, isTyping}
  server -> phone
    message:new       a MessageResponse (to the other member, and to the sender's OTHER devices)
    receipt           {conversationId, userId, deliveredSeq, readSeq}   (for ✓ / ✓✓ / "Seen")
    typing            {conversationId, userId, isTyping}
    notification:new  {unreadCount}   (Phase 5's Activity badge, live)
"""

import uuid
from typing import Annotated

from pydantic import AfterValidator, ConfigDict, Field

from app.models.chat import MAX_MESSAGE_LENGTH
from app.schemas.common import CamelModel, UtcDateTime
from app.schemas.post import PostAuthor


def _not_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("A message can't be empty")
    return value


# The text is kept AS TYPED (line breaks and indentation matter in chat); only
# a message made of nothing but spaces is refused.
MessageText = Annotated[str, Field(min_length=1, max_length=MAX_MESSAGE_LENGTH), AfterValidator(_not_blank)]


class MessageResponse(CamelModel):
    id: uuid.UUID
    conversation_id: uuid.UUID
    seq: int
    sender_id: uuid.UUID
    client_message_id: uuid.UUID
    text: str
    created_at: UtcDateTime
    is_mine: bool = False


class ConversationResponse(CamelModel):
    id: uuid.UUID
    participant: PostAuthor
    last_message: MessageResponse | None = None
    unread_count: int
    last_activity_at: UtcDateTime
    muted: bool
    # The other person's positions: the app shows ✓ (sent), ✓✓ (delivered), "Seen".
    their_delivered_seq: int
    their_read_seq: int


class OpenConversation(CamelModel):
    model_config = ConfigDict(extra="forbid")

    user_id: uuid.UUID


class SendMessage(CamelModel):
    """REST body of POST /conversations/{id}/messages."""

    model_config = ConfigDict(extra="forbid")

    client_message_id: uuid.UUID = Field(description="Made by the phone BEFORE sending; resending it never duplicates.")
    text: MessageText


class SocketSend(SendMessage):
    """The socket's message:send carries the conversation in the payload."""

    conversation_id: uuid.UUID


class SeqUpdate(CamelModel):
    """message:delivered / read: everything up to `seq`."""

    model_config = ConfigDict(extra="forbid")

    conversation_id: uuid.UUID | None = None  # in the socket payload; the REST path has it in the URL
    seq: int = Field(ge=0)


class Typing(CamelModel):
    model_config = ConfigDict(extra="forbid")

    conversation_id: uuid.UUID
    is_typing: bool


class UnreadConversations(CamelModel):
    count: int
