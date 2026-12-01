# Phase 5 Summary: Notifications, Push, Search

## Phase Goal

Make ConnectHub feel like a social network: when someone follows you, likes or comments on your post, mentions you, or someone you follow posts, you see it in **Activity** and get a **push** on your phone. Plus search for people, posts and hashtags that holds up on 50,000 users and 2 million posts.

The user's requirements for push (2026-12-01): **Firebase Cloud Messaging**, production-style token handling, several devices per person, tokens removed at logout (Phase 1), and pushes only when they make sense.

## What Was Implemented

| Area | Pieces |
| --- | --- |
| Outbox | `activities`: one row per FOLLOW / LIKE / COMMENT / MENTION / NEW_POST, written **in the same transaction** as the action (`app/services/activity_log.py`) |
| Inbox | `notifications` grouped while unread ("Maya and 12 others liked your post"), `notification_actors` (each person once per group) |
| Worker jobs | `process_activity`, `push_notifications`; crons `sweep_activities` (10 s), `sweep_pushes` (30 s), `prune_stale_devices` (nightly), `refresh_hashtag_stats` (10 min) |
| Push | `app/core/push.py`: `FcmPushSender` (firebase-admin, `send_each_async`), `LogPushSender` (default, nothing leaves the machine), fake sender in tests; texts in en/es/fr/de (`app/domain/push_texts.py`) |
| Activity API | `GET /notifications` · `GET /notifications/unread-count` · `POST /notifications/{id}/read` · `POST /notifications/read-all {upTo}` |
| Search API | `GET /search/people?q=` · `GET /search/posts?q=&cursor=` · `GET /search/hashtags?q=` |
| Data | Migration `e15264a91e38`: activities, notifications (+ actors), `posts.search_vector` (generated, GIN, statistics 10,000), `users.search_name` (generated, GiST trigram), `hashtag_stats` materialized view; 3 new ENUM types |
| Settings | `PUSH_PROVIDER` (log / fcm), `FIREBASE_CREDENTIALS_FILE`, `PUSH_COALESCE_SECONDS` (60), `PUSH_EXPIRY_MINUTES` (10), `PUSH_MAX_ATTEMPTS` (5), `DEVICE_STALE_DAYS` (60), `SEARCH_TIMEOUT_MS` (2000) |
| Scripts | `check_fcm.py` (dry run + optional real test push), `benchmark_search.py` |
| Tests | 228 (39 new), 3 clean runs, pyflakes clean |

**From Phase 5 on, the worker must run next to the API** (`arq app.jobs.worker.WorkerSettings`): it turns activities into notifications and pushes.

## How Notifications Work

```text
Omar likes Sara's post (one transaction)
   INSERT post_likes · UPDATE posts.like_count · INSERT activities (LIKE)   -> COMMIT -> enqueue process_activity

process_activity (worker)
   lock the activity (SKIP LOCKED) · still liked? Sara may hear from Omar? (not blocked/muted/disabled)
   join Sara's OPEN group "like:<post>":
       INSERT notifications ... ON CONFLICT (recipient, group_key) WHERE read_at IS NULL DO UPDATE ...
       INSERT notification_actors (group, Omar) ON CONFLICT DO NOTHING
       new actor? count + 1, updated_at = now, push_state = PENDING (if Sara's settings allow likes)
   activity.processed_at = now · COMMIT -> enqueue push_notifications

push_notifications (worker)
   lock PENDING rows (SKIP LOCKED) · expired? (>10 min) · pushed < 60 s ago? -> try again when the window ends
   one message per device: title in Sara's language, data {type, notificationId, postId}, collapse key = group
   FCM: success -> SENT · UNREGISTERED / wrong project -> delete the token · UNAVAILABLE -> retry 5, 10, 20... s
```

Who is told: the person followed, the post's author (like, comment), everyone mentioned (in a comment, the post's author gets the COMMENT one instead), followers whose 🔔 is on (new post: one `INSERT ... SELECT` for all of them). Never yourself, a disabled account, anyone blocked either way, or someone who muted you. Everything is re-checked **when the job runs**: a like undone before the worker got to it announces nothing.

## Decisions (and why)

- **firebase-admin** (the official SDK) rather than hand-made HTTP calls: OAuth with the service-account key, the FCM v1 message format and typed errors come for free. Costs: about 20 extra packages and httpx pinned to 0.28.x.
- **`PUSH_PROVIDER=log` by default:** development and tests never need Firebase; `fcm` is one setting away.
- **The server writes push texts; the app writes Activity texts.** A push is shown by the OS while the app sleeps, so it needs finished words in the person's language (the `/settings` language). The Activity list is structured data (`kind`, `actors`, `actorCount`, `post`) the app turns into a sentence.
- **Grouping closes when read.** One unread group per person and key (a partial unique index). After you read "Maya and 12 others", the next like is a new notification and a new push.
- **Coalescing:** a group pushes at most once a minute; the device shows one notification per group (Android `tag`, iOS `apns-collapse-id`), so the second push replaces the first: "Fan 2 and 2 others liked your post".
- **Expiry:** a push not delivered within 10 minutes is dropped. A late "liked your post" is noise.
- **Search: three endpoints** (`/search/people|posts|hashtags`) instead of `/search?type=`: each returns a different shape, simpler for Retrofit and URLSession.
- **Recent searches stay on the phone** (private, and they work offline).

