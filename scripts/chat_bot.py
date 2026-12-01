"""
A DEV CHAT BOT (Phase 7): a seeded person who answers, so ONE phone can demo chat.

    python -m scripts.chat_bot                      as maya@connecthub.app
    python -m scripts.chat_bot --email omar@connecthub.app --server http://localhost:8006

It behaves like a well-written app, which makes it a reference for the
Android and iOS work:
  - connects with auth {token}; reconnects by itself (Socket.IO backoff);
  - on "message:new": confirms delivery at once (message:delivered), marks it
    read (read), shows "typing" for a moment, then replies with a fresh
    clientMessageId through message:send and checks the ack;
  - ignores its own messages (echoes from its other devices).
The fake replies of the old apps (Android's repository, iOS's
FakeChatService) are gone: replies now come from a real account. Development only.
"""

import argparse
import asyncio
import uuid

import httpx
import socketio

from app.core.config import settings

REPLIES = [
    "Got it! I'll take a look and get back to you.",
    "Interesting, tell me more.",
    "Haha, nice one.",
    "Sounds good to me 👍",
]


async def run(server: str, email: str) -> None:
    async with httpx.AsyncClient(base_url=server) as http:
        login = await http.post("/api/v1/auth/login", data={"username": email, "password": settings.demo_user_password})
        login.raise_for_status()
        token = login.json()["access_token"]
        me = (await http.get("/api/v1/me", headers={"Authorization": f"Bearer {token}"})).json()

    bot = socketio.AsyncClient(reconnection=True)
    counter = {"replies": 0}

    @bot.event
    async def connect():
        print(f"@{me['handle']} is online at {server}. Send it a message from the app.")

    @bot.event
    async def disconnect():
        print("disconnected; Socket.IO will reconnect")

    @bot.on("message:new")
    async def on_message(message):
        if message["senderId"] == me["id"]:
            return
        conversation = message["conversationId"]
        print(f"<- {message['text']!r} (seq {message['seq']})")
        await bot.call("message:delivered", {"conversationId": conversation, "seq": message["seq"]})
        await bot.call("read", {"conversationId": conversation, "seq": message["seq"]})
        await bot.call("typing", {"conversationId": conversation, "isTyping": True})
        await asyncio.sleep(1.2)
        if "?" in message["text"]:
            text = "Good question! Let me think about it."
        else:
            text = REPLIES[counter["replies"] % len(REPLIES)]
        counter["replies"] = counter["replies"] + 1
        ack = await bot.call(
            "message:send", {"conversationId": conversation, "clientMessageId": str(uuid.uuid4()), "text": text}
        )
        if ack.get("ok"):
            print(f"-> {text!r} (seq {ack['message']['seq']})")
        else:
            print("send failed:", ack.get("error"))

    await bot.connect(server, auth={"token": token}, transports=["websocket"])
    await bot.wait()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--server", default="http://localhost:8006")
    parser.add_argument("--email", default="maya@connecthub.app")
    arguments = parser.parse_args()
    asyncio.run(run(arguments.server, arguments.email))


if __name__ == "__main__":
    main()
