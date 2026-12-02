"""
Phase 8: reports and moderation, per-account content limits, suspension
and account deletion (the counters of everyone else stay right), metrics.
"""

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import func, select, update

from app.core.config import settings
from app.core.security import create_access_token
from app.models import (
    Conversation,
    Media,
    MediaPurpose,
    MediaStatus,
    Notification,
    Post,
    Report,
    ReportResolution,
    User,
)
from app.services.counter_check import find_drift
from tests.conftest import API, ChatClient, TestSessionLocal, bearer, create_user, make_client


class Person:
    def __init__(self, user, http):
        self.id = str(user.id)
        self.uuid = user.id
        self.token = create_access_token(user.id)
        self.http = http


async def _person(email, handle, name, admin=False):
    user = await create_user(email, handle, name=name)
    if admin:
        async with TestSessionLocal() as session:
            await session.execute(update(User).where(User.id == user.id).values(is_admin=True))
            await session.commit()
    return user


@pytest.fixture
async def sara(client):
    user = await _person("sara@example.com", "sara", "Sara Ahmed")
    async with make_client(bearer({"access_token": create_access_token(user.id)})) as http:
        yield Person(user, http)


@pytest.fixture
async def omar(client):
    user = await _person("omar@example.com", "omar", "Omar Khan")
    async with make_client(bearer({"access_token": create_access_token(user.id)})) as http:
        yield Person(user, http)


@pytest.fixture
async def nadia(client):
    user = await _person("nadia@example.com", "nadia", "Nadia Khan")
    async with make_client(bearer({"access_token": create_access_token(user.id)})) as http:
        yield Person(user, http)


@pytest.fixture
async def admin(client):
    user = await _person("mod@example.com", "moderator", "Mo Derator", admin=True)
    async with make_client(bearer({"access_token": create_access_token(user.id)})) as http:
        yield Person(user, http)


@pytest.fixture
def content_limits(monkeypatch):
    """Switch the per-account limits on (conftest switches them off for everything else)."""
    monkeypatch.setattr(settings, "content_limits_enabled", True)
    return settings


async def post(person, content="Hello", **fields) -> dict:
    response = await person.http.post(f"{API}/posts", json={"content": content, **fields})
    assert response.status_code == 201, response.text
    return response.json()


async def comment(person, post_id, text="Nice") -> dict:
    response = await person.http.post(f"{API}/posts/{post_id}/comments", json={"text": text})
    assert response.status_code == 201, response.text
    return response.json()


async def report(person, target_type, target_id, reason="SPAM", expect=201) -> dict:
    body = {"targetType": target_type, "targetId": str(target_id), "reason": reason}
    response = await person.http.post(f"{API}/reports", json=body)
    assert response.status_code == expect, response.text
    return response.json()


async def open_chat(a, b) -> str:
    response = await a.http.post(f"{API}/conversations", json={"userId": b.id})
    assert response.status_code == 200, response.text
    return response.json()["id"]


async def send(a, chat, text="hi") -> dict:
    body = {"clientMessageId": str(uuid.uuid4()), "text": text}
    response = await a.http.post(f"{API}/conversations/{chat}/messages", json=body)
    assert response.status_code == 201, response.text
    return response.json()


# ================================================================== reports


async def test_reporting_twice_is_one_report(sara, omar):
    item = await post(omar, "Buy followers at spam.example")
    first = await report(sara, "POST", item["id"])
    again = await report(sara, "POST", item["id"], reason="HATE", expect=200)
    assert again["id"] == first["id"]
    assert first["status"] == "OPEN"
    async with TestSessionLocal() as session:
        assert await session.scalar(select(func.count()).select_from(Report)) == 1


async def test_you_can_only_report_what_you_can_see_and_not_your_own(sara, omar, nadia):
    mine = await post(sara, "my post")
    await report(sara, "POST", mine["id"], expect=422)
    await report(sara, "USER", sara.id, expect=422)

    theirs = await post(omar, "omar's post")
    await omar.http.put(f"{API}/users/{sara.id}/block")
    await report(sara, "POST", theirs["id"], expect=404)  # blocked: hidden, so not reportable
    await report(sara, "USER", omar.id, expect=404)
    await report(sara, "POST", uuid.uuid4(), expect=404)

    # Messages: only the other member of that chat.
    chat = await open_chat(nadia, sara)
    message = await send(nadia, chat, "a rude message")
    await report(omar, "MESSAGE", message["id"], expect=404)  # not in that chat
    await report(nadia, "MESSAGE", message["id"], expect=422)  # her own message
    await report(sara, "MESSAGE", message["id"], reason="HARASSMENT")


