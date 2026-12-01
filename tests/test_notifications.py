"""
Notifications: activity -> grouped notifications -> pushes, the rules about
who is told, coalescing, dead tokens and retries, and the Activity endpoints.

The API records activities in the request's transaction; the tests then run
the worker's jobs explicitly (recorded_jobs.run_all) with a FakePushSender,
so each step can be checked before and after the background work.
"""

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import func, select, update

from app.jobs import notification_jobs
from app.models import Activity, Device, Notification, PushState
from tests.conftest import API, TestSessionLocal, create_many_users, make_client
from tests.helpers import my_id, new_post

TOKEN_SARA = "sara-phone-token-0123456789abcdef:APA91b"
TOKEN_SARA_TABLET = "sara-tablet-token-0123456789abcdef:APA91b"
TOKEN_OMAR = "omar-phone-token-0123456789abcdef:APA91b"


async def register_device(client, token: str, platform: str = "ANDROID") -> None:
    response = await client.put(
        f"{API}/me/devices/{uuid.uuid4()}", json={"platform": platform, "pushToken": token, "locale": "en"}
    )
    assert response.status_code == 200, response.text


async def settle(recorded_jobs, push_sender) -> None:
    """Run everything the API enqueued (activities, then the pushes they enqueue)."""
    await recorded_jobs.run_all({"push": push_sender})


def tick(frozen_clock, seconds: int = 1) -> None:
    """Move the frozen clock: real events happen at different moments (ties would make 'newest' ambiguous)."""
    frozen_clock.set((frozen_clock.now() + timedelta(seconds=seconds)).isoformat())


async def notifications_of(client) -> list[dict]:
    return (await client.get(f"{API}/notifications")).json()["items"]


@pytest.fixture
async def sara_with_phone(user_client):
    await register_device(user_client, TOKEN_SARA)
    return user_client


# ------------------------------------------------------------------ the basics


async def test_a_like_becomes_a_notification_and_a_push(sara_with_phone, other_client, recorded_jobs, push_sender):
    post = await new_post(sara_with_phone, "Shipping the offline cache today")
    await other_client.put(f"{API}/posts/{post['id']}/like")
    assert "process_activity" in recorded_jobs.names()
    assert await notifications_of(sara_with_phone) == []  # nothing until the worker runs

    await settle(recorded_jobs, push_sender)
    items = await notifications_of(sara_with_phone)
    assert len(items) == 1
    item = items[0]
    assert item["kind"] == "LIKE"
    assert item["actorCount"] == 1
    assert [actor["handle"] for actor in item["actors"]] == ["omar"]
    assert item["post"]["snippet"] == "Shipping the offline cache today"
    assert item["isRead"] is False

    assert len(push_sender.sent) == 1
    push = push_sender.sent[0]
    assert push.token == TOKEN_SARA
    assert push.title == "Omar Khan liked your post"
    assert push.body == "Shipping the offline cache today"
    assert push.data["type"] == "LIKE"
    assert push.data["postId"] == post["id"]
    assert push.collapse_key == f"like:{post['id']}"
    assert push.channel_id == "likes"
    assert push.badge == 1


async def test_the_activity_row_is_written_with_the_like(user_client, other_client):
    """The outbox: the like and its activity commit together (no worker needed to see the row)."""
    post = await new_post(user_client)
    await other_client.put(f"{API}/posts/{post['id']}/like")
    await other_client.put(f"{API}/posts/{post['id']}/like")  # a retried PUT: no second activity
    async with TestSessionLocal() as db:
        kinds = list(await db.scalars(select(Activity.kind).order_by(Activity.id)))
    assert kinds == ["NEW_POST", "LIKE"]


async def test_likes_are_grouped(sara_with_phone, recorded_jobs, push_sender, frozen_clock):
    post = await new_post(sara_with_phone)
    fans = await create_many_users(3)
    for _, headers in fans:
        async with make_client(headers) as fan:
            await fan.put(f"{API}/posts/{post['id']}/like")
        await settle(recorded_jobs, push_sender)
        tick(frozen_clock)

    items = await notifications_of(sara_with_phone)
    assert len(items) == 1
    assert items[0]["actorCount"] == 3
    assert [actor["handle"] for actor in items[0]["actors"]] == ["fan_2", "fan_1", "fan_0"]  # newest first


