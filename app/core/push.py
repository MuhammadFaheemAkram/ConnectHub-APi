"""
SENDING PUSH NOTIFICATIONS (Phase 5): Firebase Cloud Messaging, and stand-ins.

    PUSH_PROVIDER=fcm   the real thing: firebase-admin with the service-account key
                        (FIREBASE_CREDENTIALS_FILE). FCM delivers to Android directly
                        and to iOS through APNs (that needs the APNs key in the
                        Firebase console; see PHASE_5_SUMMARY.md).
    PUSH_PROVIDER=log   (the default) writes each push to the log. Development
                        without a Firebase project; nothing leaves the machine.
    tests               FakePushSender (tests/conftest.py): records, and can
                        pretend tokens are dead or FCM is down.

ONE MESSAGE PER DEVICE. A person with a phone and a tablet gets two messages
(each device has its own registration token). send_each_async sends up to
500 in one call, concurrently over HTTP/2, and answers one result per message.

WHAT AN ANSWER MEANS (the part that keeps a token list healthy):
    success                         -> the device will get it (FCM accepted it)
    UNREGISTERED                    -> the app was uninstalled, or the token expired:
                                       DELETE the token, never send to it again
    SENDER_ID_MISMATCH,
    "not a valid registration token"-> the token belongs to another Firebase
                                       project or is garbage: delete it too
    UNAVAILABLE, INTERNAL,
    QUOTA_EXCEEDED                  -> FCM's problem, temporary: RETRY later, with backoff
    anything else (e.g. THIRD_PARTY_AUTH_ERROR: the APNs key isn't set up)
                                    -> a configuration problem: log it, don't retry,
                                       don't blame the token
Keeping dead tokens means paying to send into the void forever, and FCM
may throttle senders with many invalid tokens.
"""

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Protocol

from app.core.config import settings

logger = logging.getLogger(__name__)

FCM_BATCH = 500  # the most send_each_async accepts in one call


@dataclass(frozen=True)
class PushMessage:
    """One push to one device."""

    token: str
    title: str
    body: str
    # Strings only (FCM's rule): what the app needs to open the right screen.
    data: dict[str, str] = field(default_factory=dict)
    # The same key REPLACES the earlier notification on the device ("Maya and 12
    # others" updates in place instead of stacking 13 notifications).
    collapse_key: str | None = None
    # Android notification channel (the app creates them; users can mute each).
    channel_id: str = "social"
    # iOS app-icon badge: the unread count.
    badge: int | None = None


@dataclass(frozen=True)
class PushResult:
    token: str
    ok: bool
    dead_token: bool = False  # delete this token
    retry: bool = False  # temporary failure: try again later
    error: str | None = None


class PushSender(Protocol):
    async def send(self, messages: list[PushMessage]) -> list[PushResult]: ...


class LogPushSender:
    """Development: every push goes to the log, and counts as delivered."""

    async def send(self, messages: list[PushMessage]) -> list[PushResult]:
        results = []
        for message in messages:
            logger.info("PUSH (log only) to ...%s: %s | %s %s", message.token[-6:], message.title, message.body, message.data)
            results.append(PushResult(token=message.token, ok=True))
        return results


class FcmPushSender:
    """The real sender: firebase-admin, async."""

    def __init__(self, credentials_file: str):
        # Imported here: only processes that really send need the SDK loaded.
        import firebase_admin
        from firebase_admin import credentials

        self._app = firebase_admin.initialize_app(credentials.Certificate(credentials_file), name="connecthub-push")

    def _to_fcm(self, message: PushMessage):
        from firebase_admin import messaging

        return messaging.Message(
            token=message.token,
            notification=messaging.Notification(title=message.title, body=message.body or None),
            data=message.data,
            android=messaging.AndroidConfig(
                priority="high",
                collapse_key=message.collapse_key,
                notification=messaging.AndroidNotification(tag=message.collapse_key, channel_id=message.channel_id),
            ),
            apns=messaging.APNSConfig(
                # apns-collapse-id: iOS's version of the Android tag (max 64 bytes).
                headers={"apns-collapse-id": message.collapse_key} if message.collapse_key else None,
                payload=messaging.APNSPayload(
                    aps=messaging.Aps(badge=message.badge, sound="default", thread_id=message.channel_id)
                ),
            ),
        )

    async def send(self, messages: list[PushMessage], dry_run: bool = False) -> list[PushResult]:
        from firebase_admin import messaging

        results = []
        for start in range(0, len(messages), FCM_BATCH):
            chunk = messages[start : start + FCM_BATCH]
            fcm_messages = []
            for message in chunk:
                fcm_messages.append(self._to_fcm(message))
            batch = await messaging.send_each_async(fcm_messages, dry_run=dry_run, app=self._app)
            for message, response in zip(chunk, batch.responses):
                results.append(classify(message.token, response.success, response.exception))
        return results


def classify(token: str, success: bool, error: Exception | None) -> PushResult:
    """FCM's answer for one message -> what we do about it (see the module docstring)."""
    from firebase_admin import exceptions, messaging

    if success:
        return PushResult(token=token, ok=True)
    text = f"{type(error).__name__}: {error}"
    if isinstance(error, (messaging.UnregisteredError, messaging.SenderIdMismatchError)):
        return PushResult(token=token, ok=False, dead_token=True, error=text)
    if isinstance(error, exceptions.InvalidArgumentError) and "registration token" in str(error).lower():
        return PushResult(token=token, ok=False, dead_token=True, error=text)
    if isinstance(error, (messaging.QuotaExceededError, exceptions.UnavailableError, exceptions.InternalError)):
        return PushResult(token=token, ok=False, retry=True, error=text)
    return PushResult(token=token, ok=False, error=text)


_sender: PushSender | None = None


def get_sender() -> PushSender:
    """The configured sender, created once per process."""
    global _sender
    if _sender is None:
        if settings.push_provider == "fcm":
            if not settings.firebase_credentials_file:
                raise RuntimeError("PUSH_PROVIDER=fcm needs FIREBASE_CREDENTIALS_FILE (the service-account JSON).")
            _sender = FcmPushSender(settings.firebase_credentials_file)
        else:
            _sender = LogPushSender()
    return _sender


async def check_credentials() -> str:
    """
    A real call to FCM that sends nothing (dry_run=True) to a made-up token:
    if the credentials work, FCM answers "invalid token" (that's success for
    this check); if they don't, the error says why. Used by scripts/check_fcm.py.
    """
    sender = get_sender()
    if not isinstance(sender, FcmPushSender):
        return "PUSH_PROVIDER isn't fcm: nothing to check."
    message = PushMessage(token="not-a-real-token", title="check", body="")
    results = await sender.send([message], dry_run=True)
    await asyncio.sleep(0)
    error = results[0].error or ""
    # FCM only looks at the token AFTER accepting the credentials and the
    # project. So "not a valid registration token" for our made-up token is
    # the SUCCESS answer here. (A first version printed it as-is and it looked
    # like a failure; the user rightly read it as "fine, we just have no token".)
    if "registration token" in error.lower():
        return "OK: FCM accepted the credentials and the project (it rejected the made-up token, as expected)."
    if not error:
        return "OK: FCM accepted the dry run."
    return f"PROBLEM: {error}"
