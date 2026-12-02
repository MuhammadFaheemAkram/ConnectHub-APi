"""
CONTENT RATE LIMITS (Phase 8): how much one ACCOUNT may post, comment,
message, follow and report.

    action     per minute   per day     why
    post           5           100      a person posts a few times a day; a bot floods
    comment       20           500
    message       30         2,000      chat is bursty ("ok" "lol" "see you"), so higher
    follow        30           400      follow/unfollow churn is the classic growth hack
    report        10            50      reports cost a moderator's time

Two windows on purpose: the MINUTE stops floods, the DAY stops a slow bot
that stays just under the minute limit all day long.
Over the limit -> 429 RATE_LIMITED + Retry-After (REST), or the same code in
a Socket.IO ack ({ok: false, error: {code: "RATE_LIMITED", ...}}).

WHY REDIS AND NOT THE POSTGRESQL COUNTERS OF app/core/rate_limit.py
The login limiter (Phase 1) commits one row per attempt in PostgreSQL: fine
for logins (rare, and a failed login must still count). Chat messages are
far more frequent, and a database write per message just for counting is
waste. Redis does it in memory, atomically:

    INCR limit:message:<user>:m:<minute number>     -> 17
    EXPIRE ... 60 NX                                  (the key disappears with its window)

INCR is atomic, so 50 messages at once can't all read "29". Every API
process shares the same Redis, so the limit holds across processes.

FAIL OPEN: if Redis is down, the action is ALLOWED (and logged). Blocking
every post because a counter is unavailable would turn a Redis hiccup into
an outage. The limit is protection, not a correctness rule.

The windows use clock.utc_now() (frozen in tests), and are fixed windows
(the minute 10:15:00-10:15:59). A burst across a window edge can reach 2x
the per-minute limit for a moment; the daily limit bounds the total. A
sliding window would be exact, at more cost: not worth it here.
"""

import logging
import uuid
from dataclasses import dataclass

from redis.exceptions import RedisError

from app.core import clock
from app.core.config import settings
from app.core.exceptions import RateLimitedError
from app.core.redis import get_redis

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ContentLimit:
    per_minute: int
    per_day: int
    message: str


def _limits() -> dict[str, ContentLimit]:
    # Read from settings on each call: tests and .env can change them.
    return {
        "post": ContentLimit(settings.limit_posts_per_minute, settings.limit_posts_per_day, "You're posting too fast."),
        "comment": ContentLimit(
            settings.limit_comments_per_minute, settings.limit_comments_per_day, "You're commenting too fast."
        ),
        "message": ContentLimit(
            settings.limit_messages_per_minute, settings.limit_messages_per_day, "You're sending messages too fast."
        ),
        "follow": ContentLimit(
            settings.limit_follows_per_minute, settings.limit_follows_per_day, "You're following people too fast."
        ),
        "report": ContentLimit(settings.limit_reports_per_minute, settings.limit_reports_per_day, "Too many reports."),
    }


WINDOWS = (("m", 60), ("d", 86_400))


async def check(action: str, user_id: uuid.UUID) -> None:
    """
    Count one `action` by `user_id`; raise RateLimitedError if it goes over
    either window. Call it BEFORE doing the work (a refused post isn't saved).
    """
    if not settings.content_limits_enabled:
        return
    limit = _limits()[action]
    now = int(clock.utc_now().timestamp())
    keys = []
    for name, seconds in WINDOWS:
        keys.append((f"limit:{action}:{user_id}:{name}:{now // seconds}", seconds))
    try:
        pipeline = get_redis().pipeline(transaction=False)
        for key, seconds in keys:
            pipeline.incr(key)
            pipeline.expire(key, seconds, nx=True)
        results = await pipeline.execute()
    except (RedisError, OSError) as error:
        logger.warning("Content limit not checked (%s): allowing %s", type(error).__name__, action)
        return

    counts = (results[0], results[2])
    maxima = (limit.per_minute, limit.per_day)
    for (_, seconds), count, maximum in zip(WINDOWS, counts, maxima):
        if count > maximum:
            from app.core.metrics import RATE_LIMITED

            RATE_LIMITED.labels(action).inc()
            retry_after = seconds - (now % seconds)
            if seconds == 86_400:
                detail = f"{limit.message} You've reached today's limit."
            else:
                detail = f"{limit.message} Please wait a moment."
            raise RateLimitedError(detail, retry_after)
