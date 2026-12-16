"""
Chat: conversations and numbered messages (REST), the Socket.IO events with
REAL socket clients, the delivery rule (socket when online, push when not or
when the phone doesn't confirm), receipts, typing, presence, live badges.
"""

import asyncio
import uuid

import pytest
from sqlalchemy import func, select

from app.core.security import create_access_token
from app.models import Message
from app.realtime import presence
from tests.conftest import (
    API,
    ChatClient,
    TestSessionLocal,
    bearer,
    create_user,
    make_client,
    warm_up_pool,
)
from tests.helpers import new_post


class Person:
    def __init__(self, user, client):
        self.id = str(user.id)
        self.token = create_access_token(user.id)
        self.http = client


@pytest.fixture
async def sara(client):
    user = await create_user("sara@example.com", "sara", name="Sara Ahmed")
    async with make_client(bearer({"access_token": create_access_token(user.id)})) as http:
        yield Person(user, http)


@pytest.fixture
async def omar(client):
    user = await create_user("omar@example.com", "omar", name="Omar Khan")
    async with make_client(bearer({"access_token": create_access_token(user.id)})) as http:
        yield Person(user, http)


async def open_chat(a: Person, b: Person) -> str:
    response = await a.http.post(f"{API}/conversations", json={"userId": b.id})
    assert response.status_code == 200, response.text
    return response.json()["id"]


async def send_rest(person: Person, conversation_id: str, text: str, client_id: str | None = None) -> dict:
    body = {"clientMessageId": client_id or str(uuid.uuid4()), "text": text}
    response = await person.http.post(f"{API}/conversations/{conversation_id}/messages", json=body)
    assert response.status_code == 201, response.text
    return response.json()


# ================================================================== REST and the numbers


async def test_one_conversation_per_pair(sara, omar):
    first = await open_chat(sara, omar)
    again = await open_chat(sara, omar)
    from_omar = await open_chat(omar, sara)
    assert first == again == from_omar
    assert (await sara.http.post(f"{API}/conversations", json={"userId": sara.id})).status_code == 422


async def test_both_opening_at_once_still_makes_one(sara, omar):
    await warm_up_pool(connections=4)
    ids = await asyncio.gather(open_chat(sara, omar), open_chat(omar, sara), open_chat(sara, omar), open_chat(omar, sara))
    assert len(set(ids)) == 1


async def test_messages_are_numbered_and_resends_are_free(sara, omar):
    chat = await open_chat(sara, omar)
    first = await send_rest(sara, chat, "Hi Omar")
    client_id = str(uuid.uuid4())
    second = await send_rest(omar, chat, "Hey!", client_id)
    resent = await send_rest(omar, chat, "Hey!", client_id)  # the answer was lost; the phone retries
    assert (first["seq"], second["seq"]) == (1, 2)
    assert resent["id"] == second["id"]
    async with TestSessionLocal() as db:
        assert await db.scalar(select(func.count()).select_from(Message)) == 2


async def test_twenty_messages_at_once_get_twenty_numbers(sara, omar):
    """
    The conversation row is LOCKED while a seq is assigned. Without the lock,
    parallel sends read the same last_seq and collide on the unique (conversation, seq).
    """
    chat = await open_chat(sara, omar)
    await warm_up_pool(connections=10)
    sends = []
    for number in range(20):
        sends.append(send_rest(sara if number % 2 else omar, chat, f"message {number}"))
    results = await asyncio.gather(*sends)
    assert sorted(result["seq"] for result in results) == list(range(1, 21))


async def test_history_and_catch_up(sara, omar):
    chat = await open_chat(sara, omar)
    for number in range(1, 8):
        await send_rest(sara, chat, f"m{number}")
    url = f"{API}/conversations/{chat}/messages"
    newest = (await omar.http.get(url, params={"limit": 3})).json()
    assert [m["seq"] for m in newest] == [5, 6, 7]  # oldest first, even for "the newest page"
    older = (await omar.http.get(url, params={"beforeSeq": 5, "limit": 3})).json()
    assert [m["seq"] for m in older] == [2, 3, 4]
    caught_up = (await omar.http.get(url, params={"afterSeq": 4})).json()
    assert [m["seq"] for m in caught_up] == [5, 6, 7]
    assert caught_up[0]["isMine"] is False