## Search, Measured (`scripts/benchmark_search.py`, 50,000 users, 2M posts, 300,000 hashtag rows)

| Query | First version | Final | What changed |
| --- | --- | --- | --- |
| people "user_4242" | 270.6 ms | 8.9 ms | KNN candidates, then rerank |
| people "bench" (all 50,000 match) | 219.3 ms | 4.4 ms | ″ |
| people "us" (2 letters) | 206.0 ms | 6.9 ms | ″ |
| people "usr_4242" (typo) | 4.3 ms | 13.4 ms | (slightly slower: it now always reads 200 candidates) |
| posts "post 1999999" | **3,570 ms** | **2.5 ms** | statistics target 10,000 |
| posts "post" (all 2M match) | 2.9 ms | 3.0 ms | |
| hashtags "tag1" | 107.0 ms | 0.3 ms | materialized view |
| hashtags "tag12" | 18.0 ms | 0.2 ms | ″ |

**People.** The first version matched with the GIN trigram index and then scored and sorted *every* match. When a query matches most users ("bench" is in every bench name), that's 50,000 scores. Final: a GiST trigram index on a generated `search_name` returns the 200 **closest** names directly (`ORDER BY search_name <->> 'q' LIMIT 200`, a KNN search). Those 200 are re-ranked by match quality, then by followers. The trade-off: with thousands of *equally* good matches, the 200 are some of them, not necessarily the most-followed.

**Posts.** The last word is a prefix (`cac` finds `cache`), written `cache:*` in the tsquery. PostgreSQL can't estimate how rare a prefix is from the default statistics: it guessed **39,996** matches for `post & 1999999:*` (real: 1) and walked the newest-first index through all 2 million posts. With the column's statistics target raised from 100 to **10,000**, the estimate for the same query was 4 rows, the plan used the full-text index, and it took **0.09 ms**. A 2-second `statement_timeout` (503 `SEARCH_TIMEOUT`) is the safety net if a plan is ever misjudged again.

**Hashtags.** Counting live posts per tag on every keystroke cost up to 107 ms. A **materialized view** (`hashtag_stats`) stores the counts and is refreshed `CONCURRENTLY` every 10 minutes (readers keep the old version meanwhile). Search becomes an index range: 0.3 ms. The cost: new tags appear in suggestions after the next refresh.

## Backend Concepts Demonstrated

