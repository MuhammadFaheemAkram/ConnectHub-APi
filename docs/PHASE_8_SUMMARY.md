# Phase 8 Summary: Safety and Production

## Phase Goal

Make ConnectHub safe to open to strangers and ready to run as a real service:
- people can **report** posts, comments, people and chat messages, and **moderators** can act on them;
- **per-account limits** on posting, commenting, messaging, following and reporting stop spam;
- people can **delete their account**, and everyone else's counters stay correct;
- the whole system runs in **Docker Compose** with **two API replicas** behind a load balancer, **Prometheus** metrics, graceful shutdown, and a **mixed load test**.

## What Was Implemented

| Area | Pieces |
| --- | --- |
| Reports | `reports` table (one OPEN report per reporter and target, partial unique index); `POST /reports` for POST / COMMENT / USER / MESSAGE, with the same visibility rules as reading |
| Moderation | `users.is_admin` (`scripts/make_admin.py`); `GET /admin/reports` (queue with a content preview and the open count per target); `POST /admin/reports/{id}/resolve` (DISMISS / REMOVE_CONTENT / SUSPEND_USER, closes every open report about the target); `POST /admin/users/{id}/suspend` and `/reinstate` |
| Account state | `users.disabled_reason` (SUSPENDED / DELETING) on top of Phase 1's `disabled_at`; disabling logs out everywhere (refresh tokens, devices) and disconnects sockets on every replica (`account:disabled`) |
| Login | a suspended account gets **403 ACCOUNT_SUSPENDED** at login, refresh and every request; one being deleted gets 401 (like an unknown account) |
| Content limits | `app/core/content_limits.py`: Redis INCR per minute and per day for post, comment, message, follow and report; fails open; retries (same clientId / clientMessageId) aren't counted; 429 + Retry-After, or `retryAfter` in the socket ack |
| Account deletion | `POST /me/deletion {password}` → 202; `delete_account` job in batches, keeping other people's counters right; `sweep_deletions` cron re-enqueues lost jobs |
| Chat | chats with disabled accounts are hidden, can't receive messages, and no longer count in the unread badge (also fixed for blocked chats) |
| Metrics | `GET /metrics` (token-protected): HTTP by route template, socket connects / events / latency, chat messages by transport, rate-limited actions, reports; live gauges for open sockets, queue depth, activity backlog and lag, pending pushes, fan-out lag, open reports, accounts being deleted. The worker serves push results on its own port |
| Shutdown | measured: SIGTERM → process gone in ~0.2 s; phones see a transport error and reconnect elsewhere; leftover presence is cleared |
| Deployment | `Dockerfile` (one Uvicorn process per container), `docker-compose.yml` (proxy, api ×2, worker, migrate, storage-setup, db, redis, RustFS, Prometheus), `deploy/nginx.conf` (WebSockets, DNS re-resolution, retry on connect errors), `deploy/prometheus.yml` (finds the replicas by DNS) |
| Load test | `scripts/load_mixed.py`: N people with a realistic mix plus chatting pairs, through nginx; `--restart-at` restarts one replica mid-run |
| Tests | 287 (18 new), 3 clean runs, pyflakes clean, 10 sabotage checks |

## Decisions (and why)

- **Suspension reuses `disabled_at`.** Since Phase 1 every query filters out disabled accounts: feeds, search, profiles, comments, notifications, pushes, chat and sockets. One UPDATE makes a person disappear everywhere, and reinstating brings everything back, because nothing was deleted. `disabled_reason` only says what happens next.
- **A moderation decision is about the target, not the report.** Ten reports about one post cost one decision, and all ten close together.
- **You can only report what you can see.** The visibility checks are the same as for reading, so reports can't be used to find hidden posts or people who blocked you.
- **Reported messages are visible to moderators.** The reporter chose to show that message. Only that message is shown, never the rest of the chat.
- **Content limits live in Redis, not PostgreSQL.** Messages are frequent, and a database write per message just to count it is waste. Redis INCR is atomic and shared by all replicas. If Redis fails, the action is allowed: protection, not correctness. There are two windows: the minute stops floods, and the day stops a slow bot.
- **Retries are free.** The limit is checked after the clientId / clientMessageId replay check, so an app resending after a timeout never hits 429.
- **Account deletion runs as a job that fixes counters before cascading.** `DELETE FROM users` alone would cascade correctly but leave thousands of other rows' `like_count`, `comment_count`, `followers_count` and `following_count` wrong, inside one huge transaction. The job undoes her effect on other people's rows in batches of 1,000. Each batch is a short transaction, locking rows in the same order as the request paths, so nothing deadlocks.
- **Deleted accounts' chats are removed for both people.** Simple and complete erasure. Instagram's alternative keeps a tombstone "Instagram user": a possible later change.
- **The password is asked again for deletion.** A stolen token or an unlocked phone isn't enough.
- **One Uvicorn process per container, two containers.** Momentum used `--workers 2` in one container. Two replicas can be restarted one at a time, and Prometheus scrapes each one, so per-process values like "sockets open here" stay meaningful without multiprocess mode.
- **The WebSocket transport only, so no sticky sessions.** Socket.IO's HTTP long-polling needs every request of a session to reach the same server. Our apps use WebSocket only, so nginx can round-robin freely.

