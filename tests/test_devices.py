"""
Devices and push tokens: the four rules in app/models/device.py, and how
login / logout keep them.
"""

import uuid

from sqlalchemy import select

from app.models import Device
from tests.conftest import API, bearer, create_user, login, make_client

PHONE = str(uuid.uuid4())
TABLET = str(uuid.uuid4())
TOKEN_A = "fcm-token-aaaaaaaaaaaaaaaaaaaaaaaa:APA91b"
TOKEN_B = "fcm-token-bbbbbbbbbbbbbbbbbbbbbbbb:APA91b"


def device_body(token: str | None = TOKEN_A, platform: str = "ANDROID") -> dict:
    return {
        "platform": platform,
        "pushToken": token,
        "appVersion": "1.0.0 (1)",
        "osVersion": "Android 16",
        "locale": "en-PK",
        "timeZone": "Asia/Karachi",
    }


async def all_devices(db) -> list[Device]:
    db.expire_all()
    return list(await db.scalars(select(Device).order_by(Device.created_at)))


async def logged_in_as(client, email: str, handle: str, installation_id: str | None):
    await create_user(email, handle)
    tokens = await login(client, email, installation_id=installation_id)
    return tokens, make_client(bearer(tokens))


async def test_register_device_is_idempotent(client, db):
    _, sara = await logged_in_as(client, "sara@example.com", "sara", PHONE)
    async with sara:
        first = await sara.put(f"{API}/me/devices/{PHONE}", json=device_body())
        second = await sara.put(f"{API}/me/devices/{PHONE}", json=device_body())
        listed = await sara.get(f"{API}/me/devices")

    assert first.status_code == 200, first.text
    assert second.status_code == 200
    body = second.json()
    assert body["installationId"] == PHONE
    assert body["platform"] == "ANDROID"
    assert body["hasPushToken"] is True
    assert "pushToken" not in body  # never echoed back
    assert body["lastSeenAt"].endswith("Z")
    assert len(listed.json()) == 1
    assert len(await all_devices(db)) == 1


async def test_a_user_can_have_many_devices(client):
    _, sara = await logged_in_as(client, "sara@example.com", "sara", PHONE)
    async with sara:
        await sara.put(f"{API}/me/devices/{PHONE}", json=device_body(TOKEN_A))
        await sara.put(f"{API}/me/devices/{TABLET}", json=device_body(TOKEN_B, platform="IOS"))
        listed = (await sara.get(f"{API}/me/devices")).json()
    platforms = set()
    for device in listed:
        platforms.add(device["platform"])
    assert platforms == {"ANDROID", "IOS"}


async def test_token_rotation_updates_the_same_row(client, db):
    _, sara = await logged_in_as(client, "sara@example.com", "sara", PHONE)
    async with sara:
        await sara.put(f"{API}/me/devices/{PHONE}", json=device_body(TOKEN_A))
        await sara.put(f"{API}/me/devices/{PHONE}", json=device_body(TOKEN_B))
    devices = await all_devices(db)
    assert len(devices) == 1
    assert devices[0].push_token == TOKEN_B


async def test_a_push_token_moves_to_the_new_installation(client, db):
    """Rule 3: one token, one installation (an app reinstall restored from a backup)."""
    _, sara = await logged_in_as(client, "sara@example.com", "sara", PHONE)
    async with sara:
        await sara.put(f"{API}/me/devices/{PHONE}", json=device_body(TOKEN_A))
        moved = await sara.put(f"{API}/me/devices/{TABLET}", json=device_body(TOKEN_A))
    assert moved.status_code == 200
    by_installation = {}
    for device in await all_devices(db):
        by_installation[str(device.installation_id)] = device.push_token
    assert by_installation == {PHONE: None, TABLET: TOKEN_A}


async def test_push_token_can_be_cleared(client, db):
    """The user turned notifications off in the OS: the app sends pushToken = null."""
    _, sara = await logged_in_as(client, "sara@example.com", "sara", PHONE)
    async with sara:
        await sara.put(f"{API}/me/devices/{PHONE}", json=device_body(TOKEN_A))
        cleared = await sara.put(f"{API}/me/devices/{PHONE}", json=device_body(None))
    assert cleared.json()["hasPushToken"] is False


async def test_logout_removes_the_device(client, db):
    """Rule 4: after logout, no more pushes to that phone."""
    tokens, sara = await logged_in_as(client, "sara@example.com", "sara", PHONE)
    async with sara:
        await sara.put(f"{API}/me/devices/{PHONE}", json=device_body())
    assert len(await all_devices(db)) == 1

    await client.post(f"{API}/auth/logout", json={"refresh_token": tokens["refresh_token"]})
    assert await all_devices(db) == []


