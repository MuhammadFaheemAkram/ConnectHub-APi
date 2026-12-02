"""
FastAPI dependencies (dependency injection), carried over from Momentum.

    Authorization: Bearer <token>
        -> get_current_user()   401 no/bad token · 403 disabled account

    X-Installation-ID: <uuid>
        -> InstallationId       which app installation is calling (login only, for now)

ASYNC: every dependency here is `async def`. A plain `def` dependency would
be sent to the thread pool on every request, a hop we don't need.

Android analogy: Hilt. A route asks for `ProfileServiceDep` and FastAPI builds
the chain (database session -> current user -> service) for each request.
FastAPI caches a dependency WITHIN one request: get_current_user and the
service share the same database session.
"""

import uuid
from typing import Annotated

from fastapi import Depends, Header, Query
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.cursor import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE, Cursor, decode_optional
from app.core.database import get_db
from app.core.exceptions import ForbiddenError, UnauthorizedError
from app.core.security import InvalidTokenError, decode_access_token
from app.models import User
from app.repositories import UserRepository
from app.services import (
    AuthService,
    CommentService,
    DeviceService,
    GraphService,
    PostService,
    ProfileService,
    SettingsService,
)
from app.services.account_service import AccountService, AdminAccountService, refuse_disabled
from app.services.report_service import ModerationService, ReportService

# "An AsyncSession, created by get_db()".
DbSession = Annotated[AsyncSession, Depends(get_db)]

# Reads "Authorization: Bearer <token>". tokenUrl adds Swagger's "Authorize"
# button. auto_error=False: we raise OUR 401 (the one error shape).
oauth2_scheme = OAuth2PasswordBearer(tokenUrl=f"{settings.api_v1_prefix}/auth/login", auto_error=False)

INVALID_TOKEN_MESSAGE = "Invalid or expired token. Please log in again."


async def get_current_user(
    db: DbSession,
    token: Annotated[str | None, Depends(oauth2_scheme)],
) -> User:
    """The bearer token -> the logged-in User (loaded fresh on every request)."""
    if token is None:
        raise UnauthorizedError("Not authenticated. Log in and send 'Authorization: Bearer <token>'.")

    try:
        user_id = decode_access_token(token)  # microseconds of CPU: fine on the loop
    except InvalidTokenError:
        raise UnauthorizedError(INVALID_TOKEN_MESSAGE)

    user = await UserRepository(db).get_by_id(user_id)
    if user is None:
        raise UnauthorizedError(INVALID_TOKEN_MESSAGE)
    refuse_disabled(user, INVALID_TOKEN_MESSAGE)  # Phase 8: 403 ACCOUNT_SUSPENDED, or 401 while being deleted
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


async def get_admin_user(user: CurrentUser) -> User:
    """Phase 8: the /admin routes. 403 for everyone else (set admins with scripts/make_admin.py)."""
    if not user.is_admin:
        raise ForbiddenError("Moderators only.")
    return user


AdminUser = Annotated[User, Depends(get_admin_user)]


async def get_installation_id(
    x_installation_id: Annotated[
        uuid.UUID | None,
        Header(
            alias="X-Installation-ID",
            description="The app installation's id (a UUID the app generates once and keeps). "
            "Sent at login so logging out can stop this device's pushes.",
        ),
    ] = None,
) -> uuid.UUID | None:
    """Missing = an unknown client (Swagger, curl): the session isn't tied to a device."""
    return x_installation_id


InstallationId = Annotated[uuid.UUID | None, Depends(get_installation_id)]


# ------------------------------------------------------------------ paging


class PageParams:
    """?cursor=...&limit=20 on every list (Phase 2). A bad cursor -> 422 INVALID_CURSOR."""

    def __init__(self, cursor: Cursor | None, limit: int):
        self.cursor = cursor
        self.limit = limit


async def get_page_params(
    cursor: Annotated[str | None, Query(description="`nextCursor` from the previous page. Leave out for page 1.")] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
) -> PageParams:
    return PageParams(decode_optional(cursor), limit)


PageQuery = Annotated[PageParams, Depends(get_page_params)]


# ------------------------------------------------------------------ services


async def get_auth_service(db: DbSession) -> AuthService:
    return AuthService(db)


async def get_profile_service(db: DbSession, user: CurrentUser) -> ProfileService:
    return ProfileService(db, user)


async def get_graph_service(db: DbSession, user: CurrentUser) -> GraphService:
    return GraphService(db, user)


async def get_post_service(db: DbSession, user: CurrentUser) -> PostService:
    return PostService(db, user)


async def get_comment_service(db: DbSession, user: CurrentUser) -> CommentService:
    return CommentService(db, user)


async def get_settings_service(db: DbSession, user: CurrentUser) -> SettingsService:
    return SettingsService(db, user)


async def get_device_service(db: DbSession, user: CurrentUser) -> DeviceService:
    return DeviceService(db, user)


AuthServiceDep = Annotated[AuthService, Depends(get_auth_service)]
ProfileServiceDep = Annotated[ProfileService, Depends(get_profile_service)]
GraphServiceDep = Annotated[GraphService, Depends(get_graph_service)]
PostServiceDep = Annotated[PostService, Depends(get_post_service)]
CommentServiceDep = Annotated[CommentService, Depends(get_comment_service)]
SettingsServiceDep = Annotated[SettingsService, Depends(get_settings_service)]
DeviceServiceDep = Annotated[DeviceService, Depends(get_device_service)]


# Phase 8: safety.
async def get_report_service(db: DbSession, user: CurrentUser) -> ReportService:
    return ReportService(db, user)


async def get_moderation_service(db: DbSession, admin: AdminUser) -> ModerationService:
    return ModerationService(db, admin)


async def get_account_service(db: DbSession, user: CurrentUser) -> AccountService:
    return AccountService(db, user)


async def get_admin_account_service(db: DbSession, admin: AdminUser) -> AdminAccountService:
    return AdminAccountService(db, admin)


ReportServiceDep = Annotated[ReportService, Depends(get_report_service)]
ModerationServiceDep = Annotated[ModerationService, Depends(get_moderation_service)]
AccountServiceDep = Annotated[AccountService, Depends(get_account_service)]
AdminAccountServiceDep = Annotated[AdminAccountService, Depends(get_admin_account_service)]

