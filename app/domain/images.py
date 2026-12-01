"""
IMAGE PROCESSING (Phase 6): pure functions on bytes, no database, no network.
CPU work: the worker runs them in a thread (asyncio.to_thread).

    make_variants(data, purpose, max_pixels) -> [Variant(name, bytes, width, height), ...]
    raises ImageRejected("...") for anything we won't publish

WHAT HAPPENS TO AN UPLOAD
 1. TRUST NOTHING THE PHONE SAID. The file name and the declared Content-Type
    are claims; Pillow reads the first bytes ("magic numbers": JPEG starts with
    FF D8 FF, PNG with 89 50 4E 47) and tells us what it really is. Only JPEG,
    PNG and WebP are accepted. (A text file renamed photo.jpg is refused.)
 2. COUNT PIXELS BEFORE DECODING. A "decompression bomb": a tiny PNG that
    claims 50,000 x 50,000 pixels would need ~7.5 GB of memory once decoded.
    The size is in the header, so it's checked before anything is decoded.
 3. ROTATE BY EXIF, THEN THROW EXIF AWAY. Phones store "this photo is
    sideways" as an EXIF Orientation tag instead of rotating the pixels;
    exif_transpose applies it. Then we re-encode WITHOUT any EXIF: photos
    carry GPS coordinates (where you live), the camera serial, the time.
    Publishing them is a classic privacy leak.
 4. RE-ENCODE: always a fresh JPEG (quality 85, progressive) in the sizes the
    apps need. Re-encoding also neutralizes files crafted to exploit image
    decoders on other people's phones: only pixels survive.

    AVATAR  square, center-cropped: "avatar" 400x400, "small" 96x96
    POST    fit inside 1600x1600 (never enlarged): "large"; and 480x480: "thumb"
"""

import io
from dataclasses import dataclass

from PIL import Image, ImageOps, UnidentifiedImageError

from app.models.media import MediaPurpose

ACCEPTED_FORMATS = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}
JPEG = "image/jpeg"


class ImageRejected(Exception):
    """The upload isn't an image we publish. The message is safe to show the user."""


@dataclass(frozen=True)
class Variant:
    name: str
    data: bytes
    width: int
    height: int


def make_variants(data: bytes, purpose: MediaPurpose, max_pixels: int) -> list[Variant]:
    image = _open_checked(data, max_pixels)
    image = ImageOps.exif_transpose(image)  # step 3: upright pixels, Orientation applied
    image = _to_rgb(image)
    if purpose == MediaPurpose.AVATAR:
        return [_square(image, "avatar", 400), _square(image, "small", 96)]
    return [_fit(image, "large", 1600), _fit(image, "thumb", 480, quality=80)]


def _open_checked(data: bytes, max_pixels: int) -> Image.Image:
    try:
        image = Image.open(io.BytesIO(data))  # reads the HEADER only (lazy)
    except (UnidentifiedImageError, OSError):
        raise ImageRejected("This file isn't an image.")
    if image.format not in ACCEPTED_FORMATS:
        raise ImageRejected("Only JPEG, PNG and WebP images are accepted.")
    width, height = image.size
    if width * height > max_pixels:  # step 2: before decoding a single pixel
        raise ImageRejected("This image is too large (too many pixels).")
    try:
        image.load()  # now decode: a truncated or corrupt file fails HERE
    except (OSError, SyntaxError, Image.DecompressionBombError):
        raise ImageRejected("This image is damaged and can't be read.")
    return image


def _to_rgb(image: Image.Image) -> Image.Image:
    """JPEG has no transparency: put transparent PNG/WebP pixels on white (not black)."""
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return image.convert("RGB")


def _encode(image: Image.Image, quality: int = 85) -> bytes:
    """A fresh JPEG with NO EXIF (we never pass `exif=`), only the color profile kept."""
    buffer = io.BytesIO()
    options = {"format": "JPEG", "quality": quality, "optimize": True, "progressive": True}
    icc_profile = image.info.get("icc_profile")
    if icc_profile:
        options["icc_profile"] = icc_profile  # colors, not personal data
    image.save(buffer, **options)
    return buffer.getvalue()


def _fit(image: Image.Image, name: str, box: int, quality: int = 85) -> Variant:
    copy = image.copy()
    copy.thumbnail((box, box), Image.Resampling.LANCZOS)  # keeps the ratio, never enlarges
    return Variant(name=name, data=_encode(copy, quality), width=copy.width, height=copy.height)


def _square(image: Image.Image, name: str, side: int) -> Variant:
    cropped = ImageOps.fit(image, (side, side), Image.Resampling.LANCZOS, centering=(0.5, 0.5))
    return Variant(name=name, data=_encode(cropped), width=side, height=side)
