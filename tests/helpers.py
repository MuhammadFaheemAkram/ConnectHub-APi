"""Small helpers shared by the Phase 3+ tests."""

import uuid

from tests.conftest import API


async def my_id(client) -> str:
    return (await client.get(f"{API}/me")).json()["id"]


async def new_post(client, content: str = "Hello ConnectHub", **fields) -> dict:
    body = {"content": content}
    body.update(fields)
    response = await client.post(f"{API}/posts", json=body)
    assert response.status_code == 201, response.text
    return response.json()


async def feed_contents(client, scope: str = "everyone", limit: int = 50) -> list[str]:
    body = (await client.get(f"{API}/feed", params={"scope": scope, "limit": limit})).json()
    contents = []
    for item in body["items"]:
        contents.append(item["content"])
    return contents


def random_id() -> str:
    return str(uuid.uuid4())
