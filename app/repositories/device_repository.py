"""
DeviceRepository: queries for `devices` (the rules are in app/models/device.py).
"""

import uuid

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Device


class DeviceRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def list_for_user(self, user_id: uuid.UUID) -> list[Device]:
        statement = select(Device).where(Device.user_id == user_id).order_by(Device.last_seen_at.desc())
        return list(await self.db.scalars(statement))

    async def release_push_token(self, push_token: str, keep_installation_id: uuid.UUID) -> None:
        """
        Rule 3: a token belongs to ONE installation. If another row holds this
        token (an old install on the same phone), that row loses it, BEFORE
        we give it to the new row (otherwise the UNIQUE index would refuse).
        """
        statement = (
            update(Device)
            .where(Device.push_token == push_token, Device.installation_id != keep_installation_id)
            .values(push_token=None)
        )
        await self.db.execute(statement)

    async def upsert(self, values: dict) -> Device:
        """
        Create the row, or replace an existing one with the same installation
        id, in ONE atomic statement:

            INSERT INTO devices (...) VALUES (...)
            ON CONFLICT (installation_id) DO UPDATE SET user_id = ..., push_token = ..., ...
            RETURNING *

        "Find it, then insert or update" in Python would race: the app often
        sends two registrations at once (login + a token refresh), and both
        would see "no row" and both INSERT. ON CONFLICT lets PostgreSQL decide
        under its own lock. (The same tool as Momentum's PUT create-or-replace.)

        Rule 2 is the `user_id` in the SET list: the row moves to whoever is
        registering it now.
        """
        updatable = {}
        for key, value in values.items():
            if key not in ("installation_id", "created_at"):
                updatable[key] = value
        statement = (
            insert(Device)
            .values(**values)
            .on_conflict_do_update(index_elements=[Device.installation_id], set_=updatable)
            .returning(Device)
        )
        # populate_existing: if this session already holds the row, refresh it
        # with what the statement returned.
        result = await self.db.scalars(statement, execution_options={"populate_existing": True})
        return result.one()

    async def delete(self, installation_id: uuid.UUID, user_id: uuid.UUID | None = None) -> int:
        """
        Remove one installation's row. With `user_id`, only if it belongs to
        that user (so nobody can log out someone else's phone by guessing ids).
        """
        statement = delete(Device).where(Device.installation_id == installation_id)
        if user_id is not None:
            statement = statement.where(Device.user_id == user_id)
        result = await self.db.execute(statement)
        return result.rowcount

    async def delete_if_owned_by_someone_else(self, installation_id: uuid.UUID, user_id: uuid.UUID) -> int:
        """At login: the installation's row goes, unless it already belongs to the user logging in."""
        statement = delete(Device).where(Device.installation_id == installation_id, Device.user_id != user_id)
        result = await self.db.execute(statement)
        return result.rowcount
