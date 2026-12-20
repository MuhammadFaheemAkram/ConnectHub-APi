"""
Application entry point.

Run (project root, virtual env active):
    fastapi dev app/main.py --port 8006

Docs:  http://127.0.0.1:8006/docs
(8000 Movie, 8001 SpendWise, 8002 Evently, 8003/8005 fake push providers, 8004 Momentum.)

ONE PROCESS, ONE EVENT LOOP (as in Evently and Momentum): every `async def`
endpoint runs on it, taking turns at each `await`.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import socketio
from fastapi import FastAPI

from app.api.router import api_router
from app.api.routes import health
from app.core.config import settings
from app.core.database import engine
from app.core.exceptions import register_exception_handlers
from app.core.logging import setup_logging
from app.core.middleware import request_context_middleware
from app.core.queue import close_queue
from app.core.redis import close_redis
from app.realtime.server import forget_local_sockets, presence_heartbeat, sio

# Configure logging FIRST, so everything below can log.
setup_logging(settings.log_level, settings.log_json)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(api: FastAPI) -> AsyncIterator[None]:
    """Startup before `yield`, shutdown after it."""
    # Phase 7: keep this process's sockets counted as online (app/realtime/presence.py).
    heartbeat = asyncio.create_task(presence_heartbeat())
    yield  # the app serves requests while we're paused here
    heartbeat.cancel()
    # Phase 8, GRACEFUL SHUTDOWN (SIGTERM from Docker during a deploy). By now
    # Uvicorn has closed every WebSocket: the phones see a TRANSPORT error,
    # which Socket.IO clients answer by reconnecting (with backoff), through
    # the load balancer, to an instance that is still up. A socket event cut
    # off mid-way loses only its ack; the app resends with the same
    # clientMessageId and the server answers with the saved message.
    # Measured: SIGTERM -> process gone in ~0.2 s, presence already cleared by
    # each socket's disconnect handler. This is the safety net for any socket
    # still listed (the keys would expire in 60 s anyway).
    await forget_local_sockets()
    await close_queue()
    await close_redis()
    await engine.dispose()


# The REST API.
api = FastAPI(
    lifespan=lifespan,
    title=settings.app_name,
    version="0.1.0",
    description=(
        "Async FastAPI backend for the ConnectHub social apps (Android and iOS): "
        "profiles with @handles, devices and push tokens, the social graph, feeds, "
        "notifications with FCM, media uploads, and Socket.IO chat (on /socket.io)."
    ),
)

register_exception_handlers(api)
api.middleware("http")(request_context_middleware)
api.include_router(health.router)
api.include_router(api_router, prefix=settings.api_v1_prefix)

# Phase 7: what Uvicorn runs. /socket.io/... goes to the Socket.IO server
# (chat in real time, app/realtime/server.py); everything else to FastAPI,
# including its startup/shutdown (the lifespan above). One process, one port.
socket_app = socketio.ASGIApp(sio, other_asgi_app=api, socketio_path="socket.io")


async def app(scope, receive, send):
    """
    Behind a path prefix (EC2: https://<domain>/connecthub/, uvicorn
    --root-path /connecthub), Uvicorn puts the prefix in scope["path"]:
    "/connecthub/socket.io/...". Socket.IO only answers "/socket.io/...", so
    take the prefix off for its requests. FastAPI handles the prefix itself.
    Without a prefix (local, Docker) nothing changes.
    """
    root_path = scope.get("root_path", "").rstrip("/")
    if root_path and scope["type"] in ("http", "websocket"):
        path = scope["path"]
        if path == root_path + "/socket.io" or path.startswith(root_path + "/socket.io/"):
            scope = {**scope, "path": path[len(root_path):]}
    await socket_app(scope, receive, send)

# EC2, behind https://<domain>/<app>/: Swagger's Authorize posts to the login
# URL under that prefix, not the site's root (app/core/openapi_paths.py).
from app.core.openapi_paths import serve_openapi_with_prefix  # noqa: E402

serve_openapi_with_prefix(api)
