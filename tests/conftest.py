"""
Shared test setup (pytest fixtures), carried over from Momentum.

  - a SEPARATE test database (TEST_DATABASE_URL), never your real data
  - tables created once from the models, emptied after every test
  - the app's get_db dependency swapped for one using the test database
  - httpx.AsyncClient sends requests straight into the app on the TEST's
    event loop, so tests can fire requests AT THE SAME TIME (asyncio.gather)
  - `frozen_clock`: every test runs at 2026-12-01 12:00:30 UTC unless it
    moves the clock (frozen_clock.set("...")); the rate limiter reads the
    same clock, so no test straddles the turn of a minute

Clients:
  client          anonymous
  user_client     sara@example.com  (@sara)
  other_client    omar@example.com  (@omar)
  third_client    nadia@example.com (@nadia)
  query_counter   counts SQL statements (Phase 2: proves lists have no N+1)
"""

import asyncio
from datetime import UTC, datetime

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import settings

# Phase 4: the tests' Redis database is 12, never next to dev data (2).
settings.redis_url = "redis://localhost:6379/12"
# Phase 5: tests NEVER talk to Firebase, whatever .env says (PUSH_PROVIDER=fcm
# on a developer's machine). Tests that look at pushes use FakePushSender.
settings.push_provider = "log"
# Phase 7: one process in the tests: Socket.IO keeps its rooms in memory (no Redis manager).
settings.socket_redis_enabled = False
# Phase 8: content limits off (tests post 20 times in one frozen minute);
# tests/test_limits.py switches them on with the `content_limits` fixture.
settings.content_limits_enabled = False
settings.metrics_token = None

import app.core.clock as clock_module  # noqa: E402
import app.core.queue as queue_module  # noqa: E402
from app.core.database import create_db_engine, get_db  # noqa: E402
from app.core.security import hash_password  # noqa: E402
from app.main import api, app  # noqa: E402
from app.models import Base, User, UserSettings  # noqa: E402

if settings.test_database_url is None:
    raise RuntimeError("Set TEST_DATABASE_URL in .env before running the tests.")

test_engine = create_db_engine(settings.test_database_url)
TestSessionLocal = async_sessionmaker(bind=test_engine, autoflush=False, expire_on_commit=False)

TEST_PASSWORD = "a-long-test-password"
# Argon2 is slow on purpose (~40 ms). Hash the test password ONCE per run.
_test_password_hash: str | None = None

API = "/api/v1"


async def shared_password_hash() -> str:
    global _test_password_hash
    if _test_password_hash is None:
        _test_password_hash = await hash_password(TEST_PASSWORD)
    return _test_password_hash


@pytest.fixture(scope="session", autouse=True)
async def create_test_tables():
    """Once per test run: fresh tables built from the models (sync DDL via run_sync)."""
    from app.models.hashtag_stats import CREATE_SQL, DROP_SQL

    async with test_engine.begin() as connection:
        await connection.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
        await connection.execute(text(DROP_SQL))  # a view depends on the tables: drop it first
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
        # Phase 5: the materialized view isn't part of the models (create_all can't make it).
        for statement in CREATE_SQL:
            await connection.execute(text(statement))
    yield
    async with test_engine.begin() as connection:
        await connection.execute(text(DROP_SQL))
        await connection.run_sync(Base.metadata.drop_all)
    await test_engine.dispose()


class FrozenClock:
    """Replaces app.core.clock.utc_now with a fixed instant that a test can move."""

    def __init__(self, instant: datetime):
        self.instant = instant

    def set(self, iso: str) -> None:
        self.instant = datetime.fromisoformat(iso)
        assert self.instant.tzinfo is not None, "give the instant an offset or Z"

    def now(self) -> datetime:
        return self.instant


@pytest.fixture(autouse=True)
def frozen_clock(monkeypatch) -> FrozenClock:
    """30 seconds into a minute: the rate limiter's window never flips during a test."""
    frozen = FrozenClock(datetime(2026, 12, 1, 12, 0, 30, tzinfo=UTC))
    monkeypatch.setattr(clock_module, "utc_now", frozen.now)
    return frozen


