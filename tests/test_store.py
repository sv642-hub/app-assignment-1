"""Store contract: memory always, Postgres when TEST_DATABASE_URL is set.

Each Postgres test runs in its own new schema, dropped afterwards, so the
database's existing tables are not touched. Example for a local run:

    docker run --rm -d --name gateway-test-db -p 127.0.0.1:55432:5432 \
      -e POSTGRES_PASSWORD=test postgres:18.6-alpine
    TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55432/postgres \
      uv run pytest tests/test_store.py
"""

import asyncio
import logging
import os
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app_assignment_1.api import create_app
from app_assignment_1.config import PUBLIC_DATABASE_PASSWORD, Settings
from app_assignment_1.records import JevAssessment, ReplyCheck
from app_assignment_1.router import MockJevRouter
from app_assignment_1.schemas import (
    KEPT_REASON_MARKER,
    ChatResponse,
    Intervention,
    MonitorSample,
    ReleaseEvent,
    Trace,
)
from app_assignment_1.service import Gateway
from app_assignment_1.store import (
    MIGRATIONS,
    MemoryStore,
    PostgresStore,
    RevisionTaken,
    Store,
    create_store,
    migrate,
    stored_response,
)

DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
MakeStore = Callable[..., Store]


@pytest.fixture(params=["memory", "postgres"])
def make_store(request: pytest.FixtureRequest) -> MakeStore:
    if request.param == "memory":
        return lambda limit=1000: MemoryStore(limit)
    url = request.getfixturevalue("postgres_url")
    return lambda limit=1000: PostgresStore(url, limit, connect_timeout=10)


def run(store: Store, body: Callable[[Store], Awaitable[None]]) -> None:
    """Open the store, run the body and close it, all on one event loop."""

    async def main() -> None:
        await store.open()
        try:
            await body(store)
        finally:
            await store.close()

    asyncio.run(main())


def response(n: int = 0) -> ChatResponse:
    return ChatResponse(
        completed_at=datetime(2026, 11, 9, 12, 0, n, 123456, tzinfo=UTC),
        id=uuid4(),
        intent="card_arrival",
        reply=f"Reply {n}",
        policy_facts=["Fact one.", "Fact two."],
        trace=Trace(
            router="mock_jev",
            jev_choice="standard",
            route="standard",
            model="qwen3-1.7b",
            reply_source="policy_template",
            confidence=0.87,
            latency_ms=12.5,
            simulated_latency_ms=10,
            format_check="passed",
            fallback_reason=None,
        ),
    )


def assessments(request_id: UUID) -> list[JevAssessment]:
    """One call's two records: an ok route answer and an intent error."""
    call = {
        "request_id": request_id,
        "call_id": uuid4(),
        "finished_at": datetime(2026, 11, 9, 12, tzinfo=UTC),
        "mocked": False,
        "option_set_version": "labels-0123456789ab",
        "latency_ms": 840.0,
        "jev_model": "jev-1.14.0",
        "provider_request_id": "req_123",
        "input_tokens": 900,
        "output_tokens": 12,
    }
    return [
        JevAssessment(
            **call,
            question="route",
            status="ok",
            choice="standard",
            confidence=0.4,
            probabilities={"standard": 0.7, "complex": 0.3},
        ),
        JevAssessment(
            **call, question="intent", status="error", error_type="wrong_options"
        ),
    ]


def intervention(n: int) -> Intervention:
    return Intervention(
        at=datetime(2026, 11, 9, tzinfo=UTC) + timedelta(seconds=n),
        backend="qwen3-1.7b",
        action="disabled",
        reason=f"reason {n}",
    )


def test_saved_request_reads_back_unchanged(make_store: MakeStore) -> None:
    async def body(store: Store) -> None:
        saved = response()
        await store.save_request(saved)
        assert await store.get_request(saved.id) == saved
        assert await store.get_request(uuid4()) is None

    run(make_store(), body)


def test_feedback_is_kept_once_per_request_and_replaced(make_store: MakeStore) -> None:
    async def body(store: Store) -> None:
        saved = response()
        await store.save_request(saved)
        assert await store.get_feedback(saved.id) is None
        await store.save_feedback(saved.id, "up")
        await store.save_feedback(saved.id, "down")
        assert await store.get_feedback(saved.id) == "down"

    run(make_store(), body)


def test_recent_requests_are_newest_first_and_limited(make_store: MakeStore) -> None:
    async def body(store: Store) -> None:
        saved = [response(n) for n in range(5)]
        for item in saved:
            await store.save_request(item)
        assert await store.recent_requests(3) == saved[::-1][:3]
        assert await store.recent_requests(20) == saved[::-1]

    run(make_store(), body)


