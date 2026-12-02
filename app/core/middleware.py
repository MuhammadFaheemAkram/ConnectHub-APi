"""
Request middleware (carried over from Momentum): runs around EVERY request.

    request in  -> pick a request id -> call the endpoint -> add X-Request-ID
                   to the response -> log one line: method, path, status, time

The REQUEST ID ties everything about one request together: the log lines
it produced, and the error the app received. When a user reports "posting
failed", the app can show or send the X-Request-ID from the response, and
you can find exactly that request in the logs.

If the client sends its own X-Request-ID, we keep it (letters, digits,
- _ . only; max 64), so the same id appears on both sides.

Phase 8: the same measurement also feeds the Prometheus metrics (app/core/metrics.py).

Android analogy: an OkHttp Interceptor, but on the server side.
"""

import logging
import re
import time
import uuid

from fastapi import Request, Response

from app.core.logging import request_id_var
from app.core.metrics import HTTP_LATENCY, HTTP_REQUESTS, route_label

REQUEST_ID_HEADER = "X-Request-ID"
VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

logger = logging.getLogger("app.requests")


def choose_request_id(incoming: str | None) -> str:
    if incoming is not None and VALID_REQUEST_ID.match(incoming):
        return incoming
    return uuid.uuid4().hex


async def request_context_middleware(request: Request, call_next) -> Response:
    """Wraps every request: request id in, X-Request-ID out, one log line."""
    request_id = choose_request_id(request.headers.get(REQUEST_ID_HEADER))
    request_id_var.set(request_id)
    started = time.perf_counter()

    try:
        response = await call_next(request)
    except Exception:
        # An unexpected error: the 500 handler (app/core/exceptions.py)
        # logs the traceback and builds the response. Just log the line here.
        log_request(request, 500, started)
        raise

    response.headers[REQUEST_ID_HEADER] = request_id
    log_request(request, response.status_code, started)
    return response


def log_request(request: Request, status_code: int, started: float) -> None:
    """One log line AND the metrics (Phase 8), from the same measurement."""
    seconds = time.perf_counter() - started
    duration_ms = round(seconds * 1000, 1)
    # The route TEMPLATE as label, never the real path (app/core/metrics.py).
    # Known only after routing, which is why this runs after call_next.
    route = route_label(request.scope)
    HTTP_REQUESTS.labels(request.method, route, str(status_code)).inc()
    HTTP_LATENCY.labels(request.method, route).observe(seconds)
    # The path only, never the query string: it can contain search text or
    # other personal data. (And never headers: Authorization holds the token.)
    path = request.url.path
    logger.info(
        "%s %s %s %sms",
        request.method,
        path,
        status_code,
        duration_ms,
        extra={"method": request.method, "path": path, "status": status_code, "duration_ms": duration_ms},
    )
