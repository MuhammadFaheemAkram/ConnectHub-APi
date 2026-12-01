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
