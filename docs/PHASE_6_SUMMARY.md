# Phase 6 Summary: Media Uploads

## Phase Goal

Replace "paste an image URL" (both apps today) with real photo uploads for posts and avatars, done the way production apps do it:
- the phone uploads **straight to object storage**; the bytes never pass through the API;
- the storage itself enforces the size and type it was promised;
- nothing a phone uploaded is published as-is: a worker **decodes** it, **rotates** it upright, **strips EXIF** (GPS!) and publishes freshly encoded variants;
- uploads nobody uses are cleaned up.

## What Was Implemented

| Area | Pieces |
| --- | --- |
| Storage | `app/core/storage.py`: `S3Storage` (boto3, any S3-compatible server), presigned POST forms, HEAD/GET/PUT/DELETE in threads, public URLs from `MEDIA_PUBLIC_BASE_URL`; `scripts/setup_storage.py` (bucket + public-read on `media/*`) |
| Dev storage | **RustFS 1.0.7** in Docker on Colima (`connecthub-storage`, ports 9000/9001), random credentials in `.env` |
| Uploads API | `POST /media/uploads` → upload form · `POST /media/{id}/complete` → checked and queued · `GET /media/{id}` → status and variant URLs |
| Processing | `app/domain/images.py` (Pillow: real format, pixel limit, orientation, RGB, JPEG variants without EXIF); `process_media` job; hourly `cleanup_media` |
| Attaching | `POST /posts {mediaId}`; `PATCH /me/profile {avatarMediaId}` (replacing an avatar releases the old one) |
| Responses | posts: `imageUrl`, new `thumbnailUrl`, `imageWidth`, `imageHeight`; `avatarUrl` everywhere is the uploaded avatar when there is one |
| Data | Migration `3409c338b83a`: `media` (PENDING → UPLOADED → READY / FAILED), variant keys + size copied onto `posts` and `users` |
| Errors | 413 `FILE_TOO_LARGE`, 409 `UPLOAD_MISSING`, 409 `MEDIA_NOT_READY`, 409 `MEDIA_IN_USE` |
| Tests | 250 (22 new), 2 clean runs, pyflakes clean |

## The Upload, Step by Step

```text
phone: POST /media/uploads {purpose: POST, contentType: image/jpeg, sizeBytes: 94791}
  API: media row PENDING, key = uploads/<me>/<media id>   (the SERVER picks the key)
       presigned POST policy: this key, image/jpeg, 1..94791 bytes, 15 minutes
   -> {mediaId, upload: {url, fields}, maxBytes, expiresAt}

phone: POST <url> multipart: fields..., file          -> the STORAGE checks the policy -> 204

phone: POST /media/{id}/complete
  API: HEAD the object (exists? not bigger than announced?) -> UPLOADED -> enqueue process_media

worker: download -> Pillow in a thread: real format? <= 40 MP? decode, rotate by EXIF, to RGB
        -> media/<id>/large.jpg (fits 1600) + thumb.jpg (fits 480)    [avatars: 400x400 + 96x96 squares]
        -> delete the original -> READY (or FAILED + a reason the app can show)

phone: GET /media/{id} until READY  (~0.3-0.5 s measured)   -> POST /posts {content, mediaId}
```

## Decisions (and why)

