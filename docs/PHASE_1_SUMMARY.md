# Phase 1 Summary: Foundation, Auth, Profiles, Devices

## Phase Goal

Start ConnectHub on Momentum's proven async core, and build the parts every later phase depends on:
- accounts that are also **public profiles**, each with a unique **@handle**;
- sessions (JWT + rotating refresh tokens) that know **which app installation** they belong to;
- a **devices** table that holds push tokens the production way: several devices per user, a token that moves between installations and users safely, and logout that stops pushes;
- account settings: language and per-type push preferences (used in Phase 5);
- the people from both apps' fake data, seeded as real accounts.

No push is sent yet (that's Phase 5, with Firebase). Phase 1 makes sure that when pushes start, they go to the right phones only.

## What Was Implemented

| Area | Endpoints / pieces |
| --- | --- |
| Auth | `POST /auth/register` (name, email, password → account + generated handle) · `POST /auth/login` (+ `X-Installation-ID`) · `POST /auth/refresh` · `POST /auth/logout` |
| Me | `GET /me` (with email) · `PATCH /me/profile` (name, handle, bio, avatarUrl) |
| Devices | `GET /me/devices` · `PUT /me/devices/{installationId}` · `DELETE /me/devices/{installationId}` |
| Profiles | `GET /users/{id}` · `GET /users/by-handle/{handle}` (no email; `isMe`) |
| Settings | `GET /settings` · `PATCH /settings` (language + 7 push switches) |
| Ops | `GET /health` · `GET /ready` |
| Data | Migration `9b7c3358c7f9`: users, refresh_tokens, user_settings, devices, rate_limit_counters |
| Seed | `scripts/seed_demo_data.py`: Demo User + Android's 4 people + iOS's 5 people, all with `DEMO_USER_PASSWORD` |
| Tests | 73 (handles, auth, devices, profiles, settings, health) |

Ported from Momentum with small changes: config, async database, error shape, logging with request ids, middleware, Argon2 off the loop, JWT + refresh rotation with reuse detection, the PostgreSQL rate limiter, the frozen clock.

Not ported (arrive with their phase): Redis, arq, the push client, Prometheus, sync columns (ConnectHub's rows are created by the server).

### Changes from the roadmap, and why

- **Handles are stored lower-case and checked with a plain `UNIQUE`**, not a `lower(handle)` unique index. Normalizing on the way in ("@Maya_Chen" → "maya_chen") is simpler and lets the database also enforce the format (`ck_users_handle_format`).
- **Counters (followers, following, posts) wait for Phase 2**, with the graph that maintains them. The profile response gets them there.
- **`GET /me` replaces Momentum's `GET /auth/me`**; profile edits are `PATCH /me/profile`.
- **One session per installation**: logging in on an installation ends any other session there. Not in the roadmap, but it's what makes "shared phone, different user" safe.
- **A register rate limit** (10 per minute per IP): sign-up spam is the first attack a social network meets.
- **Passwords need 8 characters** (iOS accepted 6). The iOS app moves to 8 in its 8A phase.

## Backend Concepts Demonstrated

1. **A unique, human-chosen name under concurrency.** Checking "is it free?" and then inserting is two steps; two sign-ups can both pass the check. The UNIQUE index decides, and the loser retries inside a **SAVEPOINT** (`begin_nested()`), so the failed INSERT doesn't abort the whole transaction.
2. **Telling unique violations apart.** asyncpg reports the constraint name (`uq_users_email` vs `uq_users_handle`), which the naming convention makes predictable: email → 409 `EMAIL_TAKEN`, handle → retry.
3. **Upsert with `INSERT ... ON CONFLICT DO UPDATE ... RETURNING`** for device registration: one atomic statement, no read-then-write race when the app registers twice at once.
4. **A stable key for an unstable value.** The FCM token rotates; the installation id doesn't. Keying the row on the installation turns a rotation into an UPDATE instead of a new row (and a dead token left behind).
5. **Linking sessions to devices.** The refresh-token family stores the installation, so every way a session ends (logout, reuse detection, someone else logging in on that phone) also removes the device's push token.
6. **Private vs public views of one row.** `MeResponse` (with email) and `ProfileResponse` (without) are separate classes, so the email can't leak by forgetting to hide a field.
7. **Dates on the wire.** Every instant is serialized as `YYYY-MM-DDTHH:MM:SS.mmmZ` (`UtcDateTime`); the phones format them in their own time zone.
8. **A hot row serializes everyone** (found by accident, see "Tests"): requests that update the same counter row wait for each other's locks. Phase 4 is about exactly this.

## Data Flow

```text
Phone (first launch)          generates installationId = UUID, stores it forever
  │
  ├─ POST /auth/login  X-Installation-ID: <id>
  │     → revoke any session on <id>  → delete devices[<id>] if it's someone else's
  │     → new refresh-token family {installation_id: <id>}
  │
  ├─ PUT /me/devices/<id>  {platform, pushToken, appVersion, locale, timeZone}
  │     → token held by another installation? it loses it
  │     → INSERT ... ON CONFLICT (installation_id) DO UPDATE  (row is mine now)
  │
  ├─ (FCM rotates the token) PUT /me/devices/<id> {pushToken: new} → same row, new token
  │
  └─ POST /auth/logout {refresh_token}
        → revoke the family → DELETE devices[<id>] → Phase 5 has nothing to send to
```

## Important Files

| File | What to look at |
| --- | --- |
| `app/domain/handles.py` | normalize, validate, generate; reserved words; ASCII folding |
| `app/services/auth_service.py` | the handle race loop; `_take_over_installation`; `_end_session` |
| `app/repositories/device_repository.py` | `upsert`, `release_push_token`, owner-checked deletes |
| `app/models/device.py` | the four device rules, in the docstring |
| `app/core/db_errors.py` | reading the constraint name from an IntegrityError |
| `app/schemas/common.py` | `UtcDateTime`, `HttpsUrl` |
| `alembic/versions/..._create_users_settings_devices_and_.py` | the downgrade also drops the ENUM types |
| `tests/test_devices.py` | one test per rule |

## Important Classes

| Class | Role | Android analogy |
| --- | --- | --- |
| `AuthService` | register / login / refresh / logout, handle race, session ↔ device | `AuthRepository` + use cases |
| `ProfileService` | `/me/profile` and other people's profiles | `ProfileRepository` |
| `DeviceService` | device registration and removal | a `PushTokenRepository` |
| `DeviceRepository` | upsert, token release, guarded deletes | a DAO with `@Upsert` |
| `ProfileResponse` / `MeResponse` | public vs private view | two DTOs for one entity |
| `Device` | one installation and its push token | a Room entity with a unique key |

## Tests

73 tests, all passing 5 runs in a row; pyflakes clean.

Mutation checks (break the code, a test must fail):

| Broken on purpose | Caught by |
| --- | --- |
| no handle retry (`HANDLE_ATTEMPTS = 1`) | `test_handle_race_retries_instead_of_failing`, `test_parallel_sign_ups_...` |
| token not released from the old installation | `test_a_push_token_moves_to_the_new_installation` |
| login keeps the previous user's device | `test_another_person_logging_in_on_the_same_phone` |
| logout keeps the device | 3 device tests |

**A race test that proved nothing, twice.** `test_parallel_sign_ups_with_the_same_name_all_succeed` fires 5 sign-ups named "Maya Chen" at once. The first version passed **even with the retry removed**: the five never collided. Timing probes found three things spreading them apart:
1. password hashing (~40 ms each, two at a time behind the semaphore);
2. all five came from one IP, so they shared ONE rate-limit counter row, and each waited for the previous one's row lock (the first was done at 17 ms; the others only got past the limiter at 45 ms);
3. a cold connection pool: four of the five had to open a new PostgreSQL connection first (~30 ms each).

A real server has none of these (different IPs, a warm pool). The final test makes hashing instant, turns the limiter off and warms the pool; now it **fails 3/3 runs without the retry** and passes with it. Lesson: a concurrency test must be checked against a broken version, or it may be testing nothing.

## Verified on the Running Server

Uvicorn on port 8006 with the seeded database:
- login as `demo@connecthub.app` with an `X-Installation-ID`; `GET /me` returned the private view;
- `GET /users/by-handle/@Maya_Chen` found `maya_chen` (no email in the response);
- `PUT /me/devices/<id>` registered an Android device with a token;
- a NEW account named "Maya Chen" got the handle `maya_chen577`;
- `POST /auth/logout` → 204; the device row for that installation was gone (0 rows); refreshing the old token → 401.
- Afterwards the test account was deleted and the demo settings restored (the dev database has the 10 seeded people and no devices).

## Interview Notes

- **"How do you make usernames unique under concurrency?"** A UNIQUE index is the only real guard; the pre-check is just for a friendly message. On a violation, either report it (PATCH: 409 `HANDLE_TAKEN`) or retry with another candidate (sign-up), inside a savepoint.
- **"How do you store push tokens?"** One row per app installation (a stable id the app generates), the token as a unique nullable column, owned by one user at a time. Register on login, on token refresh and on app start; delete on logout; remove tokens FCM reports as unregistered (Phase 5).
- **"A user logs out but still gets notifications. Why?"** The server didn't connect the session to the device. Here the refresh-token family stores the installation, so logout deletes that device.
- **"Shared phone: Sara logs out, Omar logs in. What must happen?"** Sara's session on that installation ends, and her device row (and token) is deleted at Omar's login, even if Sara's app never managed to call logout (no network).
- **"Why not return the same user DTO everywhere?"** Different audiences need different fields; separate response classes make leaks like the email impossible by construction.
- **"Why ISO-8601 UTC and not epoch millis or local time?"** Unambiguous, readable in logs, parsed natively on both platforms; the client owns presentation in the user's zone.

## Learning Checklist

- [ ] I can explain why the pre-check for a free handle isn't enough on its own.
- [ ] I know what a SAVEPOINT is and why the retry needs one in PostgreSQL.
- [ ] I can write an `INSERT ... ON CONFLICT DO UPDATE ... RETURNING` and say when it beats "select, then insert or update".
- [ ] I can explain why devices are keyed by installation id, not by push token.
- [ ] I can list every way a session ends and what each does to the device row.
- [ ] I can explain why the parallel sign-up test needed three changes before it tested anything.
- [ ] I know why the theme isn't an account setting but the language is.

## Future Improvements

- `GET /users/by-handle/{handle}/available` for live feedback in Edit Profile.
- Handle history (redirect old handles for a while after a change).
- An "active sessions" screen (list families with their installation; log out another device).
- Email verification and password reset (an email provider; out of scope for now).
- Stale-device pruning (Phase 5, with FCM's own "unregistered" answers).

## Next: Phase 2

The social graph: follow / unfollow (idempotent, with the per-follow 🔔 for new-post notifications), followers / following lists with keyset cursors, stored counters with a race test and a reconcile script, blocks and mutes, and "people you may know".