async def test_unread_counts_and_read_never_goes_back(sara, omar):
    chat = await open_chat(sara, omar)
    for number in range(3):
        await send_rest(sara, chat, f"m{number}")
    assert (await omar.http.get(f"{API}/conversations/unread-count")).json() == {"count": 1}
    listed = (await omar.http.get(f"{API}/conversations")).json()["items"][0]
    assert listed["unreadCount"] == 3
    assert listed["lastMessage"]["text"] == "m2"
    assert listed["participant"]["handle"] == "sara"

    await omar.http.post(f"{API}/conversations/{chat}/read", json={"seq": 3})
    await omar.http.post(f"{API}/conversations/{chat}/read", json={"seq": 1})  # a late, older receipt
    seen = (await sara.http.get(f"{API}/conversations/{chat}")).json()
    assert seen["theirReadSeq"] == 3  # still 3: positions only move forward
    assert (await omar.http.get(f"{API}/conversations/unread-count")).json() == {"count": 0}
    # My own messages never count as unread for me.
    assert (await sara.http.get(f"{API}/conversations")).json()["items"][0]["unreadCount"] == 0


async def test_blocks_close_the_conversation(sara, omar):
    chat = await open_chat(sara, omar)
    await send_rest(sara, chat, "hello")
    await omar.http.put(f"{API}/users/{sara.id}/block")
    blocked = await sara.http.post(f"{API}/conversations/{chat}/messages", json={"clientMessageId": str(uuid.uuid4()), "text": "?"})
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "BLOCKED"
    assert (await sara.http.get(f"{API}/conversations")).json()["items"] == []
    assert (await sara.http.post(f"{API}/conversations", json={"userId": omar.id})).status_code == 404


async def test_strangers_cant_read_a_conversation(sara, omar, client):
    chat = await open_chat(sara, omar)
    nadia = await create_user("nadia@example.com", "nadia")
    async with make_client(bearer({"access_token": create_access_token(nadia.id)})) as other:
        assert (await other.get(f"{API}/conversations/{chat}/messages")).status_code == 404
        response = await other.post(f"{API}/conversations/{chat}/messages", json={"clientMessageId": str(uuid.uuid4()), "text": "hi"})
        assert response.status_code == 404


async def test_message_validation(sara, omar):
    chat = await open_chat(sara, omar)
    for text in ["", "    ", "x" * 2001]:
        response = await sara.http.post(f"{API}/conversations/{chat}/messages", json={"clientMessageId": str(uuid.uuid4()), "text": text})
        assert response.status_code == 422, repr(text)
    kept = await send_rest(sara, chat, "  line one\n  line two  ")
    assert kept["text"] == "  line one\n  line two  "  # chat text is kept as typed


# ================================================================== real sockets


async def test_a_socket_needs_a_valid_token(socket_server, sara):
    import socketio

    for auth in (None, {"token": "nope"}):
        client = socketio.AsyncClient(reconnection=False)
        with pytest.raises(socketio.exceptions.ConnectionError):
            await client.connect(socket_server, auth=auth, transports=["websocket"], wait_timeout=3)
    ok = await ChatClient(socket_server, sara.token).connect()
    await ok.close()


async def test_sockets_work_behind_a_path_prefix(socket_server_behind_prefix, sara, omar):
    """
    EC2: phones connect to https://<domain>/connecthub/socket.io/; Nginx strips
    /connecthub and Uvicorn (--root-path /connecthub) adds it back to the path.
    This server gets the request the way Nginx forwards it.
    """
    import socketio

    chat = await open_chat(sara, omar)
    sara_phone = socketio.AsyncClient(reconnection=False)
    await sara_phone.connect(
        socket_server_behind_prefix,
        auth={"token": sara.token},
        transports=["websocket"],
        wait_timeout=5,
    )
    try:
        ack = await sara_phone.call(
            "message:send", {"conversationId": chat, "clientMessageId": str(uuid.uuid4()), "text": "Hi!"}, timeout=5
        )
        assert ack["ok"] is True
    finally:
        await sara_phone.disconnect()


