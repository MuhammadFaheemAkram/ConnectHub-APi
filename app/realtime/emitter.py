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
_write_only: socketio.AsyncRedisManager | None = None


def user_room(user_id) -> str:
    return f"user:{user_id}"


def register_server(emit) -> None:
    global _server_emit
    _server_emit = emit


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