async def test_the_queue_is_for_moderators_only(sara, omar, admin):
    assert (await sara.http.get(f"{API}/admin/reports")).status_code == 403
    item = await post(omar, "spam spam")
    await report(sara, "POST", item["id"])
    page = (await admin.http.get(f"{API}/admin/reports")).json()
    assert len(page["items"]) == 1
    entry = page["items"][0]
    assert entry["content"] == {"exists": True, "text": "spam spam", "isDeleted": False}
    assert entry["reporter"]["handle"] == "sara"
    assert entry["targetOwner"]["handle"] == "omar"
    assert entry["openReportsForTarget"] == 1


async def test_removing_content_closes_every_report_about_it(sara, omar, nadia, admin):
    item = await post(omar, "against the rules")
    first = await report(sara, "POST", item["id"])
    await report(nadia, "POST", item["id"], reason="HATE")
    page = (await admin.http.get(f"{API}/admin/reports")).json()
    assert [entry["openReportsForTarget"] for entry in page["items"]] == [2, 2]

    response = await admin.http.post(f"{API}/admin/reports/{first['id']}/resolve", json={"action": "REMOVE_CONTENT"})
    assert response.json() == {"resolution": "CONTENT_REMOVED", "resolvedReports": 2}
    assert (await sara.http.get(f"{API}/posts/{item['id']}")).status_code == 404
    assert (await omar.http.get(f"{API}/me")).json().get("postsCount", 0) == 0
    again = await admin.http.post(f"{API}/admin/reports/{first['id']}/resolve", json={"action": "DISMISS"})
    assert again.status_code == 409
    assert (await admin.http.get(f"{API}/admin/reports")).json()["items"] == []
    resolved = (await admin.http.get(f"{API}/admin/reports", params={"status": "RESOLVED"})).json()["items"]
    assert {entry["resolution"] for entry in resolved} == {"CONTENT_REMOVED"}
    assert resolved[0]["content"]["isDeleted"] is True


async def test_removing_a_comment_fixes_the_count_and_users_cant_be_removed(sara, omar, admin):
    item = await post(sara, "a post")
    rude = await comment(omar, item["id"], "rude comment")
    created = await report(sara, "COMMENT", rude["id"], reason="HARASSMENT")
    response = await admin.http.post(f"{API}/admin/reports/{created['id']}/resolve", json={"action": "REMOVE_CONTENT"})
    assert response.status_code == 200
    assert (await sara.http.get(f"{API}/posts/{item['id']}")).json()["commentCount"] == 0

    person_report = await report(sara, "USER", omar.id, reason="IMPERSONATION")
    refused = await admin.http.post(
        f"{API}/admin/reports/{person_report['id']}/resolve", json={"action": "REMOVE_CONTENT"}
    )
    assert refused.status_code == 422
    async with TestSessionLocal() as session:
        assert await find_drift(session) == []


async def test_suspension_hides_everything_and_reinstating_brings_it_back(sara, omar, admin):
    item = await post(omar, "omar's post")
    chat = await open_chat(sara, omar)
    await send(omar, chat, "hello sara")
    created = await report(sara, "USER", omar.id, reason="HARASSMENT")

    response = await admin.http.post(f"{API}/admin/reports/{created['id']}/resolve", json={"action": "SUSPEND_USER"})
    assert response.json()["resolution"] == "USER_SUSPENDED"
    assert (await omar.http.get(f"{API}/me")).status_code == 403  # every request, even with a valid token
    assert (await sara.http.get(f"{API}/users/{omar.id}")).status_code == 404
    assert (await sara.http.get(f"{API}/posts/{item['id']}")).status_code == 404
    assert (await sara.http.get(f"{API}/conversations")).json()["items"] == []
    assert (await sara.http.get(f"{API}/conversations/unread-count")).json()["count"] == 0
    blocked = await sara.http.post(
        f"{API}/conversations/{chat}/messages", json={"clientMessageId": str(uuid.uuid4()), "text": "?"}
    )
    assert blocked.status_code == 409

    assert (await admin.http.post(f"{API}/admin/users/{omar.id}/reinstate")).status_code == 204
    assert (await sara.http.get(f"{API}/posts/{item['id']}")).status_code == 200
    assert len((await sara.http.get(f"{API}/conversations")).json()["items"]) == 1
    # Suspension logged him out everywhere: the old access token still works
    # again after reinstating (it hasn't expired), but his refresh tokens are gone.
    async with TestSessionLocal() as session:
        from app.models import RefreshToken

        assert await session.scalar(select(func.count()).select_from(RefreshToken)) == 0