def test_retention_limit_drops_the_oldest(make_store: MakeStore) -> None:
    async def body(store: Store) -> None:
        saved = [response(n) for n in range(5)]
        for item in saved:
            await store.save_request(item)
        assert [r.id for r in await store.recent_requests(10)] == [
            r.id for r in saved[:1:-1]
        ]
        assert await store.get_request(saved[0].id) is None
        assert await store.get_request(saved[4].id) == saved[4]

    run(make_store(limit=3), body)


def test_interventions_keep_order_and_return_the_last(make_store: MakeStore) -> None:
    async def body(store: Store) -> None:
        assert await store.recent_interventions(50) == []
        await store.save_interventions([])
        await store.save_interventions([intervention(0), intervention(1)])
        await store.save_interventions([intervention(2)])
        assert await store.recent_interventions(50) == [
            intervention(n) for n in range(3)
        ]
        assert await store.recent_interventions(2) == [intervention(1), intervention(2)]

    run(make_store(), body)


def test_stored_responses_ignore_fields_this_version_lacks() -> None:
    """A row saved by a newer gateway still reads after an image rollback."""
    saved = response().model_dump(mode="json")
    saved["added_later"] = 1
    saved["trace"]["also_added_later"] = {"x": 1}
    assert stored_response(saved) == response_with_id(saved)
    # The API models themselves stay strict.
    with pytest.raises(ValidationError):
        ChatResponse.model_validate(saved)


def response_with_id(saved: dict) -> ChatResponse:
    known = {k: v for k, v in saved.items() if k != "added_later"}
    known["trace"] = {
        k: v for k, v in saved["trace"].items() if k != "also_added_later"
    }
    return ChatResponse.model_validate(known)


def test_postgres_reads_rows_with_unknown_trace_fields(postgres_url: str) -> None:
    saved = response()

    async def body(store: Store) -> None:
        await store.save_request(saved)
        async with await psycopg.AsyncConnection.connect(postgres_url) as conn:
            await conn.execute(
                "UPDATE requests SET response = jsonb_set(response, "
                "'{trace,added_later}', '1') WHERE id = %s",
                (saved.id,),
            )
            await conn.commit()
        assert await store.get_request(saved.id) == saved
        assert await store.recent_requests(1) == [saved]

    run(PostgresStore(postgres_url, 10, connect_timeout=10), body)


def test_memory_store_keeps_the_last_50_interventions() -> None:
    async def body(store: Store) -> None:
        await store.save_interventions([intervention(n) for n in range(60)])
        kept = await store.recent_interventions(100)
        assert kept == [intervention(n) for n in range(10, 60)]

    run(MemoryStore(10), body)


def test_api_reads_history_from_the_store(make_store: MakeStore) -> None:
    settings = Settings(_env_file=None)
    message = "My card has not arrived, tracking code zebra-quartz"
    with TestClient(create_app(settings, store=make_store())) as client:
        chat = client.post("/v1/chat", json={"message": message}).json()
        fetched = client.get(f"/v1/requests/{chat['id']}")
        assert fetched.status_code == 200
        assert fetched.json() == chat
        recent = client.get("/v1/health").json()["recent_requests"]
        assert [r["completed_at"] for r in recent] == [chat["completed_at"]]
        assert "zebra-quartz" not in fetched.text


def test_memory_store_saves_jev_assessments_with_the_request() -> None:
    store = MemoryStore(1)
    first, second = response(0), response(1)
    asyncio.run(store.save_request(first, assessments(first.id)))
    asyncio.run(store.save_request(second, assessments(second.id)))
    # The request limit is 1, and the assessments keep 2 per request.
    assert list(store.requests) == [second.id]
    assert [r.request_id for r in store.jev_assessments] == [second.id] * 2


def test_postgres_saves_jev_assessments_with_the_request(postgres_url: str) -> None:
    first, second = response(0), response(1)
    records = assessments(first.id)

    async def body(store: Store) -> None:
        await store.save_request(first, records)
        await store.save_request(second, assessments(second.id))

    run(PostgresStore(postgres_url, 1, connect_timeout=10), body)
    with psycopg.connect(postgres_url) as conn:
        rows = conn.execute(
            "SELECT request_id, question, status, mocked, option_set_version,"
            " choice, error_type, record FROM jev_assessments ORDER BY seq"
        ).fetchall()
        kept = conn.execute("SELECT id FROM requests").fetchall()
    # The first request is pruned; its assessments stay for the monitor.
    assert kept == [(second.id,)]
    assert len(rows) == 4
    assert rows[0][:7] == (
        first.id,
        "route",
        "ok",
        False,
        "labels-0123456789ab",
        "standard",
        None,
    )
    assert rows[1][:7] == (
        first.id,
        "intent",
        "error",
        False,
        "labels-0123456789ab",
        None,
        "wrong_options",
    )
    assert [JevAssessment.model_validate(row[7]) for row in rows[:2]] == records


