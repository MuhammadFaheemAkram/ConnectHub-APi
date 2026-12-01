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

import app.core.clock as clock_module  # noqa: E402
import app.core.queue as queue_module  # noqa: E402
from app.core.database import create_db_engine, get_db  # noqa: E402
from app.core.security import hash_password  # noqa: E402
from app.main import app  # noqa: E402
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
    async with test_engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as connection:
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
                "bookmarks, comments, post_mentions, comment_mentions, post_hashtags, timelines, rate_limit_counters CASCADE"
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

    async def enqueue(self, function: str, *args, job_id: str) -> bool:
        self.jobs.append((function, args))
        return True

    def names(self) -> list[str]:
        names = []
        for function, _ in self.jobs:
            names.append(function)
        return names

    async def run_all(self) -> None:
        """Run every recorded job (and any they enqueue) against the TEST database, oldest first."""
        from app.jobs import feed_jobs

        ctx = {"sessions": TestSessionLocal, "redis": self}
        while self.jobs:
            function, args = self.jobs.pop(0)
            await getattr(feed_jobs, function)(ctx, *args)

    async def enqueue_job(self, function: str, *args, _job_id: str | None = None):
        """The arq-style method jobs use (the sweeper)."""
        self.jobs.append((function, args))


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
    app.dependency_overrides[get_db] = override_get_db
    async with make_client() as test_client:
        yield test_client
    app.dependency_overrides.clear()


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
async def db():
    """A session on the test database, for tests that look at rows directly."""
    async with TestSessionLocal() as session:
        yield session