async def test_a_suspended_account_is_disconnected(socket_server, sara, admin):
    phone = await ChatClient(socket_server, sara.token).connect()
    try:
        assert (await admin.http.post(f"{API}/admin/users/{sara.id}/suspend")).status_code == 204
        assert await phone.next("account:disabled") == {"reason": "SUSPENDED"}
        for _ in range(30):
            if not phone.sio.connected:
                break
            import asyncio

            await asyncio.sleep(0.05)
        assert not phone.sio.connected
    finally:
        await phone.close()
    assert (await admin.http.post(f"{API}/admin/users/{admin.id}/suspend")).status_code == 409


# ================================================================== content limits


async def test_posting_is_limited_per_minute_and_retries_are_free(sara, content_limits, frozen_clock):
    client_id = str(uuid.uuid4())
    await post(sara, "first", clientId=client_id)
    for number in range(4):
        await post(sara, f"post {number}")
    response = await sara.http.post(f"{API}/posts", json={"content": "one too many"})
    assert response.status_code == 429
    assert response.json()["code"] == "RATE_LIMITED"
    assert response.headers["Retry-After"] == "30"  # the frozen clock is 30 s into its minute
    # A RETRY of an earlier post isn't a new post: still answered.
    replay = await sara.http.post(f"{API}/posts", json={"content": "first", "clientId": client_id})
    assert replay.status_code == 200
    frozen_clock.instant = frozen_clock.instant + timedelta(seconds=60)
    await post(sara, "next minute")


async def test_the_daily_limit_catches_a_slow_bot(sara, content_limits, frozen_clock, monkeypatch):
    monkeypatch.setattr(settings, "limit_comments_per_day", 3)
    item = await post(sara, "a post")
    for _ in range(3):
        await comment(sara, item["id"])
        frozen_clock.instant = frozen_clock.instant + timedelta(minutes=5)  # never more than 1 a minute
    response = await sara.http.post(f"{API}/posts/{item['id']}/comments", json={"text": "fourth"})
    assert response.status_code == 429
    assert "today" in response.json()["detail"]


async def test_follows_and_messages_are_limited_too(sara, omar, content_limits, monkeypatch, socket_server):
    monkeypatch.setattr(settings, "limit_follows_per_minute", 2)
    monkeypatch.setattr(settings, "limit_messages_per_minute", 2)
    for _ in range(2):
        assert (await sara.http.put(f"{API}/users/{omar.id}/follow")).status_code == 200
    assert (await sara.http.put(f"{API}/users/{omar.id}/follow")).status_code == 429

    chat = await open_chat(sara, omar)
    phone = await ChatClient(socket_server, sara.token).connect()
    try:
        for _ in range(2):
            answer = await phone.call("message:send", {"conversationId": chat, "clientMessageId": str(uuid.uuid4()), "text": "x"})
            assert answer["ok"]
        answer = await phone.call("message:send", {"conversationId": chat, "clientMessageId": str(uuid.uuid4()), "text": "x"})
        assert answer["ok"] is False
        assert answer["error"]["code"] == "RATE_LIMITED"
        assert answer["error"]["retryAfter"] == 30
    finally:
        await phone.close()


async def test_limits_fail_open_when_redis_is_down(sara, content_limits, monkeypatch):
    from redis.asyncio import Redis

    import app.core.content_limits as limits_module

    dead = Redis.from_url("redis://localhost:1/0", socket_connect_timeout=0.1, socket_timeout=0.1)
    monkeypatch.setattr(limits_module, "get_redis", lambda: dead)
    for number in range(7):  # over the limit of 5, but nobody can count
        await post(sara, f"post {number}")
    await dead.aclose()


# ================================================================== account deletion


