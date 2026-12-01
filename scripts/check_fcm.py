"""
Check the Firebase setup (Phase 5), before any app is involved.

    python -m scripts.check_fcm                       credentials only (a dry run: nothing is sent)
    python -m scripts.check_fcm --token <FCM token>   ALSO send one real test push to that device

Needs in .env:
    PUSH_PROVIDER=fcm
    FIREBASE_CREDENTIALS_FILE=secrets/firebase-service-account.json   (outside git: see .gitignore)

What the dry run proves: FCM's answer to a made-up token is "invalid
registration token". Getting THAT answer means the key was accepted, the
project exists and the FCM API is enabled. Any other answer says what's wrong
(e.g. 403 = the Firebase Cloud Messaging API isn't enabled for the project).

The --token check needs a real registration token from an app installation
(Android 8B prints it in Logcat); delivery to iOS also needs the APNs key
uploaded in the Firebase console.
"""

import argparse
import asyncio

from app.core.config import settings
from app.core.push import FcmPushSender, PushMessage, check_credentials, get_sender


async def run(token: str | None) -> None:
    if settings.push_provider != "fcm":
        raise SystemExit("Set PUSH_PROVIDER=fcm and FIREBASE_CREDENTIALS_FILE in .env first.")
    print("Dry run:", await check_credentials())
    if token:
        sender = get_sender()
        assert isinstance(sender, FcmPushSender)
        message = PushMessage(
            token=token,
            title="ConnectHub test push",
            body="If you can read this, FCM works end to end.",
            data={"type": "TEST"},
            collapse_key="test",
            channel_id="social",
        )
        result = (await sender.send([message]))[0]
        print("Real push:", "accepted by FCM" if result.ok else result.error)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--token", help="a real FCM registration token to send one test push to")
    arguments = parser.parse_args()
    asyncio.run(run(arguments.token))


if __name__ == "__main__":
    main()