1. **The transactional outbox, twice:** action → activity (same transaction) → notification + push state (same transaction). Each step has a sweeper for lost enqueues, and each job is safe to run twice (`FOR UPDATE SKIP LOCKED` + a state check).
2. **Grouping with a partial unique index** and `INSERT ... ON CONFLICT ... WHERE read_at IS NULL DO UPDATE`: "join the open group or start one" in one atomic statement.
3. **Set-based fan-out:** a new post notifies 150 (or 40,000) followers with one `INSERT ... SELECT`, using a `CASE` on each follower's settings. Measured in tests: fewer than 25 statements for 150 followers.
4. **Push token hygiene:** delete on UNREGISTERED, SENDER_ID_MISMATCH and "invalid registration token"; retry UNAVAILABLE, INTERNAL and QUOTA with exponential backoff; prune devices not seen for 60 days.
5. **Coalescing and collapse keys:** fewer pushes, one notification per group on the device.
6. **Trigram similarity and KNN search:** `word_similarity`, GiST vs GIN (GiST can return nearest-first, GIN can't), "candidates then rerank".
7. **Full-text search:** generated `tsvector`, `to_tsquery` with prefix matching, building tsquery text safely (only `\w+` pieces get through).
8. **Planner statistics:** `ALTER COLUMN ... SET STATISTICS` changed a 3.9 s query into 0.09 ms. Then a `statement_timeout` as the safety net.
9. **Materialized views:** precomputed answers with `REFRESH ... CONCURRENTLY` (which needs a unique index), and how to keep them out of `create_all`.
10. **Window functions:** the 3 newest actors of every group on a page in one query (`row_number() OVER (PARTITION BY ...)`), and `DISTINCT ON` for "the newest actor of each group".

## Important Files

| File | What to look at |
| --- | --- |
| `app/models/notification.py` | outbox, inbox, grouping, push states (all in the docstring) |
| `app/services/activity_log.py` | how services record activities |
| `app/jobs/notification_jobs.py` | `_recipients` (who is told), `_join_group`, `_notify_bell_followers`, `push_notifications`, the sweepers |
| `app/core/push.py` | senders, `classify` (what each FCM answer means) |
| `app/domain/push_texts.py` | four languages, snippets |
| `app/services/notification_service.py` | the Activity page in constant queries |
| `app/services/search_service.py` | KNN people search, prefix tsquery, the timeout, the view |
| `app/models/hashtag_stats.py` | the materialized view |
| `tests/test_notifications.py`, `tests/test_search.py` | every rule above |

## Tests

228 tests. Sabotage checks (each made a test fail):

| Broken on purpose | Caught by |
| --- | --- |
| the same actor counted again | `test_like_unlike_like_counts_and_pushes_once` |
| no coalescing | `test_busy_groups_are_coalesced` |
| dead tokens kept | `test_dead_tokens_are_removed` |
| mutes ignored | `test_blocked_and_muted_actors_are_silent` |
| an undone like still announced | `test_undone_before_the_worker_ran` |

The tests run the worker's jobs explicitly, with a `FakePushSender` that can pretend tokens are dead or FCM is down. Delayed jobs are kept aside until the test moves the frozen clock (coalescing, retry backoff 5 s then 10 s).

Bugs found while building:
- Several tests first failed because every event had **the same frozen timestamp**, so "newest" was a coin toss. The tests now move the clock between events, as real events have different times.
- `rollback()` expiring the current user (Phase 2's lesson), this time inside the search benchmark.
- SQLAlchemy didn't know `<->>` returns a number: `op("<->>", return_type=Float)`.
- Alembic still doesn't create ENUM types for added columns or drop them on downgrade: done by hand.

## Verified on the Running Server

API + worker on the dev database, `PUSH_PROVIDER=log`:
- demo registered a device; Omar liked demo's post and followed demo;
- demo's Activity: LIKE (omar_malik) and FOLLOW (omar_malik), unread count 2;
- the worker logged both pushes: "Omar Malik started following you" and "Omar Malik liked your post" with the post text as body, `postId`, collapse key `like:<post>`;
- search: "nadya" → nadia_khan; "offline cac" → Maya's post; "an" → #android (2 posts);
- afterwards: the test like, follow, device and notifications removed; `reconcile_counters --fix` repaired the like count the SQL cleanup bypassed.

**Not verified yet: a real FCM push.** That needs your Firebase files (below), and a real registration token from the Android app (Phase 8B). `python -m scripts.check_fcm` checks the credentials as soon as the service-account file is in place.

## What You Need to Provide (Firebase)

1. A **Firebase project** (console.firebase.google.com) with **Cloud Messaging** (the FCM v1 API) enabled.
2. The **service-account key**: Project settings → Service accounts → *Generate new private key*. Save it as `connecthub-api/secrets/firebase-service-account.json` (git-ignored), then in `.env`:
   `PUSH_PROVIDER=fcm` and `FIREBASE_CREDENTIALS_FILE=secrets/firebase-service-account.json`.
3. For the apps (Phase 8B): an Android app `co.bitfuse.connecthub` in that project → `google-services.json`; an iOS app with your bundle id → `GoogleService-Info.plist`.
4. iOS delivery also needs an **APNs authentication key** (.p8) uploaded under Cloud Messaging → Apple app configuration, which needs a paid Apple developer account. Without it, iOS code can be finished but not delivered to (as agreed).

## Interview Notes

- **"Design notifications for a social app."** Outbox in the action's transaction → a worker builds per-recipient notifications (grouped, filtered by blocks, mutes and settings) → push jobs per device with retries, token cleanup, coalescing and expiry. The inbox is the source of truth; push is best-effort delivery.
- **"How do you avoid notification spam?"** Group by target, count each actor once, coalesce pushes per group with a time window, collapse keys on the device, per-type settings, mute and block.
- **"Your push tokens: how do you keep them clean?"** One per installation; re-register on token refresh; delete on UNREGISTERED/SENDER_ID_MISMATCH; delete on logout; prune unused ones after ~1–2 months.
- **"Typo-tolerant name search in PostgreSQL?"** pg_trgm. GiST for nearest-first candidates (KNN), then rerank by your own score.
- **"A search is fast for most queries and 4 s for one. Why?"** A bad row estimate (here, prefix matching on a rare term). Fix the statistics, check EXPLAIN, and keep a statement timeout.

## Learning Checklist

- [ ] I can walk an action from the request to a push on the phone, naming every transaction.
- [ ] I can explain the partial unique index that makes grouping work, and why reading closes a group.
- [ ] I can list FCM's error kinds and what we do for each.
- [ ] I can explain coalescing and collapse keys.
- [ ] I can explain why GiST (not GIN) for "closest names first".
- [ ] I can explain how a statistics target fixed a 3.9 s query.
- [ ] I know when a materialized view is the right tool, and its cost.

## Future Improvements

- Push and badge updates over the socket while the app is open (Phase 7).
- Quiet hours per user (needs the person's time zone: devices already send theirs).
- Notification retention (delete read notifications after N days) and activity purging.
- Rank people search by relationship too (people you follow first).
- Language-aware full-text configs per post language.

## Next: Phase 6

Media uploads: MinIO (S3-compatible) in Docker, presigned upload URLs, validation of the real file type and size, an arq job with Pillow that makes resized variants and strips EXIF (GPS), avatars and post images, cleanup of uploads never attached.