async def test_deleting_an_account_leaves_everyone_elses_counters_right(
    sara, omar, nadia, recorded_jobs, push_sender, fake_storage, monkeypatch
):
    monkeypatch.setattr(settings, "deletion_batch_size", 2)  # make every step loop
    # --- Sara's footprint on other people's rows
    omar_posts = [await post(omar, f"omar {n}") for n in range(3)]
    for item in omar_posts:
        await sara.http.put(f"{API}/posts/{item['id']}/like")
    await nadia.http.put(f"{API}/posts/{omar_posts[0]['id']}/like")  # a group: "Nadia and Sara liked"
    for n in range(3):
        await comment(sara, omar_posts[0]["id"], f"comment {n}")
    gone = await comment(sara, omar_posts[1]["id"], "deleted later")
    await sara.http.delete(f"{API}/comments/{gone['id']}")  # soft-deleted: already out of the count
    await sara.http.put(f"{API}/users/{omar.id}/follow")
    await sara.http.put(f"{API}/users/{nadia.id}/follow")
    await omar.http.put(f"{API}/users/{sara.id}/follow")
    await nadia.http.put(f"{API}/users/{sara.id}/follow")
    # --- Sara's own things
    her_post = await post(sara, "sara's post")
    await omar.http.put(f"{API}/posts/{her_post['id']}/like")
    await comment(omar, her_post["id"], "omar on sara's post")
    chat = await open_chat(sara, omar)
    await send(sara, chat, "hi omar")
    report_about_her = await report(omar, "POST", her_post["id"])
    async with TestSessionLocal() as session:
        media = Media(
            owner_id=sara.uuid,
            purpose=MediaPurpose.AVATAR,
            status=MediaStatus.READY,
            declared_type="image/jpeg",
            declared_bytes=10,
            upload_key=f"uploads/{sara.id}/a",
            variants={"large": {"key": "media/a/large.jpg"}, "small": {"key": "media/a/small.jpg"}},
        )
        session.add(media)
        await session.commit()
    fake_storage.objects["media/a/large.jpg"] = (b"x", "image/jpeg")
    fake_storage.objects["media/a/small.jpg"] = (b"x", "image/jpeg")
    await recorded_jobs.run_all({"push": push_sender})  # activities -> notifications

    # --- the request: the password again
    wrong = await sara.http.post(f"{API}/me/deletion", json={"password": "not it"})
    assert wrong.status_code == 401
    response = await sara.http.post(f"{API}/me/deletion", json={"password": "a-long-test-password"})
    assert response.status_code == 202
    assert recorded_jobs.names("delete_account") == ["delete_account"]
    # Gone for everyone AT ONCE, before the job has run (her own token: 401, like any unknown token).
    assert (await sara.http.get(f"{API}/me")).status_code == 401
    assert (await omar.http.get(f"{API}/users/{sara.id}")).status_code == 404
    assert (await omar.http.get(f"{API}/conversations")).json()["items"] == []

    # --- the job
    await recorded_jobs.run_all({"push": push_sender, "storage": fake_storage})
    async with TestSessionLocal() as session:
        assert await session.get(User, sara.uuid) is None
        assert await find_drift(session) == []  # every stored counter matches the rows
        likes = {row.id: row.like_count for row in await session.scalars(select(Post).where(Post.author_id == omar.uuid))}
        assert sorted(likes.values()) == [0, 0, 1]  # only Nadia's like is left
        groups = list(await session.scalars(select(Notification).where(Notification.recipient_id == omar.uuid)))
        assert [group.actor_count for group in groups if group.kind == "LIKE"] == [1]
        assert all(group.actor_count >= 1 for group in groups)
        assert await session.get(Conversation, uuid.UUID(chat)) is None
        closed = await session.get(Report, uuid.UUID(report_about_her["id"]))
        assert closed.resolution == ReportResolution.TARGET_DELETED
    profile = (await omar.http.get(f"{API}/me")).json()
    assert (profile["followersCount"], profile["followingCount"]) == (0, 0)
    assert "media/a/large.jpg" not in fake_storage.objects
    # The email and the handle are free again.
    await create_user("sara@example.com", "sara", name="New Sara")


async def test_the_job_never_touches_an_account_that_isnt_being_deleted(sara, admin):
    from app.jobs.account_jobs import delete_account

    ctx = {"sessions": TestSessionLocal}
    assert await delete_account(ctx, sara.id) == "refused: not marked for deletion"
    await admin.http.post(f"{API}/admin/users/{sara.id}/suspend")
    assert await delete_account(ctx, sara.id) == "refused: not marked for deletion"
    async with TestSessionLocal() as session:
        assert await session.get(User, sara.uuid) is not None


