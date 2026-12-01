"""
Measure the FOLLOWING FEED's strategies on the benchmark database (Phase 4).

    python -m scripts.seed_scale             (first, once)
    python -m scripts.benchmark_feed         (~5-10 minutes)

What it measures, on real code paths (the same repository functions the API calls):

  READ LATENCY of page 1 and page 5 (20 posts each), p50 / p95, for four
  kinds of readers: QUIET (follows a few accounts that rarely post), LIGHT
  (follows 10-30 accounts), TYPICAL (80-150), HEAVY (800-3,000), under five setups:

      read-plain     Phase 3's single query (posts WHERE author_id IN (...))
      read           the default: one LATERAL per followed author (fan-out on read)
      hybrid-1000    authors with >= 1,000 followers pulled, the rest from timelines
      hybrid-5000    the same with 5,000
      push-all       EVERYTHING fanned out (no celebrities): pure timelines

  FAN-OUT COST: the INSERT ... SELECT that copies one post to all followers,
  for authors of different sizes (rolled back each time).

  WRITE AMPLIFICATION AND STORAGE: timeline rows written per day and kept for
  the retention, per threshold, from the real posts and follower counts.

Timelines are built only for the SAMPLED readers (building them for all
50,000 would take tens of millions of rows); storage is extrapolated from
the measured bytes per row.
"""

import argparse
import asyncio
import random
import statistics
import time
from datetime import timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core import clock
from app.core.config import settings
from app.core.cursor import Cursor
from app.repositories.feed_repository import FeedRepository
from app.repositories.post_repository import PostRepository
from scripts.seed_scale import bench_url

PAGE = 20
BUCKETS = {"quiet": None, "light": (10, 30), "typical": (80, 150), "heavy": (800, 3000)}
HUGE = 10**9


def percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1))))
    return ordered[index]


async def sample_readers(db, per_bucket: int, rng: random.Random) -> dict[str, list]:
    readers = {}
    # QUIET: people who follow a few accounts that rarely post (the worst case
    # for a query that walks the global newest-first index).
    quiet = await db.execute(
        text(
            "SELECT f.follower_id FROM follows f JOIN users u ON u.id = f.followee_id "
            "GROUP BY f.follower_id HAVING count(*) >= 3 ORDER BY sum(u.posts_count), f.follower_id LIMIT :n"
        ),
        {"n": per_bucket},
    )
    readers["quiet"] = []
    for (user_id,) in quiet:
        readers["quiet"].append(user_id)
    for name, bounds in BUCKETS.items():
        if bounds is None:
            continue
        low, high = bounds
        rows = await db.execute(
            text("SELECT id FROM users WHERE following_count BETWEEN :low AND :high ORDER BY id"),
            {"low": low, "high": high},
        )
        ids = []
        for (user_id,) in rows:
            ids.append(user_id)
        readers[name] = rng.sample(ids, min(per_bucket, len(ids)))
    return readers


async def set_threshold(db, threshold: int) -> None:
    """Every post DONE (fanned out) or SKIPPED (pulled), as the fan-out job would have decided."""
    await db.execute(
        text(
            "UPDATE posts p SET fanout_status = CASE WHEN u.followers_count >= :t THEN 'SKIPPED' ELSE 'DONE' END::fanout_status "
            "FROM users u WHERE u.id = p.author_id"
        ),
        {"t": threshold},
    )
    await db.commit()


async def build_timelines(db, reader_ids: list, horizon) -> int:
    """What fanout_post would have written for these readers: rows for DONE posts by whom they follow (+ themselves)."""
    await db.execute(text("TRUNCATE timelines"))
    result = await db.execute(
        text(
            """
            INSERT INTO timelines (user_id, post_id, author_id, created_at)
            SELECT r.id, p.id, p.author_id, p.created_at
            FROM unnest(CAST(:readers AS uuid[])) AS r(id)
            JOIN (SELECT follower_id, followee_id FROM follows
                  UNION ALL SELECT id, id FROM users) f ON f.follower_id = r.id
            JOIN posts p ON p.author_id = f.followee_id
            WHERE p.fanout_status = 'DONE' AND p.deleted_at IS NULL AND p.created_at >= :horizon
            """
        ),
        {"readers": reader_ids, "horizon": horizon},
    )
    await db.commit()
    return result.rowcount