async def test_like_unlike_like_counts_and_pushes_once(sara_with_phone, other_client, recorded_jobs, push_sender):
    post = await new_post(sara_with_phone)
    await other_client.put(f"{API}/posts/{post['id']}/like")
    await settle(recorded_jobs, push_sender)
    await other_client.delete(f"{API}/posts/{post['id']}/like")
    await other_client.put(f"{API}/posts/{post['id']}/like")
    await settle(recorded_jobs, push_sender)

    items = await notifications_of(sara_with_phone)
    assert items[0]["actorCount"] == 1
    assert len(push_sender.sent) == 1


async def test_busy_groups_are_coalesced(sara_with_phone, recorded_jobs, push_sender, frozen_clock):
    """
    Three likes within a minute: one push at once, then ONE more after the
    coalescing window, saying "... and 2 others" (not three pushes).
    """
    post = await new_post(sara_with_phone)
    fans = await create_many_users(3)
    for number, (_, headers) in enumerate(fans):
        async with make_client(headers) as fan:
            await fan.put(f"{API}/posts/{post['id']}/like")
        await settle(recorded_jobs, push_sender)
    assert push_sender.titles() == ["Fan 0 liked your post"]
    assert recorded_jobs.deferred  # the next push waits for the window

    frozen_clock.set((frozen_clock.now() + timedelta(seconds=61)).isoformat())
    delays = recorded_jobs.release_deferred()
    assert 0 < max(delays) <= 60
    await settle(recorded_jobs, push_sender)
    assert push_sender.titles() == ["Fan 0 liked your post", "Fan 2 and 2 others liked your post"]


async def test_reading_closes_the_group(sara_with_phone, other_client, third_client, recorded_jobs, push_sender, frozen_clock):
    post = await new_post(sara_with_phone)
    await other_client.put(f"{API}/posts/{post['id']}/like")
    await settle(recorded_jobs, push_sender)
    first = (await notifications_of(sara_with_phone))[0]
    assert (await sara_with_phone.post(f"{API}/notifications/{first['id']}/read")).status_code == 204
    tick(frozen_clock, 120)  # later, and past the push coalescing window

    await third_client.put(f"{API}/posts/{post['id']}/like")
    await settle(recorded_jobs, push_sender)
    items = await notifications_of(sara_with_phone)
    assert len(items) == 2  # a NEW group for Nadia
    assert items[0]["actorCount"] == 1 and items[0]["isRead"] is False
    assert items[1]["isRead"] is True
    assert len(push_sender.sent) == 2


# ------------------------------------------------------------------ who is told


async def test_nobody_is_told_about_their_own_actions(sara_with_phone, recorded_jobs, push_sender):
    post = await new_post(sara_with_phone, "hi @sara")
    await sara_with_phone.put(f"{API}/posts/{post['id']}/like")
    await sara_with_phone.post(f"{API}/posts/{post['id']}/comments", json={"text": "me again"})
    await settle(recorded_jobs, push_sender)
    assert await notifications_of(sara_with_phone) == []
    assert push_sender.sent == []


async def test_blocked_and_muted_actors_are_silent(sara_with_phone, other_client, third_client, recorded_jobs, push_sender):
    post = await new_post(sara_with_phone)
    await sara_with_phone.put(f"{API}/users/{await my_id(third_client)}/mute")  # Sara muted Nadia
    await other_client.put(f"{API}/posts/{post['id']}/like")
    await third_client.put(f"{API}/posts/{post['id']}/like")
    await sara_with_phone.put(f"{API}/users/{await my_id(other_client)}/block")  # ...and blocked Omar before the worker ran
    await settle(recorded_jobs, push_sender)
    assert await notifications_of(sara_with_phone) == []


