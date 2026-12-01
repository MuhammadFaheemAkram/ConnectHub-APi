# Phase 3 Summary: Posts, Likes, Bookmarks, Comments

## Phase Goal

Put the apps' main content on the server: posts, likes, bookmarks and comments. Both apps did most of this on the phone only: iOS likes and bookmarks were local flags, comment deletes and Android's "create post" never reached a real API. Now:
- posts with @mentions resolved to real people and #hashtags you can browse;
- the global feed and a new **Following** feed, with cursors;
- every card carries the **viewer's** flags (`isLiked`, `isBookmarked`, `isMine`) without an N+1;
- likes and bookmarks are idempotent; comments have real delete rules;
- blocks and mutes start hiding content;
- no double posts or comments when a phone retries.

## What Was Implemented

| Area | Endpoints / pieces |
| --- | --- |
| Posts | `POST /posts` (201, or 200 for a retry with the same `clientId`) · `GET /posts/{id}` · `DELETE /posts/{id}` (soft, author only) |
| Likes | `PUT`/`DELETE /posts/{id}/like` → the updated post · `GET /posts/{id}/likes` (who liked) |
| Bookmarks | `PUT`/`DELETE /posts/{id}/bookmark` → the updated post · `GET /me/bookmarks` (by save time) |
| Comments | `GET /posts/{id}/comments` (oldest first) · `POST /posts/{id}/comments` (`clientId` too) · `DELETE /comments/{id}` (comment author or post author) |
| Feeds | `GET /feed?scope=everyone\|following` · `GET /users/{id}/posts` · `GET /hashtags/{tag}/posts` |
| Profiles | `postsCount` on profiles and `/me` |
| Parsing | `app/domain/text_entities.py`: mentions (not emails), hashtags in any alphabet, capped at 10 each |
| Data | Migration `9db7a526810c`: `posts`, `post_likes`, `bookmarks`, `comments`, `post_mentions`, `comment_mentions`, `post_hashtags`, `users.posts_count`; partial feed indexes `WHERE deleted_at IS NULL` |
| Counters | `posts_count`, `like_count`, `comment_count` stored and covered by the reconciler (now one generic `Drift` per field) |
| Seed | Both apps' 21 posts + a demo post with a mention, 13 comments, 33 likes, 2 bookmarks (`scripts/demo_content.py`); fixed `clientId`s (uuid5) keep it idempotent |
| Tests | 150 (46 new), 5 clean runs, pyflakes clean |

### Decisions

- **Soft delete** for posts and comments: hidden at once, purged later (notifications and reports will point at them; a big post's likes and comments shouldn't cascade inside a request).
- **`clientId` on posts and comments** (`UNIQUE (author_id, client_id)`): a retry returns the first one (200). The same idea will protect chat messages in Phase 7.
- **Like / bookmark are `PUT`/`DELETE`** and return the updated post (real count, not a local +1).
- **The following feed includes your own posts**, like every home timeline. It's built at read time for now ("fan-out on read"); Phase 4 measures the alternatives.
- **Mutes hide the person from feeds and comments**, but opening their post or profile directly still works.
- **Comment delete**: the comment's author or the post's author (you moderate under your own post). `canDelete` tells the app when to show the button.
- **Mentions are stored as user ids**: the text is never rewritten, and a renamed person's link still works (`mentions` returns their current handle).
- **280 characters = 280 Unicode code points** (`len()` / `char_length`). The apps must count the same way: Kotlin `codePointCount`, Swift `unicodeScalars.count`.
- **Comments read oldest first** (a conversation), so their cursor goes forward (`>`).

## Backend Concepts Demonstrated

1. **Constant queries per page.** A feed page is 4 SQL statements whatever its size: the current user, the posts JOINed with their authors, the viewer's likes and bookmarks (two `EXISTS` per post in one query), and the mentions. Measured with the query counter: 4 for 5 posts and for 25. Fetching flags and mentions per post made the 25-post page **52 statements**.
2. **Partial indexes.** `ix_posts_feed ON posts (created_at, id) WHERE deleted_at IS NULL`: deleted rows aren't in the index at all, and queries with the same condition use it.
3. **Idempotent create with a client id.** Check first (fast path), then insert inside a **savepoint**; a unique violation on `uq_posts_author_client_id` means a parallel copy won, so return that one. Reproduced: 5 copies at once, without the savepoint, gave **500s**.
4. **Lock, then check (again).** Like and comment lock the post row and check it isn't deleted after the lock. Reproduced without the second check: a like racing a delete was **saved on the deleted post** (and the API still answered 404, so only looking at the rows showed it).
5. **A full `rollback()` expires the logged-in user too.** After the savepoint had already undone a failed INSERT, an extra `db.rollback()` expired `self.viewer`, and the next `self.viewer.id` crashed (`MissingGreenlet`). Fix: don't roll back what a savepoint already handled; don't roll back before raising (the session does it when it closes).
6. **Unicode length is three different numbers.** "👍🏽" = 1 grapheme, 2 code points, 4 UTF-16 units. The API picks code points and says so.
7. **Text entities with regular expressions**: lookbehinds to skip emails and `issue#42`, `[^\W\d_]` for "a letter in any alphabet", `casefold()` for case-insensitive tags in every language.
8. **Denormalizing for an index**: `post_hashtags.created_at` is copied from the post so "newest posts with #tag" is one index range without joining to sort.

## Data Flow