### Changed from the plan

- **Storage in Compose is RustFS, not MinIO** (Phase 6's reason: MinIO no longer publishes images).
- **Reports also cover chat messages** (harassment happens in DMs).
- **Content limits in Redis** instead of the PostgreSQL counter table.
- **Login now refuses suspended accounts** (Phase 1 let disabled accounts log in and answered 403 later; the live check showed that's wrong for suspension).
- **No separate "graceful socket shutdown" code was needed.** Uvicorn already closes WebSockets on SIGTERM, and the clients reconnect. Only a presence safety net was added.

## Verified Live

**On the development server (with the worker):** an account posted spam, and demo followed it (following 4 → 5) and reported the post. The queue showed the post's text and 1 open report. SUSPEND_USER answered 403 to the account's token; reinstate worked. The owner then deleted the account (202). The job finished in 0.36 s, and demo's following count was back to **4**. Metrics showed `connecthub_reports_total{target="POST"} 1`, 0 open reports and 0 accounts deleting; `/metrics` without the token returned 401.

The same check found a gap: a suspended account could still **log in** (200), then got 403 everywhere. Login, refresh and every request now share one rule (`refuse_disabled`), with its own test and sabotage check.

**In Docker Compose (Colima, 4 vCPUs, 6 GB):** every service started healthy. Prometheus scraped 3 targets (2 API replicas found by DNS, plus the worker), and nginx returned 404 for `/metrics` from outside.

**Rolling restart** (`--restart-at 12`, 24 people, 3 chatting pairs): one replica stopped in 7.8 s and started again.

| What users would notice | Result |
| --- | --- |
| HTTP errors (5xx) | **0** (nginx sent requests to the other replica) |
| HTTP network errors | **0** |
| Socket reconnects | 4 (the sockets of the stopped replica) |
| Messages resent with the same clientMessageId | 5 |
| Duplicates delivered (dropped by seq in the app) | 4 |
| Messages lost | **0** |

**Graceful shutdown (one process):** SIGTERM took ~0.17 s, and the connected client saw `transport error`. Socket.IO clients reconnect after that, unlike after a server-side `disconnect`. The person's presence was already cleared.

## The Load Test: What Was Measured, and What Couldn't Be

The first sweep ran when the Mac was reasonably quiet:

| People | Requests/s | Feed p50 / p95 | Like p50 | Chat ack p50 / arrival p50 | 5xx | Lost messages |
| --- | --- | --- | --- | --- | --- | --- |
| 50 | 37 | 42 / 624 ms | 65 ms | 70 / 50 ms | 0 | 0 |
| 150 | 59 | 458 / 3,609 ms | 914 ms | 1,105 / 792 ms | 0 | 0 |
| 200 | 61 | 910 / 3,029 ms | 1,521 ms | 1,286 / 899 ms | 0 | 0 |

**Capacity on this VM is about 60 requests/second** with the chat traffic on top (each chat message is three socket events plus a push-fallback job). At saturation the API replicas, PostgreSQL and the worker together used all 4 vCPUs. Past the knee, throughput stays flat and latency grows. Nothing fails: no 5xx, no lost messages.

Later runs could not be trusted. The Mac's load average reached **47–72 on 11 cores** (background macOS services). Redis logged "Event loop cycle off-CPU (starvation)" of up to 0.5 s with involuntary context switches, and even 25 people looked slow. **Real capacity planning needs separate machines** (load generator, API, database) and a quiet host. The script is ready for that: `--base` and `--db-url` point anywhere.

### What the load test found (and fixed)

1. **Socket events died when the pool was exhausted.** SQLAlchemy's pool TimeoutError escaped the event handler, so the phone never got its ack. REST already answered 503 `SERVER_BUSY`. Now the socket ack does too (`{code: "SERVER_BUSY", retryAfter: 2}`), and any other unexpected error answers `SERVER_ERROR` instead of silence. A test covers it.
2. **Connection churn.** `pg_stat_statements` showed asyncpg's type-introspection query 960 times in 36 s, and `pg_stat_database` showed **283 new connections**. With `pool_size=10, max_overflow=10`, every connection above 10 was opened for one request and closed when returned. Each one costs a PostgreSQL process fork plus asyncpg's lookups of our enum types. A fixed pool of 20 cut new connections to ~26, but under overload requests queued behind slow holders (10 s timeouts). The Compose setting is **20 + 10 overflow** for each API replica, and **20 for the worker** (= its 20 concurrent jobs).
3. **Deploying all replicas at once is an outage.** `docker compose up -d api` recreated both replicas together, and nginx logged "api could not be resolved". Restart replicas one at a time, as `--restart-at` does.
4. **Redis timeouts under CPU starvation trigger the fail-open paths.** "Content limit not checked: allowing post" and "Presence lookup failed, treating as offline" (which means a push instead of a socket delivery). Both did what they were designed to do.

### Found later (by RoamReady's Phase 8, which uses the same nginx setup)

5. **Any client could pick its own IP.** nginx APPENDED to the client's `X-Forwarded-For` (`$proxy_add_x_forwarded_for`), and Uvicorn (`--forwarded-allow-ips '*'`) takes the FIRST entry, so `X-Forwarded-For: 1.2.3.4` became the client's IP and every request got a fresh per-IP login limit. Fixed in `deploy/nginx.conf`: `proxy_set_header X-Forwarded-For $remote_addr;` (overwrite). Checked on the Compose stack: 25 failed logins, each with a different spoofed header and a different email, answered 20 × 401 then 429 from #21 on; the old header shape (`10.88.N.1, <nginx>`), sent straight to a replica, got 25 × 401 and no 429.
6. **A rolling restart can leave nginx no live upstream.** A replica that refuses a connection is skipped for `fail_timeout`, 10 s by default; RoamReady's restarted replica was healthy after ~6 s but still skipped, and restarting the second one gave 753 × 502 "no live upstreams". Fixed: `max_fails=1 fail_timeout=3s` on the upstream server (not re-measured here).

## Backend Concepts Demonstrated

1. **Trust and safety basics:** reports with deduplication, a moderation queue, target-level decisions, suspension vs deletion, reinstatement.
2. **Soft state switches:** one indexed column (`disabled_at`) that every query respects, so moderation is instant and reversible.
3. **Per-account rate limiting** with Redis fixed windows, two time scales, idempotent retries, and fail-open.
4. **Erasure with integrity:** undo the account's effect on other rows (counters, notification groups, reports), then cascade; batches with short transactions and consistent lock order; an idempotent job plus a sweeper.
5. **Horizontal scaling of HTTP and WebSockets:** stateless replicas, a load balancer with DNS re-resolution, Redis for cross-replica rooms, no sticky sessions with the WebSocket transport.
6. **Observability:** route-template labels, per-replica gauges, live backlog gauges, a protected endpoint, worker metrics, `pg_stat_statements`, py-spy on a running container.
7. **Load testing honestly:** find the knee; separate server limits from client and host limits; drain background work between runs.
8. **Connection pools:** overflow churn, pool sizing vs concurrency, the connection budget.

## Important Files

| File | What to look at |
| --- | --- |
| `app/services/report_service.py` | visibility-checked reporting; the queue in a fixed number of queries; `resolve` closes the whole target |
| `app/services/account_service.py` | `disable` / `refuse_disabled`; deletion request; suspend / reinstate |
| `app/jobs/account_jobs.py` | the 9 deletion steps, lock order, batches, the sweeper |
| `app/core/content_limits.py` | INCR + EXPIRE NX, two windows, fail-open |
| `app/core/metrics.py`, `app/api/routes/health.py` | what is measured, and the live gauges |
| `app/realtime/emitter.py` | `disconnect_user` across replicas |
| `docker-compose.yml`, `Dockerfile`, `deploy/` | the production-like stack and the reasons behind each setting |
| `scripts/load_mixed.py` | the mix, chat timing, resends, the rolling restart |
| `tests/test_safety.py` | 18 tests, including the full deletion scenario checked with `find_drift` |

## Tests

287 tests. Sabotage checks (each break made a test fail):

| Broken on purpose | Caught by |
| --- | --- |
| deletion doesn't fix other people's like counts | `test_deleting_an_account_leaves_everyone_elses_counters_right` |
| deletion also subtracts soft-deleted comments | the same test (`find_drift`) |
| deletion leaves notification groups alone | the same test (actor counts) |
| deletion job without the DELETING check | `test_the_job_never_touches_an_account_that_isnt_being_deleted` |
| resolving closes only one report | `test_removing_content_closes_every_report_about_it` |
| reporting without the visibility check | `test_you_can_only_report_what_you_can_see_and_not_your_own` |
| limit counted before the replay check | `test_posting_is_limited_per_minute_and_retries_are_free` |
| unread chats count hidden chats | `test_suspension_hides_everything_and_reinstating_brings_it_back` |
| metrics labelled with the real path | `test_metrics_use_route_templates_and_can_be_protected` |
| login doesn't refuse disabled accounts | `test_a_suspended_account_cant_log_in_and_a_deleted_one_looks_unknown` |

## For the Apps (Android 8A/8B, iOS 8A/8B)

- **New error codes:** `ACCOUNT_SUSPENDED` (403, at login or any time: show the message and go to login), `RATE_LIMITED` (429 + `Retry-After`; in socket acks `error.retryAfter`), `SERVER_BUSY` (503, or in an ack: keep the message in the outbox and resend later).
- **Socket event `account:disabled` {reason}:** log out. The server disconnects right after, and Socket.IO won't reconnect by itself after a server disconnect.
- **Report:** a "Report" item on posts, comments, profiles and received messages, with the reasons list. After reporting, offer **Block**.
- **Delete account:** Settings → Delete account → password → `POST /me/deletion` → 202 → clear local data and go to the start screen.

## Interview Notes

- **"How would you design content moderation for a social app?"** Reports with deduplication and visibility checks, a queue ordered by age with report counts as a priority signal, decisions per target, reversible suspension through a status column every query respects, an audit trail (who resolved, when, a note), and rate limits so reporting itself can't be abused.
- **"How do you delete a user's data without corrupting the rest?"** Undo their effect on shared rows first (denormalized counters, aggregates), in batches with short transactions and a consistent lock order, then cascade. Make the job idempotent with a sweeper. Remember data outside the database, such as object storage, caches and search indexes.
- **"How do you scale WebSockets behind a load balancer?"** Stateless replicas, a pub/sub backplane (Redis) for rooms, WebSocket-only transport (or sticky sessions for long-polling), long proxy read timeouts, a heartbeat shorter than every idle timeout on the path, and clients that reconnect with backoff and resend idempotently.
- **"Your service is slow under load: where do you start?"** Find the saturated resource (CPU per container, pool waits, `pg_stat_statements`, a profiler on a live process), separate it from the client and the host, and fix one thing at a time while draining background work between runs.

## Learning Checklist

- [ ] I can explain why suspension is a column and deletion is a job.
- [ ] I can list what the deletion job must fix before the cascade, and why.
- [ ] I can explain the two rate-limit windows, why Redis, and why fail-open.
- [ ] I can explain why the limit check comes after the replay check.
- [ ] I can explain why WebSocket-only needs no sticky sessions.
- [ ] I can explain pool overflow churn and how it showed up in `pg_stat_statements`.
- [ ] I can explain what users notice during a rolling restart, and why nothing is lost.

## Future Improvements

- An admin web screen (the API is ready; today it's Swagger).
- Auto-hiding content after N distinct reports, pending review.
- A grace period for account deletion (30 days, cancel by logging in), and a data export before deleting.
- Tombstone accounts so the other person keeps a deleted user's chat.
- Grafana dashboards and alert rules (worker lag, push failure rate, p95 per route).
- PgBouncer in front of PostgreSQL once there are more replicas than connections.
- Load testing on separate machines for real capacity numbers.

## Next: the Apps

The backend is complete. Next, step 9 of the roadmap is **Android 8A** on `feature/api-binding`: Retrofit/OkHttp/kotlinx.serialization, auth ported from Momentum, feeds, posts, profiles and search on the server. Then **Android 8B**: FCM (with `google-services.json` from Downloads), notifications, Socket.IO chat, image uploads and settings. Then iOS 8A/8B.
