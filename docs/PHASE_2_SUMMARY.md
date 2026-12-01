# Phase 2 Summary: The Social Graph

## Phase Goal

Give ConnectHub its graph: who follows, blocks and mutes whom. Neither app had any of it (no follow button, static follower numbers). Along the way, meet the problems every social backend meets first:
- **stored counters** that must stay right while many people follow at once (a hot row);
- **deadlocks** when two people follow each other at the same moment;
- **paging lists that change while you scroll** (keyset cursors instead of offsets);
- **per-viewer flags** ("Follows you", "Following") for a whole page without an N+1;
- **blocks** that hide two people from each other everywhere, and the race between a follow and a block.

## What Was Implemented

| Area | Endpoints / pieces |
| --- | --- |
| Follow | `PUT /users/{id}/follow` (idempotent; body `{notifyPosts}` sets the 🔔) · `DELETE /users/{id}/follow` · both return the updated profile |
| Lists | `GET /users/{id}/followers` · `GET /users/{id}/following` · `GET /me/blocks` · `GET /me/mutes`, all `{items, nextCursor}` with `?cursor=&limit=` (1-50, default 20) |
| Block / mute | `PUT`/`DELETE /users/{id}/block` · `PUT`/`DELETE /users/{id}/mute` |
| Suggestions | `GET /me/suggestions?limit=` friends of friends (`mutualCount`, `followedBy`), popular accounts to fill |
| Profiles | `followersCount`, `followingCount` and the viewer's `isFollowing`, `followsYou`, `isBlocked`, `isMuted`, `notifyPosts`; `GET /me` has the counts too |
| Data | Migration `479f8d101dbd`: `follows`, `blocks`, `mutes` (pair primary keys, `CHECK` not-self), two list indexes, `users.followers_count/following_count` with `CHECK >= 0` |
| Tools | `app/core/cursor.py` (opaque keyset cursors, 422 `INVALID_CURSOR`), `app/services/counter_check.py` + `scripts/reconcile_counters.py [--fix]` |
| Seed | 30 follows between the 10 seeded people (counts set by the reconcile repair) |
| Tests | 104 (31 new), 5 clean runs, pyflakes clean |

### Decisions made along the way

- **PUT/DELETE, not a toggle.** The Android fake API's `likePost` toggled; a retried toggle undoes itself. `PUT /follow` twice = followed once.
- **Follow/unfollow return the updated profile**, so the app shows the real new count without a second request.
- **One `PUT` sets the 🔔 too** (no separate `PATCH`): PUT on an existing follow with `{notifyPosts}` only changes the bell.
- **What a block does** (as on Instagram and X): removes the follows both ways; the blocked person gets a plain **404** for the blocker everywhere (no hint they were blocked); the blocker still sees the profile with `isBlocked: true` (to unblock); following someone you blocked is **409 `BLOCKED`**; **unblocking doesn't restore** the follows; either person may block the other.
- **Mutes are silent**: nothing changes for the muted person. Mutes take effect in the feed (Phase 3-4) and notifications (Phase 5).
- **Suggestions explain themselves** ("Followed by @ada and @linus"), and fall back to popular accounts for new users (the cold start).

## Backend Concepts Demonstrated