@pytest.fixture(autouse=True)
async def clean_tables():
    """After EVERY test: remove all rows."""
    yield
    async with test_engine.begin() as connection:
        await connection.execute(
            text(
                "TRUNCATE users, user_settings, refresh_tokens, devices, follows, blocks, mutes, posts, post_likes, "
                "bookmarks, comments, post_mentions, comment_mentions, post_hashtags, timelines, activities, notifications, "
                "notification_actors, media, conversations, conversation_members, messages, reports, rate_limit_counters CASCADE"
            )
        )


class RecordedJobs:
    """
    Phase 4: what the API enqueued during a test, instead of sending it to
    Redis. A test runs them when it wants (run_all), so it can look at the
    world BEFORE and AFTER the background work, deterministically.
    """

    def __init__(self):
        self.jobs: list[tuple[str, tuple]] = []
        # Jobs enqueued with a delay (_defer_by): kept aside until release_deferred(),
        # so run_all() doesn't loop on "come back in 60 s" jobs under a frozen clock.
        self.deferred: list[tuple[str, tuple, float]] = []

    async def enqueue(self, function: str, *args, job_id: str, defer_seconds: float = 0) -> bool:
        if defer_seconds:
            self.deferred.append((function, args, defer_seconds))
        else:
            self.jobs.append((function, args))
        return True

    def only(self, *names: str) -> list[tuple[str, tuple]]:
        """The recorded jobs with these function names (Phase 5 adds process_activity to most actions)."""
        found = []
        for function, args in self.jobs:
            if function in names:
                found.append((function, args))
        return found

    def names(self, *only: str) -> list[str]:
        names = []
        for function, _ in self.jobs:
            if not only or function in only:
                names.append(function)
        return names

    async def run_all(self, ctx_extra: dict | None = None) -> None:
        """Run every recorded job (and any they enqueue) against the TEST database, oldest first."""
        from app.jobs import account_jobs, chat_jobs, feed_jobs, media_jobs, notification_jobs

        ctx = {"sessions": TestSessionLocal, "redis": self}
        if ctx_extra:
            ctx.update(ctx_extra)
        while self.jobs:
            function, args = self.jobs.pop(0)
            module = notification_jobs
            for candidate in (feed_jobs, media_jobs, chat_jobs, account_jobs):
                if hasattr(candidate, function):
                    module = candidate
            await getattr(module, function)(ctx, *args)

    async def enqueue_job(self, function: str, *args, _job_id: str | None = None, _defer_by=None):
        """The arq-style method jobs use (sweepers, push retries)."""
        if _defer_by:
            self.deferred.append((function, args, _defer_by))
        else:
            self.jobs.append((function, args))

    def release_deferred(self) -> list[float]:
        """Move the delayed jobs to the queue (the test moves the clock first); returns their delays."""
        delays = []
        for function, args, delay in self.deferred:
            self.jobs.append((function, args))
            delays.append(delay)
        self.deferred = []
        return delays


class FakePushSender:
    """
    Phase 5: stands in for FCM. Records every message; `dead_tokens` answer
    UNREGISTERED, and `temporarily_down = True` makes every send a retryable failure.
    """

    def __init__(self):
        self.sent: list = []
        self.dead_tokens: set[str] = set()
        self.temporarily_down = False

    async def send(self, messages):
        from app.core.push import PushResult

        results = []
        for message in messages:
            if message.token in self.dead_tokens:
                results.append(PushResult(token=message.token, ok=False, dead_token=True, error="UnregisteredError"))
            elif self.temporarily_down:
                results.append(PushResult(token=message.token, ok=False, retry=True, error="UnavailableError"))
            else:
                self.sent.append(message)
                results.append(PushResult(token=message.token, ok=True))
        return results

    def titles(self) -> list[str]:
        titles = []
        for message in self.sent:
            titles.append(message.title)
        return titles


class FakeStorage:
    """
    Phase 6: the object storage, as a dict. The tests play the PHONE by
    putting bytes at the key the upload form names (the real storage's own
    checks, size and type, were tested live on RustFS: PHASE_6_SUMMARY.md).
    """

    def __init__(self):
        self.objects: dict[str, tuple[bytes, str]] = {}

    def upload_form(self, key, content_type, max_bytes, expires_seconds):
        from app.core.storage import UploadForm

        return UploadForm(url="http://storage.test/connecthub-media", fields={"key": key, "Content-Type": content_type})

    async def head(self, key):
        from app.core.storage import StoredObject

        if key not in self.objects:
            return None
        data, content_type = self.objects[key]
        return StoredObject(size=len(data), content_type=content_type)

    async def get(self, key):
        return self.objects[key][0]

    async def put(self, key, data, content_type):
        self.objects[key] = (data, content_type)

    async def delete(self, keys):
        for key in keys:
            self.objects.pop(key, None)

    def public_url(self, key):
        return f"http://media.test/{key}"


