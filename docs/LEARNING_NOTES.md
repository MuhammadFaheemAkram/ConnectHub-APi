# Learning Notes

Concepts collected across all phases, like the notes of the earlier projects. Each section says which phase introduced it.
Async itself (the event loop, `await`, `AsyncSession`) is explained in Evently's notes; refresh tokens and Argon2 in SpendWise's and Evently's. They aren't repeated here.

---

## Phase 1: Handles, Devices and Dates

### 1. "Check, then insert" is a race

```text
Sign-up A                         Sign-up B
SELECT ... WHERE handle='maya'    SELECT ... WHERE handle='maya'
  -> free                           -> free
INSERT handle='maya'  ✓           INSERT handle='maya'  ✗ unique violation
```

Between A's check and A's insert, B can do the same check. Only the **UNIQUE index** sees both inserts and lets exactly one through. So:
- the pre-check gives a friendly answer in the common case;
- the index is the real rule;
- the code must expect the index to say no (here: pick another handle and try again).

Kotlin analogy: `if (!map.containsKey(k)) map[k] = v` on a shared map from two coroutines. The fix there is `putIfAbsent` (atomic); in SQL it's the unique index (or `ON CONFLICT`).

### 2. Savepoints: undoing one statement, not the transaction

In PostgreSQL, after any error inside a transaction, every following statement fails with "current transaction is aborted" until you roll back. To try the INSERT again we must undo only the failed part:

```python
try:
    async with db.begin_nested():   # SAVEPOINT sp1
        await users.add(user)       # INSERT ... (may fail)
except IntegrityError:              # ROLLBACK TO SAVEPOINT sp1: the transaction lives on
    ...pick another handle...
```

`begin_nested()` = `SAVEPOINT`; leaving the block normally = `RELEASE SAVEPOINT`; an exception = `ROLLBACK TO SAVEPOINT`.

### 3. Which constraint failed?

`IntegrityError` alone says "some rule was broken". The driver knows which: asyncpg's `UniqueViolationError.constraint_name`, kept by SQLAlchemy as `error.orig.__cause__`. Thanks to the naming convention in `app/models/base.py` the names are predictable (`uq_users_email`, `uq_users_handle`), so the code can answer `EMAIL_TAKEN` or retry the handle.

### 4. Upsert: `INSERT ... ON CONFLICT DO UPDATE`

```sql
INSERT INTO devices (installation_id, user_id, push_token, ...)
VALUES (...)
ON CONFLICT (installation_id) DO UPDATE SET user_id = ..., push_token = ..., last_seen_at = ...
RETURNING *;
```

One statement, decided by PostgreSQL under its own lock: insert if new, update if it exists. "SELECT, then INSERT or UPDATE" in Python has the race from note 1. Room's `@Upsert` does the same job on the phone.

Gotcha: the ORM's `onupdate=func.now()` doesn't run for this Core statement, so `updated_at` is set by hand.

### 5. Push tokens: what production apps do

| Rule | Why |
| --- | --- |
| Key devices by an **installation id** the app generates once | FCM tokens rotate; the installation is stable |
| Many devices per user | Phone + tablet |
| One user per device at a time | Shared phones; a new login takes the row over |
| One installation per token (unique column) | A restored backup brings the old token along; no double or misdirected pushes |
| Delete the device when its session ends | Logout, a replayed refresh token, someone else logging in: no more pushes |
| Re-register on login, on token refresh, on app start | Keeps the token current and `last_seen_at` fresh (Phase 5 prunes stale devices) |

### 6. One session per installation

The refresh-token family stores the installation id. At login, every other active session on that installation is revoked. So "Sara forgot to log out, Omar logs in on her phone" ends Sara's session there and deletes her device row, even if Sara's app never reached the server to log out.

### 7. Instants on the wire

The API sends `2026-12-01T15:48:23.065Z`: ISO-8601, UTC, milliseconds, a `Z`. The phone parses it (`Instant.parse` on Android, `ISO8601FormatStyle` / `Date.ISO8601FormatStyle(includingFractionalSeconds: true)` on iOS) and formats it in the device's time zone. The server never sends "2h ago" or local times: it doesn't know where the reader is, and the text would be stale a minute later.