def test_postgres_saves_a_request_and_its_assessments_together(
    postgres_url: str,
) -> None:
    saved = response(0)
    broken = assessments(saved.id)
    broken.append(broken[0])  # a duplicate (call_id, question) row fails

    async def body(store: Store) -> None:
        with pytest.raises(psycopg.errors.UniqueViolation):
            await store.save_request(saved, broken)
        assert await store.get_request(saved.id) is None

    run(PostgresStore(postgres_url, 10, connect_timeout=10), body)


def test_postgres_history_survives_a_restart(postgres_url: str) -> None:
    """A new store on the same database is what a restarted gateway sees."""
    settings = Settings(_env_file=None)
    with TestClient(create_app(settings, store=PostgresStore(postgres_url, 10))) as c:
        chat = c.post("/v1/chat", json={"message": "card arrival"}).json()
    with TestClient(create_app(settings, store=PostgresStore(postgres_url, 10))) as c:
        assert c.get(f"/v1/requests/{chat['id']}").json() == chat
        assert len(c.get("/v1/health").json()["recent_requests"]) == 1


def test_postgres_keeps_no_message_text(postgres_url: str) -> None:
    settings = Settings(_env_file=None)
    with TestClient(create_app(settings, store=PostgresStore(postgres_url, 10))) as c:
        c.post("/v1/chat", json={"message": "card arrival zebra-quartz"})
    with psycopg.connect(postgres_url) as conn:
        rows = conn.execute("SELECT row_to_json(requests)::text FROM requests")
        dumped = [row[0] for row in rows.fetchall()]
        rows = conn.execute(
            "SELECT row_to_json(jev_assessments)::text FROM jev_assessments"
        )
        jev = [row[0] for row in rows.fetchall()]
    assert len(dumped) == 1
    assert "zebra-quartz" not in dumped[0]
    assert len(jev) == 2
    assert not any("zebra-quartz" in row for row in jev)


def test_reply_check_is_saved_without_text(
    make_store: MakeStore, request: pytest.FixtureRequest
) -> None:
    check = ReplyCheck(
        request_id=uuid4(),
        call_id=uuid4(),
        status="ok",
        finished_at=datetime(2026, 11, 26, 8, 0, tzinfo=UTC),
        mocked=True,
        option_set_version="mock-intents-0123456789ab",
        latency_ms=12.5,
        jev_model="mock-jev",
        input_tokens=0,
        output_tokens=0,
        intent_first="card_arrival",
        intent_second="lost_or_stolen_card",
        intent_agrees=False,
        reply_fit="does_not_fit",
        reply_fit_confidence=0.8,
    )

    async def body(store: Store) -> None:
        await store.save_reply_check(check)

    store = make_store()
    run(store, body)
    if isinstance(store, MemoryStore):
        assert list(store.reply_checks) == [check]
        return
    with psycopg.connect(request.getfixturevalue("postgres_url")) as conn:
        row = conn.execute(
            "SELECT status, mocked, latency_ms, intent_first, intent_second,"
            " intent_agrees, route_agrees, reply_fit, record"
            " FROM jev_reply_checks WHERE call_id = %s",
            (check.call_id,),
        ).fetchone()
    assert row is not None
    assert row[:8] == (
        "ok", True, 12.5, "card_arrival", "lost_or_stolen_card", False, None,
        "does_not_fit",
    )  # fmt: skip
    assert ReplyCheck.model_validate(row[8]) == check


def test_postgres_copies_the_escalation_fields_into_columns(
    postgres_url: str,
) -> None:
    settings = Settings(_env_file=None, escalation_enabled=True)
    with TestClient(create_app(settings, store=PostgresStore(postgres_url, 10))) as c:
        # The mock models give 0.3 for a message they cannot match.
        chat = c.post("/v1/chat", json={"message": "zzz qqq"}).json()
    assert chat["trace"]["escalated"] is True
    with psycopg.connect(postgres_url) as conn:
        row = conn.execute(
            "SELECT escalation_score, escalated FROM requests WHERE id = %s",
            (chat["id"],),
        ).fetchone()
    assert row == (0.3, True)