async def test_logout_on_the_phone_keeps_the_tablet(client, db):
    await create_user("sara@example.com", "sara")
    phone_tokens = await login(client, "sara@example.com", installation_id=PHONE)
    tablet_tokens = await login(client, "sara@example.com", installation_id=TABLET)
    async with make_client(bearer(phone_tokens)) as phone:
        await phone.put(f"{API}/me/devices/{PHONE}", json=device_body(TOKEN_A))
    async with make_client(bearer(tablet_tokens)) as tablet:
        await tablet.put(f"{API}/me/devices/{TABLET}", json=device_body(TOKEN_B, platform="IOS"))

    await client.post(f"{API}/auth/logout", json={"refresh_token": phone_tokens["refresh_token"]})

    remaining = await all_devices(db)
    assert len(remaining) == 1
    assert str(remaining[0].installation_id) == TABLET
    still_works = await client.post(f"{API}/auth/refresh", json={"refresh_token": tablet_tokens["refresh_token"]})
    assert still_works.status_code == 200


async def test_another_person_logging_in_on_the_same_phone(client, db):
    """
    Rule 2 at login: Sara's session on the phone ends, and her device row
    (with its push token) is deleted, so Omar never sees her notifications.
    """
    sara_tokens, sara = await logged_in_as(client, "sara@example.com", "sara", PHONE)
    async with sara:
        await sara.put(f"{API}/me/devices/{PHONE}", json=device_body(TOKEN_A))

    _, omar = await logged_in_as(client, "omar@example.com", "omar", PHONE)
    assert await all_devices(db) == []  # Sara's row is gone at Omar's login

    sara_refresh = await client.post(f"{API}/auth/refresh", json={"refresh_token": sara_tokens["refresh_token"]})
    assert sara_refresh.status_code == 401  # her session on that phone ended

    async with omar:
        omar_id = (await omar.get(f"{API}/me")).json()["id"]
        await omar.put(f"{API}/me/devices/{PHONE}", json=device_body(TOKEN_A))
    devices = await all_devices(db)
    assert len(devices) == 1
    assert str(devices[0].user_id) == omar_id
    assert devices[0].push_token == TOKEN_A


async def test_logging_in_again_on_my_own_phone_keeps_my_device(client, db):
    await create_user("sara@example.com", "sara")
    first = await login(client, "sara@example.com", installation_id=PHONE)
    async with make_client(bearer(first)) as sara:
        await sara.put(f"{API}/me/devices/{PHONE}", json=device_body())

    second = await login(client, "sara@example.com", installation_id=PHONE)
    assert len(await all_devices(db)) == 1  # the same user: the row stays
    old_session = await client.post(f"{API}/auth/refresh", json={"refresh_token": first["refresh_token"]})
    assert old_session.status_code == 401  # but only ONE session per installation
    new_session = await client.post(f"{API}/auth/refresh", json={"refresh_token": second["refresh_token"]})
    assert new_session.status_code == 200


async def test_session_kept_its_installation_through_refresh(client, db):
    """A refreshed token still knows its installation, so a later logout still removes the device."""
    tokens, sara = await logged_in_as(client, "sara@example.com", "sara", PHONE)
    async with sara:
        await sara.put(f"{API}/me/devices/{PHONE}", json=device_body())
    refreshed = (await client.post(f"{API}/auth/refresh", json={"refresh_token": tokens["refresh_token"]})).json()
    await client.post(f"{API}/auth/logout", json={"refresh_token": refreshed["refresh_token"]})
    assert await all_devices(db) == []


async def test_delete_device_only_touches_my_own(client, db):
    _, sara = await logged_in_as(client, "sara@example.com", "sara", PHONE)
    async with sara:
        await sara.put(f"{API}/me/devices/{PHONE}", json=device_body())
    _, omar = await logged_in_as(client, "omar@example.com", "omar", TABLET)
    async with omar:
        attempt = await omar.delete(f"{API}/me/devices/{PHONE}")
    assert attempt.status_code == 204  # no hint either way
    assert len(await all_devices(db)) == 1  # Sara's phone is untouched

    async with make_client(sara.headers) as sara_again:
        mine = await sara_again.delete(f"{API}/me/devices/{PHONE}")
    assert mine.status_code == 204
    assert await all_devices(db) == []


async def test_device_validation(client):
    _, sara = await logged_in_as(client, "sara@example.com", "sara", PHONE)
    async with sara:
        bad_platform = await sara.put(f"{API}/me/devices/{PHONE}", json=device_body() | {"platform": "WINDOWS"})
        bad_zone = await sara.put(f"{API}/me/devices/{PHONE}", json=device_body() | {"timeZone": "Mars/Base"})
        bad_token = await sara.put(f"{API}/me/devices/{PHONE}", json=device_body("short"))
        bad_id = await sara.put(f"{API}/me/devices/not-a-uuid", json=device_body())
    assert bad_platform.status_code == 422
    assert bad_zone.status_code == 422
    assert bad_token.status_code == 422
    assert bad_id.status_code == 422


async def test_login_rejects_a_malformed_installation_id(client):
    await create_user("sara@example.com", "sara")
    response = await client.post(
        f"{API}/auth/login",
        data={"username": "sara@example.com", "password": "a-long-test-password"},
        headers={"X-Installation-ID": "my-phone"},
    )
    assert response.status_code == 422
