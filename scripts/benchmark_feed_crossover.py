"""
Where should FEED_PER_AUTHOR_BELOW be? (Phase 4)

    python -m scripts.benchmark_feed_crossover

For readers grouped by how many accounts they follow, take the 5 WORST
readers of each group for the global query (the lowest "posts per followed
account": their people rarely post, so the newest-first index must be walked
far), and time page 1 with both query shapes, 12 times each (more than 5 runs
also catches a generic-plan flip, see feed_repository.force_custom_plan):

    global       Phase 3's "posts WHERE author_id IN (my follows) ORDER BY created_at DESC"
    per-author   one LATERAL per followed account, merged (FeedRepository.read_ids_page)

Run on the benchmark database (scripts/seed_scale.py first).
"""

import asyncio
import statistics
import time

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.repositories.feed_repository import FeedRepository
from app.repositories.post_repository import PostRepository
from scripts.seed_scale import bench_url

GROUPS = [(3, 20), (20, 40), (40, 80), (80, 150), (150, 300), (300, 600), (600, 1200), (1200, 3000)]
RUNS = 12


async def timed(call) -> float:
    started = time.perf_counter()
    await call()
    return (time.perf_counter() - started) * 1000


async def main() -> None:
    engine = create_async_engine(bench_url())
    sessions = async_sessionmaker(bind=engine, expire_on_commit=False)
    async with sessions() as db:
        feed = FeedRepository(db)
        posts = PostRepository(db)
        print(f"{'following':<12}{'global p50':>11}{'global max':>11}{'per-author p50':>15}{'per-author max':>15}")
        for low, high in GROUPS:
            rows = await db.execute(
                text(
                    "SELECT f.follower_id FROM follows f JOIN users u ON u.id = f.followee_id "
                    "JOIN users me ON me.id = f.follower_id WHERE me.following_count BETWEEN :low AND :high "
                    "GROUP BY f.follower_id ORDER BY sum(u.posts_count)::float / count(*) LIMIT 5"
                ),
                {"low": low, "high": high},
            )
            readers = []
            for (reader_id,) in rows:
                readers.append(reader_id)
            global_times = []
            per_author_times = []
            for reader_id in readers:
                for _ in range(RUNS):
                    global_times.append(await timed(lambda: posts.feed_page(reader_id, True, None, 20)))
                    per_author_times.append(await timed(lambda: feed.read_ids_page(reader_id, None, 20)))
            print(
                f"{low}-{high:<9}{statistics.median(global_times):>11.1f}{max(global_times):>11.1f}"
                f"{statistics.median(per_author_times):>15.1f}{max(per_author_times):>15.1f}"
            )
        await db.rollback()
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
