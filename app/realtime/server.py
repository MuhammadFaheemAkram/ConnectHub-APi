"""
THE SOCKET.IO SERVER (Phase 7): chat in real time, next to the REST API.

    app/main.py wraps FastAPI:  app = socketio.ASGIApp(sio, other_asgi_app=api)
    -> /socket.io/...  goes to Socket.IO, everything else to FastAPI. One server, one port.

SOCKET.IO, NOT RAW WEBSOCKETS (the user's choice, and a good one)
Socket.IO runs on top of a WebSocket and adds what every chat app rebuilds:
  - named EVENTS ("message:send") instead of parsing raw frames;
  - ACKS: emit with a callback, the other side's return value comes back
    (message:send answers {ok, message} with the server's seq);
  - ROOMS: "user:<id>" = all of a person's devices; emit once, reach them all;
  - heartbeats (ping/pong) to notice dead connections, and client RECONNECTION
    with backoff;
  - a REDIS MANAGER so several server processes share rooms.
Clients exist for Android (socket.io-client-java), iOS (Socket.IO-Client-Swift) and web.

CONNECTING
    socket.connect(url, auth = {"token": "<access token>"})
The access token is checked ONCE, at connect (like a REST request); the
socket then belongs to that user. A token that expires later doesn't close
the socket; the next reconnect needs a fresh one. A disabled account is
refused, and every event re-checks it.

EVENTS: see app/schemas/chat.py. Every event opens its own short database
session (there's no FastAPI request here); `sessions` is a module attribute
so the tests can point it at the test database.
"""

import asyncio
import logging
import time
import uuid

import socketio
from pydantic import ValidationError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.exceptions import AppError, RateLimitedError
from app.core.metrics import CHAT_MESSAGES, SOCKET_CONNECTS, SOCKET_EVENT_LATENCY, SOCKET_EVENTS
from app.core.security import InvalidTokenError, decode_access_token
from app.models import User
from app.realtime import presence
from app.realtime.delivery import announce_receipt, deliver
from app.realtime.emitter import emit_to_user, register_server, user_room
from app.schemas.chat import SeqUpdate, SocketSend, Typing
from app.services.chat_service import ChatService, message_response

logger = logging.getLogger(__name__)

sessions = SessionLocal  # the tests replace it with the test database's factory


def _manager():
    if settings.socket_redis_enabled:
        return socketio.AsyncRedisManager(settings.redis_url, channel=settings.socket_redis_channel)
    return socketio.AsyncManager()  # one process only (the tests)


sio = socketio.AsyncServer(
    async_mode="asgi",
    client_manager=_manager(),
    ping_interval=settings.socket_ping_interval,
    ping_timeout=settings.socket_ping_timeout,
    # Native apps don't send Origin headers; browsers would need an allow-list here.
    cors_allowed_origins=[],
    logger=False,
    engineio_logger=False,
)
register_server(sio.emit, sio.disconnect)

# This process's sockets: sid -> user id (for the presence heartbeat).
local_sockets: dict[str, uuid.UUID] = {}


# ------------------------------------------------------------------ lifecycle


@sio.event
async def connect(sid, environ, auth):
    token = None
    if isinstance(auth, dict):
        token = auth.get("token")
    if not token:
        SOCKET_CONNECTS.labels("refused").inc()
        raise socketio.exceptions.ConnectionRefusedError({"code": "UNAUTHORIZED", "detail": "Send auth: {token}."})
    try:
        user_id = decode_access_token(token)
    except InvalidTokenError:
        SOCKET_CONNECTS.labels("refused").inc()
        raise socketio.exceptions.ConnectionRefusedError({"code": "UNAUTHORIZED", "detail": "Invalid or expired token."})
    async with sessions() as db:
        user = await db.get(User, user_id)
    if user is None or not user.is_active:
        SOCKET_CONNECTS.labels("refused").inc()
        raise socketio.exceptions.ConnectionRefusedError({"code": "UNAUTHORIZED", "detail": "Unknown or disabled account."})

    await sio.save_session(sid, {"user_id": str(user_id)})
    await sio.enter_room(sid, user_room(user_id))
    local_sockets[sid] = user_id
    await presence.add(user_id, sid)
    SOCKET_CONNECTS.labels("accepted").inc()
    logger.info("Socket connected: user %s (%s)", user_id, sid)


@sio.event
async def disconnect(sid, reason=None):
    user_id = local_sockets.pop(sid, None)
    if user_id is not None:
        await presence.remove(user_id, sid)
    logger.info("Socket disconnected: %s (%s)", sid, reason)


async def forget_local_sockets() -> None:
    """At shutdown: this process's sockets are no longer anyone's presence (Phase 8)."""
    for sid, user_id in list(local_sockets.items()):
        await presence.remove(user_id, sid)
        local_sockets.pop(sid, None)


async def presence_heartbeat() -> None:
    """Started with the app: keeps this process's sockets counted as online (app/realtime/presence.py)."""
    while True:
        await asyncio.sleep(presence.PRESENCE_REFRESH)
        await presence.refresh(list(local_sockets))


