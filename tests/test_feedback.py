"""Thumbs up or down on a reply (#41): the route and the store."""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app_assignment_1.api import create_app
from app_assignment_1.config import Settings
from app_assignment_1.store import MemoryStore


def make_client() -> TestClient:
    """A gateway on the mocks with an in-memory store."""
    return TestClient(create_app(Settings(_env_file=None)))


def test_a_rating_is_saved_and_the_latest_one_wins() -> None:
    with make_client() as c:
        reply = c.post("/v1/chat", json={"message": "my card has not arrived"}).json()
        url = f"/v1/requests/{reply['id']}/feedback"
        first = c.post(url, json={"rating": "up"})
        assert first.status_code == 200
        assert first.json() == {"id": reply["id"], "rating": "up"}
        assert c.post(url, json={"rating": "down"}).json()["rating"] == "down"
        store = c.app.state.gateway.store
        assert isinstance(store, MemoryStore)
        assert list(store.feedback.values()) == ["down"]


def test_feedback_for_an_unknown_request_is_404() -> None:
    with make_client() as c:
        r = c.post(f"/v1/requests/{uuid4()}/feedback", json={"rating": "up"})
        assert r.status_code == 404


@pytest.mark.parametrize(
    "body",
    [{"rating": "meh"}, {}, {"rating": "up", "comment": "my card number is 1"}],
)
def test_only_up_or_down_is_accepted_and_no_text(body: dict[str, str]) -> None:
    with make_client() as c:
        reply = c.post("/v1/chat", json={"message": "my card has not arrived"}).json()
        r = c.post(f"/v1/requests/{reply['id']}/feedback", json=body)
        assert r.status_code == 422


def test_the_memory_store_bounds_its_ratings() -> None:
    import asyncio

    async def body() -> None:
        store = MemoryStore(2)
        ids = [uuid4() for _ in range(3)]
        for i in ids:
            await store.save_feedback(i, "up")
        assert await store.get_feedback(ids[0]) is None
        assert await store.get_feedback(ids[2]) == "up"

    asyncio.run(body())
