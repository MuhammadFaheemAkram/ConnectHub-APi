# Phase 7 Summary: Real-Time Chat (Socket.IO)

## Phase Goal

Real one-to-one chat, built the way production messengers are:
- messages are sent and received over a **Socket.IO** connection the app keeps open while it is in the foreground;
- every message gets a **number per conversation** and is saved **exactly once**, even when the phone retries;
- the server knows who is **online**. An online person gets the message over the socket. Anyone else gets an **FCM push**;
- a phone that looks online but has a dead socket still gets the push a few seconds later;
- it works with **several server processes** (Redis connects them);
- typing indicators, ✓✓ / "Seen" receipts, unread counts, mute, and catch-up after reconnecting.

## What Was Implemented

| Area | Pieces |
| --- | --- |
| Data | Migration `252b7db29dec`: `conversations` (DIRECT, unique `direct_key`, `last_seq`, `last_activity_at`), `conversation_members` (`last_read_seq`, `last_delivered_seq`, `last_pushed_seq`, `muted`), `messages` (UNIQUE `(conversation_id, seq)`, UNIQUE `(sender_id, client_message_id)`, text 1..2000) |
| Service | `app/services/chat_service.py`: find-or-create, send (row lock → seq), history (`afterSeq` / `beforeSeq`), delivered/read positions that only move forward, unread counts, mute; blocks close the chat |
| Socket server | `app/realtime/server.py`: `python-socketio` ASGI app wrapped around FastAPI at `/socket.io`; token auth on connect; one room per user; events `message:send` (with ack), `message:delivered`, `read`, `typing` |
| Presence | `app/realtime/presence.py`: Redis set of a user's socket ids + one expiring key per socket (60 s, refreshed every 20 s); fails open to "offline" (so a push is sent) |
| Delivery | `app/realtime/delivery.py` + `app/jobs/chat_jobs.py`: socket to the recipient and the sender's other devices; `chat_push_fallback` queued now (offline) or after `CHAT_ACK_TIMEOUT_SECONDS` (online) |
| Several processes | `AsyncRedisManager` (pub/sub channel `connecthub-socketio`); the worker emits through a write-only manager |
| Live Activity badge | `process_activity` emits `notification:new {unreadCount}` to the recipient's open apps |
| REST | `/conversations` (list, open, unread-count, one chat, messages GET/POST, read, mute) |
| Scripts | `chat_bot.py` (a seeded person who answers), `check_cluster.py` (two processes), `load_sockets.py` (many sockets) |
| Tests | 269 (19 new) with real Socket.IO clients against a real uvicorn server, 3 clean runs, pyflakes clean |

## The Delivery Rule

```text
Sara sends "Hi" (socket message:send, or REST POST .../messages)
  API: lock the conversation row -> seq = last_seq + 1 -> insert (sender, clientMessageId unique)
       -> ack {ok, message} to Sara's phone
       -> "message:new" to Omar's room (all his open devices) + Sara's OTHER devices
       -> is Omar online?  yes: chat_push_fallback in 5 s   no: chat_push_fallback now

Omar's phone receives it -> "message:delivered {seq}"  -> last_delivered_seq = seq -> Sara sees ✓✓
Omar opens the chat      -> "read {seq}"               -> last_read_seq = seq     -> Sara sees "Seen"

chat_push_fallback(message), for Omar:
  delivered already (last_delivered_seq >= seq)   -> nothing: the socket did its job
  pushed already (last_pushed_seq >= seq)         -> nothing: a duplicate job
  chat muted / Sara muted or blocked / push off   -> nothing
  otherwise -> FCM to each of Omar's devices: title "Sara Ahmed", body "Hi",
               collapse key chat:<conversation> (one notification per chat), channel "messages",
               badge = unread chats + unread Activity
```

**Whether to show a banner is the app's decision**, because only the app knows which screen is open: no banner on that chat's screen, an in-app banner anywhere else, and the OS notification (from FCM) when the app isn't connected.

## Decisions (and why)

