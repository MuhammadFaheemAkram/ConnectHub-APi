"""SettingsService: GET / PATCH /settings (the language and push preferences)."""

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import User, UserSettings
from app.schemas import SettingsUpdate


class SettingsService:
    def __init__(self, db: AsyncSession, user: User):
        self.db = db
        self.user = user

    async def get(self) -> UserSettings:
        # The row is created with the account (AuthService.register), so it exists.
        return await self.db.get_one(UserSettings, self.user.id)

    async def update(self, data: SettingsUpdate) -> UserSettings:
        """Only fields that were sent AND not null change: {"pushLikes": false}."""
        row = await self.get()
        changes = data.model_dump(exclude_unset=True)
        for field, value in changes.items():
            if value is not None:
                setattr(row, field, value)
        await self.db.commit()
        return row
