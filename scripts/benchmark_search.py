"""
Time SEARCH on the benchmark database (Phase 5).

    python -m scripts.benchmark_search

Runs the real SearchService code (10 times per query, after one warm-up) as
an ordinary user, and prints p50 / max and the plan's main access path:

  people   "user_4242" (exact handle), "usr_4242" (a typo), "bench" (EVERY
           one of the 50,000 names contains it), "us" (a 2-letter prefix)
  posts    a rare word, and "post" (in all 2,000,000 posts)
  hashtags prefixes over 300,000 tag rows (added on the first run: the
           seed has no hashtags)

The interesting rows are the ones that match MANY rows: ranking all of them
costs more than finding them.
"""

import asyncio
import random
import statistics
import time

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models import PostHashtag, User
from app.services.search_service import SearchService
from scripts.seed_scale import bench_url

RUNS = 10


async def add_hashtags_once(db) -> None:
    """300,000 tag rows on random posts, Zipf-ish popularity over 2,000 tags (tag0 is the most used)."""
    if await db.scalar(select(func.count()).select_from(PostHashtag)):
        return
    started = time.perf_counter()
    await db.execute(
        text(
            """
            INSERT INTO post_hashtags (post_id, tag, created_at)
            SELECT p.id, 'tag' || floor(2000 * power(random(), 3))::int, p.created_at
            FROM (SELECT id, created_at FROM posts TABLESAMPLE SYSTEM (15) LIMIT 300000) p
            ON CONFLICT DO NOTHING
            """
        )
    )
    await db.commit()
    await db.execute(text("ANALYZE post_hashtags"))
    print(f"added hashtags in {time.perf_counter() - started:.1f}s")


async def timed(call) -> tuple[float, object]:
    started = time.perf_counter()
    result = await call()
    return (time.perf_counter() - started) * 1000, result


async def run() -> None:
    engine = create_async_engine(bench_url())
    sessions = async_sessionmaker(bind=engine, expire_on_commit=False)
    async with sessions() as db:
        await add_hashtags_once(db)
        viewer_id = await db.scalar(select(User.id).order_by(User.id).limit(1))

    cases = [
        ("people", "user_4242"),
        ("people", "usr_4242"),
        ("people", "bench"),
        ("people", "us"),
        ("posts", "post 1999999"),
        ("posts", "post"),
        ("hashtags", "tag12"),
        ("hashtags", "tag1"),
    ]
    print(f"{'kind':<10}{'query':<16}{'p50 ms':>9}{'max ms':>9}{'results':>9}")
    for kind, query in cases:
        times = []
        found = 0
        async with sessions() as db:
            viewer = await db.get(User, viewer_id)
            service = SearchService(db, viewer)
            for run_number in range(RUNS + 1):
                if kind == "people":
                    elapsed, result = await timed(lambda: service.people(query, 20))
                    found = len(result)
                elif kind == "posts":
                    elapsed, result = await timed(lambda: service.posts(query, None, 20))
                    found = len(result.items)
                else:
                    elapsed, result = await timed(lambda: service.hashtags(query, 20))
                    found = len(result)
                if run_number > 0:  # the first run is the warm-up
                    times.append(elapsed)
            # One rollback at the END: a rollback between runs would expire `viewer`
            # (MissingGreenlet on the next viewer.id: the Phase 2 lesson, again).
            await db.rollback()
        print(f"{kind:<10}{query:<16}{statistics.median(times):>9.1f}{max(times):>9.1f}{found:>9}")
    await engine.dispose()


if __name__ == "__main__":
    random.seed(1)
    asyncio.run(run())
