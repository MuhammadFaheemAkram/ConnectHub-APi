"""
DELIVERING A SAVED MESSAGE (Phase 7): the rule the user asked for.

    the recipient is ONLINE (a connected app)  -> over the socket, no push...
                                                  ...unless their phone doesn't confirm
                                                  it within CHAT_ACK_TIMEOUT_SECONDS
    the recipient is NOT connected             -> FCM push (the app is in the
                                                  background, killed, or offline)

How:
  1. emit "message:new" to the recipient's room (all their open devices),
     and to the SENDER's other devices (the tablet shows what the phone sent);
  2. enqueue chat_push_fallback(message): NOW if the recipient is offline,
     in CHAT_ACK_TIMEOUT_SECONDS if online. The job pushes only if the
     recipient's last_delivered_seq is still below the message: a phone that
     received it over the socket confirmed with "message:delivered" in time.

So "online but the socket silently died" (a lift, a tunnel) still ends in a
push a few seconds later. Whether to show a BANNER for a socket message is
the app's decision (it knows which screen is open): no banner on that chat's
screen, an in-app banner anywhere else.

A RESENT message (same clientMessageId) is delivered again: if the server
died between saving and emitting the first time, this is what gets it out.
Apps ignore a message:new whose seq they already have.
"""

from app.core import queue
from app.core.config import settings
from app.realtime import presence
from app.realtime.emitter import emit_to_user
from app.services.chat_service import Sent, message_response


async def deliver(sent: Sent, sender_sid: str | None = None) -> None:
    message = sent.message
    for recipient_id in sent.recipient_ids:
        await emit_to_user(recipient_id, "message:new", message_response(message, recipient_id).model_dump(mode="json", by_alias=True))
        online = await presence.is_online(recipient_id)
        await queue.enqueue(
            "chat_push_fallback",
            str(message.id),
            job_id=f"chatpush:{message.id}",
            defer_seconds=settings.chat_ack_timeout_seconds if online else 0,
        )
    # The sender's OTHER devices (not the one that sent it: it has the ack).
    mine = message_response(message, message.sender_id).model_dump(mode="json", by_alias=True)
    await emit_to_user(message.sender_id, "message:new", mine, skip_sid=sender_sid)


async def announce_receipt(conversation_id, user_id, delivered: int, read: int, other_id, sender_sid: str | None = None) -> None:
    """
    "Sara's phone has everything up to 12, and she read up to 10": to the
    other person (✓✓ / Seen) and to Sara's other devices (their unread badge).
    """
    data = {"conversationId": str(conversation_id), "userId": str(user_id), "deliveredSeq": delivered, "readSeq": read}
    await emit_to_user(other_id, "receipt", data)
    await emit_to_user(user_id, "receipt", data, skip_sid=sender_sid)