@pytest.fixture(autouse=True)
def fake_storage(monkeypatch) -> FakeStorage:
    import app.core.storage as storage_module

    storage = FakeStorage()
    monkeypatch.setattr(storage_module, "_storage", storage)
    return storage


@pytest.fixture
def push_sender() -> FakePushSender:
    return FakePushSender()


@pytest.fixture(autouse=True)
def recorded_jobs(monkeypatch) -> RecordedJobs:
    recorder = RecordedJobs()
    monkeypatch.setattr(queue_module, "enqueue", recorder.enqueue)
    return recorder


async def override_get_db():
    """Same as app.core.database.get_db, but connected to the TEST database."""
    async with TestSessionLocal() as session:
        yield session


def make_client(headers: dict | None = None) -> AsyncClient:
    """
    Calls the app in memory. raise_app_exceptions=False: when the app crashes,
    give us the 500 response (as a real client would get).
    """
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    return AsyncClient(transport=transport, base_url="http://test", headers=headers)


@pytest.fixture
async def client():
    api.dependency_overrides[get_db] = override_get_db
    async with make_client() as test_client:
        yield test_client
    api.dependency_overrides.clear()


async def create_user(email: str, handle: str, name: str = "Test User") -> User:
    """Insert a user AND their settings row directly, with TEST_PASSWORD."""
    async with TestSessionLocal() as session:
        user = User(email=email, name=name, handle=handle, hashed_password=await shared_password_hash())
        session.add(user)
        await session.flush()
        session.add(UserSettings(user_id=user.id))
        await session.commit()
        return user