- **Numbers per conversation, assigned under a row lock.** `SELECT ... FOR UPDATE` on the conversation, then `last_seq + 1`. Twenty messages sent at the same moment get 1..20 with no gaps or repeats. With the numbers, everything else becomes simple: "give me what's after 41", "read up to 57", "delivered up to 60".
- **`clientMessageId` makes sending exactly-once.** The phone creates a UUID before sending and keeps it through retries. A resend returns the saved message (same seq) and delivers it again, which also covers "the server died between saving and emitting". A parallel resend that loses the race lands in a SAVEPOINT, so the lock and the transaction survive.
- **Positions instead of per-message flags.** One `last_delivered_seq` and one `last_read_seq` per member, updated with `greatest(old, new)` and capped at `last_seq`. A late or repeated receipt can never move them back, and unread = `last_seq − last_read_seq`, with no counting of rows.
- **The phone confirms delivery (`message:delivered`).** Without that, the server would only know it *sent* the frame. A socket that died in a tunnel looks online for up to a heartbeat, and the confirmation plus the 5 s fallback turns that into "a push a few seconds late" instead of "a lost notification".
- **Presence fails open.** If Redis can't answer, the user counts as offline and gets a push. A duplicate notification is better than a missing one.
- **Short heartbeats** (ping every 10 s, timeout 5 s), so a dead socket is noticed in ~15 s; the ack fallback covers the gap.
- **The sending socket doesn't get its own message back** (`skip_sid`): it has the ack. The sender's *other* devices do get it, so a tablet shows what the phone sent.
- **A REST send exists too** (`POST /conversations/{id}/messages`): same rules, same delivery, for a share sheet or a retry while the socket reconnects.
- **Blocks close the chat both ways:** sending fails with `BLOCKED`, and the chat disappears from the list.

### Changed from the plan

- **No `chat:focus` / `chat:blur` events.** The app decides banners itself and marks messages read with `read {seq}`, which is all the server needs. Fewer events and less state on the server.
- **No `installationId` in the socket auth.** The token is enough to find the user's room, and push tokens are already per installation.
- **Receipts are `message:delivered` + `read`** (positions), not one acknowledgement per message.

## Verified Live

| Check | Result |
| --- | --- |
| **Two server processes** (`check_cluster.py`): demo on :8006, maya on :8007 | message arrived through Redis in **13.7 ms**; the receipt and typing went back the other way; presence written by :8007 and read by the script |
| **Chat bot** (maya on :8007), demo sends on :8006 | demo received the reply, plus `receipt` and `typing` |
| **Push fallback with the worker** (log push sender, a test device for maya) | offline → **1 push at once**; online + confirmed → **0 pushes**; online but silent → **1 push after 5 s** |
| **Load, one process** (`load_sockets.py`) | 2,000 sockets opened in 2.8 s; every message reached all 2,000 (0 missing); last socket p50 58 ms / p95 122 ms; memory +27 MB (~15–50 KB per socket across runs) |

What the load test showed: the cost is **CPU per frame** (~85 µs to send one frame to one socket in Python), not open connections. 2,000 idle sockets are cheap. One message to 2,000 sockets is 2,000 frames (~170 ms of one core), which also delays that process's other work (the sender's ack). In real chat a message goes to 2–4 devices, so one process handles roughly **10,000+ frames per second**. Past that, you add processes behind the Redis manager (Phase 8 runs two).

The live checks left a short conversation between demo and maya in the dev database. The test device was removed.

## Backend Concepts Demonstrated