1. **Lost updates.** Read a counter into Python, add 1, write it back: two requests both read 41 and both write 42. Measured: with that code and no lock, 100 parallel follows ended at **followers_count = 35**.
2. **Two protections, each enough alone**: computing `followers_count + 1` in SQL, and locking the row before changing it. Checked separately: either one kept the count at 100.
3. **Deadlocks and lock ordering.** A follow changes two user rows. Sara↔Omar following each other at once, each locking "their own" row first, wait for each other forever; PostgreSQL kills one after 1 s (**reproduced: a 500 with `DeadlockDetectedError`**). Fix: lock both rows **in id order** before changing anything (`lock_users`).
4. **`FOR NO KEY UPDATE`** instead of `FOR UPDATE`: inserting a follow takes `KEY SHARE` locks on both users (the foreign-key check). `FOR UPDATE` would conflict with those; `FOR NO KEY UPDATE` (what an ordinary `UPDATE` takes) doesn't.
5. **Check after locking.** A follow and a block racing: the follow's early check sees no block, then waits for the lock while the block commits. Re-checking after the lock catches it (**reproduced without the re-check: Sara ended up following someone who had just blocked her**).
6. **Keyset pagination.** `WHERE (created_at, id) < (:c_at, :c_id) ORDER BY created_at DESC, id DESC LIMIT n + 1`. Measured on 50,000 followers: page 1 **0.07 ms**, a page 40,000 rows deep **0.06 ms** (backward index-only scan); the same deep page with `OFFSET 40000` **22.5 ms** with a sort spilled to disk (~350×). Tests prove new follows while scrolling cause no duplicates and unfollows skip nobody.
7. **N+1 and how to count it.** The viewer's flags for a page come from one query (`relationship_flags`). A `query_counter` fixture counts SQL statements: a 3-row and a 15-row page both take 5. With a per-row lookup, the 15-row page took **17**.
8. **Stored counters need a reconciler.** `find_drift` compares the counters with `GROUP BY` counts in one pass; `repair` fixes each user in its own short transaction, locking the user row first so a concurrent follow can't slip between the count and the write.
9. **`rollback()` expires every object** (even with `expire_on_commit=False`). Reading `target.handle` after a rollback triggered a hidden reload, which async SQLAlchemy can't do (`MissingGreenlet`). Found by a test; fixed by reading the value first.

## Data Flow

```text
PUT /users/{omar}/follow   (Sara)
  visible_user(omar)                      404 if missing, disabled, or Omar blocked Sara
  lock_users(sara, omar)                  SELECT ... ORDER BY id FOR NO KEY UPDATE
  re-check blocks                         404 (Omar blocked Sara) / 409 BLOCKED (Sara blocked Omar)
  INSERT follows ... ON CONFLICT DO NOTHING RETURNING
    new row?  UPDATE users SET following_count = following_count + 1 WHERE id = sara
              UPDATE users SET followers_count = followers_count + 1 WHERE id = omar
    existing? only the 🔔, if sent
  COMMIT
  refresh(omar) + relationship_flags(sara, [omar])  -> the profile with the new count

GET /users/{maya}/followers?cursor=...&limit=20   (Sara)
  visible_user(maya)
  SELECT users.*, follows.created_at ... WHERE followee_id = maya
    AND no block either way with Sara AND (created_at, follower_id) < cursor
    ORDER BY created_at DESC, follower_id DESC LIMIT 21
  relationship_flags(sara, those 20 ids)   ONE query
  -> {items: [...20], nextCursor: <key of item 20> | null}
```

## Important Files

| File | What to look at |
| --- | --- |
| `app/repositories/graph_repository.py` | the three ideas in its docstring; `lock_users`; `relationship_flags`; `_page`; `suggestions` (one query with `array_agg ... ORDER BY`) |
| `app/services/graph_service.py` | the five-step write shape; block rules; `_page` and the limit + 1 trick |
| `app/services/profile_service.py` | `visible_user`: the block rule in one place; `summaries_of` |
| `app/core/cursor.py` | why keyset, why `(created_at, id)`, why opaque |
| `app/services/counter_check.py` | drift detection and the safe repair |
| `tests/test_follows.py` | the hot row (100 at once) and the forced deadlock |
| `tests/test_blocks.py` | what a block hides; the follow/block race |
| `tests/test_follow_lists.py` | paging while the list changes; the N+1 counter |

## Important Classes

| Class | Role | Android analogy |
| --- | --- | --- |
| `GraphService` | follow, block, mute, lists, suggestions | a `SocialRepository` + use cases |
| `GraphRepository` | locks, pair-table writes, counters, pages, flags | a DAO with `@Transaction` methods |
| `Flags` | the viewer's relation to one person | a UI model derived per screen |
| `Cursor` | the last row's sort key, opaque to the app | Paging 3's `nextKey` |
| `Page[T]` | `{items, nextCursor}` | `PagingSource.LoadResult.Page` |
| `Drift` | a user whose stored counts disagree with the rows | — |