async def test_undone_before_the_worker_ran(sara_with_phone, other_client, recorded_jobs, push_sender):
    """Liked then unliked (or followed then unfollowed) quickly: nothing to announce."""
    post = await new_post(sara_with_phone)
    sara = await my_id(sara_with_phone)
    await other_client.put(f"{API}/posts/{post['id']}/like")
    await other_client.delete(f"{API}/posts/{post['id']}/like")
    await other_client.put(f"{API}/users/{sara}/follow")
    await other_client.delete(f"{API}/users/{sara}/follow")
    await settle(recorded_jobs, push_sender)
    assert await notifications_of(sara_with_phone) == []


async def test_follows_comments_and_mentions(sara_with_phone, other_client, third_client, recorded_jobs, push_sender):
    sara = await my_id(sara_with_phone)
    await other_client.put(f"{API}/users/{sara}/follow")
    post = await new_post(sara_with_phone, "Thoughts?")
    await other_client.post(f"{API}/posts/{post['id']}/comments", json={"text": "Great one @sara and @nadia"})
    await settle(recorded_jobs, push_sender)

    kinds = []
    for item in await notifications_of(sara_with_phone):
        kinds.append(item["kind"])
    # Sara: the follow and the comment; NOT a separate mention (she gets the comment).
    assert sorted(kinds) == ["COMMENT", "FOLLOW"]
    comment_item = None
    for item in await notifications_of(sara_with_phone):
        if item["kind"] == "COMMENT":
            comment_item = item
    assert comment_item["comment"]["snippet"] == "Great one @sara and @nadia"
    # Nadia was mentioned in the comment.
    nadia_items = await notifications_of(third_client)
    assert [item["kind"] for item in nadia_items] == ["MENTION"]
    assert "Omar Khan commented on your post" in push_sender.titles()


async def test_new_posts_reach_bell_followers_only(user_client, other_client, third_client, recorded_jobs, push_sender):
    omar = await my_id(other_client)
    await register_device(user_client, TOKEN_SARA)
    await user_client.put(f"{API}/users/{omar}/follow")  # bell on (default)
    await third_client.put(f"{API}/users/{omar}/follow", json={"notifyPosts": False})  # bell off
    await settle(recorded_jobs, push_sender)
    push_sender.sent.clear()

    await new_post(other_client, "Big news today")
    await settle(recorded_jobs, push_sender)
    assert [item["kind"] for item in await notifications_of(user_client)] == ["NEW_POST"]
    assert await notifications_of(third_client) == []
    assert push_sender.titles() == ["Omar Khan posted"]
    assert push_sender.sent[0].body == "Big news today"


async def test_a_new_post_to_many_followers_in_one_statement(other_client, recorded_jobs, push_sender, query_counter):
    omar = await my_id(other_client)
    fans = await create_many_users(150)
    for _, headers in fans:
        async with make_client(headers) as fan:
            await fan.put(f"{API}/users/{omar}/follow")
    await settle(recorded_jobs, push_sender)

    await new_post(other_client, "Hello followers")
    query_counter.count = 0
    await settle(recorded_jobs, push_sender)
    async with TestSessionLocal() as db:
        created = await db.scalar(select(func.count()).select_from(Notification).where(Notification.kind == "NEW_POST"))
    assert created == 150
    # 150 notifications without 150 queries (processing, not counting the pushes: no devices here).
    assert query_counter.count < 25, query_counter.count


# ------------------------------------------------------------------ settings and devices


async def test_settings_decide_the_push_not_the_inbox(sara_with_phone, other_client, recorded_jobs, push_sender):
    await sara_with_phone.patch(f"{API}/settings", json={"pushLikes": False})
    post = await new_post(sara_with_phone)
    await other_client.put(f"{API}/posts/{post['id']}/like")
    await settle(recorded_jobs, push_sender)
    assert len(await notifications_of(sara_with_phone)) == 1  # still in Activity
    assert push_sender.sent == []  # but no push


async def test_every_device_gets_its_own_message(sara_with_phone, other_client, recorded_jobs, push_sender):
    await register_device(sara_with_phone, TOKEN_SARA_TABLET, platform="IOS")
    post = await new_post(sara_with_phone)
    await other_client.put(f"{API}/posts/{post['id']}/like")
    await settle(recorded_jobs, push_sender)
    tokens = set()
    for message in push_sender.sent:
        tokens.add(message.token)
    assert tokens == {TOKEN_SARA, TOKEN_SARA_TABLET}