def test_migrations_run_once(postgres_url: str) -> None:
    async def main() -> None:
        async with await psycopg.AsyncConnection.connect(postgres_url) as conn:
            first = await migrate(conn)
            second = await migrate(conn)
            cur = await conn.execute("SELECT version, name FROM schema_migrations")
            rows = await cur.fetchall()
        # Every file in migrations/, in order, so a new migration needs no edit.
        files = sorted(path.name for path in MIGRATIONS.glob("*.sql"))
        assert files[:2] == [
            "001_requests_and_interventions.sql",
            "002_jev_assessments.sql",
        ]
        assert first == files
        assert second == []
        assert sorted(rows) == [(int(name.split("_", 1)[0]), name) for name in files]

    asyncio.run(main())


def test_postgres_store_needs_a_url() -> None:
    with pytest.raises(ValidationError, match="APP_DATABASE_URL is required"):
        Settings(_env_file=None, store="postgres")
    with pytest.raises(ValidationError, match="APP_DATABASE_URL is required"):
        Settings(_env_file=None, store="postgres", database_url="")


def test_database_url_is_secret_and_selects_the_store() -> None:
    url = "postgresql://gateway:hunter2-secret@postgres:5432/gateway"
    settings = Settings(_env_file=None, store="postgres", database_url=url)
    assert "hunter2-secret" not in repr(settings)
    assert isinstance(create_store(settings), PostgresStore)
    assert isinstance(create_store(Settings(_env_file=None)), MemoryStore)


class BrokenStore(MemoryStore):
    def __init__(self) -> None:
        super().__init__(10)
        self.fail = True

    async def save_request(
        self, response: ChatResponse, jev: Sequence[JevAssessment] = ()
    ) -> None:
        if self.fail:
            raise ConnectionError("database is down")
        await super().save_request(response, jev)

    async def save_interventions(self, items: object) -> None:
        if self.fail:
            raise ConnectionError("database is down")
        await super().save_interventions(items)  # type: ignore[arg-type]


def test_store_failure_still_returns_the_reply(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = BrokenStore()
    settings = Settings(
        _env_file=None,
        backends_path="config/backends.chaos.json",
        monitor_min_samples=1,
        monitor_window=1,
    )
    caplog.set_level(logging.WARNING)
    with TestClient(create_app(settings, store=store)) as client:
        chat = client.post("/v1/chat", json={"message": "card arrival"})
        assert chat.status_code == 200
        assert chat.json()["trace"]["controller_action"].startswith("disabled")
        assert "Could not save request (ConnectionError)" in caplog.text
        assert "Could not save interventions (ConnectionError)" in caplog.text
        assert client.get(f"/v1/requests/{chat.json()['id']}").status_code == 404
        # Unsaved interventions are kept and saved once the store recovers.
        store.fail = False
        health = client.get("/v1/health").json()
        assert [i["action"] for i in health["interventions"]] == ["disabled"]
    assert "database is down" not in caplog.text


# Review fixes (PR 72): bounded waits, no secrets in logs or errors, order.

SECRET_URL = "postgresql://gw:Hunter2Pass@127.0.0.1:1/gw"


class HangingStore(MemoryStore):
    async def save_request(
        self, response: ChatResponse, jev: Sequence[JevAssessment] = ()
    ) -> None:
        await asyncio.sleep(60)

    async def save_interventions(self, items: object) -> None:
        await asyncio.sleep(60)


def chaos_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "backends_path": "config/backends.chaos.json",
        "monitor_min_samples": 1,
        "monitor_window": 1,
    } | overrides
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


def test_a_hanging_store_delays_the_reply_by_the_timeout_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    settings = chaos_settings(store_timeout_seconds=0.2)
    with TestClient(create_app(settings, store=HangingStore(10))) as client:
        start = time.perf_counter()
        chat = client.post("/v1/chat", json={"message": "card arrival"})
        elapsed = time.perf_counter() - start
    assert chat.status_code == 200
    # One intervention save and one request save, each cut off at 0.2 s.
    assert elapsed < 1.5
    assert "Could not save interventions (TimeoutError)" in caplog.text
    assert "Could not save request (TimeoutError)" in caplog.text


def test_unreachable_postgres_is_quick_and_keeps_the_url_out_of_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    settings = Settings(_env_file=None)

    async def main() -> float:
        store = PostgresStore(SECRET_URL, 10, timeout=0.3)
        await store.pool.open(wait=False)
        gateway = Gateway(settings, MockJevRouter(settings.intents_path), store=store)
        try:
            start = time.perf_counter()
            await gateway.chat("card arrival")
            await asyncio.sleep(0.5)  # let the pool log its connection attempts
            return time.perf_counter() - start - 0.5
        finally:
            await store.close()

    assert asyncio.run(main()) < 2
    assert "Could not save request" in caplog.text
    assert "Hunter2Pass" not in caplog.text
    assert "127.0.0.1" not in caplog.text


