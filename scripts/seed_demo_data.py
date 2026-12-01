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
Phase 3 adds both apps' posts and comments, plus likes and bookmarks
(scripts/demo_content.py).

Idempotent: an email or follow that already exists is skipped, so running it
twice changes nothing. Later phases extend it (posts in Phase 3...).

The fake apps' emails used @connecthub.dev on Android; everything here uses
@connecthub.app (one domain, the one iOS already used for its demo login).
"""

import asyncio
import uuid
from datetime import timedelta

from app.core.config import settings
from app.core.database import SessionLocal, engine
from app.core.security import hash_password
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.core import clock
from app.domain.text_entities import find_hashtags, find_mentions
from app.models import Comment, Follow, Post, User, UserSettings
from app.repositories import PostRepository, UserRepository
from scripts import demo_content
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
    Insert the follow rows directly (ON CONFLICT DO NOTHING); the counts are
    set at the end of seed() by the counter repair.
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
    return created


SEED_NAMESPACE = uuid.UUID("6f1c7a52-2b0e-4b8e-9a51-6f6a1c0c5e11")


def seed_client_id(key: str) -> uuid.UUID:
    """A FIXED clientId per seeded item (uuid5 = a hash of the key): re-running the seed finds it."""
    return uuid.uuid5(SEED_NAMESPACE, key)


async def seed_posts(db) -> tuple[int, int]:
    """
    Posts with their mentions and hashtags (the same parsing as the API),
    then comments, likes and bookmarks. Rows go in directly with chosen
    times; the counters are set by the reconcile repair at the end of seed().
    """
    ids_by_handle = {}
    for user in await db.scalars(select(User)):
        ids_by_handle[user.handle] = user.id
    posts = PostRepository(db)
    now = clock.utc_now()

    post_ids = {}
    created_posts = 0
    for item in demo_content.POSTS:
        author_id = ids_by_handle[item["author"]]
        client_id = seed_client_id(item["key"])
        existing = await posts.find_by_client_id(author_id, client_id)
        if existing is not None:
            post_ids[item["key"]] = existing.id
            continue
        post = Post(
            author_id=author_id,
            content=item["content"],
            image_url=item["image"],
            client_id=client_id,
            created_at=now - timedelta(hours=item["hours_ago"]),
        )
        db.add(post)
        await db.flush()
        mentioned = await posts.users_by_handles(find_mentions(post.content))
        await posts.save_post_entities(post, mentioned, find_hashtags(post.content))
        post_ids[item["key"]] = post.id
        created_posts = created_posts + 1

    created_comments = 0
    for post_key, handle, minutes_after, text_value in demo_content.COMMENTS:
        author_id = ids_by_handle[handle]
        client_id = seed_client_id(f"{post_key}/{handle}/{minutes_after}")
        if await posts.find_comment_by_client_id(author_id, client_id) is not None:
            continue
        post = await db.get(Post, post_ids[post_key])
        comment = Comment(
            post_id=post.id,
            author_id=author_id,
            text=text_value,
            client_id=client_id,
            created_at=post.created_at + timedelta(minutes=minutes_after),
        )
        db.add(comment)
        await db.flush()
        await posts.save_comment_mentions(comment, await posts.users_by_handles(find_mentions(text_value)))
        created_comments = created_comments + 1

    for handle, keys in demo_content.LIKES.items():
        for key in keys:
            await posts.insert_like(post_ids[key], ids_by_handle[handle])
    for handle, keys in demo_content.BOOKMARKS.items():
        for key in keys:
            await posts.insert_bookmark(post_ids[key], ids_by_handle[handle])
    await db.commit()
    return created_posts, created_comments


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
                external_avatar_url=person["avatar"],
                hashed_password=hashed,
            )
            await users.add(user)
            db.add(UserSettings(user_id=user.id))
            created = created + 1
        await db.commit()

    async with SessionLocal() as db:
        follows_created = await seed_follows(db)
        posts_created, comments_created = await seed_posts(db)
        # Every counter (followers, posts, likes, comments) set by the reconcile
        # repair: the same tool that fixes drift in production keeps the seed honest.
        drifts = await find_drift(db)
        await db.rollback()
        await repair(db, drifts)

    print(f"Seeded {created} new account(s); {len(DEMO_PEOPLE) - created} already existed.")
    print(f"Seeded {follows_created} new follow(s), {posts_created} post(s), {comments_created} comment(s).")
    print("Log in as demo@connecthub.app (or any seeded email) with DEMO_USER_PASSWORD from .env.")


async def main() -> None:
    try:
        await seed()
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
