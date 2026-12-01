"""
SOCKET LOAD CHECK (Phase 7): how many open sockets, and how fast is a message?

    ulimit -n 10240
    uvicorn app.main:app --port 8006 &
    python -m scripts.load_sockets --sockets 1000 --messages 50

What it does:
  1. opens N sockets as maya (like N devices; each one is a real WebSocket
     with its own heartbeat and presence key), in batches of 100;
  2. demo sends M messages over its own socket, one at a time;
  3. for each message it times: the ACK (saved + numbered) and the moment
     the LAST of maya's N sockets received it (the fan-out).
  4. prints the server's memory (RSS) before and after the sockets opened.

The numbers are for ONE process on a laptop; Phase 8 runs two behind a proxy.
Leaves one conversation between demo and maya in the dev database.
"""

import argparse
import asyncio
import statistics
import subprocess
import time
import uuid

import httpx
import socketio

from app.core.config import settings


async def login(server: str, email: str) -> tuple[str, dict]:
    async with httpx.AsyncClient(base_url=server) as http:
        response = await http.post("/api/v1/auth/login", data={"username": email, "password": settings.demo_user_password})
        response.raise_for_status()
        token = response.json()["access_token"]
        me = (await http.get("/api/v1/me", headers={"Authorization": f"Bearer {token}"})).json()
        return token, me


def server_rss_mb(port: int) -> float | None:
    """The memory of the process listening on the port (macOS / Linux, via lsof + ps)."""
    try:
        pid = subprocess.run(["lsof", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"], capture_output=True, text=True).stdout.split()[0]
        rss_kb = subprocess.run(["ps", "-o", "rss=", "-p", pid], capture_output=True, text=True).stdout.strip()
        return int(rss_kb) / 1024
    except (IndexError, ValueError):
        return None


def percentile(values: list[float], share: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * share))]


async def main(server: str, sockets: int, messages: int) -> None:
    port = int(server.rsplit(":", 1)[1])
    demo_token, _ = await login(server, "demo@connecthub.app")
    maya_token, maya = await login(server, "maya@connecthub.app")
    async with httpx.AsyncClient(base_url=server, headers={"Authorization": f"Bearer {demo_token}"}) as http:
        chat = (await http.post("/api/v1/conversations", json={"userId": maya["id"]})).json()["id"]

    rss_before = server_rss_mb(port)
    arrivals: dict[int, list[float]] = {}
    clients: list[socketio.AsyncClient] = []

    def make_client() -> socketio.AsyncClient:
        client = socketio.AsyncClient(reconnection=False)

        @client.on("message:new")
        async def on_message(message):
            arrivals.setdefault(message["seq"], []).append(time.perf_counter())

        return client

    started = time.perf_counter()
    for first in range(0, sockets, 100):
        batch = [make_client() for _ in range(min(100, sockets - first))]
        await asyncio.gather(*(c.connect(server, auth={"token": maya_token}, transports=["websocket"]) for c in batch))
        clients.extend(batch)
    connect_seconds = time.perf_counter() - started
    await asyncio.sleep(1)
    rss_after = server_rss_mb(port)
    print(f"{len(clients)} sockets open in {connect_seconds:.1f} s")
    if rss_before and rss_after:
        print(f"server memory: {rss_before:.0f} MB -> {rss_after:.0f} MB (~{(rss_after - rss_before) * 1024 / len(clients):.0f} KB per socket)")

    demo = socketio.AsyncClient(reconnection=False)
    await demo.connect(server, auth={"token": demo_token}, transports=["websocket"])
    acks, fanouts, missing = [], [], 0
    try:
        for number in range(messages):
            sent_at = time.perf_counter()
            ack = await demo.call(
                "message:send", {"conversationId": chat, "clientMessageId": str(uuid.uuid4()), "text": f"load {number}"}, timeout=10
            )
            acks.append((time.perf_counter() - sent_at) * 1000)
            seq = ack["message"]["seq"]
            deadline = time.perf_counter() + 5
            while len(arrivals.get(seq, [])) < len(clients) and time.perf_counter() < deadline:
                await asyncio.sleep(0.002)
            got = arrivals.get(seq, [])
            missing = missing + (len(clients) - len(got))
            if got:
                fanouts.append((max(got) - sent_at) * 1000)
    finally:
        await demo.disconnect()
        await asyncio.gather(*(c.disconnect() for c in clients), return_exceptions=True)

    print(f"{messages} messages, each to {len(clients)} sockets ({missing} deliveries missing)")
    print(f"ack (saved + numbered):  p50 {statistics.median(acks):.1f} ms   p95 {percentile(acks, 0.95):.1f} ms")
    print(f"last socket received it: p50 {statistics.median(fanouts):.1f} ms   p95 {percentile(fanouts, 0.95):.1f} ms")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--server", default="http://localhost:8006")
    parser.add_argument("--sockets", type=int, default=1000)
    parser.add_argument("--messages", type=int, default=50)
    arguments = parser.parse_args()
    asyncio.run(main(arguments.server, arguments.sockets, arguments.messages))
