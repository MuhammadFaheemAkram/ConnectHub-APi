"""UserRepository: queries for the `users` table."""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import User


class UserRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def get_by_id(self, user_id: uuid.UUID) -> User | None:
        return await self.db.get(User, user_id)

    async def get_by_email(self, email: str) -> User | None:
        """`email` must already be lower-case (the schemas normalize it)."""
        return (await self.db.scalars(select(User).where(User.email == email))).first()

    async def get_by_handle(self, handle: str) -> User | None:
        """`handle` must already be normalized (lower-case, no '@')."""
        return (await self.db.scalars(select(User).where(User.handle == handle))).first()

    async def taken_handles(self, candidates: list[str]) -> set[str]:
        """
        Which of these handles already exist? ONE query for the whole list
        (WHERE handle = ANY(...), using the unique index), instead of one
        query per candidate.
        """
        result = await self.db.scalars(select(User.handle).where(User.handle.in_(candidates)))
        taken = set()
        for handle in result:
            taken.add(handle)
        return taken

    async def add(self, user: User) -> User:
        self.db.add(user)  # remembers the object: no database work, no await
        await self.db.flush()  # sends the INSERT now (inside the open transaction)
        return user