### 8. A concurrency test must fail when the code is broken

The first parallel sign-up test passed with the retry removed: the five requests never actually overlapped. They were spread apart by password hashing, by **one shared rate-limit row** (same IP: each request waited for the previous one's row lock) and by a **cold connection pool** (opening a PostgreSQL connection takes ~30 ms). The fix was in the test, not the code: instant hashing, the limiter off, a warmed pool. Then "retry removed" failed 3/3.

Rule: after writing a race test, break the code it protects and watch the test fail. Otherwise it may be testing nothing.

### 9. Public and private views are different types

```python
class MeResponse(CamelModel):        # only for the owner
    email: str
    ...
class ProfileResponse(CamelModel):   # for everyone else
    ...                              # no email field at all
```

Both fake APIs sent the same `UserDto` (with email) everywhere. With two classes, leaking the email to other users isn't a forgotten `exclude=`, it's impossible.

---

## Phase 2: The Social Graph

### 10. Lost updates

```text
Request A: SELECT followers_count -> 41        Request B: SELECT followers_count -> 41
Request A: UPDATE ... SET followers_count = 42  Request B: UPDATE ... SET followers_count = 42
```

Two follows, one counted. Measured: 100 parallel follows with this pattern (and no lock) ended at **35**. Two fixes, each enough alone:
- let the database do the arithmetic: `SET followers_count = followers_count + 1` (it uses the latest committed value under the row lock);
- lock the row first (`SELECT ... FOR NO KEY UPDATE`), so the read and the write can't interleave.

Kotlin analogy: `count = count + 1` from two coroutines vs `AtomicInteger.incrementAndGet()` or a `Mutex`.

### 11. Deadlocks come from lock order

```text
Sara follows Omar: locks Sara ─────────── wants Omar ┐
Omar follows Sara: locks Omar ─────────── wants Sara ┘  each waits for the other: deadlock
```

PostgreSQL detects the cycle after `deadlock_timeout` (1 s) and aborts one transaction (`DeadlockDetectedError`, a 500 for that user). The rule: **every transaction that locks several rows locks them in the same global order**. Here: `SELECT id FROM users WHERE id IN (a, b) ORDER BY id FOR NO KEY UPDATE` before any change.

### 12. Row lock strengths

| Lock | Taken by | Conflicts with |
| --- | --- | --- |
| `FOR KEY SHARE` | a foreign-key check (inserting a follow checks both users exist) | `FOR UPDATE` only |
| `FOR NO KEY UPDATE` | a plain `UPDATE` of non-key columns (our counters) | `FOR NO KEY UPDATE`, `FOR UPDATE` |
| `FOR UPDATE` | `DELETE`, key changes, explicit `FOR UPDATE` | everything, including `KEY SHARE` |

Locking users with `FOR UPDATE` would make every follow of a popular person also wait on unrelated follows' foreign-key checks. `FOR NO KEY UPDATE` is exactly as strong as needed.

### 13. Check after you lock

A rule check before a lock can be stale by the time the lock is granted: someone else's committed change (a block) may have happened while we waited. Pattern: **lock → check → write → commit**. The early check (before locking) is only for a fast, friendly answer.

### 14. Keyset (cursor) pagination

```sql
SELECT ... ORDER BY created_at DESC, id DESC
WHERE (created_at, id) < (:last_created_at, :last_id)
LIMIT :page_size + 1
```

- `(created_at, id)` is unique (the id breaks ties), so no row is skipped at a page boundary.
- `LIMIT n + 1`: if the extra row comes back, there's a next page; its cursor is the n-th row.
- The index `(followee_id, created_at, follower_id)` returns rows already in order: no sort, and the cost doesn't depend on how deep you are. Measured: 0.06 ms at row 40,000 vs 22.5 ms for `OFFSET 40000`.
- The cursor is opaque base64: the apps store and send it back, nothing more (like Paging 3's `nextKey`).

### 15. Finding N+1 with a query counter

```python
event.listen(engine.sync_engine, "before_cursor_execute", counter)
```

SQLAlchemy calls the listener for every statement. A test loads a 3-row page and a 15-row page and asserts the same number of statements. If the number grows with the page size, something runs a query per row.

### 16. Stored counters need a reconciler

A counter is a cache of `count(*)`. Code paths that bypass the transaction (scripts, manual fixes, bulk deletes, restores) make it drift. A reconciler compares and repairs. Repair safely: lock the row, count, write, commit, per user, so a concurrent change can't land between the count and the write.

### 17. `rollback()` expires everything

`expire_on_commit=False` only affects `commit()`. After `rollback()` every loaded object is expired, and reading an attribute triggers a reload: a hidden query, which async SQLAlchemy refuses (`MissingGreenlet`). Read what you need before rolling back.

---

## Phase 3: Posts, Likes and Comments

### 18. A page in a constant number of queries

```text
1. SELECT posts JOIN users            the page, each post WITH its author
2. SELECT id, EXISTS(like), EXISTS(bookmark) FROM posts WHERE id IN (...)    the viewer's flags
3. SELECT ... FROM post_mentions JOIN users WHERE post_id IN (...)            the mentions
```

Anything per item (flags, mentions, later images) is fetched for the whole page with one `IN (...)` query and matched up in Python with a dict. Measured: 4 statements for 5 posts or 25; per-item lookups made it 52.

Kotlin analogy: one Room `@Query("... WHERE postId IN (:ids)")` returning a list you group into a map, instead of calling a DAO inside `posts.map { }`.

### 19. Idempotency keys from the client

```text
POST /posts {clientId: 7f3c...}   -> 201, post A
(answer lost, the app retries)
POST /posts {clientId: 7f3c...}   -> 200, post A again (nothing new)
```

`UNIQUE (author_id, client_id)` is the guard. The code checks first (fast), then inserts inside a SAVEPOINT; if a parallel copy won the race, the unique violation is caught and that copy is returned.

### 20. Soft delete + partial indexes

`deleted_at` hides a row without removing it. Every query says `deleted_at IS NULL`, and the hot indexes are declared `WHERE deleted_at IS NULL`, so deleted rows aren't in them: no extra cost, and the planner uses them for any query with the same condition.

### 21. Don't roll back what a savepoint already handled

`async with db.begin_nested()` rolls back to the savepoint by itself when the block raises. The outer transaction is fine. A full `db.rollback()` on top would expire EVERY loaded object, including the request's current user, and the next attribute read would need a hidden reload (`MissingGreenlet` in async). Also: before raising an error there's no need to roll back; the session does it when the request ends.

### 22. How long is a string?

| "👍🏽" | count |
| --- | --- |
| graphemes (what a person sees; Swift `String.count`) | 1 |
| Unicode code points (Python `len`, PostgreSQL `char_length`, Swift `unicodeScalars.count`, Kotlin `codePointCount`) | 2 |
| UTF-16 units (Kotlin/Java `String.length`) | 4 |
| UTF-8 bytes | 8 |

The API's 280 limit is in code points, enforced by Pydantic and by a `CHECK (char_length(content) ...)`.

### 23. A status code isn't proof

The like/delete race test first asserted only "404". Without the protection the like was saved AND the response was 404 (building the response saw the deleted post). Race tests should check the rows, not just the answer.

---

## Phase 4: The Feed at Scale

### 24. Fan-out on read, on write, hybrid

| | When someone posts | When someone reads | Weak spot |
| --- | --- | --- | --- |
| on read | nothing | merge the newest posts of everyone you follow | readers who follow many, or whose people rarely post (depends on the query) |
| on write | copy the post to every follower's timeline | one index range on your timeline | a celebrity post = tens of thousands of rows; storage; backfill on follow |
| hybrid | copy only for authors below a follower threshold | timeline + celebrities pulled | complexity: two sources, no duplicates, no gaps |

Measured here (50,000 users, 2M posts): fan-out on read, done well, was fast for every reader. Push-everything would have stored ~120 GB of timelines for a 2 GB dataset.

### 25. Data skew: look at the worst user, not the average

`posts WHERE author_id IN (my follows) ORDER BY created_at DESC LIMIT 21` walks the global newest-first index and keeps only my people's posts. If my people post a lot, it stops after a few dozen entries (2–5 ms). If I follow 4 quiet accounts, it walks almost the whole 2-million-entry index (p50 749 ms, worst 8.3 s). The average hid it; a "quiet readers" bucket found it.

### 26. LATERAL: top N per group

```sql
SELECT p.* FROM my_authors a
CROSS JOIN LATERAL (
  SELECT id, created_at FROM posts
  WHERE author_id = a.author_id AND deleted_at IS NULL
  ORDER BY created_at DESC LIMIT 21
) p
ORDER BY p.created_at DESC LIMIT 21
```

The subquery runs once per author and may use that author's columns. The cost is (number of authors) × (one short index scan), whatever the table size. Kotlin analogy: `authors.flatMap { newest21(it) }.sortedByDescending { it.createdAt }.take(21)`.

### 27. The application can choose the query shape

The planner picks the best plan for ONE query. It can't turn a global scan into a per-author LATERAL. When two shapes fail in opposite cases, choose in code from data you already have (here `following_count < 150`, measured crossover), and test both shapes against the same reference.

### 28. Generic plans

A prepared statement runs with custom plans (planned with the real values) 5 times; then PostgreSQL may keep a generic plan that ignores the values. Usually good: it saves planning time. Here the hybrid query went from 18 ms to 150–290 ms on its 6th execution, and stayed slow for every reader on that connection. Detect: time a query 10+ times on one connection. Fix for one query: `SET LOCAL plan_cache_mode = force_custom_plan`.

### 29. `OR` across different conditions defeats an index

`WHERE users.id = :me OR users.id IN (SELECT followee_id ...)` can't be one index lookup, so PostgreSQL read all 50,000 users. Rewritten as `(SELECT followee_id ... UNION ALL SELECT :me)` joined to `users` by primary key: 87 lookups instead of a table scan (6.9 ms → 1.5 ms).

### 30. A status column as an outbox

A post is PENDING until the fan-out job writes its timeline rows AND sets DONE in the same transaction. Readers take DONE posts from timelines and everything else from the posts table, so a post is never shown twice or missed. A lost "please fan out" message only delays the copy: the sweeper finds PENDING posts and enqueues them again.

### 31. Benchmarks lie unless you check them

- Warm up first (the first read of a page from disk took 94 ms, later reads 8 ms).
- After a bulk rewrite, run `CHECKPOINT`. Otherwise you measure the background flush (p95 ~1 s).
- Measure the worst users, not only the median.
- Check each design produced the right answer (every like design ended at exactly 1,000).
- Run it twice; the second run here caught the generic-plan flip and the OR scan.

### 32. Hot counters

One row, many writers: each waits for the previous writer's row lock. Measured on one post: 2,300–3,300 likes/s (stored counter), ~4,800 (counter in its own small table), ~17,000 (16 sharded rows, read = SUM), ~40,000 (no counter, count later). Turning off the synchronous commit barely helped: the time is lock waiting, not the disk.

---

## Phase 5: Notifications, Push, Search

### 33. The outbox, in two steps

```text
request:  INSERT like + INSERT activity            -- one transaction: both or neither
worker:   activity -> notification rows, processed_at   -- one transaction
worker:   PENDING notification -> FCM -> SENT           -- one transaction per batch
```

Each step is triggered by a queue message (fast) and by a sweeper that finds rows left behind (safe). Each job claims its rows with `FOR UPDATE SKIP LOCKED` and checks their state, so a duplicate message does nothing.

### 34. "Join the open group, or start one" in one statement

```sql
INSERT INTO notifications (recipient_id, group_key, ...) VALUES (...)
ON CONFLICT (recipient_id, group_key) WHERE read_at IS NULL
DO UPDATE SET comment_id = coalesce(EXCLUDED.comment_id, notifications.comment_id)
RETURNING id;
```

The conflict target is a PARTIAL unique index (`WHERE read_at IS NULL`): only unread rows compete, so a read group is closed and the next event creates a new row.

### 35. What FCM's answers mean

| Answer | Action |
| --- | --- |
| success | done (FCM accepted it; delivery is up to the device) |
| UNREGISTERED, SENDER_ID_MISMATCH, invalid token | delete the token |
| UNAVAILABLE, INTERNAL, QUOTA_EXCEEDED | retry later, exponential backoff (5, 10, 20 s ...) |
| THIRD_PARTY_AUTH_ERROR (APNs key missing) | configuration problem: log, don't retry, keep the token |

### 36. Fewer, better pushes

- Group by target ("Maya and 12 others").
- Count each person once (a table with a primary key on (group, person)).
- Coalesce: at most one push per group per minute; the delayed one carries the final count.
- Collapse on the device: same `tag` (Android) / `apns-collapse-id` (iOS) = replace, not stack.
- Expire: don't deliver a 10-minute-old "liked your post".

### 37. Trigram search and KNN

pg_trgm compares 3-letter pieces: `word_similarity('nadya', 'Nadia Khan') = 0.5`. A GIN trigram index finds every match (and then you score them all); a **GiST** trigram index can also return them **closest first** (`ORDER BY col <->> 'q' LIMIT 200`), so you read 200 candidates no matter how many match. Rerank those with your own rules (score, then followers).

### 38. Statistics targets

The planner estimates "how many rows match" from samples. For a tsvector it keeps the most common words; a rare word typed as a prefix (`1999999:*`) fell through, the guess was 39,996 rows, and the planner picked a plan that walked 2 million posts (3.9 s). `ALTER TABLE posts ALTER COLUMN search_vector SET STATISTICS 10000` + `ANALYZE` gave it enough detail: estimate 4, real 1, 0.09 ms. Always compare EXPLAIN's estimated rows with the actual rows.

### 39. statement_timeout as a seat belt

`SET LOCAL statement_timeout = 2000` makes PostgreSQL cancel the statement after 2 s, for this transaction only. Better a "try more specific words" error than one search holding a connection and a CPU for 10 s while everyone else waits.

### 40. Materialized views

A view whose result is stored. `REFRESH MATERIALIZED VIEW CONCURRENTLY v` recomputes it while readers keep the old data (it needs a unique index). Right when the answer is expensive, asked often, and may be a few minutes old (hashtag counts: 107 ms → 0.3 ms).

### 41. Window functions

```sql
row_number() OVER (PARTITION BY notification_id ORDER BY created_at DESC)
```

numbers the rows inside each group without collapsing them (GROUP BY would). Filter `<= 3` outside and you have "the 3 newest actors of every notification" in one query.

---

## Phase 6: Media Uploads

### 42. Direct-to-storage uploads

```text
phone --(1) "may I upload 94 KB of JPEG?"--> API --> {url, fields}  (a signed POLICY)
phone --(2) multipart POST fields + file -------------------------> storage (checks the policy)
phone --(3) "done" --> API --HEAD--> storage (exists? right size?) --> worker
```

The bytes go phone → storage once. Through the API they would go phone → API → storage, tying up an API worker for the whole upload.

### 43. Presigned PUT vs presigned POST

| | PUT | POST (policy) |
| --- | --- | --- |
| What's signed | the URL (method, key, host, expiry) | a policy document (key, Content-Type, size range, expiry) |
| Limits the size | no | yes: `content-length-range` |
| Host name in the signature | yes | no |
| Phone code | a raw body | a multipart form |

### 44. Trust nothing the phone says

| Claim | Checked by |
| --- | --- |
| "it's a JPEG" (Content-Type, file name) | the storage policy (type), then Pillow reading the real format from the bytes |
| "it's 94 KB" | the policy's size range; HEAD on complete |
| "it's an image" | decoding it |
| "it's a normal size" | width × height from the header, before decoding (decompression bombs) |

### 45. EXIF

Metadata inside JPEGs: GPS coordinates, camera make/model/serial, capture time, and Orientation ("this photo is sideways"). Apply Orientation to the pixels first (`ImageOps.exif_transpose`), THEN re-encode without EXIF. In the other order, the published image is sideways.

### 46. Re-encoding sanitizes

Decoding to pixels and encoding a new JPEG throws away everything except the picture: metadata, hidden payloads, malformed structures meant to crash decoders on other people's phones.

### 47. Immutable URLs

A variant's URL contains the media id; a new image means a new id. So the bytes behind a URL never change, and it can be cached "forever" (`Cache-Control: public, max-age=31536000, immutable`) by the CDN and the phone, with no invalidation problems.

### 48. Store keys, build URLs

The database stores `media/<id>/large.jpg`, not `http://localhost:9000/...`. The URL is built per response from `MEDIA_PUBLIC_BASE_URL`, so a CDN or a new domain is a config change, not a data migration.

## Phase 7: Real-Time Chat

### 49. Socket.IO in one picture

```text
phone --WebSocket /socket.io (auth {token})--> process A  [sockets of A only]
                                                  |  emit to room "user:<omar>"
                                                  v
                                        Redis pub/sub channel
                                                  |
phone of Omar <--WebSocket-- process B  <---------+   (B holds Omar's socket)
worker -----------write-only manager------------->+   (no sockets at all, can still emit)
```

Socket.IO adds four things on top of a raw WebSocket: **rooms** (emit to a user, not to a connection), **acks** (an event with a reply, like a request), **heartbeats** (ping/pong to notice dead connections), and **reconnection** with backoff in the clients.

### 50. Order: a sequence, not a timestamp

`SELECT ... FROM conversations WHERE id = ? FOR UPDATE`, then `seq = last_seq + 1`. The second of two simultaneous sends waits for the first one's commit, then reads the new `last_seq`. Timestamps can't order messages: phone clocks differ, and two messages can share a millisecond.

### 51. Exactly once = at least once + idempotency

The phone resends until it gets an ack (at least once). `UNIQUE (sender_id, client_message_id)` turns duplicates into "return the saved one" (exactly once). Two resends racing: the loser's INSERT fails inside a SAVEPOINT, which keeps the transaction and its lock.

### 52. Positions instead of flags

| Per-message flags | Positions |
| --- | --- |
| `UPDATE messages SET read = true WHERE ...` (many rows) | `UPDATE members SET last_read_seq = greatest(last_read_seq, 57)` (one row) |
| unread = `COUNT(*) WHERE NOT read` | unread = `last_seq − last_read_seq` |
| a late receipt can overwrite a newer state | `greatest()` only moves forward |

### 53. Presence with expiring keys

`SADD presence:user:<id> <sid>` + `SET presence:sid:<sid> 1 EX 60`, refreshed every 20 s. Online = at least one sid in the set whose key still exists. If a process crashes, nothing removes its sids, but their keys expire within a minute. When Redis fails, assume **offline**: an extra push is better than a missing one.

### 54. Sent is not delivered

A frame written to a socket can vanish (a tunnel, a lift, a phone that froze the app). Only the phone's `message:delivered` proves delivery. So every message also schedules a push job: right away for offline users, after 5 s for online ones, and the job does nothing if the confirmation arrived.

### 55. The cost of sockets is frames, not connections

Measured: 2,000 open sockets cost ~30 MB and nothing while idle. Sending is the cost: ~85 µs of CPU per frame per socket in Python. One message to 2,000 sockets kept one process busy for ~170 ms. Real chat sends a message to 2–4 devices, so the limit is frames per second per process, and you scale by adding processes behind the Redis manager.

## Phase 8: Safety and Production

### 56. One switch every query respects

`disabled_at IS NULL` has been in every feed, search, profile, comment, notification, push and chat query since Phase 1. So suspending someone is ONE `UPDATE`: they vanish everywhere at once, and reinstating brings everything back, because nothing was deleted. Design hidden-state columns early. Adding them to 40 queries later is where bugs come from.

### 57. Reports: deduplicate, check visibility, decide per target

| Rule | Why |
| --- | --- |
| One OPEN report per reporter and target (partial unique index) | one angry person can't inflate a count |
| Report only what you can see (the read path's checks) | reports can't probe for hidden content |
| A decision closes every open report about the target | ten reports, one decision |
| The reporter never learns the outcome's details | privacy; no arguing with moderators |

### 58. Rate limits per account: two windows, fail open

```text
INCR limit:post:<user>:m:<minute number>    EXPIRE 60 NX      > 5   -> 429
INCR limit:post:<user>:d:<day number>       EXPIRE 86400 NX   > 100 -> 429
```

The minute window stops floods; the day window stops a slow bot. INCR is atomic and shared by every replica. If Redis is down, ALLOW: a limit is protection, not correctness. Count AFTER the replay check, so a retry with the same clientId is never refused.

### 59. Deleting an account without breaking everyone else

`ON DELETE CASCADE` removes the rows but not their EFFECTS: other people's `like_count`, `followers_count` and "Maya and 3 others" groups would still count her. So: undo the effects in batches (lock the shared rows in id order, delete, subtract), then cascade. Each batch is a short transaction, the job can be re-run, and a sweeper re-enqueues lost jobs. Don't forget data outside PostgreSQL (object storage).

### 60. Replicas behind a load balancer

```text
phone -> nginx (round robin, re-resolves `api` every 5 s) -> api-1 | api-2
                                                                 \  /
                                                     Redis (rooms, presence, limits, jobs)
```

WebSocket-only Socket.IO needs no sticky sessions: one connection stays on one replica for its whole life. Long-polling would need every request of a session on the same server. Restart replicas ONE AT A TIME: restarting both at once is an outage (measured).

### 61. What a phone sees when a server stops

| How the socket ends | Client reaction |
| --- | --- |
| transport closed (SIGTERM, crash, network) | reconnects by itself, with backoff |
| server calls `disconnect(sid)` | stays disconnected (use it for "account suspended") |

A send cut off mid-way loses only its ack. The app resends with the same clientMessageId, the server returns the saved message, and a duplicate `message:new` is dropped by seq.

### 62. Connection pool overflow churn

With `pool_size=10, max_overflow=10`, connections 11 to 20 are opened for one request and closed when returned. Under steady load that's a new PostgreSQL process (a fork) plus asyncpg type lookups for every request above 10. Measured: 283 new connections in 36 s. Size the pool for the normal concurrency and keep overflow for bursts. `pg_stat_database.sessions` and `pg_stat_statements` show it.

### 63. Load testing honestly

1. Find the knee: throughput stops growing, latency starts growing.
2. Find WHICH resource saturated (CPU per container, pool waits, `pg_stat_statements`, py-spy).
3. Make sure it isn't the load generator or the host (here: a Mac at load average 70 starved the whole VM).
4. Drain background work (the job queue) between runs, or runs overlap.

### 64. Two nginx defaults that bite behind a proxy

- **X-Forwarded-For is written by the CLIENT first.** Uvicorn with `--forwarded-allow-ips '*'` takes the first entry, so nginx must OVERWRITE the header (`$remote_addr`), not append to it (`$proxy_add_x_forwarded_for`). Appending let every request claim a new IP and skip the per-IP login limit (found by RoamReady, verified here: 25 spoofed logins now get a 429 from #21). With a CDN in front, use `set_real_ip_from` + `real_ip_header` for the CDN's ranges instead.
- **`fail_timeout` (default 10 s)** is how long nginx skips a replica after one failed connection, even if it's healthy again. A rolling restart that moves on to the next replica sooner leaves nginx with none (RoamReady: 753 × 502). Keep it short (3 s here) and still restart one replica at a time.
