# ConnectHub API Roadmap

Backend for the **ConnectHub** social app:
- Android: `~/AndroidStudioProjects/ConnectHub` (MVVM, branch `master`)
- iOS: `~/BitFuse/iOS/ConnectHub` (SwiftUI, branch `main`)

Built phase by phase like SpendWise, Evently and Momentum. Each phase ends with:
- passing tests;
- a `docs/PHASE_N_SUMMARY.md`;
- an updated README and LEARNING_NOTES;
- a review, then a commit.

After the backend come the **Android** integration and then the **iOS** integration, on each app's `feature/api-binding` branch.

**Status:**
- Plan approved on 2026-12-01, with the user's feedback folded in:
  - only the MVVM Android app and the main iOS app (the MVI and TCA editions are out of scope);
  - **real push notifications with Firebase Cloud Messaging (FCM)**, with production-grade device-token handling (several devices per user, removed at logout);
  - **chat over Socket.IO** (WebSockets), with push only for users who aren't connected;
  - the usual notifications of a social network (follows, likes, comments, mentions, new posts from people you follow, messages);
  - **practical, production-style choices everywhere**: where something can be simpler or better for real users, do it (the follow button was the first example).
- **Phase 1 done** ([summary](PHASE_1_SUMMARY.md)). Changed from this plan: handles are stored lower-case with a plain `UNIQUE` (no `lower()` index needed); counters move to Phase 2 with the graph; `GET /me` instead of `/auth/me`; one session per installation; a sign-up rate limit; passwords of 8+ characters.
- **Phase 2 done** ([summary](PHASE_2_SUMMARY.md)). Changed from this plan: no `PATCH /users/{id}/follow` (a `PUT` with `{notifyPosts}` on an existing follow sets the 🔔); follow/unfollow return the updated profile; suggestions carry `mutualCount` and `followedBy`. Measured: lost updates (35 of 100 without protection), a reproduced deadlock fixed by lock order, keyset vs OFFSET on 50,000 rows (0.06 ms vs 22.5 ms).
- **Phase 3 done** ([summary](PHASE_3_SUMMARY.md)). Additions to this plan: a `clientId` on posts and comments (no double posts on retries), the following feed built at read time already (Phase 4 measures it), `GET /hashtags/{tag}/posts`, `canDelete` on comments. Hashtags aren't returned in the post response (the apps style `#tags` from the text); mentions are, resolved to user ids.
- **Phase 4 done** ([summary](PHASE_4_SUMMARY.md)). Measured on 50,000 users / 2M posts: **fan-out on read won** at this scale, made ADAPTIVE (a per-author LATERAL for readers following < 150 accounts, the global query for the rest: each shape is catastrophic where the other is fast). The hybrid (timelines filled by arq jobs, celebrities pulled) is built, equivalence-tested and switchable (`FEED_STRATEGY=hybrid`); push-to-everyone would need ~120 GB. Found on the way: a generic-plan flip (18 → 150-290 ms) and an `OR` that scanned all users. Hot row: the stored like counter handles 2,300-3,300 likes/s on one post; sharded counters (~17,000/s) are the next step if ever needed. Changes for later phases: the worker is only needed for the hybrid until Phase 5 (notifications) arrives.
- **Phase 5 done** ([summary](PHASE_5_SUMMARY.md)). Notifications through an activity outbox, grouped while unread, pushed via **firebase-admin** (`PUSH_PROVIDER=log` until the Firebase files arrive) with coalescing, expiry, retries and dead-token cleanup. Changed from this plan: search is three endpoints (`/search/people|posts|hashtags`), no `push_attempts` table (the state lives on the notification), the notification kinds don't include `message` yet (Phase 7). Measured on the bench DB: people search with KNN candidates (270 → 9 ms), a statistics target fixing a 3.6 s post search (→ 2.5 ms), hashtags from a materialized view (107 → 0.3 ms). Real FCM delivery is checked when the Firebase files and the Android app (8B) are ready. (Update: the Firebase project `connecthub-ecaf1` and its server key were provided; the credentials are verified by `scripts/check_fcm.py`.)
- **Phase 6 done** ([summary](PHASE_6_SUMMARY.md)). Changed from this plan: **RustFS instead of MinIO** (MinIO no longer publishes community images; RustFS is S3-compatible and maintained, and the code is storage-neutral), **presigned POST instead of PUT** (the storage enforces the announced size and type, and the host isn't signed, which helps the emulator), the size limit is the declared size (found by the live check). Images are re-encoded JPEG variants without EXIF; HEIC is converted on the phone.
- **Phase 7 done** ([summary](PHASE_7_SUMMARY.md)). Socket.IO chat with per-conversation numbering under a row lock, `clientMessageId` exactly-once, presence in Redis, socket delivery with a confirmed-delivery push fallback (offline: push now; online: push after 5 s unless the phone confirmed), receipts, typing, mute, catch-up by `afterSeq`, and the live Activity badge. Changed from this plan: **no `chat:focus` / `chat:blur`** (the app decides banners and sends `read {seq}`), **no `installationId` in the socket auth**, receipts are positions (`message:delivered` + `read`), and a REST send exists as a fallback. Verified with two real server processes over Redis, a chat bot, the worker's push fallback, and 2,000 sockets in one process (0 missing, last socket p95 122 ms).
- **Phase 8 done**, in review ([summary](PHASE_8_SUMMARY.md)). Reports (posts, comments, people, **and chat messages**) with a moderation queue, decisions per target, reversible suspension through `disabled_at` + `disabled_reason`; per-account content limits **in Redis** (minute + day, fail-open, retries free); account deletion as a batched job that fixes everyone else's counters; Prometheus metrics; Docker Compose with **two single-process API replicas** behind nginx, the worker, PostgreSQL, Redis, **RustFS** and Prometheus. Changed from this plan: RustFS instead of MinIO, Redis instead of PostgreSQL for the content limits, login now refuses suspended accounts (`ACCOUNT_SUSPENDED`), no extra socket-shutdown code (Uvicorn closes WebSockets and the clients reconnect). The mixed load test found and fixed the socket ack on pool exhaustion (`SERVER_BUSY`) and pool overflow churn. Capacity on the 4-vCPU Colima VM is about 60 req/s with chat; a rolling restart lost nothing.

---

## Why ConnectHub, and What It Teaches

The 5th backend. The goal is still **backend expertise**; AI waits for NoteMind.

| Project | What it taught |
| --- | --- |
| SpendWise (sync) | Auth and refresh tokens; data owned by one user; money; SQL aggregation; a scheduler; production basics |
| Evently (async) | The event loop; races on shared rows; idempotency keys; outbox + worker; rate limits; SSE + LISTEN/NOTIFY |
| Momentum (async) | Offline two-way sync; calendars; analytics at scale; Redis, arq; ETag/If-Match; Docker on Colima; Prometheus |
| **ConnectHub** (async) | **Many users looking at each other's data**: a social graph, feeds, hot counters, real-time chat, real push, media |

Every earlier backend served data that mostly belongs to ONE user. In a social app every row is read by many people, and every reader sees it differently. That is new territory:

1. **Per-viewer data.** The same post shows `isLiked`, `isBookmarked`, `isMine` and the author's `isFollowing` differently for every viewer. Computing that for 20 posts without 60 extra queries (the N+1 problem) is the everyday skill of social backends.
2. **Feed architecture.** The most famous system-design question:
   - **fan-out on read**: build the "following" feed at read time with one query;
   - **fan-out on write**: copy each new post into every follower's timeline when it is posted;
   - **hybrid**: fan out for normal users, read celebrities' posts at read time.
   We seed a realistic graph (a power law: a few accounts with tens of thousands of followers) and **measure all three**.
3. **Hot rows.** A viral post gets thousands of likes per minute. `UPDATE posts SET like_count = like_count + 1` makes every liker wait for one row lock. Measured against a separate counter table, sharded counters and Redis counters flushed by a job.
4. **Real push notifications (FCM).** The earlier projects only had a fake push provider. Here:
   - **device registration**: one row per app installation, several per user, re-registered when the token rotates;
   - a token belongs to **one user at a time** (log out, log in as someone else on the same phone);
   - **logout removes the device's token**; tokens FCM reports as dead are deleted; stale ones are pruned;
   - per-type preferences (likes, comments, follows, mentions, new posts, messages);
   - sending from the worker, in batches (one celebrity post → thousands of followers), with retries.
5. **Real-time chat over Socket.IO.** Evently pushed one-way (SSE) from one process. Chat is two-way and must work across several server processes:
   - a Socket.IO server (`python-socketio`, WebSocket transport) with token authentication;
   - **presence**: the server knows which users have a connected app;
   - fan-out between processes with Redis (`AsyncRedisManager`);
   - per-conversation **sequence numbers** (ordering) and **client message ids** (a retried send is never doubled);
   - **acks**: a message counts as delivered only when the phone acknowledges it; otherwise a push goes out;
   - catch-up after a reconnect ("give me everything after seq 41"); typing indicators (never stored); read receipts; unread counts.
6. **Media uploads.** Real image uploads to S3-compatible object storage (**MinIO**):
   - **presigned URLs**: the phone uploads straight to storage, not through the API;
   - validation (real image type from the file's bytes, size, dimensions);
   - a job that makes resized variants and **strips EXIF** (photos carry GPS coordinates);
   - cleanup of uploads that were never attached.
7. **Notifications done the social way.** "Maya and 12 others liked your post" (grouping), mentions parsed from `@handle` in text, no notification spam from like-unlike-like, an unread badge count.
8. **Search people can't spell.** `pg_trgm` trigram similarity for names and handles ("nadya" finds "Nadia"), full-text search for posts, hashtags.
9. **Safety rules everywhere.** A block must hide both people from each other in the feed, search, comments, profiles, chat and notifications. Mutes, reports, and rate limits against spam (posting, commenting, messaging).

---

## What the Apps Have Today (from their code, 2026-12-01)

Both apps were built on fakes, with everything saved on the phone. Many actions never reach their fake service at all, so the API adds them, and the apps change wherever a fake shortcut doesn't survive a real backend.

| Topic | Android (ConnectHub MVVM) | iOS (ConnectHub) | API decision |
| --- | --- | --- | --- |
| Ids | Prefixed strings (`user-maya`, `post-001`, `post-<millis>`) | Prefixed strings (`u_ada`, `p1`, `p_<8 chars>`) | **UUIDs made by the server**. Chat messages also carry a **client message id** (idempotent send) |
| Timestamps | Epoch millis (`Long`) | ISO-8601 | **ISO-8601 in UTC** on the wire (`2026-12-01T09:30:00Z`). Each device converts to its **own time zone** for display ("2 h ago", "Yesterday 14:05") |
| Current user | `user-alex` hard-coded, but login returns `user-<hash>` (mismatch) | Seed profile with the typed email | The JWT says who you are; `GET /me` |
| Feed | Global, page size 3, "load more" | Global, page size 6, pull to refresh + load more | **Cursor pages** (`?cursor=`); a global feed and a new **"Following"** feed |
| Like / bookmark | Toggles in the fake API | Local flags only | **`PUT` / `DELETE`** (idempotent: a retried like isn't an unlike) |
| Create post | Fake API, author always `user-alex` | Local SwiftData insert | `POST /posts` (280 characters, as iOS validates) |
| Delete own comment | Local only | Local only | `DELETE /comments/{id}` (author or the post's owner) |
| Other users' profiles | None (only your own) | Read-only, built from cached posts | `GET /users/{id}` with counts, `isFollowing`, their posts |
| Follow | None | None | **New**: Follow button on profiles, Everyone / Following feed switch |
| Sign up | Name, email, password | Name, email, password | Same fields; the server picks a unique `@handle` from the name (editable later), so sign-up stays simple |
| Edit profile | Room only | UserDefaults only | `PATCH /me/profile` |
| Search | Local `LIKE` over cached posts; users from a hard-coded list | Local filter over cached posts | `GET /search` on the server (recent searches stay on the phone) |
| Notifications | 4 seeds; read state local; badge hard-coded to 3 | 8 seeds, pre-rendered text; read state local | Server notifications with actor + target ids, grouping, read state, unread count, **and FCM pushes** |
| Images | A typed `https://` URL | A typed URL | Uploads to object storage (Phase 6) |
| Chat | Fake API; the "reply" is made by the repository after 900 ms | Messages built locally; replies from a fake, typing indicator | Real messages over **Socket.IO**; replies come from another account (a dev chat-bot script for one-phone demos) |
| Settings | DataStore (theme, dynamic color, notifications, language) | UserDefaults (appearance, notifications, language) | `GET/PATCH /settings`: language + notification preferences. Theme stays on the phone (it's a per-device choice) |

---

## Notification Delivery Rules

One place that decides how each event reaches a person. Chat first, because it has the strictest rules.

### Chat messages

The server tracks **presence**: a user is *online* while at least one of their devices has a connected socket. The apps connect the socket when they come to the **foreground** and disconnect it when they go to the **background**, so "connected" means "the app is open".

| Recipient's state | Server does | App does |
| --- | --- | --- |
| Online, **on the chat screen with the sender** | Sends the message over the socket | Shows it in the conversation. No banner |
| Online, anywhere else in the app | Sends the message over the socket | Shows an **in-app banner** (a local notification), updates the unread count |
| **Not connected** (background, killed, no network) | Sends an **FCM push** to each of the user's devices | The OS shows the notification; tapping it opens that chat |
| Online, but the phone never **acks** the message (the socket died silently) | After a few seconds without an ack, falls back to **FCM push** | — |

Details that make it reliable:
- The app tells the server which conversation it is looking at (`chat:focus` / `chat:blur`). The server uses that to mark messages read; the decision to show a banner stays on the phone, which knows its own screen.
- Short heartbeats (Socket.IO ping interval ~10 s) so a dead connection is noticed quickly; the ack fallback covers the gap.
- Presence is per user: if any device is online, the message goes over the socket and no push is sent. Other devices catch up from `afterSeq` when they open.
- Pushes in a conversation collapse (one notification per conversation, updated), and messages from muted conversations or blocked users never push.

### Social notifications

| Event | Who is notified | Grouped |
| --- | --- | --- |
| Someone follows you | You | "Maya and 3 others followed you" |
| Someone likes your post | The post's author | "Maya and 12 others liked your post" |
| Someone comments on your post | The post's author | Per post |
| Someone mentions you (`@handle`) in a post or comment | You | No |
| Someone you follow publishes a post | Their followers (each follow has a 🔔 switch, on by default) | No |

Every event is stored in the **Activity** list (the in-app notifications screen, with read state and an unread badge). A push is sent only if the user's preference for that type is on. If the app is open, the event also goes over the socket so the badge updates live and the app can show its own banner.

---

## Technical Decisions

Carried over from Momentum:
- async FastAPI; SQLAlchemy 2 `AsyncSession` + asyncpg; async Alembic;
- pytest + `httpx.AsyncClient`;
- JWT + rotating refresh tokens; Argon2id off the event loop (semaphore);
- `TIMESTAMPTZ` in UTC; camelCase JSON; the error shape `{detail, code, requestId, errors?}`;
- request ids, rate limits, a frozen clock in tests;
- Redis + **arq** for jobs; Docker Compose on Colima; Prometheus `/metrics`;
- simple, heavily commented code.

New or different:

| Decision | Choice | Why |
| --- | --- | --- |
| Port | **8006** | 8000 Movie, 8001 SpendWise, 8002 Evently, 8003/8005 fake push providers, 8004 Momentum |
| Who creates ids | The **server** (UUID). Chat messages: also a `clientMessageId` from the phone | Posts aren't created offline here; a chat message must survive a retry without doubling |
| Dates | ISO-8601 UTC strings; never local times on the wire | Each device formats in its own time zone |
| Pagination | **Keyset cursors** on `(created_at, id)`, opaque strings | Offset pages skip or repeat posts while new ones arrive (both apps use offsets today) |
| Handles | `@handle` stored **lower-case** with a plain unique index (input is normalized), generated at sign-up | Mentions and search need a stable name; display names repeat |
| Devices | One row per app **installation** (an id the app generates once), holding the FCM token | Several devices per user; a token can move between users on a shared phone |
| Counters | Stored on the row (followers, likes, comments), changed in the same transaction, with a **reconcile script** | Counting on every read is too slow for a feed; the drift check proves they stay right |
| Push | **Firebase Cloud Messaging** via the `firebase-admin` SDK, called from the arq worker; a fake sender in tests | One API for Android and iOS (FCM relays to APNs) |
| Real time | **Socket.IO** (`python-socketio`, ASGI, WebSocket transport) + Redis between processes | Acks, rooms, reconnection and auth built in; mature clients for Android, iOS and web |
| Object storage | **MinIO** in Docker (S3 API); local files only in tests | The same code works on AWS S3 later |
| Search | `pg_trgm` (people) + `tsvector` (posts) | Typos in names; words in posts |

### What the user provides (when the push phase starts)

- A Firebase project.
- The **service-account JSON** for the server (kept outside git; its path goes in `.env`).
- `google-services.json` for Android and `GoogleService-Info.plist` for iOS.
- iOS pushes also need an APNs key, which needs a paid Apple developer account: the iOS code is written but **delivery is only tested on Android**.

---

## Data Model (first sketch)

```text
users              id, email, password_hash, name, handle (unique, case-insensitive), bio, avatar_url,
                   followers_count, following_count, posts_count, role, created_at, disabled_at
refresh_tokens     as in Momentum, plus installation_id (which device the session belongs to)
devices            installation_id PK, user_id, platform (android | ios), push_token (unique), app_version,
                   locale, time_zone, created_at, last_seen_at
user_settings      user_id PK, language, push_enabled, push_likes, push_comments, push_follows,
                   push_mentions, push_new_posts, push_messages, updated_at

follows            follower_id, followee_id, notify_posts, created_at   PK (follower_id, followee_id)
blocks             blocker_id, blocked_id, created_at                   PK (blocker_id, blocked_id)
mutes              muter_id, muted_id, created_at                       PK (muter_id, muted_id)

posts              id, author_id, content (≤ 280), media_id, like_count, comment_count,
                   created_at, deleted_at                               INDEX (author_id, created_at, id)
post_likes         post_id, user_id, created_at                         PK (post_id, user_id)
bookmarks          user_id, post_id, created_at                         PK (user_id, post_id)
comments           id, post_id, author_id, text, created_at, deleted_at
mentions           post_id | comment_id, mentioned_user_id
hashtags, post_hashtags
timelines          user_id, post_id, author_id, created_at              (Phase 4, only if fan-out on write wins)

notifications      id, recipient_id, kind (like | comment | follow | mention | new_post | message), group_key,
                   actor_ids (latest few), actor_count, post_id, comment_id, read_at, updated_at
activity_outbox    as in Evently/Momentum: written in the action's transaction, drained by arq
push_attempts      notification or message id, installation_id, status, error, created_at   (what FCM said)

media              id, owner_id, kind (avatar | post), status (pending | ready | failed), mime, width, height,
                   bytes, storage_key, variants JSONB, created_at, attached_at
reports            id, reporter_id, target (post | comment | user), reason, status, created_at

conversations      id, kind (direct), last_seq, last_message_at, created_at
conversation_members  conversation_id, user_id, last_read_seq, muted          PK (conversation_id, user_id)
messages           id, conversation_id, seq, sender_id, client_message_id, text, created_at
                   UNIQUE (conversation_id, seq), UNIQUE (sender_id, client_message_id)
```

---

## API (first sketch)

```text
Auth                         POST /auth/register|login|refresh|logout   (login and logout carry the installationId)
Me and settings              GET /me · PATCH /me/profile · GET/PATCH /settings
Devices                      PUT /me/devices/{installationId} {platform, pushToken, appVersion, locale, timeZone}
                             DELETE /me/devices/{installationId}
Profiles                     GET /users/{id} · GET /users/by-handle/{handle}
Graph                        PUT|DELETE /users/{id}/follow · PATCH /users/{id}/follow {notifyPosts}
                             GET /users/{id}/followers|following?cursor=
                             PUT|DELETE /users/{id}/block · PUT|DELETE /users/{id}/mute · GET /me/blocks
                             GET /me/suggestions            (friends of friends)
Posts                        POST /posts · GET /posts/{id} · DELETE /posts/{id} · GET /users/{id}/posts?cursor=
Feed                         GET /feed?scope=everyone|following&cursor= · GET /feed/new-count?since=<post id>
Engagement                   PUT|DELETE /posts/{id}/like · PUT|DELETE /posts/{id}/bookmark · GET /me/bookmarks?cursor=
                             GET /posts/{id}/likes?cursor= (who liked)
Comments                     GET /posts/{id}/comments?cursor= · POST /posts/{id}/comments · DELETE /comments/{id}
Search                       GET /search?q=&type=people|posts|hashtags · GET /hashtags/{tag}/posts
Notifications                GET /notifications?cursor= · GET /notifications/unread-count
                             POST /notifications/{id}/read · POST /notifications/read-all
Media                        POST /media/uploads (→ presigned URL) · POST /media/{id}/complete · GET /media/{id}
Chat (REST)                  GET /conversations · POST /conversations {userId} (find or create)
                             GET /conversations/{id}/messages?afterSeq=|beforeSeq= · POST /conversations/{id}/read {seq}
Chat (Socket.IO, /socket.io) auth: {token, installationId}
                             app → server: message:send (ack → saved message), typing, chat:focus, chat:blur, read
                             server → app: message:new (app acks), typing, read, notification:new, unread:count
Safety                       POST /reports · admin: GET /admin/reports, POST /admin/reports/{id}/resolve
Ops                          GET /health, /ready, /metrics
```

Every post, comment and profile response carries the viewer's flags (`isLiked`, `isBookmarked`, `isMine`, `isFollowing`).

---

## Phases

### Backend

| # | Phase | Main new concepts |
| --- | --- | --- |
| 1 | **Foundation, auth, profiles, devices** | <ul><li>Momentum's async core ported (errors, request ids, rate limits, auth, refresh tokens, frozen clock)</li><li>users with a case-insensitive unique `@handle` generated at sign-up; public profiles; `PATCH /me/profile`; `/settings`</li><li>**device registration**: installations, push tokens that move between users, logout removes the device's token and session</li><li>seed: the people from both apps' fake data + demo logins</li></ul> |
| 2 | **The social graph** | <ul><li>follow / unfollow as idempotent `PUT`/`DELETE` (with the 🔔 new-post switch); followers and following lists with **keyset cursors**</li><li>stored counters changed in the same transaction; a race test (100 parallel follows) and a **reconcile script** that finds drift</li><li>blocks (remove follows both ways; hidden everywhere from now on) and mutes</li><li>"people you may know": friends of friends in one SQL query</li></ul> |
| 3 | **Posts, likes, bookmarks, comments** | <ul><li>posts with soft delete, mentions and hashtags parsed from text</li><li>the global feed with cursors (and a test proving offsets skip posts)</li><li>**per-viewer flags without N+1**: one batched query per page, query counts asserted in tests</li><li>like / bookmark idempotent; comments with delete rules (author or post owner)</li></ul> |
| 4 | **The following feed at scale** | <ul><li>seed **50,000 users / 2M posts** on a power-law graph (a few accounts with 20,000+ followers)</li><li>**fan-out on read** vs **fan-out on write** (a `timelines` table filled by an arq job) vs **hybrid** for celebrities, measured: p50/p95 reads, write amplification, storage</li><li>"N new posts" (`/feed/new-count`)</li><li>**hot rows**: 1,000 concurrent likes on one post, four counter designs measured, the winner kept</li></ul> |
| 5 | **Notifications, FCM push, search** | <ul><li>an activity outbox (in the action's transaction) → arq worker → notifications</li><li>**grouping**, no spam from like-unlike-like, mentions, new posts from people you follow, unread count, read / read-all</li><li>**FCM** with `firebase-admin`: per-type preferences, batched sends to many devices, dead tokens deleted, retries; a fake sender in tests; a real push to the Android emulator</li><li>search: `pg_trgm` for people, `tsvector` for posts, hashtags; EXPLAIN on the seeded data</li></ul> |
| 6 | **Media uploads** | <ul><li>MinIO in Docker; presigned `PUT` URLs; the API never carries the bytes</li><li>validation from the file's real bytes (not its name), size and pixel limits</li><li>an arq job with **Pillow**: resized variants, EXIF (GPS) stripped</li><li>avatars and post images; a cleanup job for uploads never attached</li></ul> |
| 7 | **Real-time chat (Socket.IO)** | <ul><li>conversations (direct, find-or-create), messages with a per-conversation **sequence** (assigned under a row lock) and a **client message id** (exactly once)</li><li>the Socket.IO server: token auth, rooms per user, **presence** in Redis, heartbeats</li><li>the delivery rules above: socket if online, **FCM if not**, push fallback when the phone doesn't ack</li><li>Redis between two Uvicorn processes (a test with 2 real processes)</li><li>typing, focus/blur, read receipts, unread counts, catch-up by `afterSeq`; live notification events over the socket</li><li>a dev chat-bot script; a load test with 2,000 open sockets</li></ul> |
| 8 | **Safety and production** | <ul><li>reports + admin resolve; rate limits on posts, comments, messages, follows</li><li>account deletion as a job (posts, likes, counters, media, chats, devices)</li><li>Docker Compose run for real: api ×2, worker, postgres, redis, minio</li><li>Prometheus: open sockets, push success/failure, fan-out lag, queue depth; a mixed load test; graceful socket shutdown</li></ul> |

### Android integration (ConnectHub Android, branch `feature/api-binding` from `master`)

| # | Phase | What changes |
| --- | --- | --- |
| 9 → app 8A | **Auth, feed, posts, profiles** | <ul><li>Retrofit/OkHttp/kotlinx.serialization added (the app has none); auth ported from Momentum Android (Keystore tokens, refresh authenticator, session gate)</li><li>Room v5 as a cache: UUIDs, `Instant` dates shown in the device's zone, cursors instead of `page`; the fakes removed</li><li>feed (Everyone / Following), like, bookmark, comments with delete, create post</li><li>**other users' profiles** (new screen) with Follow; edit profile on the server</li><li>search on the server; contract tests on recorded JSON</li></ul> |
| 10 → app 8B | **Push, notifications, chat, images, settings** | <ul><li>**Firebase Messaging**: token registered per installation, refreshed on rotation, deleted at logout; notification channels; tapping opens the right screen</li><li>server notifications with read state and the live unread badge</li><li>chat with the **Socket.IO client**: connect in the foreground, disconnect in the background; acks; outbox for unsent messages; catch-up after reconnect; typing; in-app banner unless that chat is open</li><li>image upload from the photo picker for posts and the avatar</li><li>settings synced (language, notification preferences)</li></ul> |

### iOS integration (ConnectHub iOS, branch `feature/api-binding` from `main`)

| # | Phase | What changes |
| --- | --- | --- |
| 11 → app 8A | **Auth, feed, posts, profiles** | <ul><li>`APIClient`/Keychain/session gate ported from Momentum iOS</li><li>SwiftData as a cache with server ids and cursors; dates in the device's zone</li><li>the same features as Android 8A; the existing `userProfile(id)` route gets real data and Follow</li></ul> |
| 12 → app 8B | **Push, notifications, chat, images, settings** | <ul><li>FirebaseMessaging (code complete; delivery untested without an APNs key)</li><li>the Socket.IO Swift client with the same foreground/background rules; the in-memory `MessageStore` becomes persistent</li><li>`PhotosPicker` uploads</li><li>the final check: **Android and iOS chatting with each other live**</li></ul> |

Each app phase gets its own summary in that app's `docs/`, as before.

---

## Decisions from the Plan Review (2026-12-01)

1. **Apps:** ConnectHub (MVVM) Android and ConnectHub iOS. The MVI and TCA editions are out of scope.
2. **Follow + a "Following" feed:** yes.
3. **Images:** real uploads to MinIO.
4. **Chat:** Socket.IO over WebSockets (the user's choice), with the delivery rules above.
5. **Push:** Firebase Cloud Messaging, production-style device tokens. The user provides the Firebase files when Phase 5 starts.
6. **Chat demo:** a dev-only chat-bot script; the final check is Android + iOS together.
7. **Order:** backend → Android → iOS.
8. **Standing rule:** prefer practical, production-style solutions; when a simpler or more standard way exists, take it and say so.