async def login(client: AsyncClient, email: str, installation_id: str | None = None) -> dict:
    """Log in through the API; returns the token response."""
    headers = {}
    if installation_id is not None:
        headers["X-Installation-ID"] = installation_id
    response = await client.post(
        f"{API}/auth/login", data={"username": email, "password": TEST_PASSWORD}, headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()


def bearer(tokens: dict) -> dict:
    return {"Authorization": f"Bearer {tokens['access_token']}"}


@pytest.fixture
async def user_client(client):
    """Sara (@sara)."""
    await create_user("sara@example.com", "sara", name="Sara Ahmed")
    tokens = await login(client, "sara@example.com")
    async with make_client(bearer(tokens)) as logged_in:
        yield logged_in


@pytest.fixture
async def other_client(client):
    """Omar (@omar), a second account."""
    await create_user("omar@example.com", "omar", name="Omar Khan")
    tokens = await login(client, "omar@example.com")
    async with make_client(bearer(tokens)) as logged_in:
        yield logged_in


async def logged_in_client(client: AsyncClient, email: str, handle: str, name: str = "Test User") -> tuple[AsyncClient, str]:
    """Create a person, log them in; returns (their client, their id). Close the client when done."""
    user = await create_user(email, handle, name=name)
    tokens = await login(client, email)
    return make_client(bearer(tokens)), str(user.id)


async def create_many_users(count: int, prefix: str = "fan") -> list[tuple[str, dict]]:
    """
    `count` users in ONE transaction, each with an access token made directly
    (no login: 100 logins would mean 100 Argon2 checks and the login rate
    limit). Returns [(user id, auth headers), ...].
    """
    from app.core.security import create_access_token

    password_hash = await shared_password_hash()
    people = []
    async with TestSessionLocal() as session:
        for number in range(count):
            user = User(
                email=f"{prefix}{number}@example.com",
                name=f"Fan {number}",
                handle=f"{prefix}_{number}",
                hashed_password=password_hash,
            )
            session.add(user)
            people.append(user)
        await session.flush()
        for user in people:
            session.add(UserSettings(user_id=user.id))
        await session.commit()
    results = []
    for user in people:
        results.append((str(user.id), {"Authorization": f"Bearer {create_access_token(user.id)}"}))
    return results


@pytest.fixture
async def third_client(client):
    """Nadia (@nadia), a third account."""
    await create_user("nadia@example.com", "nadia", name="Nadia Khan")
    tokens = await login(client, "nadia@example.com")
    async with make_client(bearer(tokens)) as logged_in:
        yield logged_in


async def warm_up_pool(connections: int) -> None:
    """
    Open `connections` connections AT THE SAME TIME (pg_sleep makes them
    overlap); the pool keeps them. Race tests need this: on a cold pool each
    request first spends ~30 ms opening a connection, which spreads
    "simultaneous" requests apart so they never actually collide (Phase 1
    and Phase 3 both had a race test that proved nothing because of it).
    """

    async def hold_one():
        async with TestSessionLocal() as session:
            await session.execute(text("SELECT pg_sleep(0.05)"))

    tasks = []
    for _ in range(connections):
        tasks.append(hold_one())
    await asyncio.gather(*tasks)


class QueryCounter:
    """Counts the SQL statements sent to the test database (to catch N+1 queries)."""

    def __init__(self):
        self.count = 0
        self.statements: list[str] = []

    def __call__(self, conn, cursor, statement, parameters, context, executemany):
        self.count = self.count + 1
        self.statements.append(statement)


@pytest.fixture
def query_counter():
    """
    Hooks SQLAlchemy's before_cursor_execute event on the test engine:

        query_counter.count = 0
        await user_client.get(...)
        assert query_counter.count == 4
    """
    from sqlalchemy import event

    counter = QueryCounter()
    event.listen(test_engine.sync_engine, "before_cursor_execute", counter)
    yield counter
    event.remove(test_engine.sync_engine, "before_cursor_execute", counter)


@pytest.fixture
async def socket_server(monkeypatch):
    """
    Phase 7: a REAL server (Uvicorn on a random port, inside this test's event
    loop) so real Socket.IO clients can connect. It serves the same `app`
    (Socket.IO + FastAPI) against the TEST database. Yields its base URL.
    """
    async for url in _real_server(monkeypatch):
        yield url


@pytest.fixture
async def socket_server_behind_prefix(monkeypatch):
    """The same server started like on EC2: uvicorn --root-path /connecthub."""
    async for url in _real_server(monkeypatch, root_path="/connecthub"):
        yield url


async def _real_server(monkeypatch, root_path: str = ""):
    import uvicorn

    import app.realtime.server as realtime_server

    monkeypatch.setattr(realtime_server, "sessions", TestSessionLocal)
    api.dependency_overrides[get_db] = override_get_db
    # lifespan off: the real lifespan would dispose the app's engine at the end.
    config = uvicorn.Config(
        app, host="127.0.0.1", port=0, log_level="warning", lifespan="off", root_path=root_path
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    await task
    api.dependency_overrides.clear()


class ChatClient:
    """
    A phone's socket, for tests: connect with a token, call events (with their
    ack), and wait for events from the server. Every server event lands in a
    queue by name: `await sara.next("message:new")`.
    """

    def __init__(self, url: str, token: str):
        import socketio

        self.url = url
        self.token = token
        self.sio = socketio.AsyncClient(reconnection=False)
        self.queues: dict[str, asyncio.Queue] = {}

        @self.sio.on("*")
        async def any_event(event, data):
            self._queue(event).put_nowait(data)

    def _queue(self, event: str) -> asyncio.Queue:
        if event not in self.queues:
            self.queues[event] = asyncio.Queue()
        return self.queues[event]

    async def connect(self):
        await self.sio.connect(self.url, auth={"token": self.token}, transports=["websocket"], wait_timeout=5)
        return self

    async def call(self, event: str, data: dict) -> dict:
        return await self.sio.call(event, data, timeout=5)

    async def next(self, event: str, timeout: float = 3):
        return await asyncio.wait_for(self._queue(event).get(), timeout)

    async def nothing(self, event: str, wait: float = 0.3) -> bool:
        """True if no `event` arrives within `wait` seconds."""
        await asyncio.sleep(wait)
        return self._queue(event).empty()

    async def close(self):
        if self.sio.connected:
            await self.sio.disconnect()


@pytest.fixture
async def db():
    """A session on the test database, for tests that look at rows directly."""
    async with TestSessionLocal() as session:
        yield session