# ------------------------------------------------------------------ helpers


async def _user_of(sid, db) -> User:
    session = await sio.get_session(sid)
    user = await db.get(User, uuid.UUID(session["user_id"]))
    if user is None or not user.is_active:
        raise _Refused("UNAUTHORIZED", "This account can't chat.")
    return user


class _Refused(Exception):
    def __init__(self, code: str, detail: str):
        self.code = code
        self.detail = detail


def _error(code: str, detail: str, **extra) -> dict:
    """The same {code, detail} as REST errors, inside the ack."""
    return {"ok": False, "error": {"code": code, "detail": detail, **extra}}


async def _handle(sid, event: str, work):
    """
    Run an event's work; turn our errors into an ack the app can read (never
    a crash). Phase 8: every event is counted and timed (app/core/metrics.py).
    """
    started = time.perf_counter()
    try:
        answer = await work()
    except ValidationError as error:
        first = error.errors()[0]
        answer = _error("VALIDATION_ERROR", f"{'.'.join(str(p) for p in first['loc'])}: {first['msg']}")
    except RateLimitedError as error:
        # Phase 8: the socket's Retry-After (REST sends it as a header).
        answer = _error(error.code, error.message, retryAfter=int(error.headers["Retry-After"]))
    except AppError as error:
        answer = _error(error.code, error.message)
    except _Refused as error:
        answer = _error(error.code, error.detail)
    except PoolTimeoutError:
        # Phase 8 (found by the mixed load test): every database connection was
        # busy. REST answers 503 SERVER_BUSY; the socket must answer too, or the
        # event task dies and the phone waits for an ack that never comes.
        logger.warning("No free database connection within the pool timeout (socket %s)", event)
        answer = _error("SERVER_BUSY", "The server is busy. Please try again in a moment.", retryAfter=2)
    except Exception:  # noqa: BLE001 - a bug: log it, still answer (the app shows "not sent, retry")
        logger.exception("Socket event %s failed", event)
        answer = _error("SERVER_ERROR", "Something went wrong. Please try again.")
    result = "ok" if answer.get("ok") else answer["error"]["code"]
    SOCKET_EVENTS.labels(event, result).inc()
    SOCKET_EVENT_LATENCY.labels(event).observe(time.perf_counter() - started)
    return answer


# ------------------------------------------------------------------ events


@sio.on("message:send")
async def on_send(sid, data):
    """Answer (the ack): {ok: true, message} with the server's seq, or {ok: false, error}."""

    async def work():
        request = SocketSend.model_validate(data)
        async with sessions() as db:
            user = await _user_of(sid, db)
            sent = await ChatService(db, user).send(request.conversation_id, request.client_message_id, request.text)
            if sent.created:
                CHAT_MESSAGES.labels("socket").inc()
            answer = {"ok": True, "message": message_response(sent.message, user.id).model_dump(mode="json", by_alias=True)}
        await deliver(sent, sender_sid=sid)
        return answer

    return await _handle(sid, "message:send", work)


@sio.on("message:delivered")
async def on_delivered(sid, data):
    """The phone has everything up to seq (sent right after it stores a message:new)."""

    async def work():
        request = SeqUpdate.model_validate(data)
        async with sessions() as db:
            user = await _user_of(sid, db)
            moved = await ChatService(db, user).mark_delivered(request.conversation_id, request.seq)
            user_id = user.id
        if moved is not None:
            delivered, read, other_id = moved
            await announce_receipt(request.conversation_id, user_id, delivered, read, other_id, sender_sid=sid)
        return {"ok": True}

    return await _handle(sid, "message:delivered", work)


@sio.on("read")
async def on_read(sid, data):
    async def work():
        request = SeqUpdate.model_validate(data)
        async with sessions() as db:
            user = await _user_of(sid, db)
            moved = await ChatService(db, user).mark_read(request.conversation_id, request.seq)
            user_id = user.id
        if moved is not None:
            delivered, read, other_id = moved
            await announce_receipt(request.conversation_id, user_id, delivered, read, other_id, sender_sid=sid)
        return {"ok": True}

    return await _handle(sid, "read", work)


@sio.on("typing")
async def on_typing(sid, data):
    """
    Never stored: forwarded to the other person and forgotten. Apps send
    isTyping=true at most every ~3 s while typing, false when they stop, and
    hide the indicator after ~5 s without news (a lost "false" can't leave it on).
    """

    async def work():
        request = Typing.model_validate(data)
        async with sessions() as db:
            user = await _user_of(sid, db)
            other_id = await ChatService(db, user).other_member_id(request.conversation_id)
            user_id = user.id
        payload = {"conversationId": str(request.conversation_id), "userId": str(user_id), "isTyping": request.is_typing}
        await emit_to_user(other_id, "typing", payload)
        return {"ok": True}

    return await _handle(sid, "typing", work)