async def test_send_and_receive_over_sockets(socket_server, sara, omar):
    chat = await open_chat(sara, omar)
    sara_phone = await ChatClient(socket_server, sara.token).connect()
    sara_tablet = await ChatClient(socket_server, sara.token).connect()
    omar_phone = await ChatClient(socket_server, omar.token).connect()
    try:
        ack = await sara_phone.call("message:send", {"conversationId": chat, "clientMessageId": str(uuid.uuid4()), "text": "Hi!"})
        assert ack["ok"] is True
        assert ack["message"]["seq"] == 1

        received = await omar_phone.next("message:new")
        assert received["text"] == "Hi!"
        assert received["isMine"] is False
        echoed = await sara_tablet.next("message:new")  # Sara's OTHER device
        assert echoed["isMine"] is True
        assert await sara_phone.nothing("message:new")  # not back to the sending device: it has the ack
    finally:
        for socket in (sara_phone, sara_tablet, omar_phone):
            await socket.close()


async def test_socket_errors_come_back_in_the_ack(socket_server, sara, omar):
    sara_phone = await ChatClient(socket_server, sara.token).connect()
    try:
        missing = await sara_phone.call("message:send", {"conversationId": str(uuid.uuid4()), "clientMessageId": str(uuid.uuid4()), "text": "x"})
        assert missing == {"ok": False, "error": {"code": "NOT_FOUND", "detail": "Conversation not found."}}
        invalid = await sara_phone.call("message:send", {"text": ""})
        assert invalid["ok"] is False
        assert invalid["error"]["code"] == "VALIDATION_ERROR"
    finally:
        await sara_phone.close()


async def test_receipts_and_typing(socket_server, sara, omar):
    chat = await open_chat(sara, omar)
    sara_phone = await ChatClient(socket_server, sara.token).connect()
    omar_phone = await ChatClient(socket_server, omar.token).connect()
    try:
        await sara_phone.call("message:send", {"conversationId": chat, "clientMessageId": str(uuid.uuid4()), "text": "ping"})
        await omar_phone.next("message:new")
        await omar_phone.call("message:delivered", {"conversationId": chat, "seq": 1})
        receipt = await sara_phone.next("receipt")
        assert (receipt["userId"], receipt["deliveredSeq"], receipt["readSeq"]) == (omar.id, 1, 0)  # ✓✓

        await omar_phone.call("read", {"conversationId": chat, "seq": 1})
        receipt = await sara_phone.next("receipt")
        assert receipt["readSeq"] == 1  # "Seen"

        await omar_phone.call("typing", {"conversationId": chat, "isTyping": True})
        typing = await sara_phone.next("typing")
        assert typing == {"conversationId": chat, "userId": omar.id, "isTyping": True}
        assert await omar_phone.nothing("typing")  # never echoed to the typist
    finally:
        await sara_phone.close()
        await omar_phone.close()


async def test_presence_follows_the_socket(socket_server, sara):
    assert await presence.is_online(uuid.UUID(sara.id)) is False
    phone = await ChatClient(socket_server, sara.token).connect()
    assert await presence.is_online(uuid.UUID(sara.id)) is True
    await phone.close()
    await asyncio.sleep(0.1)
    assert await presence.is_online(uuid.UUID(sara.id)) is False


# ================================================================== the delivery rule


async def register_device(person: Person, token: str) -> None:
    response = await person.http.put(f"{API}/me/devices/{uuid.uuid4()}", json={"platform": "ANDROID", "pushToken": token})
    assert response.status_code == 200