```text
POST /posts {content, imageUrl?, clientId}
  clientId seen before?  -> that post, 200
  SAVEPOINT: INSERT posts            (unique violation on clientId -> a parallel copy won -> return it, 200)
  find_mentions -> users_by_handles  (one query)  -> post_mentions
  find_hashtags                                   -> post_hashtags (created_at copied)
  UPDATE users SET posts_count = posts_count + 1
  COMMIT -> 201 + the card

GET /feed?scope=following&cursor=...
  SELECT posts JOIN users (author)
   WHERE deleted_at IS NULL AND author not disabled AND no block either way AND author not muted
     AND (author_id IN (whom I follow) OR author_id = me)
     AND (created_at, id) < cursor
   ORDER BY created_at DESC, id DESC LIMIT n + 1
  post_flags(me, ids)          one query: isLiked, isBookmarked
  mentions_for_posts(ids)      one query
  -> {items, nextCursor}

PUT /posts/{id}/like
  visible_post -> lock post (FOR NO KEY UPDATE) -> still alive? -> INSERT ... ON CONFLICT DO NOTHING RETURNING
  -> new? like_count + 1 -> COMMIT -> the updated card
```

## Important Files

| File | What to look at |
| --- | --- |
| `app/models/post.py` | soft delete, client ids, partial indexes, why `post_hashtags.created_at` |
| `app/domain/text_entities.py` | the mention and hashtag rules |
| `app/repositories/post_repository.py` | `visible_posts_condition`, `feed_page`, the batched `post_flags` / `mentions_for_posts`, the forward cursor for comments |
| `app/services/post_service.py` | `build_responses` (no N+1), `create` (client id + savepoint), `_lock_alive` |
| `app/services/comment_service.py` | delete rules, `canDelete` |
| `app/services/counter_check.py` | now five counters, one `Drift` per field |
| `tests/test_feed.py` | following vs everyone, mutes, blocks, the 4-query page |
| `tests/test_likes.py` | the like/delete race (checks the rows, not just the status) |

## Important Classes

| Class | Role | Android analogy |
| --- | --- | --- |
| `PostService` | posts, likes, bookmarks, feeds | `FeedRepository` + use cases |
| `CommentService` | comments and their rules | `CommentRepository` |
| `PostRepository` | queries, batched extras, counters | DAOs with `@Query ... WHERE id IN (:ids)` |
| `PostRow` / `CommentRow` | a row with its author and sort key | a Room `@Relation` result |
| `PostResponse` | the card with the viewer's flags | the UI model the apps already have |

## Tests

150 tests. Mutation checks:

| Broken on purpose | Result |
| --- | --- |
| flags and mentions fetched per post | feed page of 25: **52 statements** instead of 4 |
| no re-check after locking the post | a like row **saved on a deleted post** |
| no savepoint around the client-id insert | parallel retries: **500** |

Two tests first passed against broken code and were fixed:
- the parallel-retry test never overlapped on a **cold connection pool** (the Phase 1 trap again): `warm_up_pool()` moved into `conftest.py` for every race test;
- the like/delete race test only checked the status code, which was 404 either way; it now counts the like rows.

## Verified on the Running Server

Uvicorn on 8006 with the seeded data (10 people, 30 follows, 22 posts, 13 comments, 33 likes):
- the everyone feed: newest first with counts and demo's own `isLiked`; the following feed: the people demo follows + demo's own post;
- demo's post: `mentions` = ada, maya_chen; `#ConnectHub` → demo's and linus's posts;
- Maya posted twice with one `clientId`: **201, then 200**, one post;
- demo liked it twice: `likeCount` 1 both times; commented with `@maya_chen` (mention resolved, `canDelete` true);
- Maya deleted it: 204, then GET → 404; the reconciler: all counters match;
- the test post was then removed from the dev database.

## Interview Notes

- **"How do you avoid N+1 in a feed?"** Load the page with its authors in one JOIN, then batch every per-item extra (viewer flags, mentions) into one `WHERE id IN (...)` query each. Prove it with a statement counter.
- **"How do you prevent duplicate posts on retries?"** An idempotency key from the client (`clientId`), a unique constraint, and "on conflict, return the existing one", with a savepoint for the parallel case.
- **"Soft or hard delete?"** Soft for user content that other rows point at (notifications, reports), with partial indexes so it costs nothing in the hot paths, and a purge job later.
- **"How do you count characters?"** Pick a unit (here code points), enforce it in the database too (`char_length`), and tell the clients how to count the same way.
- **"Toggle endpoint or PUT/DELETE?"** PUT/DELETE: a retried toggle undoes itself.

## Learning Checklist

- [ ] I can list the 4 queries of a feed page and say which one would multiply without batching.
- [ ] I can explain the client-id pattern and why it needs a savepoint.
- [ ] I can explain why the like checks the post again after locking.
- [ ] I know when NOT to call `db.rollback()` in async SQLAlchemy.
- [ ] I can explain partial indexes and when PostgreSQL uses them.
- [ ] I can explain grapheme vs code point vs UTF-16 unit with "👍🏽".
- [ ] I can say why hashtag rows copy `created_at`.

## Future Improvements

- Edit a post (with an "edited" mark and maybe history).
- Replies to comments (threads), reposts/quotes.
- Purge job for soft-deleted posts and comments (Phase 8, with account deletion).
- Image uploads instead of URLs (Phase 6).
- Ranking ("top" feed) instead of pure recency.

## Next: Phase 4

The following feed at scale: seed 50,000 users and 2 million posts on a power-law graph, measure fan-out on read (today's query) against fan-out on write (precomputed timelines filled by a job) and a hybrid for celebrities; "N new posts"; and the hot-row experiment: 1,000 concurrent likes on one post with four counter designs.
