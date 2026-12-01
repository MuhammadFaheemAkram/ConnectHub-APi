"""
PUT /me/devices/{installationId}: "this installation of the app belongs to me,
and here is its push token". (Rules: app/models/device.py.)

The app calls it:
  - right after login (with the FCM token if it has one);
  - when FCM gives it a NEW token (onNewToken / messaging(_:didReceiveRegistrationToken:));
  - on app start, at most once a day, so `lastSeenAt` stays fresh;
  - with pushToken = null when the user turned notifications off in the OS.
"""

import uuid
from typing import Annotated

from pydantic import ConfigDict, Field, StringConstraints

from app.models.enums import Platform
from app.schemas.common import CamelModel, TimeZoneName, UtcDateTime

ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)]
# BCP 47 language tags: "en", "en-US", "ur-PK", "zh-Hant-TW" (35 = the longest common form).
LocaleTag = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[A-Za-z]{2,3}([-_][A-Za-z0-9]{2,8})*$", max_length=35)]
# FCM registration tokens are ~160 URL-safe characters (letters, digits, - _ :).
PushToken = Annotated[str, StringConstraints(strip_whitespace=True, min_length=20, max_length=512, pattern=r"^[A-Za-z0-9_:\-.]+$")]


class DeviceRegister(CamelModel):
    model_config = ConfigDict(extra="forbid")

    platform: Platform
    push_token: PushToken | None = Field(default=None, description="The FCM registration token; null = no pushes to this device.")
    app_version: ShortText | None = Field(default=None, examples=["1.4.0 (42)"])
    os_version: ShortText | None = Field(default=None, examples=["Android 16", "iOS 26.1"])
    locale: LocaleTag | None = Field(default=None, examples=["en-PK"])
    time_zone: TimeZoneName | None = Field(default=None, examples=["Asia/Karachi"])


class DeviceResponse(CamelModel):
    """
    The token itself isn't echoed back: the app already has it, and responses
    end up in logs and crash reports more often than requests do.
    """

    installation_id: uuid.UUID
    platform: Platform
    has_push_token: bool
    app_version: str | None
    os_version: str | None
    locale: str | None
    time_zone: str | None
    created_at: UtcDateTime
    last_seen_at: UtcDateTime
