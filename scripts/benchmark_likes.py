"""
THE HOT ROW: 1,000 people like ONE post at the same moment (Phase 4).

    python -m scripts.benchmark_likes [--likes 1000] [--workers 50]

Runs on the benchmark database (scripts/seed_scale.py first). Each "like" is
one transaction by a different user, 50 at a time on 50 connections, and
must leave the post with exactly 1,000 likes counted. Designs:

  row            what the API does: lock the post row, INSERT the like,
                 UPDATE posts SET like_count = like_count + 1, COMMIT.
                 Every like waits for the previous one's lock on that row.
  row-async      the same, with synchronous_commit = off for these
                 transactions: COMMIT doesn't wait for the WAL to reach the
                 disk. Shows how much of the time is the disk flush (risk:
                 a crash can lose the last ~0.6 s of likes; never for money).
  counter-table  the count lives in its own small table (post_counters), so
                 the wide posts row isn't rewritten on every like. Same lock,
                 less work under it.
  sharded        16 counter rows per post (post_like_shards); each like bumps
                 a RANDOM one, so 16 likes can proceed at once. Reading the
                 count = SUM of 16 rows.
  no-counter     INSERT the like only; the count is computed later (here: by
                 a COUNT(*) at the end, as a flush job would). No hot row at
                 all, but the count is stale until the flush.

Prints likes/second and each transaction's p50 / p95 latency.
"""

import argparse
import asyncio
import random
import statistics
import time

import asyncpg

from scripts.seed_scale import bench_url

SHARDS = 16


def percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1))))]


async def like_row(connection, post_id, user_id, synchronous: bool) -> None:
    async with connection.transaction():
        if not synchronous:
            await connection.execute("SET LOCAL synchronous_commit = off")
        await connection.execute("SELECT id FROM posts WHERE id = $1 FOR NO KEY UPDATE", post_id)
        inserted = await connection.fetchval(
            "INSERT INTO post_likes (post_id, user_id) VALUES ($1, $2) ON CONFLICT DO NOTHING RETURNING post_id",
            post_id,
            user_id,
        )
        if inserted is not None:
            await connection.execute("UPDATE posts SET like_count = like_count + 1 WHERE id = $1", post_id)


async def like_counter_table(connection, post_id, user_id) -> None:
    async with connection.transaction():
        inserted = await connection.fetchval(
            "INSERT INTO post_likes (post_id, user_id) VALUES ($1, $2) ON CONFLICT DO NOTHING RETURNING post_id",
            post_id,
            user_id,
        )
        if inserted is not None:
            await connection.execute("UPDATE post_counters SET like_count = like_count + 1 WHERE post_id = $1", post_id)


async def like_sharded(connection, post_id, user_id) -> None:
    async with connection.transaction():
        inserted = await connection.fetchval(
            "INSERT INTO post_likes (post_id, user_id) VALUES ($1, $2) ON CONFLICT DO NOTHING RETURNING post_id",
            post_id,
            user_id,
        )
        if inserted is not None:
            await connection.execute(
                "UPDATE post_like_shards SET n = n + 1 WHERE post_id = $1 AND shard = $2",
                post_id,
                random.randrange(SHARDS),
            )


async def like_only(connection, post_id, user_id) -> None:
    await connection.execute(
        "INSERT INTO post_likes (post_id, user_id) VALUES ($1, $2) ON CONFLICT DO NOTHING", post_id, user_id
    )


async def run_design(pool, design: str, post_id, likers: list, workers: int) -> tuple[float, list[float]]:
    queue: asyncio.Queue = asyncio.Queue()
    for user_id in likers:
        queue.put_nowait(user_id)
    latencies: list[float] = []

    async def worker() -> None:
        async with pool.acquire() as connection:
            while not queue.empty():
                user_id = queue.get_nowait()
                started = time.perf_counter()
                if design == "row":
                    await like_row(connection, post_id, user_id, synchronous=True)
                elif design == "row-async":
                    await like_row(connection, post_id, user_id, synchronous=False)
                elif design == "counter-table":
                    await like_counter_table(connection, post_id, user_id)
                elif design == "sharded":
                    await like_sharded(connection, post_id, user_id)
                else:
                    await like_only(connection, post_id, user_id)
                latencies.append((time.perf_counter() - started) * 1000)

    started = time.perf_counter()
    await asyncio.gather(*[worker() for _ in range(workers)])
    return time.perf_counter() - started, latencies