def test_a_malformed_url_fails_without_quoting_it() -> None:
    with pytest.raises(ValidationError, match="not a valid Postgres URL") as exc:
        Settings(
            _env_file=None,
            store="postgres",
            database_url="postgresq://gw:Hunter2Pass@db:5432/gw",
        )
    assert "Hunter2Pass" not in str(exc.value)


def test_settings_errors_do_not_print_secrets() -> None:
    with pytest.raises(ValidationError) as exc:
        Settings(
            _env_file=None,
            monitor_min_samples=30,
            store="postgres",
            database_url=SECRET_URL,
            jev_api_key="sk-Hunter2Key",
        )
    assert "Hunter2Pass" not in str(exc.value)
    assert "Hunter2Key" not in str(exc.value)


def test_the_public_password_is_refused_outside_local_runs() -> None:
    defaults = Path("env/compose.defaults.env").read_text()
    assert f":{PUBLIC_DATABASE_PASSWORD}@" in defaults
    assert f"POSTGRES_PASSWORD={PUBLIC_DATABASE_PASSWORD}" in defaults
    url = f"postgresql://gateway:{PUBLIC_DATABASE_PASSWORD}@postgres:5432/gateway"
    Settings(_env_file=None, store="postgres", database_url=url)
    for environment in ("staging", "production"):
        with pytest.raises(ValidationError, match="public password"):
            Settings(
                _env_file=None,
                environment=environment,
                store="postgres",
                database_url=url,
            )


def test_postgres_env_template_does_not_set_a_password() -> None:
    lines = Path("env/postgres.env.example").read_text().splitlines()
    assert not [line for line in lines if line.startswith("POSTGRES_PASSWORD")]


def test_a_failed_save_keeps_interventions_in_order() -> None:
    """A retried batch must not land after a newer one saved meanwhile."""

    class FirstSaveFails(MemoryStore):
        def __init__(self) -> None:
            super().__init__(10)
            self.release = asyncio.Event()
            self.calls = 0

        async def save_interventions(self, items: object) -> None:
            self.calls += 1
            if self.calls == 1:
                await self.release.wait()
                raise ConnectionError("database is down")
            await super().save_interventions(items)  # type: ignore[arg-type]

    settings = Settings(_env_file=None)

    async def main() -> list[Intervention]:
        store = FirstSaveFails()
        gateway = Gateway(settings, MockJevRouter(settings.intents_path), store=store)
        gateway.controller.unsaved.append(intervention(0))
        first = asyncio.create_task(gateway.save_interventions())
        await asyncio.sleep(0)
        gateway.controller.unsaved.append(intervention(1))
        second = asyncio.create_task(gateway.save_interventions())
        await asyncio.sleep(0)
        store.release.set()
        await asyncio.gather(first, second)
        return await store.recent_interventions(10)

    assert asyncio.run(main()) == [intervention(0), intervention(1)]


def test_shutdown_saves_pending_interventions() -> None:
    store = MemoryStore(10)
    with TestClient(create_app(Settings(_env_file=None), store=store)) as client:
        # As if a /metrics scrape had noticed a re-enable after the last request.
        client.app.state.gateway.controller.unsaved.append(intervention(0))
    assert list(store.interventions) == [intervention(0)]


def test_monitor_samples_keep_the_newest_per_window(make_store: MakeStore) -> None:
    start = datetime(2026, 11, 22, 12, tzinfo=UTC)
    samples = [
        MonitorSample(
            at=start + timedelta(seconds=i),
            model="qwen3-1.7b",
            monitor="failure",
            outcome="call_error" if i == 0 else "ok",
            epoch=None if i < 2 else 3,
        )
        for i in range(4)
    ] + [
        MonitorSample(
            at=start + timedelta(seconds=10),
            model="qwen3-1.7b",
            monitor="semantic",
            outcome="disagree",
            traffic="own",
        ),
        MonitorSample(
            at=start + timedelta(seconds=11),
            model="qwen3-4b",
            monitor="semantic",
            outcome="agree",
            traffic="rerouted",
        ),
    ]

    async def body(store: Store) -> None:
        await store.save_monitor_samples(samples[:3])
        await store.save_monitor_samples(samples[3:])
        await store.save_monitor_samples(samples[3:4])  # a retried save
        newest = await store.recent_monitor_samples(per_window=2)
        # The oldest failure sample drops out; the rest come back oldest first,
        # and the retried one only once.
        assert newest == samples[2:]

    run(make_store(), body)


