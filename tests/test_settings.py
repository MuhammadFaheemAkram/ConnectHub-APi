"""GET / PATCH /settings, and the health endpoints."""

from tests.conftest import API


async def test_default_settings(user_client):
    response = await user_client.get(f"{API}/settings")
    assert response.status_code == 200
    assert response.json() == {
        "language": "en",
        "pushEnabled": True,
        "pushLikes": True,
        "pushComments": True,
        "pushFollows": True,
        "pushMentions": True,
        "pushNewPosts": True,
        "pushMessages": True,
    }


async def test_patch_changes_only_what_was_sent(user_client):
    response = await user_client.patch(f"{API}/settings", json={"pushLikes": False, "language": "fr"})
    assert response.status_code == 200
    body = response.json()
    assert body["pushLikes"] is False
    assert body["language"] == "fr"
    assert body["pushComments"] is True

    # null = "not changing it" (every setting always has a value)
    body = (await user_client.patch(f"{API}/settings", json={"pushLikes": None})).json()
    assert body["pushLikes"] is False

    # read back from the database, not just echoed
    assert (await user_client.get(f"{API}/settings")).json()["language"] == "fr"


async def test_settings_are_per_account(user_client, other_client):
    await user_client.patch(f"{API}/settings", json={"pushEnabled": False})
    assert (await other_client.get(f"{API}/settings")).json()["pushEnabled"] is True


async def test_settings_validation(user_client):
    assert (await user_client.patch(f"{API}/settings", json={"language": "English"})).status_code == 422
    assert (await user_client.patch(f"{API}/settings", json={"theme": "dark"})).status_code == 422


async def test_health_and_ready(client):
    health = await client.get("/health")
    assert health.json() == {"status": "ok", "database": "ok"}
    ready = await client.get("/ready")
    assert ready.status_code == 200
    assert ready.json()["status"] == "ready"


async def test_errors_have_one_shape(client):
    response = await client.get(f"{API}/no-such-endpoint")
    assert response.status_code == 404
    body = response.json()
    assert body["code"] == "NOT_FOUND"
    assert body["requestId"] == response.headers["X-Request-ID"]