## Tests

104 tests (Phase 1's 73 + 31). Mutation checks (break the code, a test must fail):

| Broken on purpose | Result |
| --- | --- |
| no `lock_users` in follow | mutual-follow test: **500, `DeadlockDetectedError`** |
| no lock **and** a Python read-modify-write counter | 100 follows → **35** counted |
| Python read-modify-write, lock kept | still 100 (the lock alone protects it) |
| no block re-check after locking | the racing follow **succeeded (200)** instead of 404 |
| flags fetched per row | 15-row page: **17 queries** instead of 5 |

## Verified on the Running Server

Uvicorn on 8006, seeded database (10 people, 30 follows):
- `demo` has 2 followers / 4 following; on Maya's profile `followsYou: true`, `isFollowing: true`, `notifyPosts: true`;
- Maya's followers in pages of 2 via `nextCursor`;
- suggestions for demo: `alan_turing` (2 mutual: ada, linus), `katherine_johnson` (2), then `nadia_khan`, `omar_malik` (1 each);
- demo followed Katherine with the 🔔 off (`notifyPosts: false`); Katherine blocked demo → the follow was removed (her count went 4 → 3) and her profile became 404 for demo;
- `python -m scripts.reconcile_counters` → "All counters match"; the block was then lifted (the dev graph is back to the seed).

## Interview Notes

- **"How do you keep follower counts correct under load?"** Change the row and the counter in one transaction; let the database do the arithmetic (`SET n = n + 1`); lock rows in a fixed order; and run a reconciler because "should never drift" isn't "never drifts".
- **"What's a deadlock and how do you avoid it?"** Two transactions each holding a lock the other wants. Avoid it by always taking locks in one global order (here, by user id); handle the rare one PostgreSQL still detects by retrying.
- **"Offset vs cursor pagination?"** Offsets repeat or skip items when the list changes, and cost grows with the offset (22.5 ms at 40,000 vs 0.06 ms). Keyset cursors are stable and constant-time with the right index; the cost is no "jump to page 57".
- **"What's N+1 and how do you prove it's gone?"** One query for the list plus one per row. Batch the per-row lookups into one `WHERE id IN (...)` query, and assert the statement count in a test.
- **"What should a block do?"** Hide both people from each other everywhere, remove follows, give the blocked person no signal (404, not 403), and check it inside the same lock as follows so the two can't race.
- **"Celebrity with 50 million followers: what breaks?"** Every follow locks one row (a hot row: they queue up). Phase 4 measures the alternatives (a separate counter table, sharded counters, Redis increments flushed later).

## Learning Checklist

- [ ] I can explain a lost update and the two ways this code prevents it.
- [ ] I can draw the Sara↔Omar deadlock and explain why id order fixes it.
- [ ] I know why `FOR NO KEY UPDATE` and not `FOR UPDATE` here.
- [ ] I can write a keyset-paged query and explain the `(created_at, id)` tie-breaker and the `LIMIT n + 1` trick.
- [ ] I can explain why the follow re-checks blocks after locking.
- [ ] I can use a query counter to prove a list has no N+1.
- [ ] I can explain why the counter repair locks the user row first.

## Future Improvements

- Private accounts with follow requests (a `pending` state on `follows`).
- Counting followers without a hot row for very large accounts (Phase 4 measures this).
- Reconcile as a scheduled job with an alert (Phase 4-5, when arq arrives).
- "Remove follower" (make someone stop following you without blocking them).
- Mute with a duration ("for 7 days").

## Next: Phase 3

Posts, likes, bookmarks and comments: soft-deleted posts with mentions and hashtags parsed from the text, the global feed with cursors, per-viewer `isLiked` / `isBookmarked` / `isMine` without N+1, idempotent likes and bookmarks, and comment delete rules. Blocks and mutes start hiding content.
