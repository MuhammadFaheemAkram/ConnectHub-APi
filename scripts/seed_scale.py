"""
Fill the BENCHMARK database with a realistic social network (Phase 4).

    python -m scripts.seed_scale                       50,000 users, ~2,000,000 posts
    python -m scripts.seed_scale --users 5000 --posts 200000   a quick small one

Runs ONLY against BENCH_DATABASE_URL (a database whose name contains "bench"),
and empties it first.

WHAT "REALISTIC" MEANS HERE: A POWER LAW
Real follower counts aren't spread evenly: a handful of accounts have
millions of followers, most have a few dozen. The classic model is Zipf:
give the account of popularity rank r a weight of 1 / r^0.9; when someone
picks whom to follow, they pick in proportion to the weights. Result here:
the top accounts end up with ~20,000-45,000 followers, rank 100 a few
thousand, rank 1,000 a few hundred, most people under 50.

How many people each user follows is log-normal (median 60, a long tail
to 3,000). Posting is also skewed toward popular accounts (weight 1/sqrt(r)).
Posts are spread over the last 90 days.

SPEED: COPY, not INSERT. asyncpg's copy_records_to_table streams rows in
PostgreSQL's binary COPY format: hundreds of thousands of rows per second,
where 2 million single INSERTs would take many minutes. Posts are loaded
with fanout_status = DONE so the partial indexes for PENDING/pulled posts
stay empty; the benchmark sets the statuses each scenario needs.
"""

import argparse
import asyncio
import bisect
import math
import random
import time
import uuid
from datetime import timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core import clock
from app.core.config import settings

TABLES = (
    "users, user_settings, refresh_tokens, devices, follows, blocks, mutes, posts, post_likes, bookmarks, "
    "comments, post_mentions, comment_mentions, post_hashtags, timelines, rate_limit_counters"
)


def bench_url() -> str:
    url = settings.bench_database_url
    if url is None or "bench" not in url.rsplit("/", 1)[-1]:
        raise SystemExit("Set BENCH_DATABASE_URL in .env to a database whose name contains 'bench'.")
    return url


def cumulative(weights: list[float]) -> list[float]:
    """Running totals, for weighted picks with bisect (what random.choices does inside)."""
    totals = []
    running = 0.0
    for weight in weights:
        running = running + weight
        totals.append(running)
    return totals


def pick(totals: list[float], rng: random.Random) -> int:
    return bisect.bisect_left(totals, rng.random() * totals[-1])


async def seed(user_count: int, post_count: int, seed_value: int) -> None:
    rng = random.Random(seed_value)
    engine = create_async_engine(bench_url())
    started = time.perf_counter()
    async with engine.connect() as connection:
        await connection.execute(text(f"TRUNCATE {TABLES} CASCADE"))
        await connection.commit()
        raw = (await connection.get_raw_connection()).driver_connection  # the asyncpg connection, for COPY

        # ---- users -------------------------------------------------------
        user_ids = []
        for _ in range(user_count):
            user_ids.append(uuid.uuid4())
        user_rows = []
        for number, user_id in enumerate(user_ids):
            user_rows.append((user_id, f"user{number}@bench.example", f"Bench User {number}", f"user_{number}", "", "!", 0, 0, 0))
        await raw.copy_records_to_table(
            "users",
            records=user_rows,
            columns=["id", "email", "name", "handle", "bio", "hashed_password", "followers_count", "following_count", "posts_count"],
        )
        settings_rows = []
        for user_id in user_ids:
            settings_rows.append((user_id,))
        await raw.copy_records_to_table("user_settings", records=settings_rows, columns=["user_id"])
        print(f"users: {user_count} in {time.perf_counter() - started:.1f}s")

        # ---- follows: Zipf popularity, log-normal out-degree --------------
        popularity = list(range(user_count))
        rng.shuffle(popularity)  # popularity[rank] = index of the user with that rank
        follow_weights = []
        post_weights = []
        for rank in range(user_count):
            follow_weights.append(1.0 / math.pow(rank + 1, 0.9))
            post_weights.append(1.0 / math.sqrt(rank + 1))
        follow_totals = cumulative(follow_weights)
        post_totals = cumulative(post_weights)

        def follow_records():
            for follower in range(user_count):
                wanted = int(min(3000, max(1, rng.lognormvariate(math.log(60), 1.0))))
                chosen = set()
                attempts = 0
                while len(chosen) < wanted and attempts < wanted * 3:
                    attempts = attempts + 1
                    followee = popularity[pick(follow_totals, rng)]
                    if followee != follower:
                        chosen.add(followee)
                for followee in chosen:
                    yield (user_ids[follower], user_ids[followee])

        step = time.perf_counter()
        await raw.copy_records_to_table("follows", records=follow_records(), columns=["follower_id", "followee_id"])
        print(f"follows in {time.perf_counter() - step:.1f}s")

        # ---- posts: skewed to popular authors, over 90 days ---------------
        now = clock.utc_now()

        def post_records():
            for number in range(post_count):
                author = popularity[pick(post_totals, rng)]
                created = now - timedelta(seconds=rng.randint(60, 90 * 24 * 3600))
                yield (uuid.uuid4(), user_ids[author], f"Post {number} by @user_{author}", created, "DONE")

        step = time.perf_counter()
        await raw.copy_records_to_table(
            "posts", records=post_records(), columns=["id", "author_id", "content", "created_at", "fanout_status"]
        )
        print(f"posts: {post_count} in {time.perf_counter() - step:.1f}s")

        # ---- counters from the rows (the reconciler's idea, in bulk) ------
        step = time.perf_counter()
        counter_updates = [
            ("followers_count", "followee_id", "follows"),
            ("following_count", "follower_id", "follows"),
            ("posts_count", "author_id", "posts"),
        ]
        for column, group_column, table in counter_updates:
            await connection.execute(
                text(
                    f"UPDATE users u SET {column} = c.n FROM "
                    f"(SELECT {group_column} AS id, count(*) AS n FROM {table} GROUP BY {group_column}) c "
                    "WHERE c.id = u.id"
                )
            )
        await connection.commit()
        print(f"counters in {time.perf_counter() - step:.1f}s")

    # VACUUM can't run inside a transaction: AUTOCOMMIT. It also builds the
    # visibility map, which index-ONLY scans need to skip the table.
    async with engine.connect() as connection:
        connection = await connection.execution_options(isolation_level="AUTOCOMMIT")
        await connection.execute(text("VACUUM ANALYZE"))
        summary = (
            await connection.execute(
                text(
                    "SELECT (SELECT count(*) FROM follows), max(followers_count), "
                    "percentile_disc(0.5) WITHIN GROUP (ORDER BY followers_count), "
                    "percentile_disc(0.5) WITHIN GROUP (ORDER BY following_count), "
                    "(SELECT count(*) FROM users WHERE followers_count >= 5000), "
                    "pg_size_pretty(pg_database_size(current_database())) FROM users"
                )
            )
        ).one()
    await engine.dispose()
    follows, top, median_followers, median_following, big, size = summary
    print(
        f"done in {time.perf_counter() - started:.0f}s: {follows} follows; followers max {top}, median {median_followers}; "
        f"following median {median_following}; {big} accounts with >= 5,000 followers; database {size}"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--users", type=int, default=50_000)
    parser.add_argument("--posts", type=int, default=2_000_000)
    parser.add_argument("--seed", type=int, default=42)
    arguments = parser.parse_args()
    asyncio.run(seed(arguments.users, arguments.posts, arguments.seed))


if __name__ == "__main__":
    main()