async def test_the_recipients_language(sara_with_phone, other_client, recorded_jobs, push_sender):
    await sara_with_phone.patch(f"{API}/settings", json={"language": "fr"})
    await other_client.put(f"{API}/users/{await my_id(sara_with_phone)}/follow")
    await settle(recorded_jobs, push_sender)
    assert push_sender.titles() == ["Omar Khan vous suit"]


async def test_dead_tokens_are_removed(sara_with_phone, other_client, recorded_jobs, push_sender):
    push_sender.dead_tokens.add(TOKEN_SARA)
    post = await new_post(sara_with_phone)
    await other_client.put(f"{API}/posts/{post['id']}/like")
    await settle(recorded_jobs, push_sender)
    async with TestSessionLocal() as db:
        token = await db.scalar(select(Device.push_token))
        state = await db.scalar(select(Notification.push_state))
    assert token is None  # never sent to again
    assert state == PushState.SKIPPED


async def test_temporary_failures_are_retried_then_given_up(sara_with_phone, other_client, recorded_jobs, push_sender, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "push_max_attempts", 3)
    push_sender.temporarily_down = True
    post = await new_post(sara_with_phone)
    await other_client.put(f"{API}/posts/{post['id']}/like")
    await settle(recorded_jobs, push_sender)

    delays = []
    for _ in range(2):  # attempts 2 and 3
        delays.extend(recorded_jobs.release_deferred())
        await settle(recorded_jobs, push_sender)
    assert delays == [5, 10]  # growing backoff
    async with TestSessionLocal() as db:
        assert await db.scalar(select(Notification.push_state)) == PushState.FAILED
    assert recorded_jobs.deferred == []


async def test_recovers_when_fcm_comes_back(sara_with_phone, other_client, recorded_jobs, push_sender):
    push_sender.temporarily_down = True
    post = await new_post(sara_with_phone)
    await other_client.put(f"{API}/posts/{post['id']}/like")
    await settle(recorded_jobs, push_sender)
    push_sender.temporarily_down = False
    recorded_jobs.release_deferred()
    await settle(recorded_jobs, push_sender)
    assert len(push_sender.sent) == 1
    async with TestSessionLocal() as db:
        assert await db.scalar(select(Notification.push_state)) == PushState.SENT


# ------------------------------------------------------------------ safety nets


async def test_sweeper_finds_lost_activities(user_client, other_client, recorded_jobs, push_sender, frozen_clock):
    post = await new_post(user_client)
    await other_client.put(f"{API}/posts/{post['id']}/like")
    recorded_jobs.jobs.clear()  # the enqueue was "lost" (Redis was down)
    async with TestSessionLocal() as db:
        await db.execute(update(Activity).values(created_at=frozen_clock.now() - timedelta(minutes=1)))
        await db.commit()
    found = await notification_jobs.sweep_activities({"sessions": TestSessionLocal, "redis": recorded_jobs})
    assert found == 2  # the NEW_POST and the LIKE
    await settle(recorded_jobs, push_sender)
    assert len(await notifications_of(user_client)) == 1


async def test_push_sweeper_resends_and_expires(sara_with_phone, other_client, recorded_jobs, push_sender, frozen_clock):
    post = await new_post(sara_with_phone)
    await other_client.put(f"{API}/posts/{post['id']}/like")
    # Process the activity but "lose" its push job.
    while recorded_jobs.jobs:
        function, args = recorded_jobs.jobs.pop(0)
        if function == "process_activity":
            await notification_jobs.process_activity({"sessions": TestSessionLocal, "redis": recorded_jobs}, *args)
    recorded_jobs.jobs.clear()

    frozen_clock.set((frozen_clock.now() + timedelta(seconds=45)).isoformat())
    assert await notification_jobs.sweep_pushes({"sessions": TestSessionLocal, "redis": recorded_jobs}) == 1
    await settle(recorded_jobs, push_sender)
    assert len(push_sender.sent) == 1

    # A push still pending after the expiry is dropped, not sent late.
    async with TestSessionLocal() as db:
        await db.execute(update(Notification).values(push_state=PushState.PENDING))
        await db.commit()
    frozen_clock.set((frozen_clock.now() + timedelta(minutes=30)).isoformat())
    assert await notification_jobs.sweep_pushes({"sessions": TestSessionLocal, "redis": recorded_jobs}) == 0
    async with TestSessionLocal() as db:
        assert await db.scalar(select(Notification.push_state)) == PushState.EXPIRED


