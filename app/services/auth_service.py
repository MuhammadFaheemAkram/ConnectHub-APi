"""
AuthService: accounts and sessions. Carried over from Momentum; new here:

    register  ALSO picks a unique @handle (with a retry when two people with
              the same name sign up at the same moment)
    login     remembers WHICH INSTALLATION logged in (X-Installation-ID) and
              ends any other session on that installation
    logout    ALSO forgets that installation's push token: a logged-out phone
              must never receive the account's notifications

    register  name + email + password        -> new user + settings row
    login     email + password (+ installation) -> access + refresh token (a new family)
    refresh   refresh token                  -> new access + new refresh token (rotation)
    logout    refresh token                  -> that login's tokens revoked, its device removed

Reading tip: every `await` below is a point where this request steps aside
and the event loop serves others (PostgreSQL, or Argon2 in a worker thread).
"""

import logging
import uuid
from datetime import timedelta

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.core.config import settings
from app.core.db_errors import violated_constraint
from app.core.exceptions import EmailTakenError, UnauthorizedError
from app.core.rate_limit import RateLimiter, login_limits, register_limit
from app.core.security import (
    create_access_token,
    hash_password,
    hash_refresh_token,
    new_refresh_token,
    verify_password,
    waste_time_like_a_password_check,
)
from app.domain.handles import base_handle, handle_candidates
from app.models import RefreshToken, User, UserSettings
from app.repositories import DeviceRepository, RefreshTokenRepository, UserRepository
from app.schemas import TokenResponse, UserRegister
from app.services.account_service import refuse_disabled

# The SAME message for "no such email" and "wrong password".
INVALID_LOGIN_MESSAGE = "Incorrect email or password."
INVALID_REFRESH_MESSAGE = "Your session has ended. Please log in again."
EMAIL_TAKEN_MESSAGE = "An account with this email already exists."

# How many times register() picks a new handle after losing a race for one.
HANDLE_ATTEMPTS = 3

logger = logging.getLogger(__name__)


