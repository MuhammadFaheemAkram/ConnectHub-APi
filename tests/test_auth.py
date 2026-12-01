"""
Sign-up, login, refresh and logout (Momentum's tests, adapted), plus the new
handle generation and its race.
"""

import asyncio

from sqlalchemy import func, select, text

from app.core.config import settings
from app.models import RefreshToken, User, UserSettings
from app.services import auth_service as auth_service_module
from tests.conftest import (
    API,
    TEST_PASSWORD,
    TestSessionLocal,
    bearer,
    create_user,
    login,
    make_client,
    test_password_hash,
)


async def warm_up_pool(connections: int) -> None:
    """Open `connections` connections AT THE SAME TIME (pg_sleep makes them overlap); the pool keeps them."""

    async def hold_one():
        async with TestSessionLocal() as session:
            await session.execute(text("SELECT pg_sleep(0.05)"))

    tasks = []
    for _ in range(connections):
        tasks.append(hold_one())
    await asyncio.gather(*tasks)


async def register(client, name="Maya Chen", email="maya@example.com", password=TEST_PASSWORD):
    return await client.post(f"{API}/auth/register", json={"name": name, "email": email, "password": password})


# ------------------------------------------------------------------ register


async def test_register_creates_account_handle_and_settings(client, db):
    response = await register(client)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["name"] == "Maya Chen"
    assert body["email"] == "maya@example.com"
    assert body["handle"] == "maya_chen"
    assert body["bio"] == ""
    assert body["avatarUrl"] is None
    assert "hashedPassword" not in body
    # ISO-8601 in UTC with a Z (the phone converts it to its own zone).
    assert body["createdAt"].endswith("Z")

    settings_rows = await db.scalar(select(func.count()).select_from(UserSettings))
    assert settings_rows == 1


async def test_register_normalizes_email_and_rejects_duplicates(client):
    first = await register(client, email="  Maya@Example.COM ")
    assert first.status_code == 201
    assert first.json()["email"] == "maya@example.com"

    again = await register(client, name="Another Maya", email="maya@example.com")
    assert again.status_code == 409
    assert again.json()["code"] == "EMAIL_TAKEN"


async def test_same_name_gets_a_different_handle(client):
    first = (await register(client, email="a@example.com")).json()
    second = (await register(client, email="b@example.com")).json()
    assert first["handle"] == "maya_chen"
    assert second["handle"].startswith("maya_chen")
    assert second["handle"] != "maya_chen"


async def test_register_validates_fields(client):
    response = await client.post(f"{API}/auth/register", json={"name": "M", "email": "nope", "password": "short"})
    assert response.status_code == 422
    fields = set()
    for error in response.json()["errors"]:
        fields.add(error["field"])
    assert fields == {"name", "email", "password"}
    # The password the client sent is never echoed back.
    assert "short" not in response.text


async def test_register_rejects_unknown_fields(client):
    response = await client.post(
        f"{API}/auth/register",
        json={"name": "Maya", "email": "m@example.com", "password": TEST_PASSWORD, "handle": "maya"},
    )
    assert response.status_code == 422


async def test_handle_race_retries_instead_of_failing(client, db, monkeypatch):
    """
    Two people named Maya Chen sign up in the same instant: both see
    "maya_chen" as free, only one INSERT can win. We reproduce the losing
    side deterministically by making the "is it free?" check lie (as it
    would during a real race): the INSERT then hits uq_users_handle, and the
    service must pick another handle instead of answering 409/500.
    """
    await create_user("first@example.com", "maya_chen", name="Maya Chen")

    async def everything_looks_free(self, candidates):
        return set()

    monkeypatch.setattr(auth_service_module.UserRepository, "taken_handles", everything_looks_free)

    response = await register(client, email="second@example.com")
    assert response.status_code == 201, response.text
    handle = response.json()["handle"]
    assert handle != "maya_chen"
    assert handle.startswith("maya_chen")
    assert await db.scalar(select(func.count()).select_from(User)) == 2


async def test_parallel_sign_ups_with_the_same_name_all_succeed(client, db, monkeypatch):
    """
    The REAL race, five at once: every sign-up gets its own handle.

    The first two versions of this test passed even with the retry switched
    off, because the five sign-ups never actually collided:
      1. each spends ~40 ms hashing its password (two at a time, behind the
         semaphore), which spreads the INSERTs apart;
      2. all five come from the SAME IP, so they share ONE rate-limit counter
         row: each waits for the previous one's row lock (measured: the
         first was done at 17 ms, the others only got past the limiter at
         45 ms). A hot row serializes everyone who touches it, the theme of
         Phase 4.
      3. the connection pool was COLD: the first request reused the pool's
         one open connection, the other four each had to open a new one
         (~30 ms each: TCP + PostgreSQL's SCRAM password exchange) before
         their first query.
    A real server has none of these: people sign up from different IPs,
    hashing overlaps, and its pool is warm. With all three removed, the five
    check "is maya_chen free?" together, and four lose the INSERT and retry.
    (Checked: with HANDLE_ATTEMPTS = 1 this test fails.)
    """
    precomputed = await test_password_hash()

    async def instant_hash(password):
        return precomputed

    monkeypatch.setattr(auth_service_module, "hash_password", instant_hash)
    monkeypatch.setattr(settings, "rate_limit_enabled", False)
    await warm_up_pool(connections=5)
    responses = await asyncio.gather(
        register(client, email="m1@example.com"),
        register(client, email="m2@example.com"),
        register(client, email="m3@example.com"),
        register(client, email="m4@example.com"),
        register(client, email="m5@example.com"),
    )
    handles = set()
    for response in responses:
        assert response.status_code == 201, response.text
        handles.add(response.json()["handle"])
    assert len(handles) == 5
    assert "maya_chen" in handles


