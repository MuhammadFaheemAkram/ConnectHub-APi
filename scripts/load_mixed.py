"""
MIXED LOAD TEST (Phase 8): many people using the app at once, through the
load balancer, against the Docker Compose stack (two API replicas).

    docker compose up -d
    DB=postgresql+asyncpg://connecthub_api_user:<POSTGRES_PASSWORD>@127.0.0.1:5442/connecthub_db
    python -m scripts.load_mixed --db-url $DB --users 300 --duration 60

1. SEEDS (once; reused next time): N people "load_<n>" directly in the
   database, each following ~30 others, with correct follower counts. Access
   tokens are made with JWT_SECRET_KEY (no 300 logins: those would test
   Argon2 and the login limit, not the app).
2. RUNS each person as a loop with ~1 s of "reading time" between actions:

        42%  GET  /feed?scope=following       10%  GET /feed?scope=everyone
        16%  PUT  /posts/{id}/like             5%  POST /posts
         5%  POST /posts/{id}/comments         8%  GET /notifications
         7%  GET  /search/people?q=            7%  GET /users/{id}

   and a quarter of them also CHAT: pairs with a socket each (through
   nginx, so the two ends usually sit on different replicas), sending a
   message every ~2 s and timing the ack and the arrival at the other end.
3. PRINTS per action: count, p50 / p95 / p99, server errors, 429s; and for
   chat: acks, deliveries, missing ones, resends after a reconnect.

--restart-at 25 stops ONE API replica 25 s in and starts it again (a rolling
deploy): the numbers then show what users notice (errors, socket reconnects).
"""

import argparse
import asyncio
import random
import subprocess
import time
import uuid
from collections import defaultdict

import httpx
import socketio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.security import create_access_token, hash_password

WORDS = ["coffee", "kotlin", "swift", "postgres", "weekend", "hiking", "music", "travel", "design", "android"]
MIX = [
    ("feed_following", 42),
    ("feed_everyone", 10),
    ("like", 16),
    ("post", 5),
    ("comment", 5),
    ("notifications", 8),
    ("search", 7),
    ("profile", 7),
]


# ------------------------------------------------------------------ seeding


async def seed(db_url: str, count: int) -> list[str]:
    engine = create_async_engine(db_url)
    async with engine.begin() as connection:
        existing = list((await connection.execute(text("SELECT id FROM users WHERE handle LIKE 'load\\_%' ORDER BY handle"))).scalars())
        if len(existing) >= count:
            await engine.dispose()
            return [str(user_id) for user_id in existing[:count]]
        print(f"seeding {count} people ...")
        password_hash = await hash_password(uuid.uuid4().hex)  # nobody logs in as them
        ids = [uuid.uuid4() for _ in range(count)]
        await connection.execute(
            text(
                "INSERT INTO users (id, email, name, handle, hashed_password, created_at, updated_at) "
                "VALUES (:id, :email, :name, :handle, :hash, now(), now()) ON CONFLICT DO NOTHING"
            ),
            [
                {"id": ids[n], "email": f"load{n}@load.test", "name": f"Load Tester {n}", "handle": f"load_{n}", "hash": password_hash}
                for n in range(count)
            ],
        )
        await connection.execute(
            text("INSERT INTO user_settings (user_id) SELECT id FROM users WHERE handle LIKE 'load\\_%' ON CONFLICT DO NOTHING")
        )
        follows = set()
        for n in range(count):
            for other in random.sample(range(count), min(30, count - 1)):
                if other != n:
                    follows.add((ids[n], ids[other]))
        await connection.execute(
            text("INSERT INTO follows (follower_id, followee_id, created_at) VALUES (:a, :b, now()) ON CONFLICT DO NOTHING"),
            [{"a": a, "b": b} for a, b in follows],
        )
        await connection.execute(
            text(
                "UPDATE users u SET followers_count = (SELECT count(*) FROM follows WHERE followee_id = u.id), "
                "following_count = (SELECT count(*) FROM follows WHERE follower_id = u.id) WHERE handle LIKE 'load\\_%'"
            )
        )
        existing = list((await connection.execute(text("SELECT id FROM users WHERE handle LIKE 'load\\_%' ORDER BY handle"))).scalars())
    await engine.dispose()
    return [str(user_id) for user_id in existing[:count]]


# ------------------------------------------------------------------ measuring