async def test_stale_devices_are_pruned(sara_with_phone, frozen_clock):
    async with TestSessionLocal() as db:
        await db.execute(update(Device).values(last_seen_at=frozen_clock.now() - timedelta(days=90)))
        await db.commit()
    assert await notification_jobs.prune_stale_devices({"sessions": TestSessionLocal}) == 1


# ------------------------------------------------------------------ the Activity endpoints


async def test_unread_count_and_read_all(sara_with_phone, other_client, third_client, recorded_jobs, push_sender, frozen_clock):
    sara = await my_id(sara_with_phone)
    post = await new_post(sara_with_phone)
    await other_client.put(f"{API}/users/{sara}/follow")
    await settle(recorded_jobs, push_sender)
    tick(frozen_clock)
    await third_client.put(f"{API}/posts/{post['id']}/like")
    await settle(recorded_jobs, push_sender)
    assert (await sara_with_phone.get(f"{API}/notifications/unread-count")).json() == {"count": 2}

    items = await notifications_of(sara_with_phone)
    oldest_seen = items[-1]["updatedAt"]
    marked = await sara_with_phone.post(f"{API}/notifications/read-all", json={"upTo": oldest_seen})
    assert marked.json() == {"marked": 1}  # only what was on screen up to that point
    marked = await sara_with_phone.post(f"{API}/notifications/read-all")
    assert marked.json() == {"marked": 1}
    assert (await sara_with_phone.get(f"{API}/notifications/unread-count")).json() == {"count": 0}


async def test_cannot_read_someone_elses(sara_with_phone, other_client, recorded_jobs, push_sender):
    post = await new_post(sara_with_phone)
    await other_client.put(f"{API}/posts/{post['id']}/like")
    await settle(recorded_jobs, push_sender)
    mine = (await notifications_of(sara_with_phone))[0]
    assert (await other_client.post(f"{API}/notifications/{mine['id']}/read")).status_code == 204
    assert (await notifications_of(sara_with_phone))[0]["isRead"] is False


async def test_deleted_posts_and_blocked_actors_disappear(sara_with_phone, other_client, third_client, recorded_jobs, push_sender):
    post = await new_post(sara_with_phone)
    await other_client.put(f"{API}/posts/{post['id']}/like")
    await third_client.put(f"{API}/users/{await my_id(sara_with_phone)}/follow")
    await settle(recorded_jobs, push_sender)
    assert len(await notifications_of(sara_with_phone)) == 2

    await sara_with_phone.delete(f"{API}/posts/{post['id']}")
    await sara_with_phone.put(f"{API}/users/{await my_id(third_client)}/block")
    assert await notifications_of(sara_with_phone) == []


async def test_activity_page_costs_the_same_for_any_size(sara_with_phone, recorded_jobs, push_sender, query_counter):
    sara = await my_id(sara_with_phone)
    fans = await create_many_users(20)
    for _, headers in fans:
        async with make_client(headers) as fan:
            post = await new_post(fan, "fan post")
            await fan.put(f"{API}/users/{sara}/follow")
        await sara_with_phone.put(f"{API}/posts/{post['id']}/like")  # (Sara is the actor here: no notification)
    for _, headers in fans:
        async with make_client(headers) as fan:
            mine = await new_post(sara_with_phone, "mine")
            await fan.put(f"{API}/posts/{mine['id']}/like")
    await settle(recorded_jobs, push_sender)

    query_counter.count = 0
    small = await sara_with_phone.get(f"{API}/notifications", params={"limit": 5})
    small_queries = query_counter.count
    query_counter.count = 0
    large = await sara_with_phone.get(f"{API}/notifications", params={"limit": 21})
    large_queries = query_counter.count
    assert len(small.json()["items"]) == 5
    assert len(large.json()["items"]) == 21
    assert small_queries == large_queries
