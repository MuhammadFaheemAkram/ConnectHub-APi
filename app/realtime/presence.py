"""
PRESENCE (Phase 7): who has the app open right now, across ALL server processes.

    presence:user:<user id>   a Redis SET of that person's connected socket ids
    presence:sid:<sid>        one key per socket, EXPIRING after PRESENCE_TTL seconds

ONLINE = at least one of the person's sockets still has its key.

Why both: the set answers "which sockets does Sara have?"; the expiring keys
make a CRASHED server harmless. If a process dies, its disconnect handlers
never run and its sockets stay in the sets, but nobody refreshes their keys
(every live process refreshes its own sockets every PRESENCE_REFRESH
seconds), so they expire and stop counting within a minute.

The app connects the socket when it comes to the foreground and disconnects
when it goes to the background (the rule agreed for ConnectHub), so "online"
means "the app is open". Socket.IO's own heartbeat (SOCKET_PING_INTERVAL)
notices dead connections; the expiring keys clean up after crashed servers.

FAIL OPEN: if Redis can't be reached, everyone counts as OFFLINE: a message
then also goes out as a push (at worst a duplicate notification), never lost.
"""

import logging
import uuid

from redis.exceptions import RedisError

from app.core.redis import get_redis

logger = logging.getLogger(__name__)

PRESENCE_TTL = 60
PRESENCE_REFRESH = 20


def _user_key(user_id) -> str:
    return f"presence:user:{user_id}"


def _sid_key(sid: str) -> str:
    return f"presence:sid:{sid}"


async def add(user_id: uuid.UUID, sid: str) -> None:
    try:
        redis = get_redis()
        await redis.sadd(_user_key(user_id), sid)
        await redis.set(_sid_key(sid), str(user_id), ex=PRESENCE_TTL)
    except (RedisError, OSError) as error:
        logger.warning("Presence: could not record a connection (%s)", type(error).__name__)


async def remove(user_id: uuid.UUID, sid: str) -> None:
    try:
        redis = get_redis()
        await redis.srem(_user_key(user_id), sid)
        await redis.delete(_sid_key(sid))
    except (RedisError, OSError) as error:
        logger.warning("Presence: could not record a disconnect (%s)", type(error).__name__)


async def refresh(sids: list[str]) -> None:
    """Keep this process's live sockets counted (called every PRESENCE_REFRESH seconds)."""
    if not sids:
        return
    try:
        redis = get_redis()
        for sid in sids:
            await redis.expire(_sid_key(sid), PRESENCE_TTL)
    except (RedisError, OSError) as error:
        logger.warning("Presence: refresh failed (%s)", type(error).__name__)


async def sids_of(user_id: uuid.UUID) -> list[str]:
    """Phase 8: every socket id of a person, on any process (to disconnect a suspended account)."""
    try:
        raw_sids = await get_redis().smembers(_user_key(user_id))
    except (RedisError, OSError) as error:
        logger.warning("Presence: lookup failed (%s)", type(error).__name__)
        return []
    return [raw.decode() if isinstance(raw, bytes) else raw for raw in raw_sids]


async def is_online(user_id: uuid.UUID) -> bool:
    try:
        redis = get_redis()
        sids = await redis.smembers(_user_key(user_id))
        online = False
        for raw in sids:
            sid = raw.decode() if isinstance(raw, bytes) else raw
            if await redis.exists(_sid_key(sid)):
                online = True
            else:
                await redis.srem(_user_key(user_id), sid)  # left behind by a crashed process
        return online
    except (RedisError, OSError) as error:
        logger.warning("Presence: lookup failed, treating as offline (%s)", type(error).__name__)
        return False