def release_event(
    minute: int, backend: str, action: str, version: str, revision: int = 0
) -> ReleaseEvent:
    return ReleaseEvent(
        at=datetime(2026, 11, 23, 12, minute, tzinfo=UTC),
        backend=backend,  # type: ignore[arg-type]
        action=action,  # type: ignore[arg-type]
        version=version,
        from_version="base" if action != "confirmed" else None,
        rollback_target="base" if action == "deployed" else None,
        actor="operator",
        reason=f"step {minute}",
        revision=revision or minute + 1,
    )


def test_a_committed_release_change_is_dated_when_it_is_written(
    make_store: MakeStore,
) -> None:
    planned = release_event(0, "qwen3-1.7b", "deployed", "v2-good").model_copy(
        update={"at": datetime.now(UTC) - timedelta(seconds=30)}
    )

    async def body(store: Store) -> None:
        before = datetime.now(UTC)
        saved = await store.commit_release_change(planned)
        after = datetime.now(UTC)
        # Everything but the time is the change as planned.
        assert saved.model_copy(update={"at": planned.at}) == planned
        assert before - timedelta(seconds=1) <= saved.at <= after + timedelta(seconds=1)
        assert saved.at > planned.at + timedelta(seconds=20)
        # What a restart reads is what the gateway applied.
        assert await store.latest_release_events() == [saved]
        assert await store.latest_release_changes() == [saved]
        # The same change again is the saved copy, not a new row.
        assert await store.commit_release_change(planned) == saved
        assert len(await store.recent_release_events(10)) == 1
        # A different change under the same revision is a conflict.
        clash = planned.model_copy(update={"version": "v3"})
        with pytest.raises(RevisionTaken):
            await store.commit_release_change(clash)
        assert await store.latest_release_events() == [saved]

    run(make_store(), body)


def test_release_events_keep_order_and_the_latest_per_model(
    make_store: MakeStore,
) -> None:
    events = [
        release_event(0, "qwen3-1.7b", "deployed", "v2-good"),
        release_event(1, "qwen3-4b", "deployed", "v2-good"),
        release_event(2, "qwen3-1.7b", "rolled_back", "base"),
    ]

    async def body(store: Store) -> None:
        assert await store.latest_release_events() == []
        await store.save_release_events(events[:2])
        await store.save_release_events(events[2:])
        await store.save_release_events([])
        assert await store.recent_release_events(10) == events
        assert await store.recent_release_events(2) == events[1:]
        latest = await store.latest_release_events()
        assert sorted(latest, key=lambda e: e.backend) == [events[2], events[1]]

    run(make_store(), body)


def test_latest_release_changes_skip_confirmations_and_kept_records(
    make_store: MakeStore,
) -> None:
    small, large = "qwen3-1.7b", "qwen3-4b"
    deploy = release_event(0, small, "deployed", "v2-good")
    kept = release_event(1, small, "deployed", "v2-good", 9).model_copy(
        update={
            "reason": f"change to v3 {KEPT_REASON_MARKER}; kept v2-good",
            "from_version": None,
        }
    )
    confirm = release_event(2, small, "confirmed", "v2-good")
    rollback = release_event(3, large, "rolled_back", "base")
    filler = [
        release_event(4 + i % 50, large, "deployed", "v2-good", 10 + i)
        for i in range(250)
    ]

    async def body(store: Store) -> None:
        assert await store.latest_release_changes() == []
        await store.save_release_events([deploy, kept, confirm, rollback])
        # The small model's newest change is the deploy: the kept record and
        # the confirmation don't count.
        changes = await store.latest_release_changes()
        assert sorted(changes, key=lambda e: e.backend) == [deploy, rollback]
        # However many newer events the other model has.
        await store.save_release_events(filler)
        changes = await store.latest_release_changes()
        assert [e for e in changes if e.backend == small] == [deploy]

    run(make_store(), body)