async def test_a_lost_deletion_job_is_picked_up_again(sara, recorded_jobs, frozen_clock):
    from app.jobs.account_jobs import sweep_deletions

    await sara.http.post(f"{API}/me/deletion", json={"password": "a-long-test-password"})
    recorded_jobs.jobs.clear()  # the job was "lost" (Redis was down)
    ctx = {"sessions": TestSessionLocal, "redis": recorded_jobs}
    assert await sweep_deletions(ctx) == 0  # too early: the first job may still be running
    frozen_clock.instant = frozen_clock.instant + timedelta(minutes=11)
    assert await sweep_deletions(ctx) == 1
    await recorded_jobs.run_all()
    async with TestSessionLocal() as session:
        assert await session.get(User, sara.uuid) is None


# ================================================================== metrics


async def test_metrics_use_route_templates_and_can_be_protected(client, sara, omar, monkeypatch):
    item = await post(omar, "hello")
    await sara.http.get(f"{API}/posts/{item['id']}")
    await report(sara, "POST", item["id"])
    body = (await client.get("/metrics")).text
    assert 'route="/api/v1/posts/{post_id}"' in body  # the template, never the real id
    assert item["id"] not in body
    assert "connecthub_reports_open 1.0" in body
    assert "connecthub_socket_connections 0.0" in body

    monkeypatch.setattr(settings, "metrics_token", "s3cret")
    assert (await client.get("/metrics")).status_code == 401
    assert (await client.get("/metrics", headers={"Authorization": "Bearer s3cret"})).status_code == 200


async def test_socket_events_are_counted(socket_server, sara, omar):
    from prometheus_client import REGISTRY

    def sent_ok():
        return REGISTRY.get_sample_value("connecthub_socket_events_total", {"event": "message:send", "result": "ok"}) or 0

    def refused():
        return REGISTRY.get_sample_value("connecthub_socket_connects_total", {"result": "refused"}) or 0

    before_sent, before_refused = sent_ok(), refused()
    chat = await open_chat(sara, omar)
    phone = await ChatClient(socket_server, sara.token).connect()
    try:
        await phone.call("message:send", {"conversationId": chat, "clientMessageId": str(uuid.uuid4()), "text": "x"})
    finally:
        await phone.close()
    with pytest.raises(Exception):
        await ChatClient(socket_server, "not-a-token").connect()
    assert sent_ok() == before_sent + 1
    assert refused() == before_refused + 1


async def test_a_busy_database_still_answers_the_socket(socket_server, sara, omar, monkeypatch):
    """Found by the mixed load test: a pool timeout inside an event killed it, and the phone never got an ack."""
    from sqlalchemy.exc import TimeoutError as PoolTimeoutError

    from app.services.chat_service import ChatService

    chat = await open_chat(sara, omar)

    async def busy(*args, **kwargs):
        raise PoolTimeoutError("QueuePool limit reached")

    monkeypatch.setattr(ChatService, "send", busy)
    phone = await ChatClient(socket_server, sara.token).connect()
    try:
        answer = await phone.call("message:send", {"conversationId": chat, "clientMessageId": str(uuid.uuid4()), "text": "x"})
        assert answer == {
            "ok": False,
            "error": {"code": "SERVER_BUSY", "detail": "The server is busy. Please try again in a moment.", "retryAfter": 2},
        }
    finally:
        await phone.close()


async def test_a_suspended_account_cant_log_in_and_a_deleted_one_looks_unknown(client, admin, sara):
    """Found by the live check: suspension used to hand out new tokens at login (then 403 on every call)."""
    from tests.conftest import TEST_PASSWORD

    assert (await admin.http.post(f"{API}/admin/users/{sara.id}/suspend")).status_code == 204
    login = await client.post(f"{API}/auth/login", data={"username": "sara@example.com", "password": TEST_PASSWORD})
    assert login.status_code == 403
    assert login.json()["code"] == "ACCOUNT_SUSPENDED"
    wrong = await client.post(f"{API}/auth/login", data={"username": "sara@example.com", "password": "wrong-password"})
    assert wrong.status_code == 401  # the reason is only shown to someone who knows the password
    me = await sara.http.get(f"{API}/me")
    assert (me.status_code, me.json()["code"]) == (403, "ACCOUNT_SUSPENDED")

    await admin.http.post(f"{API}/admin/users/{sara.id}/reinstate")
    await sara.http.post(f"{API}/me/deletion", json={"password": TEST_PASSWORD})
    login = await client.post(f"{API}/auth/login", data={"username": "sara@example.com", "password": TEST_PASSWORD})
    assert login.status_code == 401  # being deleted: the same answer as an unknown account
    assert (await sara.http.get(f"{API}/me")).status_code == 401
