"""
ACCOUNT STATE (Phase 8): suspending, reinstating and deleting accounts.

ONE SWITCH FOR "GONE EVERYWHERE": users.disabled_at
Since Phase 1 every query that shows people or their content filters
`disabled_at IS NULL` (feeds, search, profiles, comments, notifications,
pushes, chat, sockets). So setting it makes an account disappear for
everyone, at once, in one UPDATE, without touching their posts.
`disabled_reason` says why:

    SUSPENDED   a moderator decided it (POST /admin/reports/{id}/resolve
                SUSPEND_USER). Their content stays, hidden; an admin can
                reinstate them and everything reappears.
    DELETING    the owner asked (POST /me/deletion). The delete_account job
                (app/jobs/account_jobs.py) then removes everything, in batches.

Both also log the account out everywhere: refresh tokens and devices are
deleted (no more pushes to their phones), and their open sockets get
"account:disabled" and are disconnected. An access token already issued
still decodes for up to its lifetime, but get_current_user refuses a
disabled account (403) on every request.
"""

import logging
import uuid

from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock, queue
from app.core.exceptions import AccountSuspendedError, ConflictError, ForbiddenError, NotFoundError, UnauthorizedError
from app.core.security import verify_password
from app.models import Device, DisabledReason, RefreshToken, User
from app.realtime.emitter import disconnect_user

logger = logging.getLogger(__name__)


async def disable(db: AsyncSession, user_id: uuid.UUID, reason: DisabledReason) -> None:
    """Hide the account everywhere and log it out (no commit: part of the caller's transaction)."""
    await db.execute(
        update(User).where(User.id == user_id).values(disabled_at=clock.utc_now(), disabled_reason=reason)
    )
    await db.execute(delete(RefreshToken).where(RefreshToken.user_id == user_id))
    await db.execute(delete(Device).where(Device.user_id == user_id))


async def after_disable(user_id: uuid.UUID, reason: DisabledReason) -> None:
    """After COMMIT: close the account's live sockets (they'd fail on the next event anyway)."""
    await disconnect_user(user_id, reason.value)


def refuse_disabled(user: User, invalid_message: str) -> None:
    """
    For login, refresh and every request (get_current_user): a disabled
    account gets no tokens and no answers.
      SUSPENDED  403 ACCOUNT_SUSPENDED (the person should know why)
      DELETING   401, the same as a wrong password or an unknown token: the
                 account is going away, and nothing about it is revealed
      (no reason: disabled by hand, Phase 1's 403)
    """
    if user.is_active:
        return
    if user.disabled_reason == DisabledReason.DELETING:
        raise UnauthorizedError(invalid_message)
    if user.disabled_reason == DisabledReason.SUSPENDED:
        raise AccountSuspendedError("This account has been suspended for breaking the community rules.")
    raise ForbiddenError("This account is disabled.")


class AccountService:
    def __init__(self, db: AsyncSession, viewer: User):
        self.db = db
        self.viewer = viewer

    async def request_deletion(self, password: str) -> None:
        """
        POST /me/deletion {password}. The password again, even though the
        request carries a valid token: a phone left unlocked, or a stolen
        token, must not be enough to destroy an account.

        Answers 202 at once: the account is gone for everyone from now on;
        the job removes the data in the background (seconds for a normal
        account, longer for a big one).
        """
        if not await verify_password(password, self.viewer.hashed_password):
            raise UnauthorizedError("The password is incorrect.")
        user_id = self.viewer.id
        await disable(self.db, user_id, DisabledReason.DELETING)
        await self.db.commit()
        await queue.enqueue("delete_account", str(user_id), job_id=f"delete-account:{user_id}")
        await after_disable(user_id, DisabledReason.DELETING)
        logger.info("Account deletion requested: %s", user_id)


class AdminAccountService:
    """Moderators' actions on accounts (the routes check is_admin)."""

    def __init__(self, db: AsyncSession, admin: User):
        self.db = db
        self.admin = admin

    async def suspend(self, user_id: uuid.UUID) -> None:
        user = await self.db.get(User, user_id, with_for_update=True)
        if user is None or user.disabled_reason == DisabledReason.DELETING:
            raise NotFoundError("User not found.")
        if user.id == self.admin.id:
            raise ConflictError("You can't suspend your own account.")
        if user.disabled_reason == DisabledReason.SUSPENDED:
            await self.db.rollback()
            return  # already suspended: a retried click
        await disable(self.db, user_id, DisabledReason.SUSPENDED)
        await self.db.commit()
        await after_disable(user_id, DisabledReason.SUSPENDED)
        logger.info("Account suspended: %s by %s", user_id, self.admin.id)

    async def reinstate(self, user_id: uuid.UUID) -> None:
        """Undo a suspension: everything they posted reappears (nothing was deleted)."""
        user = await self.db.get(User, user_id, with_for_update=True)
        if user is None or user.disabled_reason == DisabledReason.DELETING:
            raise NotFoundError("User not found.")
        if user.disabled_reason != DisabledReason.SUSPENDED:
            await self.db.rollback()
            return
        user.disabled_at = None
        user.disabled_reason = None
        await self.db.commit()
        logger.info("Account reinstated: %s by %s", user_id, self.admin.id)