- **RustFS instead of MinIO.** The plan said MinIO, but in 2025 MinIO stopped publishing community images: Docker Hub answered "repository does not exist" and quay.io answered 401. The options left were a frozen `bitnamilegacy/minio` build (July 2025, no more security fixes) or **RustFS** (Apache-2.0, maintained, 1.0.7 from 26 November). RustFS passed every check we need (below). Nothing in the code is RustFS-specific: the same boto3 calls work on AWS S3, Cloudflare R2 and others.
- **Presigned POST, not PUT.** A POST *policy* lets the storage enforce the size and Content-Type, and the host name isn't signed. Tested: a form signed for `localhost` works when sent to `127.0.0.1`. So the Android emulator and the iOS simulator can each use their own name for the Mac.
- **The size limit is the declared size.** The live check showed the first version only enforced the global 10 MB: a phone announcing 1 KB could upload 9 MB. The policy now caps the upload at the announced size, and `complete` checks it again (defense in depth).
- **The server picks the key**, so nobody can overwrite another person's file.
- **Two areas in one bucket:** `uploads/` is private (unchecked bytes), `media/` is public-read with `Cache-Control: public, max-age=31536000, immutable` (a new image gets a new id, so a URL's bytes never change: perfect for CDNs and phone caches).
- **Posts and users copy the variant keys** when an image is attached, so a feed page needs no join, and **URLs are built at response time** from `MEDIA_PUBLIC_BASE_URL`: moving to a CDN changes one setting.
- **`imageWidth` / `imageHeight` in the post card:** the app reserves the right space before the image downloads, so the feed doesn't jump.
- **JPEG, PNG, WebP only; HEIC is converted on the phone** (`UIImage.jpegData`): Pillow can't decode HEIC without an extra native plugin, and every iPhone can export JPEG.
- **An image is used once.** Two posts can't share an upload (`MEDIA_IN_USE`); upload it again to post it again.

## Verified Against the Real Storage (RustFS)

| Check | Result |
| --- | --- |
| presigned POST within the policy | 204 |
| a bigger file than the policy allows | **400 EntityTooLarge** (5,000 bytes against an announced 1,000) |
| a different Content-Type than the policy | 400 |
| `uploads/...` read anonymously | 403 |
| `media/...` read anonymously | 200 with the immutable cache header |
| a form signed for `localhost`, sent to `127.0.0.1` | 204 |
| the whole flow through the API + worker | 3000×2000 photo with GPS → READY in ~0.5 s → 1600×1067, **0 EXIF tags**; avatar 400×400 |

Afterwards every live-check post, media row and storage object was removed (the bucket is empty), demo's seed avatar was restored, and the reconciler repaired the counters the cleanup bypassed.

## Backend Concepts Demonstrated

1. **Direct-to-storage uploads with presigned POST policies:** the API authorizes, the storage enforces, the bytes skip the API.
2. **Never trust the client's description of a file:** the real type from the bytes (magic numbers), the size from the storage (HEAD), the pixel count from the header before decoding.
3. **Decompression bombs:** refuse more than `MEDIA_MAX_PIXELS` (40 MP) from the header, before decoding anything.
4. **EXIF:** orientation applied, then all metadata dropped; only the color profile (ICC) is kept.
5. **Re-encoding as sanitizing:** only pixels survive, so files crafted against image decoders never reach other phones.
6. **CPU work off the event loop:** Pillow and boto3 run through `asyncio.to_thread`.
7. **An upload state machine** (PENDING → UPLOADED → READY / FAILED) with idempotent steps, row locks for attaching, and a cleanup job for abandoned uploads.
8. **Immutable, cacheable URLs** and a configurable public base URL (CDN-ready).

## Important Files

| File | What to look at |
| --- | --- |
| `app/core/storage.py` | why POST not PUT; the two areas; threads for boto3 |
| `app/domain/images.py` | the four steps: trust nothing, count pixels, rotate then drop EXIF, re-encode |
| `app/models/media.py` | the states; why keys are copied onto posts and users |
| `app/services/media_service.py` | `create_upload`, `complete` (HEAD + size), `take` (lock, owner, purpose, READY, once) |
| `app/jobs/media_jobs.py` | `process_media`, `cleanup_media` |
| `tests/test_media.py` | GPS stripped, orientation, transparency, refusals, attach rules, cleanup |
| `scripts/setup_storage.py` | the Docker command for RustFS, and why not MinIO |

## Tests

250 tests. Sabotage checks (each made a test fail):

| Broken on purpose | Caught by |
| --- | --- |
| EXIF copied into the variants | `test_gps_and_all_exif_are_removed` |
| no `exif_transpose` | `test_orientation_is_applied_before_exif_is_dropped` |
| no pixel limit | `test_too_many_pixels_is_refused_before_decoding` |
| no format check (GIF declared as PNG) | `test_other_formats_are_refused_whatever_the_declared_type` |
| `complete` without HEAD | `test_complete_needs_the_file_and_is_idempotent` |
| one image on two posts | `test_attach_rules` |

Found while building:
- **The rollback lesson, a fourth time:** a repeated `complete` returned 500 because `rollback()` expired the media row before the response was built.
- A "damaged JPEG" test cut the file inside its header, so it was really "not an image". The test now cuts it in the middle of the pixel data.
- `create_bucket` "succeeds" on a bucket you already own (RustFS, like AWS us-east-1), so the setup script checks with HEAD first.

## For the Apps (Phase 8B)

- Upload with a multipart POST: all `fields` first, then the file as `file`. Android: OkHttp `MultipartBody`. iOS: URLSession with a multipart body.
- **Android emulator:** run `adb reverse tcp:9000 tcp:9000` so `http://localhost:9000` (the default `MEDIA_PUBLIC_BASE_URL`) reaches the Mac's storage, and allow cleartext HTTP to localhost in the network security config. The iOS simulator reaches `localhost:9000` directly.
- Show the post card's aspect ratio from `imageWidth`/`imageHeight` before the image loads; use `thumbnailUrl` in grids.
- Poll `GET /media/{id}` (e.g. every 300 ms, up to 10 s) between `complete` and posting.

## Interview Notes

- **"How do you handle image uploads?"** Presigned direct-to-storage uploads with a policy (size, type, key), a server-side completion check, async processing (validate by content, cap pixels, rotate, strip metadata, re-encode, resize), immutable public variants behind a CDN, private originals deleted, and cleanup of abandoned uploads.
- **"Why not just accept the file in the API?"** It ties up an API worker and its bandwidth for the whole upload, and multiplies the traffic (phone → API → storage).
- **"What's in EXIF and why remove it?"** GPS coordinates, the camera serial and the capture time: a home address leak on every selfie.
- **"How do you stop a 1 KB 'image' from taking 8 GB of RAM?"** Check the dimensions in the header against a pixel budget before decoding.

## Learning Checklist

- [ ] I can explain presigned POST vs presigned PUT and why POST was chosen.
- [ ] I can list what the phone claims and how each claim is checked.
- [ ] I can explain a decompression bomb and where the check sits.
- [ ] I can explain why orientation must be applied before EXIF is dropped.
- [ ] I can explain why the variant URLs are immutable and what that gives a CDN.
- [ ] I can explain why posts store keys and not URLs.

## Future Improvements

- Several images per post (a `post_media` table with a position).
- WebP/AVIF variants for browsers that accept them; blurhash placeholders.
- Video (transcoding is a different, bigger job).
- Purge images of deleted posts and accounts (Phase 8, with account deletion).
- Content moderation of images (a classifier step in `process_media`).

## Next: Phase 7

Real-time chat with **Socket.IO**: direct conversations, messages numbered per conversation with client message ids (exactly once), presence, socket delivery when you're online and FCM push when you're not (with the ack fallback), typing indicators, read receipts, unread counts, catch-up after reconnecting, Redis between server processes, and a dev chat bot.
