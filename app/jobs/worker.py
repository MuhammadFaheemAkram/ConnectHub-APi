"""
THE WORKER (Phase 4, from Momentum): a separate process that runs background jobs, with arq.

    arq app.jobs.worker.WorkerSettings          (next to the API: `fastapi dev` / uvicorn)

arq is a job queue on Redis: the API enqueues "fanout_post(<id>)", any
worker process picks it up; cron jobs run on a schedule (with a lock in
Redis, so two worker processes don't both run them). See Momentum's worker
for the full tour (graceful shutdown, retries, why important work is also
a ROW in PostgreSQL and not only a message in Redis).

Phase 4's jobs: app/jobs/feed_jobs.py. Phase 5 adds notifications and FCM.
"""

import logging

from arq import cron

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.logging import setup_logging
from app.core.queue import redis_settings
from app.jobs.feed_jobs import backfill_follow, fanout_post, prune_author, sweep_pending_fanouts, trim_timelines


async def startup(ctx: dict) -> None:
    setup_logging(settings.log_level, settings.log_json)
    # arq's CLI gives its own logger a handler; without this, each of its lines
    # would ALSO reach ours (the root logger) and be printed twice.
    logging.getLogger("arq").propagate = False
    ctx["sessions"] = SessionLocal


async def shutdown(ctx: dict) -> None:
    from app.core.database import engine

    await engine.dispose()


class WorkerSettings:
    """What `arq app.jobs.worker.WorkerSettings` reads."""

    functions = [fanout_post, backfill_follow, prune_author]
    cron_jobs = [
        cron(sweep_pending_fanouts, second={0, 10, 20, 30, 40, 50}, run_at_startup=True),
        cron(trim_timelines, hour=3, minute=41, second=0),  # nightly, UTC
    ]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = redis_settings()
    max_jobs = settings.worker_max_jobs
    job_completion_wait = settings.worker_shutdown_wait_seconds
    job_timeout = 300
    keep_result = 3600  # a finished job's id is remembered an hour: re-enqueues of it are ignored
