"""
The API's side of the job queue (Phase 4, from Momentum): how a request
STARTS a background job.

arq's create_pool() gives an ArqRedis: a Redis client with enqueue_job().
One per process, created lazily, closed at shutdown (app/main.py). The
worker process (app/jobs/worker.py) has its own.

BEST EFFORT, ON PURPOSE: the request first COMMITS its row (a new post with
fanout_status = PENDING), THEN enqueues "fan this post out". If Redis is
down, or the process dies between the two, the row still says PENDING, and
the worker's sweeper re-enqueues it within seconds (app/jobs/feed_jobs.py:
sweep_pending_fanouts). Meanwhile readers don't miss the post: a PENDING
post is pulled at read time (app/repositories/feed_repository.py). So a
failed enqueue is logged, never an error for the user.

The job id ("fanout:<post id>") makes enqueueing idempotent: arq ignores a
job whose id is already queued, running, or recently finished.
"""

import logging

from arq import create_pool
from arq.connections import ArqRedis, RedisSettings
from redis.exceptions import RedisError

from app.core.config import settings

logger = logging.getLogger(__name__)

_queue: ArqRedis | None = None


def redis_settings() -> RedisSettings:
    """arq's connection settings, from the same REDIS_URL as the cache."""
    return RedisSettings.from_dsn(settings.redis_url)


async def enqueue(function: str, *args: object, job_id: str, defer_seconds: float = 0) -> bool:
    """Start a background job (now, or `defer_seconds` later). False (and a warning) if Redis can't be reached."""
    global _queue
    try:
        if _queue is None:
            _queue = await create_pool(redis_settings())
        await _queue.enqueue_job(function, *args, _job_id=job_id, _defer_by=defer_seconds or None)
        return True
    except (RedisError, OSError) as error:
        logger.warning("Could not enqueue %s (%s); the sweeper will pick it up", job_id, type(error).__name__)
        return False


async def close_queue() -> None:
    global _queue
    if _queue is not None:
        await _queue.aclose()
        _queue = None