1. **WebSockets with Socket.IO:** connection auth, rooms, acks (request/response over a socket), heartbeats, reconnection.
2. **Horizontal scaling of sockets:** each process holds only its own sockets. A Redis pub/sub manager carries emits between processes, and a write-only manager lets the worker emit.
3. **Presence** with expiring keys (a crashed process's sockets disappear on their own) and a heartbeat refresh.
4. **Ordering under concurrency:** a per-conversation sequence under a row lock.
5. **Exactly-once from at-least-once:** client-generated ids + a unique constraint + SAVEPOINT for the race.
6. **Monotonic positions** with `greatest()` instead of per-message state.
7. **Delivery guarantees across two channels:** socket first, confirmed delivery, a delayed push job that checks the confirmation.
8. **Push hygiene for chat:** collapse keys, a pushed-once marker, mute and settings, a badge count.

## Important Files

| File | What to look at |
| --- | --- |
| `app/services/chat_service.py` | `send` (the lock, the seq, the savepoint), `_move` (greatest + cap), `history` |
| `app/realtime/server.py` | connect auth, the four events, errors in the ack |
| `app/realtime/delivery.py` | the delivery rule in 15 lines |
| `app/realtime/presence.py` | the set + expiring keys, failing open |
| `app/realtime/emitter.py` | emitting from the API process vs from the worker |
| `app/jobs/chat_jobs.py` | when NOT to push |
| `app/main.py` | `socketio.ASGIApp` wrapping FastAPI |
| `tests/test_chat.py` | real socket clients: send/receive, receipts, typing, presence, the three delivery cases |
| `scripts/chat_bot.py` | a reference client (what the apps must do) |

## Tests

269 tests. Sabotage checks (each change made a test fail):

| Broken on purpose | Caught by |
| --- | --- |
| no row lock when numbering | `test_twenty_messages_at_once_get_twenty_numbers` |
| the read position may go back | `test_unread_counts_and_read_never_goes_back` |
| no block check on send | `test_blocks_close_the_conversation` |
| the push ignores the delivery confirmation | `test_online_and_confirmed_means_no_push` |
| no pushed-once check | `test_pushed_once_and_muting_silences` |
| online/offline delays swapped | `test_offline_means_push_now` (+2 more) |
| the sending socket gets its own message | `test_send_and_receive_over_sockets` |

Found while building:
- **The pushed-once sabotage was not caught at first.** The test ran the "duplicate job" without the fake push sender, so a second push went to the log sender and wasn't counted. Fixed by passing the fake sender. This is why the sabotage checks exist.
- The live check first showed "0 pushes" for an offline user. The server was right: the check's own device registration had failed (the installation id must be a UUID), so there was no device to push to.

## For the Apps (Phase 8B)

- Use the official clients: **socket.io-client-java** on Android and **socket.io-client-swift** on iOS. Connect with `auth: {token}` and transport `websocket`.
- **Connect when the app comes to the foreground and disconnect when it goes to the background** (Android `ProcessLifecycleOwner`, iOS `scenePhase`). In the background, FCM takes over.
- **On every `message:new`:** drop it if its seq is already stored, otherwise store it and send `message:delivered {seq}` at once. Send `read {seq}` when that chat is on screen. Show a banner unless that chat is open.
- **Send:** create a `clientMessageId` (UUID) first, show the message as "sending", emit `message:send` and wait for the ack. On timeout, keep it in an outbox and resend with the **same** id after reconnecting.
- **After reconnecting:** `GET /conversations`, then `GET .../messages?afterSeq=<newest stored>` for each chat that moved.
- A token that expires while connected: the reconnect fails with an auth error, so refresh the token and reconnect.
- Run `python -m scripts.chat_bot` to have maya answer on a one-phone demo.

## Interview Notes

- **"How would you design WhatsApp-style chat?"** Persistent connections to stateless chat servers, a pub/sub layer between them, presence with TTL keys, a per-conversation sequence, client message ids for idempotency, delivered/read positions, and push for offline users with a confirmation-based fallback.
- **"How do you keep message order?"** A sequence assigned under a lock per conversation, not timestamps. Clocks differ, and two messages can share a millisecond.
- **"How do you avoid duplicate messages on retry?"** The client generates the id, a unique constraint enforces it, and a resend returns the original.
- **"How do you scale WebSockets?"** Sticky connections and many processes, with Redis (or Kafka/NATS) pub/sub to route emits to the process holding the socket. Capacity is mostly frames per second, not connection count.
- **"How do you know a message was delivered?"** The recipient's device confirms it. A sent frame proves nothing.

## Learning Checklist

- [ ] I can explain why the seq is assigned under `FOR UPDATE` and what happens without it.
- [ ] I can explain how `clientMessageId` makes a retry safe, including the race between two resends.
- [ ] I can explain the three delivery cases (offline, online and confirmed, online and silent).
- [ ] I can explain why presence uses one expiring key per socket.
- [ ] I can explain how a message gets from a socket on process A to a socket on process B.
- [ ] I can explain why the load limit is frames per second, not open sockets.

## Future Improvements

- Group chats (`kind GROUP`, more members; the seq and positions already work for N members).
- Images in chat (reuse Phase 6's uploads with a `CHAT` purpose).
- Delete for everyone / edit, with a tombstone event.
- End-to-end encryption (the Signal protocol): the server would store only ciphertext and could no longer push the text.
- Rate limits on messages (Phase 8).

## Next: Phase 8

Safety and production: reports, rate limits on posts, comments, messages and follows, account deletion as a job, Docker Compose with two API processes, the worker, Postgres, Redis and RustFS, Prometheus metrics (open sockets, push results, queue depth, fan-out lag), graceful socket shutdown, and a mixed load test.
