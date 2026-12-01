"""
Comments: order and paging, counts, who may delete, what blocks and mutes
hide, mentions and retries.
"""

from tests.conftest import API
from tests.helpers import my_id, new_post, random_id


async def comment(client, post_id: str, text: str, **fields) -> dict:
    body = {"text": text}
    body.update(fields)
    response = await client.post(f"{API}/posts/{post_id}/comments", json=body)
    assert response.status_code == 201, response.text
    return response.json()


async def comment_texts(client, post_id: str) -> list[str]:
    items = (await client.get(f"{API}/posts/{post_id}/comments")).json()["items"]
    return [item["text"] for item in items]


async def test_comments_read_oldest_first_in_pages(user_client, other_client):
    post = await new_post(user_client)
    for number in range(5):
        await comment(other_client, post["id"], f"comment {number}")

    first = (await user_client.get(f"{API}/posts/{post['id']}/comments", params={"limit": 2})).json()
    second = (await user_client.get(
        f"{API}/posts/{post['id']}/comments", params={"limit": 2, "cursor": first["nextCursor"]}
    )).json()
    assert [item["text"] for item in first["items"]] == ["comment 0", "comment 1"]
    assert [item["text"] for item in second["items"]] == ["comment 2", "comment 3"]
    assert (await user_client.get(f"{API}/posts/{post['id']}")).json()["commentCount"] == 5


async def test_who_may_delete_a_comment(user_client, other_client, third_client):
    post = await new_post(user_client)  # Sara's post
    omars = await comment(other_client, post["id"], "Omar's comment")
    nadias = await comment(third_client, post["id"], "Nadia's comment")

    # The flags tell each app what to show.
    seen_by_omar = (await other_client.get(f"{API}/posts/{post['id']}/comments")).json()["items"]
    assert [(item["isMine"], item["canDelete"]) for item in seen_by_omar] == [(True, True), (False, False)]
    seen_by_sara = (await user_client.get(f"{API}/posts/{post['id']}/comments")).json()["items"]
    assert [item["canDelete"] for item in seen_by_sara] == [True, True]  # her post, her conversation

    assert (await third_client.delete(f"{API}/comments/{omars['id']}")).status_code == 403
    assert (await other_client.delete(f"{API}/comments/{omars['id']}")).status_code == 204  # author
    assert (await user_client.delete(f"{API}/comments/{nadias['id']}")).status_code == 204  # post owner
    assert (await user_client.delete(f"{API}/comments/{nadias['id']}")).status_code == 204  # retry
    assert await comment_texts(user_client, post["id"]) == []
    assert (await user_client.get(f"{API}/posts/{post['id']}")).json()["commentCount"] == 0


async def test_blocked_and_muted_commenters_are_hidden(user_client, other_client, third_client):
    post = await new_post(user_client)
    await comment(other_client, post["id"], "from omar")
    await comment(third_client, post["id"], "from nadia")
    await user_client.put(f"{API}/users/{await my_id(other_client)}/mute")

    assert await comment_texts(user_client, post["id"]) == ["from nadia"]
    assert await comment_texts(third_client, post["id"]) == ["from omar", "from nadia"]  # Nadia didn't mute

    await third_client.put(f"{API}/users/{await my_id(user_client)}/block")  # Nadia blocks Sara
    assert await comment_texts(user_client, post["id"]) == []
    assert (await third_client.post(f"{API}/posts/{post['id']}/comments", json={"text": "hi"})).status_code == 404


async def test_comment_mentions_and_retries(user_client, other_client):
    post = await new_post(user_client)
    client_id = random_id()
    first = await user_client.post(
        f"{API}/posts/{post['id']}/comments", json={"text": "Thanks @omar!", "clientId": client_id}
    )
    retry = await user_client.post(
        f"{API}/posts/{post['id']}/comments", json={"text": "Thanks @omar!", "clientId": client_id}
    )
    assert first.status_code == 201
    assert retry.status_code == 200
    assert retry.json()["id"] == first.json()["id"]
    assert first.json()["mentions"][0]["handle"] == "omar"
    assert (await user_client.get(f"{API}/posts/{post['id']}")).json()["commentCount"] == 1


async def test_no_comments_on_deleted_posts(user_client, other_client):
    post = await new_post(user_client)
    await user_client.delete(f"{API}/posts/{post['id']}")
    response = await other_client.post(f"{API}/posts/{post['id']}/comments", json={"text": "late"})
    assert response.status_code == 404
    assert (await other_client.get(f"{API}/posts/{post['id']}/comments")).status_code == 404


async def test_comment_validation(user_client):
    post = await new_post(user_client)
    assert (await user_client.post(f"{API}/posts/{post['id']}/comments", json={"text": " "})).status_code == 422
    long_text = "x" * 501
    assert (await user_client.post(f"{API}/posts/{post['id']}/comments", json={"text": long_text})).status_code == 422
