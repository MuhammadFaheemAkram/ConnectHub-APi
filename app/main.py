"""
Application entry point.

Run (project root, virtual env active):
    fastapi dev app/main.py --port 8006

Docs:  http://127.0.0.1:8006/docs
(8000 Movie, 8001 SpendWise, 8002 Evently, 8003/8005 fake push providers, 8004 Momentum.)

ONE PROCESS, ONE EVENT LOOP (as in Evently and Momentum): every `async def`
endpoint runs on it, taking turns at each `await`.
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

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

# Configure logging FIRST, so everything below can log.
setup_logging(settings.log_level, settings.log_json)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Startup before `yield`, shutdown after it. Phase 7 adds Socket.IO here."""
    yield  # the app serves requests while we're paused here
    await close_queue()
    await close_redis()
    await engine.dispose()


app = FastAPI(
    lifespan=lifespan,
    title=settings.app_name,
    version="0.1.0",
    description=(
        "Async FastAPI backend for the ConnectHub social apps (Android and iOS): "
        "profiles with @handles, devices and push tokens; later the social graph, feeds, "
        "notifications with FCM, Socket.IO chat and media uploads."
    ),
)

register_exception_handlers(app)
app.middleware("http")(request_context_middleware)
app.include_router(health.router)
app.include_router(api_router, prefix=settings.api_v1_prefix)
