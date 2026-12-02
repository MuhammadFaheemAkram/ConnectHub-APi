"""
Make an account a MODERATOR (Phase 8): it can then use /admin (the report
queue, suspend, reinstate). There's no API for this on purpose: becoming an
admin needs access to the server, not just an account.

    python -m scripts.make_admin demo@connecthub.app           grant
    python -m scripts.make_admin demo@connecthub.app --revoke  take it back

Against the Docker Compose database:
    docker compose exec api python -m scripts.make_admin someone@example.com
"""

import argparse
import asyncio

from sqlalchemy import update

from app.core.database import SessionLocal, engine
from app.models import User


async def main(email: str, admin: bool) -> None:
    async with SessionLocal() as db:
        result = await db.execute(update(User).where(User.email == email.strip().lower()).values(is_admin=admin))
        await db.commit()
    await engine.dispose()
    if result.rowcount == 0:
        print(f"No account with the email {email}.")
    else:
        print(f"{email} is {'now an admin' if admin else 'no longer an admin'}.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("email")
    parser.add_argument("--revoke", action="store_true")
    arguments = parser.parse_args()
    asyncio.run(main(arguments.email, not arguments.revoke))