async def test_offline_means_push_now(sara, omar, recorded_jobs, push_sender):
    """Omar has no socket open: the push job is queued without delay and pushes."""
    await register_device(omar, "omar-token-0123456789abcdef:APA91b")
    chat = await open_chat(sara, omar)
    await send_rest(sara, chat, "Are you there?")
    assert recorded_jobs.names("chat_push_fallback") == ["chat_push_fallback"]
    assert recorded_jobs.deferred == []
    await recorded_jobs.run_all({"push": push_sender})
    assert len(push_sender.sent) == 1
    push = push_sender.sent[0]
    assert (push.title, push.body) == ("Sara Ahmed", "Are you there?")
    assert push.collapse_key == f"chat:{chat}"
    assert push.channel_id == "messages"
    assert push.data["type"] == "MESSAGE"
    assert push.badge == 1  # one unread chat


async def test_online_and_confirmed_means_no_push(socket_server, sara, omar, recorded_jobs, push_sender):
    await register_device(omar, "omar-token-0123456789abcdef:APA91b")
    chat = await open_chat(sara, omar)
    omar_phone = await ChatClient(socket_server, omar.token).connect()
    try:
        await send_rest(sara, chat, "Quick question")
        message = await omar_phone.next("message:new")
        await omar_phone.call("message:delivered", {"conversationId": chat, "seq": message["seq"]})
        assert recorded_jobs.names("chat_push_fallback") == []  # not queued for "now"...
        delays = recorded_jobs.release_deferred()  # the job was queued WITH the ack delay
        assert delays == [5]
        await recorded_jobs.run_all({"push": push_sender})
        assert push_sender.sent == []  # the socket did it
    finally:
        await omar_phone.close()


async def test_online_but_silent_socket_still_gets_a_push(socket_server, sara, omar, recorded_jobs, push_sender):
    """The app is 'open' but its socket died without telling anyone: no confirmation -> push after the delay."""
    await register_device(omar, "omar-token-0123456789abcdef:APA91b")
    chat = await open_chat(sara, omar)
    omar_phone = await ChatClient(socket_server, omar.token).connect()
    try:
        await send_rest(sara, chat, "Hello?")
        await omar_phone.next("message:new")  # arrived, but the phone never confirms
        recorded_jobs.release_deferred()
        await recorded_jobs.run_all({"push": push_sender})
        assert len(push_sender.sent) == 1
    finally:
        await omar_phone.close()


async def test_pushed_once_and_muting_silences(sara, omar, recorded_jobs, push_sender):
    await register_device(omar, "omar-token-0123456789abcdef:APA91b")
    chat = await open_chat(sara, omar)
    await send_rest(sara, chat, "one")
    await recorded_jobs.run_all({"push": push_sender})
    from app.jobs import chat_jobs

    message_id = (await omar.http.get(f"{API}/conversations/{chat}/messages")).json()[0]["id"]
    # A duplicate job (a retry, or the same job enqueued twice) must not push again.
    # The fake sender goes in the ctx: without it the push would go to the log
    # sender, and a second push would not be counted.
    await chat_jobs.chat_push_fallback({"sessions": TestSessionLocal, "push": push_sender}, message_id)
    assert len(push_sender.sent) == 1

    await omar.http.put(f"{API}/conversations/{chat}/mute")
    await send_rest(sara, chat, "two")
    await omar.http.delete(f"{API}/conversations/{chat}/mute")
    await omar.http.patch(f"{API}/settings", json={"pushMessages": False})
    await send_rest(sara, chat, "three")
    await recorded_jobs.run_all({"push": push_sender})
    assert len(push_sender.sent) == 1  # muted chat, then messages switched off


async def test_activity_badge_updates_live(socket_server, sara, omar, recorded_jobs, push_sender):
    """Phase 5 + 7: the worker files a notification and the open app hears about it at once."""
    sara_phone = await ChatClient(socket_server, sara.token).connect()
    try:
        post = await new_post(sara.http, "Live badges")
        await omar.http.put(f"{API}/posts/{post['id']}/like")
        await recorded_jobs.run_all({"push": push_sender})
        event = await sara_phone.next("notification:new")
        assert event == {"unreadCount": 1}
    finally:
        await sara_phone.close()
