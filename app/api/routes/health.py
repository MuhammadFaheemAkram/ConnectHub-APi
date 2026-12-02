"""
Operations endpoints, outside /api/v1 on purpose: load balancers and Docker
health checks call them without a user token. (From Momentum; Redis joins
/ready in Phase 4, Prometheus /metrics in Phase 8.)

    GET /health    LIVENESS: the process answers. Always 200 (the database
                   status is shown, not enforced: restarting the API doesn't
                   fix a database that's down).
    GET /ready     READINESS: should this instance get traffic? 503 when
                   PostgreSQL is unreachable.
    GET /metrics   PROMETHEUS (Phase 8): this process's counters + live gauges
                   (app/core/metrics.py). With METRICS_TOKEN set, it needs
                   "Authorization: Bearer <token>" (the numbers reveal traffic).
"""

import asyncio
import hmac
import logging

from fastapi import APIRouter, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST
from prometheus_client.core import GaugeMetricFamily
from redis.exceptions import RedisError
from sqlalchemy import text

from app.api.deps import DbSession
from app.core.config import settings
from app.core.exceptions import UnauthorizedError
from app.core.metrics import render
from app.core.redis import get_redis
from app.schemas import HealthResponse, ReadyResponse

router = APIRouter(tags=["Health"])
logger = logging.getLogger(__name__)

CHECK_TIMEOUT_SECONDS = 2  # a readiness probe must answer quickly, even when a dependency hangs


@router.get("/health", response_model=HealthResponse)
async def health_check(db: DbSession):
    try:
        await db.execute(text("SELECT 1"))
        database_status = "ok"
    except Exception:
        database_status = "unavailable"
    return HealthResponse(status="ok", database=database_status)


@router.get("/ready", response_model=ReadyResponse, responses={503: {"model": ReadyResponse}})
async def readiness(db: DbSession, response: Response):
    try:
        await asyncio.wait_for(db.execute(text("SELECT 1")), CHECK_TIMEOUT_SECONDS)
        postgres = "ok"
    except Exception as error:  # noqa: BLE001 - any failure means "not available"
        logger.warning("Readiness check failed: %s", type(error).__name__)
        postgres = "unavailable"
    if postgres != "ok":
        response.status_code = 503
        return ReadyResponse(status="not_ready", postgres=postgres)
    return ReadyResponse(status="ready", postgres=postgres)


@router.get("/metrics", include_in_schema=False)
async def metrics(request: Request, db: DbSession):
    if settings.metrics_token:  # unset or empty = open (development)
        sent = request.headers.get("Authorization", "")
        # compare_digest takes the same time whatever the input: the token
        # can't be guessed one character at a time from response timings.
        if not hmac.compare_digest(sent.encode(), f"Bearer {settings.metrics_token}".encode()):
            raise UnauthorizedError("Metrics need the metrics token.")
    return Response(render(await live_gauges(db)), media_type=CONTENT_TYPE_LATEST)


ARQ_QUEUE_KEY = "arq:queue"  # arq's queue: a sorted set of job ids (score = when to run)

# The backlogs right now. Every query uses a small PARTIAL index (only the
# rows still waiting), so a scrape every 15 s costs next to nothing.
BACKLOG_SQL = text(
    """
    SELECT
      (SELECT count(*) FROM activities WHERE processed_at IS NULL) AS activities,
      (SELECT coalesce(extract(epoch FROM now() - min(created_at)), 0)
         FROM activities WHERE processed_at IS NULL) AS activities_lag,
      (SELECT count(*) FROM notifications WHERE push_state = 'PENDING') AS pushes,
      (SELECT coalesce(extract(epoch FROM now() - min(created_at)), 0)
         FROM posts WHERE fanout_status = 'PENDING') AS fanout_lag,
      (SELECT count(*) FROM reports WHERE status = 'OPEN') AS reports,
      (SELECT count(*) FROM users WHERE disabled_reason = 'DELETING') AS deleting
    """
)


async def live_gauges(db) -> list[GaugeMetricFamily]:
    from app.realtime.server import local_sockets

    gauges = [
        GaugeMetricFamily(
            "connecthub_socket_connections",
            "Socket.IO connections open on THIS process (sum over instances = everyone online).",
            value=len(local_sockets),
        )
    ]
    try:
        jobs = await asyncio.wait_for(get_redis().zcard(ARQ_QUEUE_KEY), CHECK_TIMEOUT_SECONDS)
        gauges.append(GaugeMetricFamily("connecthub_queue_jobs", "Jobs waiting in the arq queue.", value=jobs))
    except (RedisError, OSError, TimeoutError) as error:
        logger.warning("Metrics: queue depth unavailable (%s)", type(error).__name__)

    row = (await db.execute(BACKLOG_SQL)).one()
    await db.rollback()  # read-only
    for name, help_text, value in (
        ("connecthub_activities_unprocessed", "Activities not turned into notifications yet.", row.activities),
        (
            "connecthub_activities_lag_seconds",
            "Age of the oldest unprocessed activity (grows = the worker is down or stuck).",
            row.activities_lag,
        ),
        ("connecthub_pushes_pending", "Notifications waiting to be pushed.", row.pushes),
        (
            "connecthub_fanout_lag_seconds",
            "Age of the oldest post waiting for fan-out (hybrid feed only; 0 = nothing waiting).",
            row.fanout_lag,
        ),
        ("connecthub_reports_open", "Reports waiting for a moderator.", row.reports),
        ("connecthub_accounts_deleting", "Accounts the deletion job hasn't finished.", row.deleting),
    ):
        gauges.append(GaugeMetricFamily(name, help_text, value=float(value)))
    return gauges

