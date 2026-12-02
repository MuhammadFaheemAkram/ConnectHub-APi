"""
Our own error types, and how EVERY error becomes an HTTP response.
(Carried over from Momentum, which took it from Evently and SpendWise Phase 7.)

Services raise plain Python errors (they don't know about HTTP):

    raise NotFoundError("User not found.")

and every error the API returns has ONE shape:

    {"detail": "User not found.", "code": "NOT_FOUND", "requestId": "5f2c9a..."}

Validation errors add the list of bad fields:

    {"detail": "Some fields are invalid.", "code": "VALIDATION_ERROR",
     "errors": [{"field": "handle", "location": "body", "message": "..."}], "requestId": "..."}

The codes:
    VALIDATION_ERROR (422)  BUSINESS_RULE (422)  UNAUTHORIZED (401)  FORBIDDEN (403)
    NOT_FOUND (404)  METHOD_NOT_ALLOWED (405)  CONFLICT (409)
    RATE_LIMITED (429, with Retry-After)  SERVER_BUSY (503)  INTERNAL_ERROR (500)
    New in ConnectHub (Phase 1): two kinds of 409 the apps show next to a field
    EMAIL_TAKEN (409)   sign-up with an email that already has an account
    HANDLE_TAKEN (409)  PATCH /me/profile with a @handle someone else has
    New in Phase 2:
    BLOCKED (409)          following someone YOU blocked (unblock first)
    INVALID_CURSOR (422)   a page cursor we didn't make (app/core/cursor.py)
    New in Phase 5:  SEARCH_TIMEOUT (503)
    New in Phase 6 (uploads):
    FILE_TOO_LARGE (413)   the declared size is over the limit
    UPLOAD_MISSING (409)   "complete" before the file reached the storage
    MEDIA_NOT_READY (409)  attaching an image the worker hasn't finished (or that FAILED)
    MEDIA_IN_USE (409)     attaching an image that is already on a post / avatar

WHY SPECIFIC CODES? The phone shouldn't parse English text to know which
field to mark red. `code` is the contract; `detail` is for people.
"""

import logging

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.logging import request_id_var

logger = logging.getLogger(__name__)


class AppError(Exception):
    """Base class for every error we raise on purpose."""

    status_code = status.HTTP_400_BAD_REQUEST
    code = "BAD_REQUEST"
    # Extra HTTP response headers.
    headers: dict[str, str] | None = None

    def __init__(self, message: str, errors: list[dict] | None = None):
        super().__init__(message)
        self.message = message
        # An optional list of every problem found, in the same
        # {"field", "location", "message"} shape as validation errors.
        self.errors = errors


class UnauthorizedError(AppError):
    """401: "We don't know who you are"."""

    status_code = status.HTTP_401_UNAUTHORIZED
    code = "UNAUTHORIZED"
    headers = {"WWW-Authenticate": "Bearer"}


class ForbiddenError(AppError):
    """403: "We know who you are, but you're not allowed to do this"."""

    status_code = status.HTTP_403_FORBIDDEN
    code = "FORBIDDEN"


class AccountSuspendedError(ForbiddenError):
    """
    Phase 8: a moderator suspended this account. Its own code, so the apps can
    show "Your account has been suspended" and go back to the login screen
    (instead of a generic "forbidden").
    """

    code = "ACCOUNT_SUSPENDED"


class BusinessRuleError(AppError):
    """422: well-formed JSON that breaks a rule needing the database to check."""

    status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
    code = "BUSINESS_RULE"


class NotFoundError(AppError):
    """The requested item does not exist (or isn't visible to you) -> 404."""

    status_code = status.HTTP_404_NOT_FOUND
    code = "NOT_FOUND"


class ConflictError(AppError):
    """The request clashes with existing data -> 409."""

    status_code = status.HTTP_409_CONFLICT
    code = "CONFLICT"


class EmailTakenError(ConflictError):
    """Sign-up with an email that already has an account."""

    code = "EMAIL_TAKEN"


class HandleTakenError(ConflictError):
    """Another account already uses this @handle."""

    code = "HANDLE_TAKEN"


class BlockedError(ConflictError):
    """You blocked this person: unblock before following them (Phase 2)."""

    code = "BLOCKED"


