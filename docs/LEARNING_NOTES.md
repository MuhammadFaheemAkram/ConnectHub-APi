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
