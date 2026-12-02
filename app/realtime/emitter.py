"""
Sending a Socket.IO event to a PERSON (all their connected devices), from
anywhere: an API process or the worker (Phase 7).

    await emit_to_user(user_id, "message:new", {...}, skip_sid=None)

Every connected socket joins the room "user:<id>" (app/realtime/server.py).
  - In an API process, the Socket.IO server itself emits; with the Redis
    manager it also reaches sockets held by OTHER API processes.
  - In the WORKER there's no Socket.IO server. A write-only Redis manager
    publishes the event on the same channel, and whichever API process holds
    the socket delivers it. (That's how a like processed by the worker turns
    into a live badge update.)
"""

import logging
import uuid

import socketio

from app.core.config import settings

logger = logging.getLogger(__name__)

_server_emit = None  # set by app/realtime/server.py when the server lives in this process
_server_disconnect = None
_write_only: socketio.AsyncRedisManager | None = None


def user_room(user_id) -> str:
    return f"user:{user_id}"


def register_server(emit, disconnect=None) -> None:
    global _server_emit, _server_disconnect
    _server_emit = emit
    _server_disconnect = disconnect


async def emit_to_user(user_id: uuid.UUID, event: str, data: dict, skip_sid: str | None = None) -> None:
    global _write_only
    try:
        if _server_emit is not None:
            await _server_emit(event, data, room=user_room(user_id), skip_sid=skip_sid)
            return
        if not settings.socket_redis_enabled:
            return  # no server here and no Redis between processes: nobody to reach
        if _write_only is None:
            _write_only = socketio.AsyncRedisManager(
                settings.redis_url, channel=settings.socket_redis_channel, write_only=True
            )
        await _write_only.emit(event, data, room=user_room(user_id), skip_sid=skip_sid, namespace="/")
    except Exception as error:  # noqa: BLE001 - a live update must never break the caller's work
        logger.warning("Realtime: could not emit %s (%s)", event, type(error).__name__)



async def disconnect_user(user_id: uuid.UUID, reason: str) -> None:
    """
    Phase 8: a suspended or deleted account's open apps are told why
    ("account:disabled" {reason}) and then disconnected, on EVERY process
    (presence knows all their socket ids; the Redis manager forwards the
    disconnect to the process that holds each one).

    A server-side disconnect is final for the Socket.IO clients: they do NOT
    reconnect by themselves (unlike a dropped connection), which is right
    here. The app shows the reason and returns to the login screen.
    Called from API processes only (moderation and deletion happen there).
    """
    from app.realtime import presence

    await emit_to_user(user_id, "account:disabled", {"reason": reason})
    if _server_disconnect is None:
        return
    for sid in await presence.sids_of(user_id):
        try:
            await _server_disconnect(sid)
        except Exception as error:  # noqa: BLE001 - best effort: every event re-checks the account anyway
            logger.warning("Realtime: could not disconnect a socket (%s)", type(error).__name__)

