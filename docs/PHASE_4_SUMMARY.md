# Phase 4 Summary: The Following Feed at Scale

## Phase Goal

Answer the most famous social-backend design question with measurements instead of opinions:

> Build the "following" feed when it's read (**fan-out on read**), copy every post into every follower's timeline when it's written (**fan-out on write**), or mix them (**hybrid**, celebrities pulled at read time)?

And measure the second classic problem: **one post liked by 1,000 people at the same moment** (a hot row).

The plan was to measure all designs on a realistic dataset and keep the winner. That's what happened, and the winner wasn't the expected one.

## The Decision (and why)

**Default: adaptive fan-out on read (`FEED_STRATEGY=read`).**
- Readers following **fewer than 150** accounts get the **per-author** query: one `LATERAL` per followed account, merged.
- Everyone else gets **Phase 3's global** newest-first query.
- No timelines and no fan-out jobs: nothing is written when someone posts.

The **hybrid** (timelines + celebrities pulled) is fully built, tested equal to the simple query, and available with `FEED_STRATEGY=hybrid`. At this scale it costs a lot and reads no faster:

| | Writes per day | Rows kept (30 days) | Storage | Read (p50) |
| --- | --- | --- | --- | --- |
| fan-out on read | 0 | 0 | 0 | 2–8 ms with the adaptive choice |
| hybrid, threshold 5,000 | 5.4 M rows | 168 M | ~35 GB | 3–20 ms (76 ms heavy readers before the plan fix) |
| hybrid, threshold 1,000 | 2.4 M rows | 75 M | ~16 GB | similar |
| push to everyone | 17.7 M rows | 569 M | **~120 GB** (for a 2 GB dataset) | 7–19 ms, p95 ~1 s on cold timelines |

**When to switch to the hybrid:** when the read path is the bottleneck. That means the per-author or global query p95 grows past roughly 50 ms for ordinary readers, or feed reads hugely outnumber posts and the database CPU is the limit. Then the measured costs here become worth paying: 225 bytes per timeline row, about 120,000 rows/s of fan-out, and up to 0.5 s of writing per 43,000-follower post. `scripts/benchmark_feed.py` re-measures all of it on a new dataset.

**Hot row: keep the stored counter** (lock the post, `like_count + 1`). It handled about 2,300–3,300 likes per second on ONE post. Switch to sharded counters (about 17,000/s) when one post really gets thousands of likes per second.

## The Dataset

`python -m scripts.seed_scale` (105 s, binary `COPY`) into `connecthub_bench_db`:
- **50,000 users, 4,981,308 follows, 2,000,000 posts over 90 days**, 2.1 GB;
- following: Zipf popularity (weight 1/rank^0.9); out-degree log-normal (median 60, up to 3,000);
- result: max **43,336 followers**, median 33; **80 accounts above 5,000**; posting skewed to popular accounts;
- Postgres.app 18 with **default settings** (`shared_buffers` 128 MB) on an 11-core, 18 GB Mac.

## Measurements

### Feed reads (`scripts/benchmark_feed.py`, 20 readers per bucket, 3 rounds after a warm-up, page 1 and page 5 of 20 posts, ms p50 / p95)

