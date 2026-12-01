"""
DeviceService: the app installations a user is logged in on, and their push
tokens (rules in app/models/device.py).

    register(installation_id, ...)  PUT    /me/devices/{installationId}
    list()                          GET    /me/devices
    remove(installation_id)         DELETE /me/devices/{installationId}

Logout (AuthService) removes the device too; DELETE is for an app that wants
to stop pushes WITHOUT logging out (e.g. the user revoked the OS permission).
"""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.models import Device, User
from app.repositories import DeviceRepository
from app.schemas import DeviceRegister, DeviceResponse


def to_response(device: Device) -> DeviceResponse:
    return DeviceResponse(
        installation_id=device.installation_id,
        platform=device.platform,
        has_push_token=device.push_token is not None,
        app_version=device.app_version,
        os_version=device.os_version,
        locale=device.locale,
        time_zone=device.time_zone,
        created_at=device.created_at,
        last_seen_at=device.last_seen_at,
    )


class DeviceService:
    def __init__(self, db: AsyncSession, user: User):
        self.db = db
        self.user = user
        self.devices = DeviceRepository(db)

    async def register(self, installation_id: uuid.UUID, data: DeviceRegister) -> DeviceResponse:
        """
        Create or replace the row for this installation, in one transaction:
          1. if another installation holds this push token, it loses it (rule 3);
          2. INSERT ... ON CONFLICT DO UPDATE: the row is (now) mine (rules 1-2).
        The whole body replaces the row (PUT semantics): a field left out
        becomes NULL, so a token the app no longer has is really gone.
        """
        now = clock.utc_now()
        if data.push_token is not None:
            await self.devices.release_push_token(data.push_token, keep_installation_id=installation_id)

        device = await self.devices.upsert(
            {
                "installation_id": installation_id,
                "user_id": self.user.id,
                "platform": data.platform,
                "push_token": data.push_token,
                "app_version": data.app_version,
                "os_version": data.os_version,
                "locale": data.locale,
                "time_zone": data.time_zone,
                "created_at": now,
                # ON CONFLICT DO UPDATE is a Core statement: the ORM's
                # onupdate=func.now() doesn't run for it, so we set it ourselves.
                "updated_at": now,
                "last_seen_at": now,
            }
        )
        await self.db.commit()
        return to_response(device)

    async def list(self) -> list[DeviceResponse]:
        responses = []
        for device in await self.devices.list_for_user(self.user.id):
            responses.append(to_response(device))
        return responses

    async def remove(self, installation_id: uuid.UUID) -> None:
        """Always 204. Someone else's installation id is silently ignored (no hint that it exists)."""
        await self.devices.delete(installation_id, user_id=self.user.id)
        await self.db.commit()
