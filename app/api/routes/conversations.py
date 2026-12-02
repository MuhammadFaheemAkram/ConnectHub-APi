"""
Chat over REST (under /api/v1). Phase 7. Live sending and receiving happen
on the SOCKET (app/realtime/server.py); REST is for everything that isn't live.

    GET  /conversations                           my chats, newest activity first (?cursor=&limit=)
    POST /conversations {userId}                  find or create THE chat with that person
    GET  /conversations/unread-count              chats with something unread (the Chats badge)
    GET  /conversations/{id}                      one chat (participant, last message, unread, receipts)
    GET  /conversations/{id}/messages             ?afterSeq=  (catch-up after reconnecting)
                                                  ?beforeSeq= (older messages, scrolling up)
    POST /conversations/{id}/messages             send WITHOUT a socket (a share sheet, a retry
                                                  while the socket reconnects): same rules, same delivery
    POST /conversations/{id}/read {seq}           mark read (the socket's "read" does the same)
    PUT|DELETE /conversations/{id}/mute           no pushes from this chat

AFTER RECONNECTING, an app catches up in two calls: GET /conversations (which
chats moved: compare last_message.seq with what it has), then
GET .../messages?afterSeq=<its newest seq> for each of those.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from app.core.metrics import CHAT_MESSAGES
from app.api.deps import CurrentUser, DbSession, PageQuery
from app.realtime.delivery import announce_receipt, deliver
from app.schemas import Page
from app.schemas.chat import (
    ConversationResponse,
    MessageResponse,
    OpenConversation,
    SendMessage,
    SeqUpdate,
    UnreadConversations,
)
from app.services.chat_service import ChatService, message_response

router = APIRouter(prefix="/conversations", tags=["Chat"])


async def get_chat_service(db: DbSession, user: CurrentUser) -> ChatService:
    return ChatService(db, user)


ChatServiceDep = Annotated[ChatService, Depends(get_chat_service)]


@router.get("", response_model=Page[ConversationResponse])
async def list_conversations(page: PageQuery, service: ChatServiceDep):
    return await service.conversations(page.cursor, page.limit)


@router.post("", response_model=ConversationResponse)
async def open_conversation(body: OpenConversation, service: ChatServiceDep):
    """Opening the same chat twice (or both people at once) gives the same conversation. **409** `BLOCKED`."""
    return await service.open_direct(body.user_id)


@router.get("/unread-count", response_model=UnreadConversations)
async def unread_conversations(service: ChatServiceDep):
    return UnreadConversations(count=await service.unread_conversations())


@router.get("/{conversation_id}", response_model=ConversationResponse)
async def read_conversation(conversation_id: uuid.UUID, service: ChatServiceDep):
    return await service.get(conversation_id)


@router.get("/{conversation_id}/messages", response_model=list[MessageResponse])
async def history(
    conversation_id: uuid.UUID,
    service: ChatServiceDep,
    after_seq: Annotated[int | None, Query(alias="afterSeq", ge=0)] = None,
    before_seq: Annotated[int | None, Query(alias="beforeSeq", ge=1)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
):
    """Always oldest first. afterSeq: the next messages after that one; beforeSeq: the page before it; neither: the newest page."""
    return await service.history(conversation_id, after_seq, before_seq, limit)


@router.post("/{conversation_id}/messages", response_model=MessageResponse, status_code=status.HTTP_201_CREATED)
async def send_message(conversation_id: uuid.UUID, body: SendMessage, service: ChatServiceDep):
    """
    The same as the socket's message:send. Resending the same clientMessageId
    returns the stored message (still 201: from the phone's side the send succeeded).
    """
    sent = await service.send(conversation_id, body.client_message_id, body.text)
    if sent.created:
        CHAT_MESSAGES.labels("rest").inc()
    answer = message_response(sent.message, service.viewer_id)
    await deliver(sent)
    return answer


@router.post("/{conversation_id}/read", status_code=status.HTTP_204_NO_CONTENT)
async def mark_read(conversation_id: uuid.UUID, body: SeqUpdate, service: ChatServiceDep):
    moved = await service.mark_read(conversation_id, body.seq)
    if moved is not None:
        delivered, read, other_id = moved
        await announce_receipt(conversation_id, service.viewer_id, delivered, read, other_id)


@router.put("/{conversation_id}/mute", status_code=status.HTTP_204_NO_CONTENT)
async def mute(conversation_id: uuid.UUID, service: ChatServiceDep):
    await service.set_muted(conversation_id, True)


@router.delete("/{conversation_id}/mute", status_code=status.HTTP_204_NO_CONTENT)
async def unmute(conversation_id: uuid.UUID, service: ChatServiceDep):
    await service.set_muted(conversation_id, False)