def test_canary_events_read_back_and_are_not_release_changes(
    make_store: MakeStore,
) -> None:
    small = "qwen3-1.7b"
    deploy = release_event(0, small, "deployed", "v2-good")
    canary = ReleaseEvent(
        at=datetime(2026, 11, 23, 12, 1, tzinfo=UTC),
        backend=small,
        action="canary_set",
        version="v2-good",
        rollback_target="base",
        actor="operator",
        # An operator reason that happens to hold the kept marker.
        reason=f"try v3; {KEPT_REASON_MARKER}",
        revision=2,
        canary="v3",
        canary_percent=10,
        status="stable",
    )
    stop = canary.model_copy(
        update={
            "action": "canary_stopped",
            "actor": "controller",
            "reason": "canary v3 kept failing",
            "revision": 3,
            "canary": None,
            "canary_percent": 0,
        }
    )

    async def body(store: Store) -> None:
        await store.save_release_events([deploy, canary])
        assert await store.latest_release_events() == [canary]
        await store.save_release_events([stop])
        assert await store.recent_release_events(10) == [deploy, canary, stop]
        assert await store.latest_release_events() == [stop]
        # A canary change leaves the model's version alone, so the deploy is
        # still its newest release change, and is not voided as kept.
        assert await store.latest_release_changes() == [deploy]

    run(make_store(), body)


def test_a_restarted_app_resumes_from_postgres(postgres_url: str) -> None:
    settings = Settings(
        _env_file=None,
        store="postgres",
        database_url=postgres_url,
        backends_path=Path("config/backends.chaos.json"),
    )
    with TestClient(create_app(settings)) as client:
        for _ in range(5):
            client.post("/v1/chat", json={"message": "my card has not arrived"})
        before = client.get("/v1/health").json()
    with TestClient(create_app(settings)) as client:
        after = client.get("/v1/health").json()
    small = {m["name"]: m for m in after["monitor"]}["qwen3-1.7b"]
    assert small["disabled_by_controller"] is True
    assert small["format_failures"] == 5
    assert [m["samples"] for m in after["monitor"]] == [
        m["samples"] for m in before["monitor"]
    ]


def test_latest_interventions_per_model_and_action(make_store: MakeStore) -> None:
    start = datetime(2026, 11, 22, 12, tzinfo=UTC)

    def item(seconds: int, backend: str, action: str) -> Intervention:
        return Intervention(
            at=start + timedelta(seconds=seconds),
            backend=backend,
            action=action,
            reason="test",
        )

    items = [
        item(0, "qwen3-1.7b", "operator_disabled"),
        item(1, "qwen3-4b", "operator_disabled"),
        item(2, "qwen3-4b", "operator_enabled"),
        item(3, "qwen3-4b", "disabled"),
        item(4, "qwen3-1.7b", "kept_last_backend"),
        item(5, "qwen3-4b", "operator_disabled"),
    ]

    async def body(store: Store) -> None:
        await store.save_interventions(items)
        latest = await store.latest_interventions(
            ["operator_disabled", "operator_enabled", "disabled"]
        )
        assert latest == [items[0], items[2], items[3], items[5]]

    run(make_store(), body)


def test_the_highest_revision_wins_and_repeats_are_ignored(
    make_store: MakeStore,
) -> None:
    older = release_event(0, "qwen3-1.7b", "deployed", "v2-good", revision=1)
    newer = release_event(1, "qwen3-1.7b", "rolled_back", "base", revision=2)

    async def body(store: Store) -> None:
        # Written newest first, as a late write can land.
        await store.save_release_events([newer])
        await store.save_release_events([older])
        await store.save_release_events([newer])  # a retried write
        assert await store.latest_release_events() == [newer]
        assert len(await store.recent_release_events(10)) == 2

    run(make_store(), body)


def test_a_different_change_under_a_saved_revision_is_a_conflict(
    make_store: MakeStore,
) -> None:
    """Review 4 of #107: a write that the unique revision skips is reported,
    not counted as saved. The rest of the batch is saved."""
    saved = release_event(0, "qwen3-1.7b", "deployed", "v2-good", revision=1)
    clash = release_event(1, "qwen3-1.7b", "deployed", "v2-label-swap", revision=1)
    other = release_event(2, "qwen3-4b", "deployed", "v2-good", revision=1)

    async def body(store: Store) -> None:
        await store.save_release_events([saved])
        with pytest.raises(RevisionTaken) as taken:
            await store.save_release_events([clash, other])
        assert taken.value.events == [clash]
        latest = await store.latest_release_events()
        assert sorted(latest, key=lambda e: e.backend) == [saved, other]

    run(make_store(), body)


