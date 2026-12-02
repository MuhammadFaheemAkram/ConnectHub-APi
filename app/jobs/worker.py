"""
THE WORKER (Phase 4, from Momentum): a separate process that runs background jobs, with arq.

    arq app.jobs.worker.WorkerSettings          (next to the API: `fastapi dev` / uvicorn)

arq is a job queue on Redis: the API enqueues "fanout_post(<id>)", any
worker process picks it up; cron jobs run on a schedule (with a lock in
Redis, so two worker processes don't both run them). See Momentum's worker
for the full tour (graceful shutdown, retries, why important work is also
a ROW in PostgreSQL and not only a message in Redis).

Phase 4's jobs: app/jobs/feed_jobs.py (only used with FEED_STRATEGY=hybrid).
Phase 5's jobs: app/jobs/notification_jobs.py (activities -> notifications ->
FCM pushes). From Phase 5 on, the worker must run next to the API.
Phase 6's jobs: app/jobs/media_jobs.py (process uploads, clean up unused ones).
Phase 7's job: app/jobs/chat_jobs.py (the push for messages a phone didn't confirm).
"""

import logging

from arq import cron

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.logging import setup_logging
from app.core.queue import redis_settings
from app.core.push import get_sender
from app.jobs.feed_jobs import backfill_follow, fanout_post, prune_author, sweep_pending_fanouts, trim_timelines
from app.jobs.account_jobs import delete_account, sweep_deletions
from app.jobs.chat_jobs import chat_push_fallback
from app.jobs.media_jobs import cleanup_media, process_media
from app.jobs.notification_jobs import (
    process_activity,
    prune_stale_devices,
    push_notifications,
    refresh_hashtag_stats,
    sweep_activities,
    sweep_pushes,
)


async def startup(ctx: dict) -> None:
    setup_logging(settings.log_level, settings.log_json)
    # arq's CLI gives its own logger a handler; without this, each of its lines
    # would ALSO reach ours (the root logger) and be printed twice.
    logging.getLogger("arq").propagate = False
    ctx["sessions"] = SessionLocal
    # Phase 5: the push sender (FCM or log), created once: initializing the
    # Firebase app reads the service-account key and sets up its HTTP client.
    ctx["push"] = get_sender()
    # Phase 8: the worker has no web server, so prometheus_client runs a tiny
    # one (a thread) for Prometheus to scrape: push results, by kind and result.
    if settings.worker_metrics_port:
        from prometheus_client import start_http_server

        start_http_server(settings.worker_metrics_port)


async def shutdown(ctx: dict) -> None:
    from app.core.database import engine

    await engine.dispose()


class WorkerSettings:
    """What `arq app.jobs.worker.WorkerSettings` reads."""

    functions = [
        fanout_post,
        backfill_follow,
        prune_author,
        process_activity,
        push_notifications,
        process_media,
        chat_push_fallback,
        delete_account,  # Phase 8
    ]
    cron_jobs = [
        cron(sweep_pending_fanouts, second={0, 10, 20, 30, 40, 50}, run_at_startup=True),
        cron(trim_timelines, hour=3, minute=41, second=0),  # nightly, UTC
        cron(sweep_activities, second={5, 15, 25, 35, 45, 55}, run_at_startup=True),
        cron(sweep_pushes, second={20, 50}),
        cron(prune_stale_devices, hour=4, minute=7, second=0),  # nightly, UTC
        cron(refresh_hashtag_stats, minute={1, 11, 21, 31, 41, 51}, second=30, run_at_startup=True),
        cron(cleanup_media, minute=17, second=0),  # hourly
        cron(sweep_deletions, minute={3, 8, 13, 18, 23, 28, 33, 38, 43, 48, 53, 58}, second=40),  # Phase 8
    ]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = redis_settings()
    max_jobs = settings.worker_max_jobs
    job_completion_wait = settings.worker_shutdown_wait_seconds
    job_timeout = 300
    keep_result = 3600  # a finished job's id is remembered an hour: re-enqueues of it are ignored