| Setup | quiet* p1 | light p1 | typical p1 | heavy p1 |
| --- | --- | --- | --- | --- |
| global (Phase 3's query) | **246 / 432** | 4.8 / 9.2 | 6.0 / 8.5 | 5.0 / 7.5 |
| per-author LATERAL | 3.2 / 4.4 | 4.2 / 5.7 | 8.1 / 11.5 | 11.0 / 22.3 |
| hybrid-1000 | 2.1 / 3.1 | 5.5 / 9.6 | 16.9 / 25.5 | 51.8 / 85.6 |
| hybrid-5000 | 2.7 / 5.4 | 6.8 / 17.7 | 14.6 / 24.2 | 76.3 / 135.4 |
| push to everyone | 6.8 / 8.7 | 6.7 / 10.7 | 8.9 / 12.0 | 18.5 / **1075** |

\*quiet = follows a few accounts that rarely post · light = 10–30 followees · typical = 80–150 · heavy = 800–3,000. The hybrid rows were measured before the generic-plan fix (below); after it, the heavy reader that took 150–290 ms runs in about 19 ms. Push's 1 s p95 is cold timeline pages read from disk.

### The crossover (`scripts/benchmark_feed_crossover.py`, the 5 WORST readers of each group for the global query, 12 runs)

| Following | global p50 | global max | per-author p50 | per-author max |
| --- | --- | --- | --- | --- |
| 3–20 | **749** | **8,268** | 3.3 | 10.4 |
| 20–40 | 7.9 | 74.9 | 2.5 | 3.6 |
| 40–80 | 3.1 | 21.0 | 1.9 | 6.8 |
| 80–150 | 2.1 | 6.3 | 2.2 | 5.2 |
| 150–300 | 1.7 | 32.0 | 2.8 | 5.7 |
| 300–600 | 2.3 | 5.9 | 5.3 | 7.9 |
| 600–1,200 | 3.0 | 6.1 | 9.3 | 12.1 |
| 1,200–3,000 | 3.4 | 6.0 | 19.3 | 27.1 |

Separately, readers following 2,000–3,000 *popular* (often-posting) accounts took **150–180 ms** with the per-author query (21 posts from each of 3,000 authors, then a sort of ~60,000 rows). So `FEED_PER_AUTHOR_BELOW = 150`.

### Fan-out cost (one post copied to all followers, `INSERT ... SELECT`, rolled back)

| Followers | Time | Rows/s |
| --- | --- | --- |
| 100 | 2.1 ms | 47 k |
| 1,000 | 8.3 ms | 120 k |
| 5,005 | 41.8 ms | 120 k |
| 20,055 | 214 ms | 94 k |
| 43,336 | **517 ms** | 84 k |

### The hot row (`scripts/benchmark_likes.py`, 1,000 likes on one post, 50 at a time; a second run with 2,000 agreed)

| Design | Likes/s | p50 / p95 ms | Count read |
| --- | --- | --- | --- |
| row (the API: lock post, insert, `+1`) | 2,286–3,298 | 11–17 / 43–58 | 0.2 ms |
| row, `synchronous_commit = off` | 3,385–3,520 | 10 / 41–44 | 0.1–0.2 ms |
| separate counter table | ~4,800 | 7–8 / 27–31 | 0.2 ms |
| 16 sharded counters | ~17,000–17,700 | 2.5 / 4.7 | 0.3–1.4 ms (SUM) |
| no counter (count later) | ~40,000 | 1.0 / 2.5–2.7 | 0.7–1.1 ms (COUNT) and stale |

Every design ended with exactly the right count. Turning off the synchronous disk flush only helped a little: the time goes to **waiting for the row lock**, not to the disk. The counter table is faster mainly because it skips the explicit lock round trip and doesn't rewrite the wide posts row.

## What Was Implemented

| Area | Pieces |
| --- | --- |
| Adaptive read | `FeedRepository.read_ids_page` (per-author `LATERAL`), the switch in `PostService.feed` by `viewer.following_count` |
| Hybrid | `timelines` table; `posts.fanout_status` (PENDING / DONE / SKIPPED) with partial indexes; `following_ids_page` = timeline rows ∪ pulled posts; `older_ids_page` below the retention |
| Jobs (arq on Redis) | `fanout_post`, `backfill_follow`, `prune_author`, cron `sweep_pending_fanouts` (10 s), `trim_timelines` (nightly); `arq app.jobs.worker.WorkerSettings`; only in hybrid mode |
| New posts | `GET /feed/new-count?scope=&sinceId=` → `{count, hasMore}` (stops at 99) |
| Settings | `FEED_STRATEGY`, `FEED_PER_AUTHOR_BELOW`, `FEED_FANOUT_THRESHOLD`, `FEED_TIMELINE_RETENTION_DAYS`, `FEED_BACKFILL_POSTS`, `REDIS_URL` (db 2; tests 12), `BENCH_DATABASE_URL` |
| Data | Migration `a943335fc105`: `timelines`, `fanout_status` (+ the enum type, created by hand), `ix_posts_author_pull`, `ix_posts_fanout_pending` |
| Scripts | `seed_scale.py`, `benchmark_feed.py`, `benchmark_feed_crossover.py`, `benchmark_likes.py` |
| Tests | 189 (39 new): random worlds × 3 strategies vs the simple query; every job; read mode writes nothing |

## Backend Concepts Demonstrated

1. **Fan-out on read vs on write vs hybrid**, with their real costs: write amplification (rows per post), storage (225 B/row), freshness (backfill is eventual), and read latency.
2. **One SQL shape can't fit every user.** The global query is fast when your people post often, and catastrophic when they don't (8 s). The per-author query is the reverse. PostgreSQL picks plans, not query *shapes*: the application chooses, from a statistic it already has.
3. **`LATERAL` joins**: "for each followed account, its newest 21": a per-row subquery, each a short index range scan.
4. **The generic-plan flip.** A prepared statement gets 5 custom plans, then maybe a generic one. Measured: the hybrid page jumped from 18 ms to 150–290 ms on its 6th run, and every later reader on that connection inherited it. Fix: `SET LOCAL plan_cache_mode = force_custom_plan` for that query. The per-author query was checked and doesn't flip.
5. **`OR` defeats indexes.** `WHERE id = :me OR id IN (my follows)` made PostgreSQL scan all 50,000 users (6 ms) to keep 87. Rewritten as `follows UNION ALL me` joined to users by primary key: from 6.9 ms to 1.5 ms. EXPLAIN showed it.
6. **A status column as an outbox.** A post is either in timelines (DONE) or pulled (PENDING / SKIPPED), never both, because the fan-out flips the status in the same transaction as the inserts. A lost enqueue is caught by the sweeper, and readers never miss the post meanwhile.
7. **Correctness never depends on a job.** Unfollows, blocks, mutes and deletes are re-checked at read time; jobs only make reads cheaper or free space.
8. **Benchmark hygiene.** A warm-up round; a CHECKPOINT after bulk rewrites (the first run measured gigabytes of WAL being flushed: p95 of about 1 s); cold vs warm (94 ms first read, 8 ms after); measuring the *worst* users, not only the average; checking that every design produced the right count.
9. **Hot rows**: lock waiting dominates, not the disk; sharding a counter multiplies throughput by the number of shards; "count later" removes the hot row but makes the number stale.

## Data Flow

```text
GET /feed?scope=following            (FEED_STRATEGY=read, the default)
  viewer.following_count < 150 ?
     yes -> for each followed account (+ me): its newest 21 live posts (LATERAL), merge, top 21
     no  -> posts WHERE author_id IN (my follows) ORDER BY created_at DESC LIMIT 21 (global index)
  -> load posts + authors -> flags -> mentions -> {items, nextCursor}

POST /posts                           (FEED_STRATEGY=hybrid)
  INSERT post (fanout_status PENDING) -> COMMIT -> enqueue fanout_post   (best effort)
  worker: lock post -> followers >= 5,000 ? SKIPPED : INSERT timelines SELECT followers, DONE -> COMMIT
  sweeper (every 10 s): PENDING for > 5 s -> enqueue again

GET /feed?scope=following            (FEED_STRATEGY=hybrid)
  SET LOCAL plan_cache_mode = force_custom_plan
  timeline rows (author still in my authors, post alive)  UNION ALL  my authors' NOT-DONE posts (LATERAL)
  -> newest 21; if the 30-day timeline runs out, continue with the read path below the horizon
```

## Important Files

| File | What to look at |
| --- | --- |
| `app/repositories/feed_repository.py` | `my_authors` (and the OR lesson), `pulled_posts` (LATERAL), `read_ids_page`, `following_ids_page`, `force_custom_plan` |
| `app/services/post_service.py` | `feed`: the adaptive switch; `_following_hybrid`: gluing the horizon |
| `app/jobs/feed_jobs.py` | the five jobs; why none is needed for correctness |
| `app/models/timeline.py`, `app/models/post.py` | fan-out status, partial indexes |
| `tests/test_feed_equivalence.py` | random worlds, 3 strategies vs the simple query |
| `tests/test_timelines.py` | each job, the sweeper, trim, new-count, read mode writes nothing |
| `scripts/seed_scale.py` | Zipf graph + COPY |
| `scripts/benchmark_feed.py`, `benchmark_feed_crossover.py`, `benchmark_likes.py` | the measurements above |

## Tests

189 tests, 3 clean runs, pyflakes clean.

**The equivalence test** builds 8 random worlds: 12 people, random follows, 30–70 posts over 60 days, 70% fanned out with a random celebrity threshold (0, 3, 5 or 1,000) and retention (10, 30 or 365 days), then deletions, a mute, a block, a disabled account, unfollows without the prune and follows with the backfill. Every person's feed is read page by page with a random page size, and must equal the simple query exactly. It runs under three setups (per-author, global, hybrid): 24 cases.

Sabotage checks: each one makes it fail.

| Broken on purpose | Failing worlds |
| --- | --- |
| pull every status (posts shown twice) | 7 of 8 |
| pull only SKIPPED (fresh posts missing) | 7 of 8 |
| timeline rows not re-checked against my authors (stale unfollows shown) | 5 of 8 |
| no path below the retention | 7 of 8 |
| per-author read keeps deleted posts | 8 of 8 |

Problems the tests caught while building:
- `literal(uuid)` without a type was sent as text, so PostgreSQL refused it in a uuid column. Fixed with `literal(value, Uuid())`.
- Alembic's `add_column` doesn't create a PostgreSQL ENUM type. The migration now creates it first.
- The world builder could pick the same new follow twice (a bug in the test itself).

## Verified on the Running Server

Dev database (10 people, 22 posts):
- **read mode:** demo's following feed; Maya posted → `new-count` said 1; no timeline rows written;
- **hybrid mode + the arq worker:** on startup the sweeper fanned out all 23 PENDING posts (101 timeline rows); Maya's new post was DONE about 10 ms after its job started, with 5 rows (her 4 followers + herself); demo's feed showed it first;
- afterwards: test posts deleted, timelines emptied, statuses back to PENDING. Deleting the posts directly in SQL **created counter drift** (Maya's `posts_count` 4 vs 2), and `reconcile_counters --fix` repaired it: the tool doing its job on a real mistake.

## Interview Notes

- **"Design Twitter's home timeline."** Start with fan-out on read and measure. Fan out on write when reads dominate and are too slow; skip celebrities (hybrid); cap timelines by age or size; re-check visibility at read time; make every job idempotent and non-essential to correctness.
- **"Why is my query fast for most users and terrible for some?"** Data skew. The same plan walks 21 rows for one user and millions for another. Look at the worst users, not the average, and choose the query shape per user if needed.
- **"What's a generic plan?"** After 5 executions of a prepared statement, PostgreSQL may switch to a plan that ignores the parameter values. Usually fine; sometimes 10× slower. `plan_cache_mode` controls it.
- **"How do you count likes on a viral post?"** A stored counter under a row lock is enough to a few thousand per second per post. Beyond that, sharded counters, or count asynchronously, accepting a slightly stale number.
- **"How do you know the fan-out didn't lose a post?"** The status column is the outbox: PENDING until the job commits DONE together with the rows; a sweeper re-enqueues; readers pull anything not DONE.

## Learning Checklist

- [ ] I can compare fan-out on read, on write and hybrid with numbers: rows per post, storage, read latency, freshness.
- [ ] I can explain why the global query takes 8 s for some readers and 3 ms for others.
- [ ] I can write a `LATERAL` "top N per group" query.
- [ ] I can explain the generic-plan flip and how to detect it (time the 6th run).
- [ ] I can explain why `id = x OR id IN (...)` scanned the whole table.
- [ ] I can explain why a post is never shown twice in the hybrid.
- [ ] I know three ways to scale a hot counter and what each costs.
- [ ] I know why a benchmark needs a warm-up and a CHECKPOINT.

## Future Improvements

- Hybrid reads still compute the author list twice (once per part); share one CTE.
- Cap timelines by size per user (Twitter kept ~800) instead of only by age.
- Cache page 1 of busy feeds in Redis for a few seconds.
- Ranked ("For you") feeds, which need a scoring stage after candidate generation.
- Sharded like counters behind the same API, switched on per post when it gets hot.

## Next: Phase 5

Notifications and **Firebase push**: an activity outbox written in each action's transaction; grouping ("Maya and 12 others liked your post"); mentions; new posts from people you follow (the 🔔); per-type preferences; FCM sends from the arq worker with dead-token cleanup; search with `pg_trgm` and full text. The Firebase project files are needed from you at the start of that phase.