def test_postgres_release_survives_a_restart(postgres_url: str, tmp_path) -> None:
    catalog = tmp_path / "releases.json"
    catalog.write_text(
        '{"qwen3-1.7b": {"v2-bad-format": '
        '{"description": "Bad", "changes": {"fault_rate": 1}}}}'
    )
    settings = Settings(
        _env_file=None,
        releases_path=catalog,
        operator_token="operator-token-for-tests-only-0123456789",
    )
    auth = {"Authorization": "Bearer operator-token-for-tests-only-0123456789"}
    url = "/v1/operator/models/qwen3-1.7b/release"

    def app() -> TestClient:
        store = PostgresStore(postgres_url, 100, connect_timeout=10)
        return TestClient(
            create_app(settings, MockJevRouter(settings.intents_path), store=store)
        )

    with app() as client:
        assert client.post(url, json={"version": "v2-bad-format"}, headers=auth)
    with app() as client:
        health = client.get("/v1/health").json()
        small = {r["name"]: r for r in health["releases"]}["qwen3-1.7b"]
        assert (small["version"], small["status"]) == ("v2-bad-format", "watching")
        assert [e["action"] for e in health["release_history"]] == ["deployed"]


def test_migration_numbers_are_unique() -> None:
    """The runner keys files by their number, so two files with the same
    number would collide on a fresh database or be skipped on an upgrade."""
    numbers = [path.name.split("_", 1)[0] for path in MIGRATIONS.glob("*.sql")]
    assert len(numbers) == len(set(numbers))


def test_migrations_upgrade_from_every_applied_prefix(
    postgres_url: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A database that already ran the first k files gets exactly the rest."""
    files = sorted(MIGRATIONS.glob("*.sql"))

    async def main() -> None:
        for k in range(1, len(files)):
            async with await psycopg.AsyncConnection.connect(postgres_url) as conn:
                await conn.execute("DROP SCHEMA IF EXISTS up CASCADE")
                await conn.execute("CREATE SCHEMA up")
                await conn.execute("SET search_path TO up")
                old = tmp_path / f"old{k}"
                old.mkdir()
                for path in files[:k]:
                    (old / path.name).write_text(path.read_text(encoding="utf-8"))
                monkeypatch.setattr("app_assignment_1.store.MIGRATIONS", old)
                assert await migrate(conn) == [p.name for p in files[:k]]
                monkeypatch.setattr("app_assignment_1.store.MIGRATIONS", MIGRATIONS)
                assert await migrate(conn) == [p.name for p in files[k:]]
                assert await migrate(conn) == []
                await conn.execute("DROP SCHEMA up CASCADE")

    asyncio.run(main())


def test_a_version_recorded_under_another_file_name_stops_startup(
    postgres_url: str,
) -> None:
    async def main() -> None:
        async with await psycopg.AsyncConnection.connect(postgres_url) as conn:
            await migrate(conn)
            await conn.execute(
                "UPDATE schema_migrations SET name = 'other.sql' WHERE version = 1"
            )
            with pytest.raises(RuntimeError, match="renumber"):
                await migrate(conn)
            await conn.execute(
                "UPDATE schema_migrations SET name = %s WHERE version = 1",
                ("001_requests_and_interventions.sql",),
            )

    asyncio.run(main())


def test_latest_release_changes_use_revision_and_skip_voided_deploys(
    make_store: MakeStore,
) -> None:
    small = "qwen3-1.7b"
    # An operator's reason may hold the kept phrase and is still a deploy.
    first = release_event(0, small, "deployed", "v2-good", 1).model_copy(
        update={"reason": f"retry, {KEPT_REASON_MARKER}"}
    )
    # Saved before revision 2, which a retried save lands after revision 3.
    third = release_event(1, small, "deployed", "v2-faster", 3)
    second = release_event(2, small, "rolled_back", "base", 2)

    async def body(store: Store) -> None:
        await store.save_release_events([first])
        assert await store.latest_release_changes() == [first]
        await store.save_release_events([third, second])
        assert await store.latest_release_changes() == [third]
        # A kept record right after a change says that change was not made.
        kept = release_event(3, small, "confirmed", "v2-faster", 4).model_copy(
            update={"reason": f"change to v3 {KEPT_REASON_MARKER}; kept v2-faster"}
        )
        await store.save_release_events([kept])
        assert await store.latest_release_changes() == [second]
        voided = release_event(4, small, "deployed", "v3", 5)
        kept2 = kept.model_copy(update={"revision": 6})
        await store.save_release_events([voided, kept2])
        assert await store.latest_release_changes() == [second]

    run(make_store(), body)


def test_ping_answers_on_an_open_store(make_store: MakeStore) -> None:
    async def body(store: Store) -> None:
        await store.ping()

    run(make_store(), body)


def test_postgres_ping_raises_when_the_database_is_gone() -> None:
    # Nothing listens on port 9, so the pool cannot hand out a connection.
    store = PostgresStore(
        "postgresql://u:p@127.0.0.1:9/db", connect_timeout=1, timeout=0.5
    )

    async def main() -> None:
        with pytest.raises(Exception):  # noqa: B017, PT011
            await store.ping()

    asyncio.run(main())
