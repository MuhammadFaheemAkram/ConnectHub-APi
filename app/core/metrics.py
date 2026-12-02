"""
PROMETHEUS METRICS (Phase 8, from Momentum): GET /metrics on every API
process, and a small metrics server in the worker (WORKER_METRICS_PORT).

Logs answer "what happened to THIS request?". Metrics answer "how is the
system doing?": numbers over time, cheap enough to keep, graph and alert on
("p95 of POST /posts above 300 ms for 5 minutes", "push failures > 5%").
Prometheus PULLS: it calls /metrics every ~15 s.

THREE KINDS
    Counter    only goes up (requests, messages, pushes). Prometheus computes rates.
    Histogram  observations in buckets (latency); p50/p95 are estimated from them,
               across every instance at once.
    Gauge      a value right now (open sockets, jobs waiting). Measured at
               scrape time (live_gauges in app/api/routes/health.py).

LABELS: every combination is a separate time series, so labels have few
values: the route TEMPLATE ("/api/v1/posts/{post_id}"), never the real path,
and never a user id, handle or request id.

ONE PROCESS PER CONTAINER (unlike Momentum's `uvicorn --workers 2`): in
docker-compose.yml each API replica is ONE Uvicorn process, and Prometheus
finds every replica by DNS and scrapes each one. So no multiprocess mode,
and per-process values like "sockets open HERE" stay meaningful: the sum
over replicas is the total, and an uneven split shows up immediately.
"""

from prometheus_client import REGISTRY, CollectorRegistry, Counter, Histogram, generate_latest
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import Collector

# --------------------------------------------------------------------- HTTP

HTTP_REQUESTS = Counter(
    "connecthub_http_requests",  # exposed as connecthub_http_requests_total
    "HTTP requests served.",
    ["method", "route", "status"],
)
HTTP_LATENCY = Histogram(
    "connecthub_http_request_duration_seconds",
    "Time until the response starts, by endpoint.",
    ["method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)

# --------------------------------------------------------------------- sockets (Phase 7)

SOCKET_CONNECTS = Counter(
    "connecthub_socket_connects",
    "Socket.IO connection attempts: accepted or refused (bad token, disabled account).",
    ["result"],
)
SOCKET_EVENTS = Counter(
    "connecthub_socket_events",
    "Socket.IO events handled, by event and result (ok, or the error code in the ack).",
    ["event", "result"],
)
SOCKET_EVENT_LATENCY = Histogram(
    "connecthub_socket_event_duration_seconds",
    "Time to handle a Socket.IO event until its ack, by event.",
    ["event"],
    buckets=(0.002, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5),
)
CHAT_MESSAGES = Counter(
    "connecthub_chat_messages",
    "New chat messages saved (resends not counted), by how they arrived.",
    ["transport"],  # socket | rest
)

# --------------------------------------------------------------------- safety (Phase 8)

RATE_LIMITED = Counter(
    "connecthub_rate_limited",
    "Actions refused by the per-account content limits (app/core/content_limits.py).",
    ["action"],
)
REPORTS = Counter("connecthub_reports", "New reports, by target type.", ["target"])

# --------------------------------------------------------------------- worker

PUSHES = Counter(
    "connecthub_pushes",
    "Push messages handed to FCM (one per device), by kind and result.",
    ["kind", "result"],  # kind: notification | chat; result: ok | retry | dead_token | failed
)


def count_push_results(kind: str, results) -> None:
    """One counter step per device from a PushSender.send() result list."""
    for result in results:
        if result.ok:
            outcome = "ok"
        elif result.dead_token:
            outcome = "dead_token"
        elif result.retry:
            outcome = "retry"
        else:
            outcome = "failed"
        PUSHES.labels(kind, outcome).inc()


# --------------------------------------------------------------------- output


def route_label(scope: dict) -> str:
    """
    The matched route's full TEMPLATE ("/api/v1/posts/{post_id}"), or
    "unmatched" (404s: any path a scanner tries).

    FastAPI gives the template WITHOUT the include_router prefix; the real
    path ends with as many segments as the template has, so the prefix is
    what comes before them (Momentum's first metrics test found this).
    """
    template = getattr(scope.get("route"), "path_format", None)
    if template is None:
        return "unmatched"
    prefix = scope["path"].rsplit("/", template.count("/"))[0]
    return prefix + template


class _Snapshot(Collector):
    """Gauges measured just now for this scrape."""

    def __init__(self, gauges: list[GaugeMetricFamily]):
        self.gauges = gauges

    def collect(self):
        return iter(self.gauges)


def render(live: list[GaugeMetricFamily]) -> bytes:
    """The /metrics body: this process's counters and histograms + the live gauges."""
    snapshot = CollectorRegistry()
    snapshot.register(_Snapshot(live))
    return generate_latest(REGISTRY) + generate_latest(snapshot)