class AuthService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.users = UserRepository(db)
        self.refresh_tokens = RefreshTokenRepository(db)
        self.devices = DeviceRepository(db)

    # ------------------------------------------------------------ register

    async def register(self, data: UserRegister, client_ip: str) -> User:
        await RateLimiter(self.db).hit(register_limit(), client_ip)

        if await self.users.get_by_email(data.email) is not None:
            raise EmailTakenError(EMAIL_TAKEN_MESSAGE)

        hashed = await hash_password(data.password)  # ~40 ms, in a worker thread
        base = base_handle(data.name, data.email)

        # THE HANDLE RACE
        # "Is maya_chen free?" and "INSERT maya_chen" are two steps. Two people
        # named Maya Chen signing up at the same moment both see "free", and
        # the UNIQUE index lets only the first INSERT through. The second gets
        # an IntegrityError on uq_users_handle; instead of failing the sign-up,
        # we pick again (the lost handle is now taken, so the next pick differs).
        #
        # SAVEPOINT (begin_nested): the failed INSERT must not ruin the whole
        # transaction. PostgreSQL aborts a transaction after an error, unless
        # the error happened inside a savepoint, which we can roll back alone.
        # Kotlin/Room has no direct equivalent; it's a nested transaction.
        lost: set[str] = set()
        for attempt in range(1, HANDLE_ATTEMPTS + 1):
            handle = await self._free_handle(base, lost)
            user = User(email=data.email, name=data.name, handle=handle, hashed_password=hashed)
            try:
                async with self.db.begin_nested():
                    await self.users.add(user)
            except IntegrityError as error:
                constraint = violated_constraint(error)
                if constraint == "uq_users_email":
                    # The other race: the same email registered a moment ago.
                    raise EmailTakenError(EMAIL_TAKEN_MESSAGE)
                if constraint != "uq_users_handle" or attempt == HANDLE_ATTEMPTS:
                    raise
                logger.info("Handle %s was taken while signing up; picking another.", handle)
                lost.add(handle)
                continue
            break

        # The settings row is born WITH the user, in the same transaction:
        # every other part of the API may assume it exists.
        self.db.add(UserSettings(user_id=user.id))
        await self.db.commit()
        return user

    async def _free_handle(self, base: str, lost: set[str]) -> str:
        """The first candidate that is neither in the database nor lost in a race."""
        while True:
            candidates = []
            for candidate in handle_candidates(base):
                if candidate not in lost:
                    candidates.append(candidate)
            taken = await self.users.taken_handles(candidates)
            for candidate in candidates:
                if candidate not in taken:
                    return candidate
            # All 9 taken (a very common name): the loop draws new random numbers.

    # --------------------------------------------------------------- login

    async def login(self, email: str, password: str, client_ip: str, installation_id: uuid.UUID | None) -> TokenResponse:
        email = email.strip().lower()
        # Count this attempt BEFORE checking anything (committed at once, so
        # a failed login can't roll its own count back).
        per_ip, per_email = login_limits()
        limiter = RateLimiter(self.db)
        await limiter.hit(per_ip, client_ip)
        await limiter.hit(per_email, email)

        user = await self.users.get_by_email(email)
        if user is None:
            await waste_time_like_a_password_check(password)
            raise UnauthorizedError(INVALID_LOGIN_MESSAGE)
        if not await verify_password(password, user.hashed_password):
            raise UnauthorizedError(INVALID_LOGIN_MESSAGE)
        # Phase 8 (found by the live check): a suspended account used to get
        # tokens here and a 403 on every request after. Refuse at the door,
        # with the reason, AFTER the password check (so the reason is only
        # shown to the account's owner).
        refuse_disabled(user, INVALID_LOGIN_MESSAGE)

        if installation_id is not None:
            await self._take_over_installation(installation_id, user)

        response, _ = await self._issue_tokens(user, family_id=uuid.uuid4(), installation_id=installation_id)
        await self.db.commit()
        return response

    async def _take_over_installation(self, installation_id: uuid.UUID, user: User) -> None:
        """
        ONE INSTALLATION = ONE SESSION.
        Any session still open on this installation ends now, whoever owns it
        (logging in again after a crash, or a different person on a shared
        phone). If the device row belongs to SOMEONE ELSE, it is deleted: its
        push token would otherwise keep delivering the OLD user's
        notifications to the person now holding the phone. The new user
        registers the device again right after login (PUT /me/devices/...).
        """
        revoked = await self.refresh_tokens.revoke_installation(installation_id, clock.utc_now())
        if revoked:
            logger.info("Login ended %s older token(s) on installation %s.", revoked, installation_id)
        await self.devices.delete_if_owned_by_someone_else(installation_id, user.id)

    # ------------------------------------------------------------- refresh

    async def refresh(self, refresh_token: str) -> TokenResponse:
        """
        unknown -> 401 · already used / revoked -> REUSE: revoke the family, 401
        expired -> 401 · user disabled -> 403 · otherwise rotate (same family)
        """
        now = clock.utc_now()
        stored = await self.refresh_tokens.get_by_hash_for_update(hash_refresh_token(refresh_token))
        if stored is None:
            raise UnauthorizedError(INVALID_REFRESH_MESSAGE)

        if stored.revoked_at is not None:
            logger.warning("Refresh token reuse detected; revoking family %s.", stored.family_id)
            await self._end_session(stored)
            await self.db.commit()  # keep the revocation even though we answer 401
            raise UnauthorizedError(INVALID_REFRESH_MESSAGE)

        if stored.expires_at <= now:
            raise UnauthorizedError(INVALID_REFRESH_MESSAGE)

        user = await self.users.get_by_id(stored.user_id)
        if user is None:
            raise UnauthorizedError(INVALID_REFRESH_MESSAGE)
        refuse_disabled(user, INVALID_REFRESH_MESSAGE)

        response, new_row = await self._issue_tokens(user, family_id=stored.family_id, installation_id=stored.installation_id)
        stored.revoked_at = now
        stored.replaced_by_id = new_row.id
        await self.db.commit()  # old revoked + new stored: together or not at all
        return response

    # -------------------------------------------------------------- logout

    async def logout(self, refresh_token: str) -> None:
        """
        Always succeeds (204). Revokes this login's tokens AND deletes its
        device row, so pushes to that phone stop at once. (The access token
        still works until it expires: at most 60 minutes. That's the trade-off
        of stateless JWTs; the app throws its copy away at logout.)
        """
        stored = await self.refresh_tokens.get_by_hash_for_update(hash_refresh_token(refresh_token))
        if stored is not None:
            await self._end_session(stored)
        await self.db.commit()

    async def _end_session(self, stored: RefreshToken) -> None:
        """Revoke the family; forget the device it was logged in on (if that device is still this user's)."""
        await self.refresh_tokens.revoke_family(stored.family_id, clock.utc_now())
        if stored.installation_id is not None:
            await self.devices.delete(stored.installation_id, user_id=stored.user_id)

    # ------------------------------------------------------------- helpers

    async def _issue_tokens(
        self, user: User, family_id: uuid.UUID, installation_id: uuid.UUID | None
    ) -> tuple[TokenResponse, RefreshToken]:
        access_expires_in = timedelta(minutes=settings.access_token_expire_minutes)
        refresh_expires_in = timedelta(days=settings.refresh_token_expire_days)

        plain_refresh = new_refresh_token()
        row = RefreshToken(
            user_id=user.id,
            token_hash=hash_refresh_token(plain_refresh),
            family_id=family_id,
            installation_id=installation_id,
            expires_at=clock.utc_now() + refresh_expires_in,
        )
        await self.refresh_tokens.add(row)

        response = TokenResponse(
            access_token=create_access_token(user.id, access_expires_in),
            expires_in=int(access_expires_in.total_seconds()),
            refresh_token=plain_refresh,  # the ONLY time the plain token exists on the server
            refresh_expires_in=int(refresh_expires_in.total_seconds()),
        )
        return response, row