class FileTooLargeError(AppError):
    status_code = 413
    code = "FILE_TOO_LARGE"


class UploadMissingError(ConflictError):
    code = "UPLOAD_MISSING"


class MediaNotReadyError(ConflictError):
    code = "MEDIA_NOT_READY"


class MediaInUseError(ConflictError):
    code = "MEDIA_IN_USE"


class RateLimitedError(AppError):
    """
    429 Too Many Requests. `Retry-After` says how many seconds until
    the client may try again (app/core/rate_limit.py).
    """

    status_code = 429
    code = "RATE_LIMITED"

    def __init__(self, message: str, retry_after_seconds: int):
        super().__init__(message)
        self.headers = {"Retry-After": str(retry_after_seconds)}


# Codes for errors raised by FastAPI / Starlette themselves (unknown URL, wrong method).
CODES_BY_STATUS = {
    400: "BAD_REQUEST",
    401: "UNAUTHORIZED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    409: "CONFLICT",
    422: "VALIDATION_ERROR",
}


def error_response(
    status_code: int,
    code: str,
    detail: str,
    headers: dict[str, str] | None = None,
    errors: list[dict] | None = None,
) -> JSONResponse:
    """Build the one error shape. Every handler below goes through here."""
    request_id = request_id_var.get()
    content: dict = {"detail": detail, "code": code}
    if errors is not None:
        content["errors"] = errors
    content["requestId"] = request_id

    all_headers = {"X-Request-ID": request_id}
    if headers:
        all_headers.update(headers)
    return JSONResponse(status_code=status_code, content=content, headers=all_headers)


def describe_validation_errors(error: RequestValidationError) -> list[dict]:
    """
    Pydantic's raw errors -> a short, safe list for clients.
    SECURITY: the raw error includes the `input` the client sent (it could be
    a password). We never send it back.
    """
    results = []
    for raw in error.errors():
        location = raw["loc"]
        field_parts = []
        for part in location[1:]:  # location[0] is "body" / "query" / "path" / "header"
            field_parts.append(str(part))
        message = raw["msg"]
        message = message.removeprefix("Value error, ")
        results.append(
            {
                "field": ".".join(field_parts) or None,
                "location": str(location[0]) if location else None,
                "message": message,
            }
        )
    return results


def register_exception_handlers(app: FastAPI) -> None:
    """Attach the handlers to the app (called once from main.py)."""

    @app.exception_handler(AppError)
    async def handle_app_error(request: Request, error: AppError) -> JSONResponse:
        return error_response(error.status_code, error.code, error.message, headers=error.headers, errors=error.errors)

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(request: Request, error: RequestValidationError) -> JSONResponse:
        return error_response(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "VALIDATION_ERROR",
            "Some fields are invalid.",
            errors=describe_validation_errors(error),
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_error(request: Request, error: StarletteHTTPException) -> JSONResponse:
        code = CODES_BY_STATUS.get(error.status_code, "HTTP_ERROR")
        return error_response(error.status_code, code, str(error.detail), headers=error.headers)

    @app.exception_handler(IntegrityError)
    async def handle_integrity_error(request: Request, error: IntegrityError) -> JSONResponse:
        # Safety net: the DATABASE rejected the write (unique / foreign key / check rule).
        logger.warning("Database constraint rejected a write: %s", error.orig)
        return error_response(status.HTTP_409_CONFLICT, "CONFLICT", "The request conflicts with existing data.")

    @app.exception_handler(PoolTimeoutError)
    async def handle_pool_timeout(request: Request, error: PoolTimeoutError) -> JSONResponse:
        """
        Every database connection stayed busy for `pool_timeout` seconds, so
        this request gave up waiting. The server is overloaded right now:
        503 (the client may retry) + Retry-After (how soon).
        """
        logger.warning("No free database connection within the pool timeout")
        return error_response(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "SERVER_BUSY",
            "The server is busy. Please try again in a moment.",
            headers={"Retry-After": "2"},
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, error: Exception) -> JSONResponse:
        """A BUG: log the traceback for us, send the client nothing internal."""
        logger.exception("Unhandled error on %s %s", request.method, request.url.path)
        return error_response(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "INTERNAL_ERROR",
            "Something went wrong on our side. Please try again later.",
        )
