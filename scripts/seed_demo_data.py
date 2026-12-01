"""
Seed the DEVELOPMENT database with the people from both apps' fake data.

    python -m scripts.seed_demo_data

  - Android's cast: Maya Chen, Omar Malik, Nadia Khan, Alex Morgan
  - iOS's cast:     Ada Lovelace, Grace Hopper, Alan Turing, Katherine Johnson, Linus T.
  - plus demo@connecthub.app ("Demo User"), the account to log in with

EVERY seeded account logs in with DEMO_USER_PASSWORD from .env, so two
phones can log in as two different people (chat in Phase 7 needs that).

Phase 2 adds a small follow graph between them, so the apps have followers,
"Follows you" badges and suggestions to show from the first login.

Idempotent: an email or follow that already exists is skipped, so running it
twice changes nothing. Later phases extend it (posts in Phase 3...).

The fake apps' emails used @connecthub.dev on Android; everything here uses
@connecthub.app (one domain, the one iOS already used for its demo login).
"""

import asyncio

from app.core.config import settings
from app.core.database import SessionLocal, engine
from app.core.security import hash_password
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.models import Follow, User, UserSettings
from app.repositories import UserRepository
from app.services.counter_check import find_drift, repair

# The handles are chosen here (not generated) so links like @maya_chen are
# the same on every developer's machine.
DEMO_PEOPLE = [
    {"email": "demo@connecthub.app", "name": "Demo User", "handle": "demo", "bio": "Exploring ConnectHub.", "avatar": "https://i.pravatar.cc/300?img=68"},
    {"email": "maya@connecthub.app", "name": "Maya Chen", "handle": "maya_chen", "bio": "Android Engineer", "avatar": "https://images.unsplash.com/photo-1494790108377-be9c29b29330"},
    {"email": "omar@connecthub.app", "name": "Omar Malik", "handle": "omar_malik", "bio": "Product Designer", "avatar": "https://images.unsplash.com/photo-1500648767791-00dcc994a43e"},
    {"email": "nadia@connecthub.app", "name": "Nadia Khan", "handle": "nadia_khan", "bio": "Engineering Manager", "avatar": "https://images.unsplash.com/photo-1534528741775-53994a69daeb"},
    {"email": "alex@connecthub.app", "name": "Alex Morgan", "handle": "alex_morgan", "bio": "Mobile Lead", "avatar": "https://images.unsplash.com/photo-1517841905240-472988babdf9"},
    {"email": "ada@connecthub.app", "name": "Ada Lovelace", "handle": "ada", "bio": "Enchantress of numbers.", "avatar": "https://i.pravatar.cc/300?img=5"},
    {"email": "grace@connecthub.app", "name": "Grace Hopper", "handle": "grace_hopper", "bio": "It's easier to ask forgiveness than permission.", "avatar": "https://i.pravatar.cc/300?img=9"},
    {"email": "alan@connecthub.app", "name": "Alan Turing", "handle": "alan_turing", "bio": "Can machines think?", "avatar": "https://i.pravatar.cc/300?img=12"},
    {"email": "katherine@connecthub.app", "name": "Katherine Johnson", "handle": "katherine_johnson", "bio": "Numbers get you to the moon.", "avatar": "https://i.pravatar.cc/300?img=25"},
    {"email": "linus@connecthub.app", "name": "Linus T.", "handle": "linus", "bio": "Talk is cheap. Show me the code.", "avatar": "https://i.pravatar.cc/300?img=33"},
]  # fmt: skip


# Who follows whom (by handle). The demo account follows a few people, and a
# couple of people follow it back, so "Follows you" and suggestions both show up.
DEMO_FOLLOWS = {
    "demo": ["maya_chen", "ada", "grace_hopper", "linus"],
    "maya_chen": ["demo", "omar_malik", "nadia_khan", "alex_morgan", "ada"],
    "omar_malik": ["maya_chen", "nadia_khan", "grace_hopper"],
    "nadia_khan": ["maya_chen", "katherine_johnson", "alan_turing"],
    "alex_morgan": ["demo", "maya_chen", "omar_malik", "linus"],
    "ada": ["grace_hopper", "alan_turing", "katherine_johnson"],
    "grace_hopper": ["ada", "katherine_johnson"],
    "alan_turing": ["ada", "grace_hopper", "linus"],
    "katherine_johnson": ["grace_hopper", "alan_turing"],
    "linus": ["alan_turing"],
}


async def seed_follows(db) -> int:
    """
    Insert the follow rows directly (ON CONFLICT DO NOTHING), then let the
    counter REPAIR (app/services/counter_check.py) set the counts: the same
    tool that fixes drift in production keeps the seed honest.
    """
    ids_by_handle = {}
    for user in await db.scalars(select(User)):
        ids_by_handle[user.handle] = user.id
    created = 0
    for follower, followees in DEMO_FOLLOWS.items():
        for followee in followees:
            statement = (
                insert(Follow)
                .values(follower_id=ids_by_handle[follower], followee_id=ids_by_handle[followee])
                .on_conflict_do_nothing()
                .returning(Follow.follower_id)
            )
            if await db.scalar(statement) is not None:
                created = created + 1
    await db.commit()

    drifts = await find_drift(db)
    await db.rollback()
    user_ids = []
    for drift in drifts:
        user_ids.append(drift.user_id)
    await repair(db, user_ids)
    return created


async def seed() -> None:
    if not settings.demo_user_password:
        raise SystemExit("Set DEMO_USER_PASSWORD in .env first.")

    # One hash for everyone (same password): ~40 ms instead of ~400 ms.
    hashed = await hash_password(settings.demo_user_password)

    created = 0
    async with SessionLocal() as db:
        users = UserRepository(db)
        for person in DEMO_PEOPLE:
            if await users.get_by_email(person["email"]) is not None:
                continue
            user = User(
                email=person["email"],
                name=person["name"],
                handle=person["handle"],
                bio=person["bio"],
                avatar_url=person["avatar"],
                hashed_password=hashed,
            )
            await users.add(user)
            db.add(UserSettings(user_id=user.id))
            created = created + 1
        await db.commit()

    async with SessionLocal() as db:
        follows_created = await seed_follows(db)

    print(f"Seeded {created} new account(s); {len(DEMO_PEOPLE) - created} already existed.")
    print(f"Seeded {follows_created} new follow(s).")
    print("Log in as demo@connecthub.app (or any seeded email) with DEMO_USER_PASSWORD from .env.")


async def main() -> None:
    try:
        await seed()
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
