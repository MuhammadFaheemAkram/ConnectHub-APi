"""
OBJECT STORAGE (Phase 6): where image BYTES live. The database only keeps
their keys ("media/<id>/large.jpg") and facts (size, width, height).

    S3Storage     boto3 against any S3-compatible server: RustFS in
                  development (Docker, port 9000), AWS S3 / Cloudflare R2 /
                  Google Cloud Storage (S3 mode) in production. Same code.
    tests         FakeStorage (tests/conftest.py): a dict in memory.

THE BUCKET HAS TWO AREAS
    uploads/<owner>/<media id>      PRIVATE: what phones upload (unchecked bytes)
    media/<media id>/<variant>.jpg  PUBLIC READ: what the worker made from it
Anything a phone sends is untrusted until the worker has decoded and
re-encoded it, so only re-encoded files are ever public.

WHY PRESIGNED *POST* (and not a presigned PUT)
A presigned URL lets the phone upload STRAIGHT to the storage, without the
bytes passing through the API (a 10 MB photo would tie up an API worker and
its bandwidth). Two kinds exist:
  - presigned PUT: signs the URL. It can't limit the SIZE, and the signature
    covers the host name, so a URL made for "localhost" fails when the
    Android emulator uses another name for the same machine;
  - presigned POST: signs a POLICY: "this key, this Content-Type, between 1
    and 10,485,760 bytes, until 10:15". The STORAGE enforces it (tested on
    RustFS: an oversized upload gets 400 EntityTooLarge), and the host name
    isn't part of the signature (tested: signed for localhost, sent to
    127.0.0.1: 204).
The phone sends a multipart form: the policy fields first, the file last
(OkHttp MultipartBody / URLSession with a multipart body).

boto3 IS BLOCKING: every network call goes through asyncio.to_thread so the
event loop keeps serving others (the Argon2 lesson from Evently). Signing a
POST policy is local computation (no network), so it runs directly.
"""

import asyncio
import json
from dataclasses import dataclass
from typing import Protocol

from app.core.config import settings

UPLOADS_PREFIX = "uploads/"
PUBLIC_PREFIX = "media/"
IMMUTABLE = "public, max-age=31536000, immutable"  # a variant's bytes never change (new upload = new id)


@dataclass(frozen=True)
class UploadForm:
    """What the phone needs to upload: POST `url` as multipart, these `fields` first, then `file`."""

    url: str
    fields: dict[str, str]


@dataclass(frozen=True)
class StoredObject:
    size: int
    content_type: str | None


class ObjectStorage(Protocol):
    def upload_form(self, key: str, content_type: str, max_bytes: int, expires_seconds: int) -> UploadForm: ...
    async def head(self, key: str) -> StoredObject | None: ...
    async def get(self, key: str) -> bytes: ...
    async def put(self, key: str, data: bytes, content_type: str) -> None: ...
    async def delete(self, keys: list[str]) -> None: ...
    def public_url(self, key: str) -> str: ...


class S3Storage:
    def __init__(self):
        import boto3
        from botocore.config import Config

        config = Config(signature_version="s3v4", s3={"addressing_style": "path"}, retries={"max_attempts": 3})
        self._client = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint_url,
            aws_access_key_id=settings.s3_access_key,
            aws_secret_access_key=settings.s3_secret_key,
            region_name=settings.s3_region,
            config=config,
        )
        self._bucket = settings.s3_bucket

    def upload_form(self, key: str, content_type: str, max_bytes: int, expires_seconds: int) -> UploadForm:
        post = self._client.generate_presigned_post(
            self._bucket,
            key,
            Fields={"Content-Type": content_type},
            Conditions=[{"Content-Type": content_type}, ["content-length-range", 1, max_bytes]],
            ExpiresIn=expires_seconds,
        )
        # boto3 builds the URL from the SERVER's endpoint; phones use the public one.
        url = settings.media_public_base_url.rstrip("/") + "/" + self._bucket
        return UploadForm(url=url, fields=post["fields"])

    async def head(self, key: str) -> StoredObject | None:
        from botocore.exceptions import ClientError

        try:
            answer = await asyncio.to_thread(self._client.head_object, Bucket=self._bucket, Key=key)
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                return None
            raise
        return StoredObject(size=answer["ContentLength"], content_type=answer.get("ContentType"))

    async def get(self, key: str) -> bytes:
        answer = await asyncio.to_thread(self._client.get_object, Bucket=self._bucket, Key=key)
        return await asyncio.to_thread(answer["Body"].read)

    async def put(self, key: str, data: bytes, content_type: str) -> None:
        await asyncio.to_thread(
            self._client.put_object,
            Bucket=self._bucket,
            Key=key,
            Body=data,
            ContentType=content_type,
            CacheControl=IMMUTABLE,
        )

    async def delete(self, keys: list[str]) -> None:
        if not keys:
            return
        objects = []
        for key in keys:
            objects.append({"Key": key})
        await asyncio.to_thread(self._client.delete_objects, Bucket=self._bucket, Delete={"Objects": objects})

    def public_url(self, key: str) -> str:
        return settings.media_public_base_url.rstrip("/") + "/" + self._bucket + "/" + key

    def ensure_bucket(self) -> str:
        """Create the bucket if needed and make media/* public (scripts/setup_storage.py; idempotent)."""
        from botocore.exceptions import ClientError

        # HEAD first: creating a bucket you already own "succeeds" on some
        # servers (RustFS, AWS us-east-1), so the answer can't tell us.
        try:
            self._client.head_bucket(Bucket=self._bucket)
            created = "already there"
        except ClientError:
            self._client.create_bucket(Bucket=self._bucket)
            created = "created"
        policy = {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Principal": {"AWS": ["*"]},
                    "Action": ["s3:GetObject"],
                    "Resource": [f"arn:aws:s3:::{self._bucket}/{PUBLIC_PREFIX}*"],
                }
            ],
        }
        self._client.put_bucket_policy(Bucket=self._bucket, Policy=json.dumps(policy))
        return f"bucket {self._bucket} {created}; {PUBLIC_PREFIX}* is public, {UPLOADS_PREFIX}* private"


_storage: ObjectStorage | None = None


def get_storage() -> ObjectStorage:
    global _storage
    if _storage is None:
        _storage = S3Storage()
    return _storage


def public_url(key: str | None) -> str | None:
    """The URL a phone uses for a stored variant (None stays None)."""
    if key is None:
        return None
    return get_storage().public_url(key)
