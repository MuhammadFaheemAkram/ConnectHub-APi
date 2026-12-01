"""
Profiles: GET /users/..., PATCH /me/profile, and what is private.
"""

import uuid

from tests.conftest import API


async def test_public_profile_has_no_email(user_client, other_client):
    omar_id = (await other_client.get(f"{API}/me")).json()["id"]
    response = await user_client.get(f"{API}/users/{omar_id}")
    assert response.status_code == 200
    body = response.json()
    assert body["handle"] == "omar"
    assert body["isMe"] is False
    assert "email" not in body
    assert body["createdAt"].endswith("Z")


async def test_my_own_profile_says_is_me(user_client):
    my_id = (await user_client.get(f"{API}/me")).json()["id"]
    body = (await user_client.get(f"{API}/users/{my_id}")).json()
    assert body["isMe"] is True


async def test_profile_by_handle_ignores_case_and_at_sign(user_client, other_client):
    for written in ("omar", "OMAR", "@Omar", "%40omar"):  # %40 = "@" in a URL
        response = await user_client.get(f"{API}/users/by-handle/{written}")
        assert response.status_code == 200, written
        assert response.json()["handle"] == "omar"


async def test_unknown_profiles_are_404(user_client):
    assert (await user_client.get(f"{API}/users/{uuid.uuid4()}")).status_code == 404
    assert (await user_client.get(f"{API}/users/by-handle/nobody_here")).status_code == 404


async def test_profiles_need_login(client):
    assert (await client.get(f"{API}/users/{uuid.uuid4()}")).status_code == 401


async def test_disabled_accounts_look_missing(user_client, other_client, db, frozen_clock):
    from app.models import User

    omar_id = (await other_client.get(f"{API}/me")).json()["id"]
    omar = await db.get(User, uuid.UUID(omar_id))
    omar.disabled_at = frozen_clock.now()
    await db.commit()
    assert (await user_client.get(f"{API}/users/{omar_id}")).status_code == 404
    assert (await user_client.get(f"{API}/users/by-handle/omar")).status_code == 404


async def test_update_profile_partial(user_client):
    response = await user_client.patch(f"{API}/me/profile", json={"bio": "  Mobile dev  "})
    assert response.status_code == 200
    body = response.json()
    assert body["bio"] == "Mobile dev"  # trimmed
    assert body["name"] == "Sara Ahmed"  # untouched

    response = await user_client.patch(
        f"{API}/me/profile", json={"name": "Sara A.", "avatarUrl": "https://example.com/sara.png"}
    )
    assert response.json()["name"] == "Sara A."
    assert response.json()["avatarUrl"] == "https://example.com/sara.png"

    removed = await user_client.patch(f"{API}/me/profile", json={"avatarUrl": None})
    assert removed.json()["avatarUrl"] is None
    ignored = await user_client.patch(f"{API}/me/profile", json={"name": None})
    assert ignored.json()["name"] == "Sara A."


async def test_change_handle(user_client):
    response = await user_client.patch(f"{API}/me/profile", json={"handle": "@Sara_Codes"})
    assert response.status_code == 200
    assert response.json()["handle"] == "sara_codes"
    found = await user_client.get(f"{API}/users/by-handle/sara_codes")
    assert found.status_code == 200
    # Setting the handle I already have is fine (not "taken by me").
    again = await user_client.patch(f"{API}/me/profile", json={"handle": "SARA_CODES"})
    assert again.status_code == 200


async def test_handle_taken_is_409_whatever_the_case(user_client, other_client):
    response = await user_client.patch(f"{API}/me/profile", json={"handle": "OMAR"})
    assert response.status_code == 409
    assert response.json()["code"] == "HANDLE_TAKEN"


async def test_profile_validation(user_client):
    cases = [
        {"handle": "admin"},  # reserved
        {"handle": "no spaces"},
        {"handle": "ab"},
        {"bio": "x" * 161},
        {"avatarUrl": "http://example.com/a.png"},  # not https
        {"avatarUrl": "javascript:alert(1)"},
        {"name": "S"},
        {"email": "new@example.com"},  # not editable here
    ]
    for body in cases:
        response = await user_client.patch(f"{API}/me/profile", json=body)
        assert response.status_code == 422, body
