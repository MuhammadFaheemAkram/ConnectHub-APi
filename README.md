# ConnectHub API

Backend for the **ConnectHub** social apps:
- Android: `~/AndroidStudioProjects/ConnectHub`
- iOS: `~/BitFuse/iOS/ConnectHub`

This is the fifth backend in the learning path:
- **Movie Explorer:** first FastAPI app.
- **SpendWise:** sync FastAPI.
- **Evently:** async FastAPI: the event loop, races on shared rows, idempotency keys, an outbox, SSE.
- **Momentum:** offline-first two-way sync, calendars, analytics at scale, Redis + arq, Docker.
- **ConnectHub:** a social network. Many people read each other's data, so this one is about per-viewer data, a follow graph, feeds at scale, hot counters, **real push notifications (Firebase)**, **real-time chat (Socket.IO)** and media uploads.

## Status

| Phase | | |
| --- | --- | --- |
| 1 | Foundation, auth, profiles with unique **@handles**, settings, **devices and push tokens** (the session ↔ device link) | ✅ Done ([summary](docs/PHASE_1_SUMMARY.md)) |
| 2 | The social graph: follow (+ 🔔), blocks, mutes, suggestions; **stored counters** (lost updates, **lock ordering** against deadlocks, a reconciler), **keyset cursors**, per-viewer flags without N+1 | ✅ Done ([summary](docs/PHASE_2_SUMMARY.md)) |
| 3 | Posts (soft delete, **client ids** against double posts, @mentions, #hashtags), likes, bookmarks, comments; **everyone + following feeds** in 4 queries per page; blocks and mutes hide content | ✅ Done ([summary](docs/PHASE_3_SUMMARY.md)) |
| 4 | The feed at scale, **measured on 50,000 users / 2M posts**: fan-out on read vs write vs hybrid (all built, equivalence-tested); **adaptive fan-out on read** kept; timelines + arq jobs available; the generic-plan flip; hot-row like counters; "N new posts" | ✅ Done ([summary](docs/PHASE_4_SUMMARY.md)) |
| 5 | Notifications: an **activity outbox**, grouped Activity ("Maya and 12 others"), **FCM push** (firebase-admin) with coalescing, retries and dead-token cleanup; search: **KNN trigram** people, full-text posts (statistics fix: 3.6 s → 2.5 ms), hashtags from a **materialized view** | ✅ Done ([summary](docs/PHASE_5_SUMMARY.md)) |
| 6 | Media uploads: **presigned POST** straight to S3-compatible storage (**RustFS**; MinIO no longer publishes images), size/type enforced by the storage, a worker that **decodes, rotates, strips EXIF/GPS** and makes variants, attach to posts and avatars, cleanup | ✅ Done ([summary](docs/PHASE_6_SUMMARY.md)) |
| 7 | Real-time chat with **Socket.IO**: per-chat **sequence under a row lock**, `clientMessageId` exactly-once, **presence** in Redis, socket when online and **FCM when not** (plus a push if the phone doesn't confirm in 5 s), receipts, typing, mute; **two processes over Redis**; 2,000 sockets load-tested | ✅ Done ([summary](docs/PHASE_7_SUMMARY.md)) |
| 8 | Safety and production: **reports** + moderation queue (suspend / reinstate), per-account **content limits** in Redis, **account deletion** that keeps everyone's counters right, **Prometheus**, **Docker Compose** with 2 API replicas behind nginx; mixed load test + rolling restart (0 errors, 0 lost messages) | ✅ Done, in review ([summary](docs/PHASE_8_SUMMARY.md)) |
| 9–12 | Android 8A/8B, then iOS 8A/8B, on each app's `feature/api-binding` branch | Planned |

The full plan, with the reasons for each decision: [docs/ROADMAP.md](docs/ROADMAP.md).
Concepts explained: [docs/LEARNING_NOTES.md](docs/LEARNING_NOTES.md).

## Tech Stack

The same as Momentum: FastAPI (`async def`), SQLAlchemy 2 `AsyncSession` + asyncpg, async Alembic, Pydantic v2 (camelCase JSON), pytest + pytest-asyncio + `httpx.AsyncClient`, Argon2id, JWT + rotating refresh tokens. Python 3.15, PostgreSQL 18 (Postgres.app). Port **8006**.

Phase 4 added Redis + arq, Phase 5 firebase-admin, Phase 6 boto3 + Pillow (and RustFS in Docker), Phase 7 python-socketio, Phase 8 prometheus-client (+ Docker Compose, nginx, Prometheus).

## Project Structure

```text
connecthub-api/
├── app/
│   ├── main.py                 ← `api` (FastAPI: error handlers, middleware, routers) wrapped by `app` (Socket.IO at /socket.io)
│   ├── core/
│   │   ├── config.py           ← settings from .env
│   │   ├── database.py         ← async engine + sessions (UTC)
│   │   ├── clock.py            ← THE clock: every "now" comes from here (tests freeze it)
│   │   ├── security.py         ← Argon2 (off the event loop), JWTs, refresh tokens
│   │   ├── rate_limit.py       ← per-minute counters in PostgreSQL (login, register)
│   │   ├── db_errors.py        ← which UNIQUE rule did a write break? (email vs handle)
│   │   ├── cursor.py           ← keyset cursors: opaque (created_at, id) page keys (Phase 2)
│   │   ├── redis.py, queue.py  ← Redis client and best-effort enqueue (Phase 4)
│   │   ├── push.py             ← FCM / log senders, what each FCM answer means (Phase 5)
│   │   ├── storage.py          ← S3 storage: presigned POST, public URLs (Phase 6)
│   │   ├── content_limits.py   ← per-account limits in Redis: minute + day, fail-open (Phase 8)
│   │   ├── metrics.py          ← Prometheus counters, histograms, live gauges (Phase 8)
│   │   └── exceptions.py, logging.py, middleware.py   ← one error shape, request ids
│   ├── realtime/               ← Phase 7: server.py (Socket.IO events), presence.py, emitter.py, delivery.py
│   ├── domain/
│   │   ├── handles.py          ← @handle rules: normalize, validate, generate (pure functions)
│   │   ├── text_entities.py    ← @mentions and #hashtags in text (Phase 3)
│   │   ├── push_texts.py       ← push texts in en/es/fr/de (Phase 5)
│   │   └── images.py           ← validate, rotate, strip EXIF, resize (Phase 6)
│   ├── models/                 ← users (+ counters), refresh_tokens (+ installation_id), user_settings, devices, graph (follows, blocks, mutes), post (posts + fanout_status, likes, bookmarks, comments, mentions, hashtags), timeline (Phase 4), notification (activities, notifications, actors) + hashtag_stats view (Phase 5), media (Phase 6), chat (conversations, members, messages; Phase 7), report (Phase 8), rate_limit_counters
│   ├── schemas/                ← JSON shapes; MeResponse (with email) vs ProfileResponse (without)
│   ├── repositories/           ← queries; devices use INSERT ... ON CONFLICT DO UPDATE; graph_repository.py = locks, counters, pages, flags, suggestions; post_repository.py = feeds, batched flags and mentions; feed_repository.py = per-author LATERAL, hybrid timelines (Phase 4)
│   ├── services/               ← auth (handle race, session ↔ device), profiles (visible_user: the block rule), graph, posts, comments, activity_log, notifications, search, media, chat, reports + moderation, accounts (suspend, delete), counter_check, settings, devices
│   ├── jobs/                   ← worker.py (arq); feed_jobs.py (Phase 4); notification_jobs.py (Phase 5); media_jobs.py (Phase 6); chat_jobs.py (Phase 7); account_jobs.py (Phase 8: deletion)
│   └── api/
│       ├── deps.py             ← current user, X-Installation-ID, services
│       └── routes/             ← auth, me (+ blocks, mutes, suggestions, bookmarks), users (+ follow, lists, posts, block, mute), posts (+ likes, bookmarks, comments), feed (+ hashtags), notifications, search, media, conversations, reports, admin, settings, health (+ /metrics)
├── alembic/                    ← migrations (async template)
├── scripts/
│   ├── seed_demo_data.py       ← the people from both apps' fake data + a follow graph + their posts
│   ├── demo_content.py         ← the seeded posts, comments, likes, bookmarks (Phase 3)
│   ├── reconcile_counters.py   ← stored counters vs real rows [--fix] (followers, following, posts, likes, comments)
│   ├── seed_scale.py           ← 50,000 users / 2M posts on the bench DB, with COPY (Phase 4)
│   ├── benchmark_feed.py, benchmark_feed_crossover.py, benchmark_likes.py   ← Phase 4's measurements
│   ├── benchmark_search.py     ← Phase 5's search measurements
│   ├── check_fcm.py            ← Firebase credentials dry run / one real test push
│   ├── setup_storage.py        ← the media bucket and its policy (+ the RustFS Docker command)
│   ├── chat_bot.py             ← a seeded person who answers chats (one-phone demos) (Phase 7)
│   ├── check_cluster.py        ← chat between two server processes over Redis (Phase 7)
│   ├── load_sockets.py         ← N open sockets, message latency, server memory (Phase 7)
│   ├── load_mixed.py           ← the mixed load test against Docker Compose (+ a rolling restart) (Phase 8)
│   └── make_admin.py           ← grant / revoke moderator rights (Phase 8)
├── tests/                      ← 287 tests (chat ones use real Socket.IO clients)
├── Dockerfile, docker-compose.yml, deploy/   ← the production-like stack (Phase 8)
├── deploy/ec2/                  ← AWS EC2: setup_server.sh, deploy.sh, run.sh, systemd units (API + worker), Nginx files, secrets template
└── docs/                       ← ROADMAP, PHASE_N_SUMMARY, LEARNING_NOTES, DEPLOY_EC2
```

## Setup

PostgreSQL (Postgres.app) must be running: `open -a Postgres`.

```bash
cd ~/BitFuse/Python/connecthub-api
python3.15 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
```

The database role `connecthub_api_user` owns `connecthub_db` (development) and `connecthub_test_db` (tests); the credentials are in `.env` (never committed). Then:

```bash
alembic upgrade head
python -m scripts.seed_demo_data
fastapi dev app/main.py --port 8006
```

Phase 8 adds three `.env` values: `POSTGRES_PASSWORD` (the Docker Compose database), `METRICS_TOKEN` (`GET /metrics` then needs `Authorization: Bearer <token>`; Prometheus in Compose sends it), and optionally `COMPOSE_PUSH_PROVIDER=fcm` for real pushes from the Compose worker.

Swagger: http://127.0.0.1:8006/docs. Log in with `demo@connecthub.app` (or any seeded email: maya, omar, nadia, alex, ada, grace, alan, katherine, linus `@connecthub.app`) and the `DEMO_USER_PASSWORD` from `.env`.

## Common Commands

```bash
python -m pytest -q                          # all tests (needs Postgres)
python -m scripts.reconcile_counters [--fix] # stored counters vs the rows they count

# Redis (brew services run redis) and the WORKER. From Phase 5 on it must run
# next to the API: it turns activities into notifications and sends the pushes.
arq app.jobs.worker.WorkerSettings

# Phase 5: Firebase. PUSH_PROVIDER=log (default) only logs pushes. For real ones:
# PUSH_PROVIDER=fcm + FIREBASE_CREDENTIALS_FILE=secrets/firebase-service-account.json
python -m scripts.check_fcm                  # dry run: are the credentials accepted?
python -m scripts.check_fcm --token <token>  # one real push to a device
python -m scripts.benchmark_search           # search timings on the bench DB

# Phase 6: object storage (RustFS in Docker on Colima; the command is in scripts/setup_storage.py)
colima start --cpu 4 --memory 6              # then: docker start connecthub-storage
python -m scripts.setup_storage              # bucket + policy (once; safe to repeat)
# Console: http://localhost:9001 (S3_ACCESS_KEY / S3_SECRET_KEY from .env)

# Phase 7: chat. The API serves Socket.IO at /socket.io on the same port.
python -m scripts.chat_bot                   # maya answers your messages (--email to pick someone)
# two processes: uvicorn app.main:app --port 8006 & uvicorn app.main:app --port 8007 &
python -m scripts.check_cluster              # demo on 8006 <-> maya on 8007, through Redis
ulimit -n 10240; python -m scripts.load_sockets --sockets 2000 --messages 30

# Phase 8: moderation and the production-like stack
python -m scripts.make_admin demo@connecthub.app   # then /admin/* in Swagger (--revoke to undo)
docker compose up --build -d                 # proxy :8086, Prometheus :9090, RustFS :9010, db 127.0.0.1:5442
docker compose ps                            # everything healthy?
# the mixed load test (DB = the Compose database, POSTGRES_PASSWORD from .env):
python -m scripts.load_mixed --db-url postgresql+asyncpg://connecthub_api_user:<POSTGRES_PASSWORD>@127.0.0.1:5442/connecthub_db --users 50 --duration 30 [--restart-at 12]
docker compose down                          # stop (data stays in the volumes)

# Phase 4: the scale benchmarks (BENCH_DATABASE_URL in .env; CHECKPOINT needs
# GRANT pg_checkpoint TO connecthub_api_user, run once as a superuser)
python -m scripts.seed_scale                 # 50,000 users, 2M posts (~2 min)
python -m scripts.benchmark_feed             # read vs hybrid vs push (~10 min)
python -m scripts.benchmark_feed_crossover   # global vs per-author by following count
python -m scripts.benchmark_likes            # 1,000 likes on one post, 5 counter designs
python -m pyflakes app tests scripts alembic # unused imports, undefined names
alembic revision --autogenerate -m "..."     # a new migration after changing models
alembic upgrade head                         # apply migrations
alembic downgrade -1                         # undo the last one
```

## Deployment (AWS EC2)

Runs on the same EC2 instance as SpendWise and the other APIs: one Nginx site with HTTPS, one path per API. This API lives at **`https://<domain>/connecthub/`** (chat: Socket.IO path `/connecthub/socket.io/`), as the `connecthub-api` systemd service on `127.0.0.1:8006`, with the arq worker as `connecthub-worker`, the server's own Redis and an S3 bucket for photos. One-time setup is `deploy/ec2/setup_server.sh`; after that every deploy is one command from your Mac:

```bash
ssh spendwise-ec2 'sudo bash /opt/connecthub/connecthub-api/deploy/ec2/deploy.sh'
```

Steps, the S3 bucket, the Neon URL change for asyncpg, and what the apps change for chat: **[docs/DEPLOY_EC2.md](docs/DEPLOY_EC2.md)**.

## How a Request Flows

```text
POST /api/v1/auth/login   (X-Installation-ID: 31c4...)
  middleware          → request id, timing, one log line
  route (auth.py)     → reads the form + the installation header
  AuthService.login   → rate limits (committed first) → find user → verify password (thread)
                      → end any other session on this installation
                      → delete that installation's device row if it was SOMEONE ELSE's
                      → issue tokens (the session remembers the installation)
  response            → {access_token, refresh_token, ...}

POST /api/v1/auth/logout {refresh_token}
  AuthService.logout  → revoke the session's family → delete its device row → no more pushes
```

The Android analogy is the same as before: routes ≈ Retrofit interface, services ≈ UseCases, repositories ≈ DAOs, `deps.py` ≈ Hilt modules.

## Design Decisions (Phase 1)

| Decision | Why |
| --- | --- |
| Handles stored **lower-case only**, plain `UNIQUE` | "@Maya_Chen" and "@maya_chen" are one person; normalizing on input makes a case-insensitive index unnecessary |
| Handle generated at sign-up | Sign-up stays name + email + password, as both apps have it; changeable later |
| A retry when two sign-ups race for one handle | The UNIQUE index is the real guard; the loser picks again inside a SAVEPOINT instead of failing |
| `MeResponse` vs `ProfileResponse` | The email can't leak through a public profile: the field doesn't exist there |
| Devices keyed by **installation id**, not push token | Tokens rotate; the installation is stable, so a new token updates the same row |
| Sessions remember their installation | Logout (and a reused refresh token) deletes that device, so a logged-out phone never gets pushes |
| One session per installation | Someone else logging in on the same phone ends the previous person's session and removes their device |
| Dates as ISO-8601 UTC with `Z` | Each phone formats them in its own time zone |
| Theme not in `/settings` | It's per device; language and push preferences are per account |

## Reading Order for Phase 8

1. `app/services/account_service.py`: one switch (`disabled_at`) for suspension and deletion; `refuse_disabled`.
2. `app/services/report_service.py` and `app/api/routes/admin.py`.
3. `app/jobs/account_jobs.py`: deleting without breaking other people's counters.
4. `app/core/content_limits.py`, then `app/core/metrics.py` and `/metrics` in `app/api/routes/health.py`.
5. `Dockerfile`, `docker-compose.yml`, `deploy/nginx.conf`, `deploy/prometheus.yml`.
6. `tests/test_safety.py`, `scripts/load_mixed.py`, `docs/PHASE_8_SUMMARY.md`.

## Reading Order for Phase 7

1. `app/schemas/chat.py`: every socket event (docstring), then `app/api/routes/conversations.py` (catch-up).
2. `app/services/chat_service.py`: `send` (lock, seq, savepoint) and `_move` (positions).
3. `app/realtime/server.py`, `presence.py`, `delivery.py`, `emitter.py`.
4. `app/jobs/chat_jobs.py`: when not to push.
5. `tests/test_chat.py` and `scripts/chat_bot.py` (a reference client).
6. `docs/PHASE_7_SUMMARY.md`.

## Reading Order for Phase 6

1. `app/schemas/media.py`: the whole upload flow from the phone's side (docstring).
2. `app/core/storage.py`: presigned POST, the two areas of the bucket.
3. `app/domain/images.py` and `tests/test_media.py` (GPS, orientation, refusals).
4. `app/services/media_service.py` and `app/jobs/media_jobs.py`.
5. `docs/PHASE_6_SUMMARY.md`.

## Reading Order for Phase 5

1. `app/models/notification.py`: the outbox, the inbox, grouping, push states.
2. `app/services/activity_log.py` and where it's called (follow, like, comment, post).
3. `app/jobs/notification_jobs.py`: `process_activity` → `_recipients` → `_join_group`; `push_notifications`.
4. `app/core/push.py`: `classify`.
5. `tests/test_notifications.py`: coalescing, dead tokens, retries.
6. `app/services/search_service.py` and `docs/PHASE_5_SUMMARY.md` (the search measurements).

## Reading Order for Phase 4

1. `docs/PHASE_4_SUMMARY.md` first: the decision and the numbers.
2. `app/repositories/feed_repository.py`: `pulled_posts` (LATERAL), `read_ids_page`, `my_authors` (the OR lesson), `following_ids_page`, `force_custom_plan`.
3. `app/services/post_service.py::feed`: the adaptive switch.
4. `app/models/timeline.py` and `app/jobs/feed_jobs.py`: the hybrid's write side.
5. `tests/test_feed_equivalence.py`: random worlds, three strategies, one reference.
6. `scripts/seed_scale.py`, then the three benchmark scripts.

## Reading Order for Phase 3

1. `app/models/post.py`: soft delete, client ids, partial indexes (docstring).
2. `app/domain/text_entities.py` and `tests/test_text_entities.py`.
3. `app/repositories/post_repository.py`: who may see a post; the feed query; the batched extras.
4. `app/services/post_service.py`: `build_responses`, `create`, `_lock_alive`.
5. `app/services/comment_service.py`: delete rules.
6. `tests/test_feed.py::test_feed_pages_cost_the_same_number_of_queries`.
7. `tests/test_likes.py::test_like_racing_a_delete_is_refused` and `tests/test_posts.py::test_parallel_retries_still_make_one_post`.
8. `docs/PHASE_3_SUMMARY.md`.

## Reading Order for Phase 2

1. `app/core/cursor.py`: why keyset pagination, in its docstring.
2. `app/repositories/graph_repository.py`: the three ideas at the top (lock order, SQL arithmetic, one flags query).
3. `app/services/graph_service.py`: the five-step write; what a block does.
4. `tests/test_follows.py`: the 100-follow hot row and the forced deadlock.
5. `tests/test_blocks.py::test_follow_racing_a_block_never_survives_it`.
6. `tests/test_follow_lists.py`: paging while the list changes; the N+1 counter.
7. `app/services/counter_check.py` and `scripts/reconcile_counters.py`.
8. `docs/PHASE_2_SUMMARY.md`.

## Reading Order for Phase 1

1. `app/domain/handles.py` and `tests/test_handles.py`: the rules as plain functions.
2. `app/models/user.py`, `app/models/device.py`: the tables and the four device rules.
3. `app/services/auth_service.py`: the handle race (SAVEPOINT + retry) and the session ↔ device link.
4. `app/repositories/device_repository.py`: `INSERT ... ON CONFLICT DO UPDATE ... RETURNING`.
5. `tests/test_devices.py`: every device rule, one test each.
6. `tests/test_auth.py::test_parallel_sign_ups_with_the_same_name_all_succeed`: why the first two versions of a race test proved nothing.
7. `docs/PHASE_1_SUMMARY.md`.

## Exercises

1. Add `GET /users/by-handle/{handle}/available` that answers `{available: true|false, reason}` for the Edit Profile screen. Which rules from `handles.py` does it reuse?
2. A user changed their handle; old links to `@old_name` now 404. Sketch a `handle_history` table that redirects for 30 days. What happens if someone else claims the old handle?
3. "Log out my other devices": add `DELETE /me/devices/{installationId}/session` that ends the session on another installation AND removes its device. Which repository methods already do each half?