async def vacuum(engine) -> None:
    """
    VACUUM ANALYZE, then CHECKPOINT. Rewriting 2 million post statuses makes
    gigabytes of WAL; without an explicit checkpoint PostgreSQL flushes them
    in the background over the next minutes, and the first benchmark run
    measured that disk traffic (p95 of ~1 s) instead of the queries.
    (CHECKPOINT needs the pg_checkpoint role: GRANT pg_checkpoint TO connecthub_api_user.)
    """
    async with engine.connect() as connection:
        connection = await connection.execution_options(isolation_level="AUTOCOMMIT")
        await connection.execute(text("VACUUM ANALYZE posts"))
        await connection.execute(text("VACUUM ANALYZE timelines"))
        await connection.execute(text("CHECKPOINT"))


async def read_page(db, strategy: str, reader_id, cursor, horizon) -> list:
    """One page through the real repository code; returns [(post id, created_at), ...] (up to PAGE + 1)."""
    if strategy == "read-plain":
        rows = await PostRepository(db).feed_page(reader_id, True, cursor, PAGE)
        keys = []
        for row in rows:
            keys.append((row.post.id, row.post.created_at))
        return keys
    feed = FeedRepository(db)
    if strategy == "read":
        keys = await feed.read_ids_page(reader_id, cursor, PAGE)
        ids = []
        for post_id, _ in keys:
            ids.append(post_id)
        await feed.load_rows(ids)
        return keys
    keys = await feed.following_ids_page(reader_id, cursor, PAGE, horizon)
    if len(keys) <= PAGE:
        older_cursor = cursor if cursor is not None and cursor.created_at < horizon else None
        keys = keys + await feed.older_ids_page(reader_id, older_cursor, PAGE - len(keys), horizon)
    ids = []
    for post_id, _ in keys:
        ids.append(post_id)
    await feed.load_rows(ids)  # the hybrid needs this extra query; count it
    return keys


async def time_pages(sessions, strategy: str, reader_id, horizon) -> tuple[float, float | None]:
    """(page 1 ms, page 5 ms or None if the reader has fewer than 5 pages)."""
    first = None
    fifth = None
    cursor = None
    async with sessions() as db:
        for page_number in range(1, 6):
            started = time.perf_counter()
            keys = await read_page(db, strategy, reader_id, cursor, horizon)
            elapsed = (time.perf_counter() - started) * 1000
            if page_number == 1:
                first = elapsed
            if page_number == 5:
                fifth = elapsed
            if len(keys) <= PAGE:
                break  # no next page
            last_id, last_created = keys[PAGE - 1]
            cursor = Cursor(created_at=last_created, id=last_id)
        await db.rollback()
    return first, fifth


async def measure_reads(sessions, strategy: str, readers: dict, horizon, repeats: int) -> dict:
    results = {}
    for bucket, reader_ids in readers.items():
        first_pages = []
        fifth_pages = []
        for _ in range(repeats):
            for reader_id in reader_ids:
                first, fifth = await time_pages(sessions, strategy, reader_id, horizon)
                first_pages.append(first)
                if fifth is not None:
                    fifth_pages.append(fifth)
        if not fifth_pages:
            fifth_pages = [float("nan")]
        results[bucket] = (
            statistics.median(first_pages),
            percentile(first_pages, 0.95),
            statistics.median(fifth_pages),
            percentile(fifth_pages, 0.95),
        )
    return results


async def measure_fanout(db) -> list[tuple[int, float, int]]:
    """Copy one post of an author with ~N followers to all followers; time it; roll back."""
    results = []
    for target in (100, 1000, 5000, 20000, HUGE):
        if target == HUGE:
            row = (await db.execute(text("SELECT id, followers_count FROM users ORDER BY followers_count DESC LIMIT 1"))).one()
        else:
            row = (
                await db.execute(
                    text("SELECT id, followers_count FROM users ORDER BY abs(followers_count - :t) LIMIT 1"), {"t": target}
                )
            ).one()
        author_id, followers = row
        post_id = await db.scalar(text("SELECT id FROM posts WHERE author_id = :a LIMIT 1"), {"a": author_id})
        timings = []
        for _ in range(3):
            started = time.perf_counter()
            await db.execute(
                text(
                    "INSERT INTO timelines (user_id, post_id, author_id, created_at) "
                    "SELECT follower_id, CAST(:p AS uuid), CAST(:a AS uuid), now() FROM follows WHERE followee_id = :a "
                    "UNION ALL SELECT CAST(:a AS uuid), CAST(:p AS uuid), CAST(:a AS uuid), now() ON CONFLICT DO NOTHING"
                ),
                {"p": post_id, "a": author_id},
            )
            await db.execute(text("SELECT 1"))  # make sure the INSERT finished before stopping the clock
            timings.append((time.perf_counter() - started) * 1000)
            await db.rollback()
        results.append((followers, statistics.median(timings), followers + 1))
    return results


