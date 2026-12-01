"""
CHAT ACROSS TWO SERVER PROCESSES (Phase 7): does Redis really connect them?

    uvicorn app.main:app --port 8006 &      (two separate processes,
    uvicorn app.main:app --port 8007 &       SOCKET_REDIS_ENABLED=true, the default)
    python -m scripts.check_cluster

demo connects to :8006, maya to :8007. Each process only holds its OWN
sockets. If demo's message reaches maya, it went 8006 -> Redis pub/sub ->
8007 -> maya's socket. The same for the receipts and typing going back, and
presence (written by one process, read by the other).

Leaves one short conversation between demo and maya in the dev database.
"""

import asyncio
import time
import uuid

import httpx
import socketio

from app.core.config import settings

A = "http://localhost:8006"
B = "http://localhost:8007"


async def login(server: str, email: str) -> tuple[str, dict]:
    async with httpx.AsyncClient(base_url=server) as http:
        response = await http.post("/api/v1/auth/login", data={"username": email, "password": settings.demo_user_password})
        response.raise_for_status()
        token = response.json()["access_token"]
        me = (await http.get("/api/v1/me", headers={"Authorization": f"Bearer {token}"})).json()
        return token, me


async def socket(server: str, token: str) -> tuple[socketio.AsyncClient, dict[str, asyncio.Queue]]:
    client = socketio.AsyncClient(reconnection=False)
    queues: dict[str, asyncio.Queue] = {}

    @client.on("*")
    async def any_event(event, data):
        queues.setdefault(event, asyncio.Queue()).put_nowait(data)

    await client.connect(server, auth={"token": token}, transports=["websocket"])
    return client, queues


async def wait(queues, event, timeout=5):
    queue = queues.setdefault(event, asyncio.Queue())
    return await asyncio.wait_for(queue.get(), timeout)


async def main() -> None:
    demo_token, demo = await login(A, "demo@connecthub.app")
    maya_token, maya = await login(B, "maya@connecthub.app")
    async with httpx.AsyncClient(base_url=A, headers={"Authorization": f"Bearer {demo_token}"}) as http:
        chat = (await http.post("/api/v1/conversations", json={"userId": maya["id"]})).json()["id"]

    demo_socket, demo_events = await socket(A, demo_token)
    maya_socket, maya_events = await socket(B, maya_token)
    try:
        started = time.perf_counter()
        ack = await demo_socket.call(
            "message:send", {"conversationId": chat, "clientMessageId": str(uuid.uuid4()), "text": "across processes"}, timeout=5
        )
        received = await wait(maya_events, "message:new")
        print(f"1. demo@8006 -> maya@8007: {received['text']!r} seq {received['seq']} in {(time.perf_counter() - started) * 1000:.1f} ms (ack ok: {ack['ok']})")

        await maya_socket.call("message:delivered", {"conversationId": chat, "seq": received["seq"]})
        receipt = await wait(demo_events, "receipt")
        print(f"2. maya@8007 delivered -> demo@8006 receipt: deliveredSeq {receipt['deliveredSeq']}")

        await maya_socket.call("typing", {"conversationId": chat, "isTyping": True})
        typing = await wait(demo_events, "typing")
        print(f"3. maya@8007 typing -> demo@8006: {typing['isTyping']}")

        from app.realtime import presence

        online_before = await presence.is_online(uuid.UUID(maya["id"]))
        await maya_socket.disconnect()
        await asyncio.sleep(0.3)
        online_after = await presence.is_online(uuid.UUID(maya["id"]))
        print(f"4. presence of maya (socket on 8007, read here): connected {online_before}, after disconnect {online_after}")
    finally:
        await demo_socket.disconnect()
        if maya_socket.connected:
            await maya_socket.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