class Stats:
    def __init__(self):
        self.times = defaultdict(list)
        self.server_errors = defaultdict(int)
        self.limited = defaultdict(int)
        self.network_errors = defaultdict(int)
        self.chat = defaultdict(list)
        self.counts = defaultdict(int)

    def report(self, seconds: float) -> None:
        total = sum(len(values) for values in self.times.values())
        print(f"\n{total} HTTP requests in {seconds:.0f} s = {total / seconds:.0f} per second")
        print(f"{'action':<16}{'count':>7}{'p50 ms':>9}{'p95 ms':>9}{'p99 ms':>9}{'5xx':>6}{'429':>6}{'net':>6}")
        for action, _ in MIX:
            values = sorted(self.times[action])
            if not values:
                continue
            print(
                f"{action:<16}{len(values):>7}{_pct(values, 0.5):>9.1f}{_pct(values, 0.95):>9.1f}{_pct(values, 0.99):>9.1f}"
                f"{self.server_errors[action]:>6}{self.limited[action]:>6}{self.network_errors[action]:>6}"
            )
        acks = sorted(self.chat["ack"])
        arrivals = sorted(self.chat["arrival"])
        if acks:
            print(f"\nchat: {len(acks)} messages acked, {len(arrivals)} arrived at the other phone")
            print(f"  ack      p50 {_pct(acks, 0.5):.1f} ms  p95 {_pct(acks, 0.95):.1f} ms  p99 {_pct(acks, 0.99):.1f} ms")
            if arrivals:
                print(f"  arrival  p50 {_pct(arrivals, 0.5):.1f} ms  p95 {_pct(arrivals, 0.95):.1f} ms  p99 {_pct(arrivals, 0.99):.1f} ms")
        for name in ("missing", "resent", "duplicates", "disconnects", "reconnects", "send_failed"):
            print(f"  {name}: {self.counts[name]}")


def _pct(values, share):
    return values[min(len(values) - 1, int(len(values) * share))]


# ------------------------------------------------------------------ people


async def person(base: str, user_id: str, everyone: list[str], stats: Stats, stop_at: float) -> None:
    headers = {"Authorization": f"Bearer {create_access_token(uuid.UUID(user_id))}"}
    recent_posts: list[str] = []
    actions = [name for name, weight in MIX for _ in range(weight)]
    async with httpx.AsyncClient(base_url=base, headers=headers, timeout=10) as http:
        await asyncio.sleep(random.random() * 2)  # don't all start in the same millisecond
        while time.perf_counter() < stop_at:
            action = random.choice(actions)
            started = time.perf_counter()
            try:
                response = await _do(http, action, recent_posts, everyone)
            except httpx.HTTPError:
                stats.network_errors[action] += 1
                await asyncio.sleep(1)
                continue
            if response is None:
                continue
            stats.times[action].append((time.perf_counter() - started) * 1000)
            if response.status_code >= 500:
                stats.server_errors[action] += 1
            elif response.status_code == 429:
                stats.limited[action] += 1
            elif action.startswith("feed") and response.status_code == 200:
                ids = [item["id"] for item in response.json()["items"]]
                if ids:
                    recent_posts[:] = ids[:20]
            await asyncio.sleep(random.uniform(0.5, 1.5))


async def _do(http, action, recent_posts, everyone):
    if action == "feed_following":
        return await http.get("/api/v1/feed", params={"scope": "following", "limit": 20})
    if action == "feed_everyone":
        return await http.get("/api/v1/feed", params={"scope": "everyone", "limit": 20})
    if action == "notifications":
        return await http.get("/api/v1/notifications")
    if action == "search":
        return await http.get("/api/v1/search/people", params={"q": random.choice(["load", "tester", "load_1", "lod"])})
    if action == "profile":
        return await http.get(f"/api/v1/users/{random.choice(everyone)}")
    if action == "post":
        content = f"Thinking about {random.choice(WORDS)} and #{random.choice(WORDS)} today"
        return await http.post("/api/v1/posts", json={"content": content, "clientId": str(uuid.uuid4())})
    if not recent_posts:
        return None
    post_id = random.choice(recent_posts)
    if action == "like":
        return await http.put(f"/api/v1/posts/{post_id}/like")
    return await http.post(f"/api/v1/posts/{post_id}/comments", json={"text": f"Nice! {random.choice(WORDS)}"})