async def amplification(db, thresholds: list[int], retention_days: int) -> list[tuple]:
    rows = []
    for threshold in thresholds:
        per_day = (
            await db.execute(
                text(
                    "SELECT count(*), coalesce(sum(u.followers_count + 1), 0) FROM posts p JOIN users u ON u.id = p.author_id "
                    "WHERE p.created_at >= now() - interval '1 day' AND u.followers_count < :t"
                ),
                {"t": threshold},
            )
        ).one()
        kept = await db.scalar(
            text(
                "SELECT coalesce(sum(u.followers_count + 1), 0) FROM posts p JOIN users u ON u.id = p.author_id "
                "WHERE p.created_at >= now() - make_interval(days => :d) AND u.followers_count < :t"
            ),
            {"t": threshold, "d": retention_days},
        )
        rows.append((threshold, per_day[0], per_day[1], kept))
    return rows


async def run(per_bucket: int, repeats: int) -> None:
    engine = create_async_engine(bench_url(), pool_size=2)
    sessions = async_sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    rng = random.Random(7)
    horizon = clock.utc_now() - timedelta(days=settings.feed_timeline_retention_days)

    async with sessions() as db:
        readers = await sample_readers(db, per_bucket, rng)
        for bucket, ids in readers.items():
            print(f"{bucket}: {len(ids)} readers")
        all_readers = []
        for ids in readers.values():
            all_readers.extend(ids)

    await vacuum(engine)
    # (name, threshold or None, the code path)
    scenarios = [
        ("read-plain", None, "read-plain"),
        ("read", None, "read"),
        ("hybrid-1000", 1000, "hybrid"),
        ("hybrid-5000", 5000, "hybrid"),
        ("push-all", HUGE, "hybrid"),
    ]
    report = {}
    bytes_per_row = None
    for name, threshold, path in scenarios:
        if threshold is not None:
            async with sessions() as db:
                started = time.perf_counter()
                await set_threshold(db, threshold)
                built = await build_timelines(db, all_readers, horizon)
            await vacuum(engine)
            print(f"[{name}] statuses + {built} timeline rows in {time.perf_counter() - started:.0f}s")
            if threshold == HUGE and built:
                async with sessions() as db:
                    size = await db.scalar(text("SELECT pg_total_relation_size('timelines')"))
                bytes_per_row = size / built
        # One untimed warm-up round, so every setup is measured with a warm cache.
        await measure_reads(sessions, path, readers, horizon, 1)
        report[name] = await measure_reads(sessions, path, readers, horizon, repeats)
        print(f"[{name}] measured")

    print("\nREAD LATENCY, ms (p50 / p95)")
    print(f"{'setup':<14}" + "".join(f"{b + ' p1':>22}{b + ' p5':>22}" for b in BUCKETS))
    for name, results in report.items():
        line = f"{name:<14}"
        for bucket in BUCKETS:
            p1_50, p1_95, p5_50, p5_95 = results[bucket]
            line = line + f"{p1_50:>12.1f} / {p1_95:<7.1f}" + f"{p5_50:>12.1f} / {p5_95:<7.1f}"
        print(line)

    async with sessions() as db:
        await db.execute(text("TRUNCATE timelines"))
        await db.commit()
        print("\nFAN-OUT OF ONE POST (INSERT ... SELECT, rolled back)")
        for followers, milliseconds, rows in await measure_fanout(db):
            print(f"  {followers:>6} followers: {milliseconds:8.1f} ms  ({rows / max(milliseconds, 0.001) * 1000:,.0f} rows/s)")

        print(f"\nWRITE AMPLIFICATION (last day) AND ROWS KEPT ({settings.feed_timeline_retention_days} days)")
        for threshold, posts, rows_per_day, kept in await amplification(db, [0, 1000, 5000, HUGE], settings.feed_timeline_retention_days):
            label = "push-all" if threshold == HUGE else ("pull-all" if threshold == 0 else f"threshold {threshold}")
            storage = ""
            if bytes_per_row:
                storage = f", ~{kept * bytes_per_row / 1024**3:.2f} GB"
            print(f"  {label:<16} {posts:>6} posts fanned out/day -> {rows_per_day:>12,} rows/day; {kept:>14,} rows kept{storage}")
        if bytes_per_row:
            print(f"  (measured {bytes_per_row:.0f} bytes per timeline row, table + indexes)")
        await set_threshold(db, HUGE)  # back to the seed's state
        await db.execute(text("TRUNCATE timelines"))
        await db.commit()
    await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--per-bucket", type=int, default=20)
    parser.add_argument("--repeats", type=int, default=3)
    arguments = parser.parse_args()
    asyncio.run(run(arguments.per_bucket, arguments.repeats))


if __name__ == "__main__":
    main()