async def test_register_is_rate_limited_per_ip(client):
    for number in range(10):
        response = await register(client, email=f"user{number}@example.com")
        assert response.status_code == 201
    response = await register(client, email="user10@example.com")
    assert response.status_code == 429
    assert response.json()["code"] == "RATE_LIMITED"
    assert int(response.headers["Retry-After"]) >= 1


# --------------------------------------------------------------------- login


async def test_login_and_me(client):
    await create_user("sara@example.com", "sara", name="Sara Ahmed")
    tokens = await login(client, "sara@example.com")
    assert tokens["token_type"] == "bearer"

    async with make_client(bearer(tokens)) as logged_in:
        me = await logged_in.get(f"{API}/me")
    assert me.status_code == 200
    assert me.json()["email"] == "sara@example.com"
    assert me.json()["handle"] == "sara"


async def test_login_errors_do_not_reveal_which_part_was_wrong(client):
    await create_user("sara@example.com", "sara")
    wrong_password = await client.post(f"{API}/auth/login", data={"username": "sara@example.com", "password": "nope-nope-nope"})
    unknown_email = await client.post(f"{API}/auth/login", data={"username": "who@example.com", "password": TEST_PASSWORD})
    assert wrong_password.status_code == 401
    assert unknown_email.status_code == 401
    assert wrong_password.json()["detail"] == unknown_email.json()["detail"]


async def test_wrong_passwords_are_counted(client):
    """The rate-limit count is committed BEFORE the check, so failures can't roll it back."""
    await create_user("sara@example.com", "sara")
    for _ in range(5):
        response = await client.post(f"{API}/auth/login", data={"username": "sara@example.com", "password": "wrong-password"})
        assert response.status_code == 401
    blocked = await client.post(f"{API}/auth/login", data={"username": "sara@example.com", "password": TEST_PASSWORD})
    assert blocked.status_code == 429


async def test_requests_without_or_with_a_bad_token(client):
    assert (await client.get(f"{API}/me")).status_code == 401
    response = await client.get(f"{API}/me", headers={"Authorization": "Bearer not-a-jwt"})
    assert response.status_code == 401
    assert response.json()["code"] == "UNAUTHORIZED"


async def test_disabled_account_gets_403(client, db, frozen_clock):
    user = await create_user("sara@example.com", "sara")
    tokens = await login(client, "sara@example.com")
    row = await db.get(User, user.id)
    row.disabled_at = frozen_clock.now()
    await db.commit()
    async with make_client(bearer(tokens)) as logged_in:
        assert (await logged_in.get(f"{API}/me")).status_code == 403
    refreshed = await client.post(f"{API}/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert refreshed.status_code == 403


# -------------------------------------------------------------- refresh/logout


async def test_refresh_rotates_and_detects_reuse(client):
    await create_user("sara@example.com", "sara")
    first = await login(client, "sara@example.com")

    second = await client.post(f"{API}/auth/refresh", json={"refresh_token": first["refresh_token"]})
    assert second.status_code == 200
    second = second.json()
    assert second["refresh_token"] != first["refresh_token"]

    # The old token again = a replay: refused, and the whole family dies...
    replay = await client.post(f"{API}/auth/refresh", json={"refresh_token": first["refresh_token"]})
    assert replay.status_code == 401
    # ...including the newest token.
    newest = await client.post(f"{API}/auth/refresh", json={"refresh_token": second["refresh_token"]})
    assert newest.status_code == 401


async def test_two_refreshes_at_once_only_one_wins(client):
    """FOR UPDATE on the token row: the second waits, then sees it used (a reuse)."""
    await create_user("sara@example.com", "sara")
    tokens = await login(client, "sara@example.com")
    body = {"refresh_token": tokens["refresh_token"]}
    results = await asyncio.gather(
        client.post(f"{API}/auth/refresh", json=body),
        client.post(f"{API}/auth/refresh", json=body),
    )
    codes = sorted([results[0].status_code, results[1].status_code])
    assert codes == [200, 401]


async def test_logout_revokes_the_session(client, db):
    await create_user("sara@example.com", "sara")
    tokens = await login(client, "sara@example.com")
    response = await client.post(f"{API}/auth/logout", json={"refresh_token": tokens["refresh_token"]})
    assert response.status_code == 204
    refused = await client.post(f"{API}/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert refused.status_code == 401
    active = await db.scalar(select(func.count()).select_from(RefreshToken).where(RefreshToken.revoked_at.is_(None)))
    assert active == 0


async def test_logout_with_an_unknown_token_is_still_204(client):
    response = await client.post(f"{API}/auth/logout", json={"refresh_token": "never-issued"})
    assert response.status_code == 204
