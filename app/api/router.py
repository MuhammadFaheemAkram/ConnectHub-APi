"""
Collects all versioned routers. main.py mounts this under /api/v1.
New feature later? Add its router file and one include_router line here.
"""

from fastapi import APIRouter

from app.api.routes import (
    admin,
    auth,
    conversations,
    feed,
    me,
    media,
    notifications,
    posts,
    reports,
    search,
    settings,
    users,
)

api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(me.router)
api_router.include_router(users.router)
api_router.include_router(posts.router)
api_router.include_router(feed.router)
api_router.include_router(conversations.router)
api_router.include_router(media.router)
api_router.include_router(notifications.router)
api_router.include_router(search.router)
api_router.include_router(settings.router)
api_router.include_router(reports.router)  # Phase 8
api_router.include_router(admin.router)  # Phase 8
