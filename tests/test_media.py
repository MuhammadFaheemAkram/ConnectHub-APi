"""
Media uploads: the flow, what processing does to the image (orientation,
EXIF/GPS, sizes, transparency), what it refuses, attaching to posts and
avatars, and cleanup.
"""

import io
import uuid
from datetime import timedelta

import pytest
from PIL import Image
from sqlalchemy import select, update

from app.core.config import settings
from app.jobs import media_jobs
from app.models import Media, MediaStatus
from tests.conftest import API, TestSessionLocal
from tests.helpers import my_id

GPS_IFD = 0x8825
ORIENTATION = 0x0112


def jpeg(width: int = 800, height: int = 600, gps: bool = False, orientation: int | None = None) -> bytes:
    image = Image.new("RGB", (width, height), (200, 30, 30))
    exif = Image.Exif()
    exif[0x010F] = "PhoneMaker"  # camera make
    if gps:
        exif[GPS_IFD] = {1: "N", 2: (24.0, 51.0, 36.0), 3: "E", 4: (67.0, 0.0, 36.0)}  # Karachi
    if orientation is not None:
        exif[ORIENTATION] = orientation
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", exif=exif.tobytes())
    return buffer.getvalue()


def png(width: int, height: int, transparent: bool = False) -> bytes:
    mode = "RGBA" if transparent else "RGB"
    color = (0, 0, 0, 0) if transparent else (10, 120, 10)
    buffer = io.BytesIO()
    Image.new(mode, (width, height), color).save(buffer, format="PNG")
    return buffer.getvalue()


async def start_upload(client, data: bytes, content_type: str = "image/jpeg", purpose: str = "POST"):
    response = await client.post(
        f"{API}/media/uploads", json={"purpose": purpose, "contentType": content_type, "sizeBytes": len(data)}
    )
    assert response.status_code == 201, response.text
    return response.json()


async def upload(client, fake_storage, recorded_jobs, data: bytes, content_type: str = "image/jpeg", purpose: str = "POST") -> dict:
    """The phone's whole flow: ask, upload to the storage, complete; then the worker runs."""
    form = await start_upload(client, data, content_type, purpose)
    await fake_storage.put(form["upload"]["fields"]["key"], data, content_type)
    completed = await client.post(f"{API}/media/{form['mediaId']}/complete")
    assert completed.status_code == 202, completed.text
    await recorded_jobs.run_all()
    return (await client.get(f"{API}/media/{form['mediaId']}")).json()


def image_at(fake_storage, url: str) -> Image.Image:
    key = url.removeprefix("http://media.test/")
    return Image.open(io.BytesIO(fake_storage.objects[key][0]))


# ------------------------------------------------------------------ the flow


async def test_upload_to_post(user_client, fake_storage, recorded_jobs):
    media = await upload(user_client, fake_storage, recorded_jobs, jpeg(3000, 2000))
    assert media["status"] == "READY"
    assert set(media["variants"]) == {"large", "thumb"}
    assert (media["width"], media["height"]) == (1600, 1067)  # fits 1600, ratio kept

    post = (await user_client.post(f"{API}/posts", json={"content": "Sunset", "mediaId": media["id"]})).json()
    assert post["imageUrl"] == media["variants"]["large"]
    assert post["thumbnailUrl"] == media["variants"]["thumb"]
    assert (post["imageWidth"], post["imageHeight"]) == (1600, 1067)
    assert image_at(fake_storage, post["thumbnailUrl"]).size == (480, 320)
    # The phone's original is gone; only re-encoded variants remain.
    remaining = sorted(fake_storage.objects)
    assert all(key.startswith("media/") for key in remaining)


async def test_upload_form_names_a_server_chosen_key(user_client):
    form = await start_upload(user_client, b"x" * 100)
    me = await my_id(user_client)
    assert form["upload"]["fields"]["key"] == f"uploads/{me}/{form['mediaId']}"
    assert form["maxBytes"] == 100  # the declared size, not the global limit
    assert form["expiresAt"].endswith("Z")


async def test_small_images_are_never_enlarged(user_client, fake_storage, recorded_jobs):
    media = await upload(user_client, fake_storage, recorded_jobs, jpeg(300, 200))
    assert (media["width"], media["height"]) == (300, 200)


# ------------------------------------------------------------------ privacy and correctness


async def test_gps_and_all_exif_are_removed(user_client, fake_storage, recorded_jobs):
    original = Image.open(io.BytesIO(jpeg(gps=True)))
    assert GPS_IFD in original.getexif()  # the test file really carries a location
    media = await upload(user_client, fake_storage, recorded_jobs, jpeg(gps=True))
    for url in media["variants"].values():
        variant = image_at(fake_storage, url)
        assert len(variant.getexif()) == 0  # no GPS, no camera make, nothing
        assert "exif" not in variant.info


async def test_orientation_is_applied_before_exif_is_dropped(user_client, fake_storage, recorded_jobs):
    """A phone photo stored landscape with 'rotate 90' (Orientation 6) must come out portrait."""
    media = await upload(user_client, fake_storage, recorded_jobs, jpeg(800, 400, orientation=6))
    assert (media["width"], media["height"]) == (400, 800)