async def chat_pair(base: str, a: str, b: str, stats: Stats, stop_at: float) -> None:
    """Two people chatting: a sends, b's phone confirms delivery. Survives reconnects."""
    tokens = {user: create_access_token(uuid.UUID(user)) for user in (a, b)}
    async with httpx.AsyncClient(base_url=base, headers={"Authorization": f"Bearer {tokens[a]}"}, timeout=10) as http:
        response = await http.post("/api/v1/conversations", json={"userId": b})
        if response.status_code != 200:
            stats.counts["send_failed"] += 1
            return
        chat = response.json()["id"]

    sent_at: dict[int, float] = {}
    received_at: dict[int, float] = {}  # the other phone often has it BEFORE the sender's ack returns
    seen: set[int] = set()
    sender = socketio.AsyncClient(reconnection=True, reconnection_delay=0.5, reconnection_delay_max=2)
    receiver = socketio.AsyncClient(reconnection=True, reconnection_delay=0.5, reconnection_delay_max=2)

    for client in (sender, receiver):
        @client.event
        async def disconnect(reason=None):
            stats.counts["disconnects"] += 1

        @client.event
        async def connect():
            stats.counts["reconnects"] += 1

    @receiver.on("message:new")
    async def on_new(message):
        if message["conversationId"] != chat or message["senderId"] == b:
            return
        seq = message["seq"]
        if seq in seen:
            stats.counts["duplicates"] += 1  # a resend delivered again: the app ignores it by seq
            return
        seen.add(seq)
        received_at[seq] = time.perf_counter()
        try:
            await receiver.emit("message:delivered", {"conversationId": chat, "seq": seq})
        except Exception:  # noqa: BLE001 - reconnecting
            pass

    await asyncio.sleep(random.random() * 3)  # phones don't all connect in the same millisecond
    # retry=True: a failed FIRST connect is retried with backoff, as the apps do.
    await sender.connect(base, auth={"token": tokens[a]}, transports=["websocket"], wait_timeout=10, retry=True)
    await receiver.connect(base, auth={"token": tokens[b]}, transports=["websocket"], wait_timeout=10, retry=True)
    stats.counts["reconnects"] -= 2  # the first connects aren't reconnects
    acked: list[int] = []
    try:
        while time.perf_counter() < stop_at:
            client_id = str(uuid.uuid4())
            payload = {"conversationId": chat, "clientMessageId": client_id, "text": f"hey {random.choice(WORDS)}"}
            for attempt in range(10):
                started = time.perf_counter()
                try:
                    answer = await sender.call("message:send", payload, timeout=5)
                except Exception:  # noqa: BLE001 - not connected / timed out: like an app, keep it and resend
                    stats.counts["resent"] += 1
                    await asyncio.sleep(1)
                    continue
                if answer.get("ok"):
                    seq = answer["message"]["seq"]
                    sent_at.setdefault(seq, started)
                    stats.chat["ack"].append((time.perf_counter() - started) * 1000)
                    acked.append(seq)
                else:
                    stats.counts["send_failed"] += 1
                break
            await asyncio.sleep(random.uniform(1.5, 2.5))
        await asyncio.sleep(2)  # the last ones still travelling
    finally:
        stats.counts["missing"] += len(set(acked) - seen)
        for seq, arrived in received_at.items():
            if seq in sent_at:
                stats.chat["arrival"].append((arrived - sent_at[seq]) * 1000)
        for client in (sender, receiver):
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001
                pass


async def restart_one_replica(after: float) -> None:
    await asyncio.sleep(after)
    name = subprocess.run(
        ["docker", "compose", "ps", "-q", "api"], capture_output=True, text=True
    ).stdout.split()[0]
    print(f"\n[{after:.0f} s] stopping one API replica ({name[:12]}) ...", flush=True)
    started = time.perf_counter()
    await asyncio.to_thread(subprocess.run, ["docker", "stop", name], capture_output=True)
    print(f"[stopped in {time.perf_counter() - started:.1f} s] starting it again ...", flush=True)
    await asyncio.to_thread(subprocess.run, ["docker", "start", name], capture_output=True)
    print("[started]", flush=True)


async def main(arguments) -> None:
    everyone = await seed(arguments.db_url, arguments.users)
    stats = Stats()
    stop_at = time.perf_counter() + arguments.duration
    tasks = [person(arguments.base, user, everyone, stats, stop_at) for user in everyone]
    chatters = everyone[: arguments.users // 4]
    for index in range(0, len(chatters) - 1, 2):
        tasks.append(chat_pair(arguments.base, chatters[index], chatters[index + 1], stats, stop_at))
    if arguments.restart_at:
        tasks.append(restart_one_replica(arguments.restart_at))
    print(f"{len(everyone)} people ({len(chatters) // 2} chatting pairs) for {arguments.duration} s against {arguments.base}")
    started = time.perf_counter()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    failures = [result for result in results if isinstance(result, Exception)]
    stats.report(time.perf_counter() - started)
    if failures:
        print(f"\n{len(failures)} simulated people stopped with an error, e.g. {failures[0]!r}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", default="http://localhost:8086")
    parser.add_argument("--db-url", required=True)
    parser.add_argument("--users", type=int, default=300)
    parser.add_argument("--duration", type=int, default=60)
    parser.add_argument("--restart-at", type=float, default=0)
    asyncio.run(main(parser.parse_args()))