async def final_count(connection, design: str, post_id) -> tuple[int, float]:
    """The like count as each design reads it, and how long that read takes (ms)."""
    started = time.perf_counter()
    if design in ("row", "row-async"):
        value = await connection.fetchval("SELECT like_count FROM posts WHERE id = $1", post_id)
    elif design == "counter-table":
        value = await connection.fetchval("SELECT like_count FROM post_counters WHERE post_id = $1", post_id)
    elif design == "sharded":
        value = await connection.fetchval("SELECT sum(n) FROM post_like_shards WHERE post_id = $1", post_id)
    else:
        value = await connection.fetchval("SELECT count(*) FROM post_likes WHERE post_id = $1", post_id)
    return value, (time.perf_counter() - started) * 1000


async def run(likes: int, workers: int) -> None:
    dsn = bench_url().replace("postgresql+asyncpg://", "postgresql://")
    pool = await asyncpg.create_pool(dsn, min_size=workers, max_size=workers)
    async with pool.acquire() as connection:
        likers = []
        for row in await connection.fetch("SELECT id FROM users ORDER BY id LIMIT $1", likes):
            likers.append(row["id"])
        await connection.execute(
            "CREATE TABLE IF NOT EXISTS post_counters (post_id uuid PRIMARY KEY, like_count int NOT NULL DEFAULT 0)"
        )
        await connection.execute(
            "CREATE TABLE IF NOT EXISTS post_like_shards (post_id uuid, shard smallint, n int NOT NULL DEFAULT 0, "
            "PRIMARY KEY (post_id, shard))"
        )

    print(f"{likes} likes on one post, {workers} at a time\n")
    print(f"{'design':<15}{'likes/s':>10}{'p50 ms':>10}{'p95 ms':>10}{'count':>8}{'read ms':>10}")
    for design in ("row", "row-async", "counter-table", "sharded", "no-counter"):
        async with pool.acquire() as connection:
            # A fresh post for each design (any author), with zeroed counters.
            post_id = await connection.fetchval(
                "INSERT INTO posts (id, author_id, content, fanout_status) "
                "SELECT gen_random_uuid(), id, 'hot post', 'DONE' FROM users LIMIT 1 RETURNING id"
            )
            await connection.execute("INSERT INTO post_counters (post_id) VALUES ($1)", post_id)
            shard_rows = []
            for shard in range(SHARDS):
                shard_rows.append((post_id, shard))
            await connection.executemany("INSERT INTO post_like_shards (post_id, shard) VALUES ($1, $2)", shard_rows)
        seconds, latencies = await run_design(pool, design, post_id, likers, workers)
        async with pool.acquire() as connection:
            count, read_ms = await final_count(connection, design, post_id)
            # Clean up: the post (and its likes, by cascade) and the side counters.
            await connection.execute("DELETE FROM post_counters WHERE post_id = $1", post_id)
            await connection.execute("DELETE FROM post_like_shards WHERE post_id = $1", post_id)
            await connection.execute("DELETE FROM posts WHERE id = $1", post_id)
        print(
            f"{design:<15}{likes / seconds:>10.0f}{statistics.median(latencies):>10.1f}"
            f"{percentile(latencies, 0.95):>10.1f}{count:>8}{read_ms:>10.2f}"
        )
    async with pool.acquire() as connection:
        await connection.execute("DROP TABLE post_counters")
        await connection.execute("DROP TABLE post_like_shards")
    await pool.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--likes", type=int, default=1000)
    parser.add_argument("--workers", type=int, default=50)
    arguments = parser.parse_args()
    asyncio.run(run(arguments.likes, arguments.workers))


if __name__ == "__main__":
    main()