async def test_transparent_png_gets_a_white_background(user_client, fake_storage, recorded_jobs):
    media = await upload(user_client, fake_storage, recorded_jobs, png(100, 100, transparent=True), content_type="image/png")
    pixel = image_at(fake_storage, media["variants"]["large"]).getpixel((50, 50))
    assert all(channel > 245 for channel in pixel)  # white (JPEG rounding), not black


async def test_avatar_variants_are_square(user_client, fake_storage, recorded_jobs):
    media = await upload(user_client, fake_storage, recorded_jobs, jpeg(1200, 800), purpose="AVATAR")
    assert set(media["variants"]) == {"avatar", "small"}
    assert image_at(fake_storage, media["variants"]["avatar"]).size == (400, 400)
    assert image_at(fake_storage, media["variants"]["small"]).size == (96, 96)


# ------------------------------------------------------------------ what is refused


@pytest.mark.parametrize(
    "data, content_type, reason",
    [
        (b"<html>not an image</html>" * 10, "image/jpeg", "isn't an image"),
        (jpeg()[: len(jpeg()) // 2], "image/jpeg", "damaged"),  # the header is fine, the pixels are cut off
    ],
)
async def test_bad_files_fail_with_a_reason(user_client, fake_storage, recorded_jobs, data, content_type, reason):
    media = await upload(user_client, fake_storage, recorded_jobs, data, content_type)
    assert media["status"] == "FAILED"
    assert reason in media["failureReason"]
    assert fake_storage.objects == {}  # the bad upload is deleted


async def test_other_formats_are_refused_whatever_the_declared_type(user_client, fake_storage, recorded_jobs):
    buffer = io.BytesIO()
    Image.new("RGB", (50, 50)).save(buffer, format="GIF")
    media = await upload(user_client, fake_storage, recorded_jobs, buffer.getvalue(), "image/png")  # "it's a PNG", says the phone
    assert media["status"] == "FAILED"
    assert "JPEG, PNG and WebP" in media["failureReason"]


async def test_too_many_pixels_is_refused_before_decoding(user_client, fake_storage, recorded_jobs, monkeypatch):
    monkeypatch.setattr(settings, "media_max_pixels", 10_000)
    media = await upload(user_client, fake_storage, recorded_jobs, png(200, 200), "image/png")  # 40,000 pixels
    assert media["status"] == "FAILED"
    assert "too many pixels" in media["failureReason"]


async def test_request_validation(user_client):
    too_big = settings.media_max_upload_bytes + 1
    response = await user_client.post(f"{API}/media/uploads", json={"purpose": "POST", "contentType": "image/jpeg", "sizeBytes": too_big})
    assert response.status_code == 413
    assert response.json()["code"] == "FILE_TOO_LARGE"
    for content_type in ("image/gif", "image/heic", "text/html"):
        response = await user_client.post(f"{API}/media/uploads", json={"purpose": "POST", "contentType": content_type, "sizeBytes": 10})
        assert response.status_code == 422, content_type


async def test_complete_needs_the_file_and_is_idempotent(user_client, fake_storage, recorded_jobs):
    form = await start_upload(user_client, jpeg())
    early = await user_client.post(f"{API}/media/{form['mediaId']}/complete")
    assert early.status_code == 409
    assert early.json()["code"] == "UPLOAD_MISSING"

    await fake_storage.put(form["upload"]["fields"]["key"], jpeg(), "image/jpeg")
    first = await user_client.post(f"{API}/media/{form['mediaId']}/complete")
    second = await user_client.post(f"{API}/media/{form['mediaId']}/complete")
    assert first.json()["status"] == second.json()["status"] == "UPLOADED"
    assert recorded_jobs.names("process_media") == ["process_media"]  # queued once


async def test_upload_slots_are_rate_limited(user_client, monkeypatch):
    monkeypatch.setattr(settings, "media_uploads_per_hour", 2)
    for _ in range(2):
        await start_upload(user_client, b"x" * 10)
    response = await user_client.post(f"{API}/media/uploads", json={"purpose": "POST", "contentType": "image/jpeg", "sizeBytes": 10})
    assert response.status_code == 429


# ------------------------------------------------------------------ attaching


async def test_attach_rules(user_client, other_client, fake_storage, recorded_jobs):
    # Not ready yet (the worker hasn't run).
    form = await start_upload(user_client, jpeg())
    await fake_storage.put(form["upload"]["fields"]["key"], jpeg(), "image/jpeg")
    await user_client.post(f"{API}/media/{form['mediaId']}/complete")
    early = await user_client.post(f"{API}/posts", json={"content": "too soon", "mediaId": form["mediaId"]})
    assert early.status_code == 409
    assert early.json()["code"] == "MEDIA_NOT_READY"
    await recorded_jobs.run_all()

    # Someone else's upload looks missing.
    stolen = await other_client.post(f"{API}/posts", json={"content": "mine now", "mediaId": form["mediaId"]})
    assert stolen.status_code == 404
    # Both an external link and an upload: refused.
    both = await user_client.post(f"{API}/posts", json={"content": "x", "mediaId": form["mediaId"], "imageUrl": "https://e.com/a.jpg"})
    assert both.status_code == 422
    # Once is fine, twice is not.
    assert (await user_client.post(f"{API}/posts", json={"content": "ok", "mediaId": form["mediaId"]})).status_code == 201
    again = await user_client.post(f"{API}/posts", json={"content": "again", "mediaId": form["mediaId"]})
    assert again.status_code == 409
    assert again.json()["code"] == "MEDIA_IN_USE"


async def test_an_avatar_upload_cant_be_a_post_image(user_client, fake_storage, recorded_jobs):
    media = await upload(user_client, fake_storage, recorded_jobs, jpeg(), purpose="AVATAR")
    response = await user_client.post(f"{API}/posts", json={"content": "x", "mediaId": media["id"]})
    assert response.status_code == 422


async def test_a_failed_attach_creates_no_post(user_client, fake_storage, recorded_jobs):
    form = await start_upload(user_client, jpeg())  # never uploaded: PENDING
    response = await user_client.post(f"{API}/posts", json={"content": "x", "mediaId": form["mediaId"]})
    assert response.status_code == 409
    assert (await user_client.get(f"{API}/me")).json()["postsCount"] == 0


async def test_uploaded_avatar_everywhere(user_client, other_client, fake_storage, recorded_jobs):
    media = await upload(user_client, fake_storage, recorded_jobs, jpeg(), purpose="AVATAR")
    me = (await user_client.patch(f"{API}/me/profile", json={"avatarMediaId": media["id"]})).json()
    assert me["avatarUrl"] == media["variants"]["avatar"]
    post = (await user_client.post(f"{API}/posts", json={"content": "new face"})).json()
    assert post["author"]["avatarUrl"] == media["variants"]["avatar"]
    seen_by_omar = (await other_client.get(f"{API}/users/{me['id']}")).json()
    assert seen_by_omar["avatarUrl"] == media["variants"]["avatar"]

    # A new avatar releases the old one; an external link replaces an upload.
    second = await upload(user_client, fake_storage, recorded_jobs, jpeg(), purpose="AVATAR")
    await user_client.patch(f"{API}/me/profile", json={"avatarMediaId": second["id"]})
    async with TestSessionLocal() as db:
        first_row = await db.get(Media, uuid.UUID(media["id"]))
        assert first_row.attached_at is None
    linked = (await user_client.patch(f"{API}/me/profile", json={"avatarUrl": "https://example.com/me.png"})).json()
    assert linked["avatarUrl"] == "https://example.com/me.png"


# ------------------------------------------------------------------ cleanup


async def test_cleanup_deletes_only_unused_old_media(user_client, fake_storage, recorded_jobs, frozen_clock):
    used = await upload(user_client, fake_storage, recorded_jobs, jpeg())
    await user_client.post(f"{API}/posts", json={"content": "keep", "mediaId": used["id"]})
    unused = await upload(user_client, fake_storage, recorded_jobs, jpeg())
    abandoned = await start_upload(user_client, jpeg())  # never uploaded
    async with TestSessionLocal() as db:
        await db.execute(update(Media).values(created_at=frozen_clock.now() - timedelta(hours=25)))
        await db.commit()

    removed = await media_jobs.cleanup_media({"sessions": TestSessionLocal})
    assert removed == 2
    async with TestSessionLocal() as db:
        left = list(await db.scalars(select(Media.id)))
    assert [str(media_id) for media_id in left] == [used["id"]]
    for url in unused["variants"].values():
        assert url.removeprefix("http://media.test/") not in fake_storage.objects
    for url in used["variants"].values():
        assert url.removeprefix("http://media.test/") in fake_storage.objects
    assert abandoned["mediaId"]


async def test_media_of_others_is_private(user_client, other_client, fake_storage, recorded_jobs):
    media = await upload(user_client, fake_storage, recorded_jobs, jpeg())
    assert (await other_client.get(f"{API}/media/{media['id']}")).status_code == 404


async def test_processing_twice_does_nothing(user_client, fake_storage, recorded_jobs):
    media = await upload(user_client, fake_storage, recorded_jobs, jpeg())
    again = await media_jobs.process_media({"sessions": TestSessionLocal}, media["id"])
    assert again == "nothing to do"
    async with TestSessionLocal() as db:
        assert (await db.get(Media, uuid.UUID(media["id"]))).status == MediaStatus.READY


async def test_a_file_bigger_than_announced_fails(user_client, fake_storage, recorded_jobs):
    """The storage enforces the declared size; the server checks again on complete (defense in depth)."""
    form = await start_upload(user_client, b"x" * 100)  # announced 100 bytes
    await fake_storage.put(form["upload"]["fields"]["key"], jpeg(), "image/jpeg")  # uploaded far more
    completed = (await user_client.post(f"{API}/media/{form['mediaId']}/complete")).json()
    assert completed["status"] == "FAILED"
    assert "bigger than announced" in completed["failureReason"]
    assert fake_storage.objects == {}
    assert recorded_jobs.names("process_media") == []

