"""Canary releases: the per-request split (release.py) and each model's
canary, built on the model releases of releases.py."""

import json
import random
from collections import deque
from collections.abc import Sequence
from pathlib import Path
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app_assignment_1.api import create_app
from app_assignment_1.config import Settings
from app_assignment_1.release import CanaryGuard, canary_bucket, in_canary
from app_assignment_1.router import MockJevRouter
from app_assignment_1.schemas import ReleaseEvent
from app_assignment_1.service import Gateway
from app_assignment_1.store import MemoryStore

TOKEN = "operator-token-for-tests-only-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
SMALL, LARGE = "qwen3-1.7b", "qwen3-4b"
STANDARD = "my card has not arrived"  # the small model's route
COMPLEX = "my card was stolen"  # the large model's route
CATALOG = {
    SMALL: {
        "v2-good": {"description": "Fine", "changes": {"latency_ms": 1}},
        "v3-good": {"description": "Also fine", "changes": {"latency_ms": 2}},
        "v2-bad-format": {"description": "Bad", "changes": {"fault_rate": 1}},
        "v2-outage": {"description": "Down", "changes": {"error_rate": 1}},
    },
    LARGE: {"v2-good": {"description": "Fine", "changes": {"latency_ms": 2}}},
}


def ids(count: int, seed: int = 0) -> list[UUID]:
    rng = random.Random(seed)
    return [UUID(int=rng.getrandbits(128), version=4) for _ in range(count)]


def make_settings(tmp_path: Path, catalog=None, **overrides: object) -> Settings:
    backends = json.loads(Path("config/backends.json").read_text())
    for backend in backends:
        backend["latency_ms"] = 0
    path = tmp_path / "backends.json"
    path.write_text(json.dumps(backends))
    releases = tmp_path / "releases.json"
    releases.write_text(json.dumps(CATALOG if catalog is None else catalog))
    values = {
        "operator_token": TOKEN,
        "controller_cooldown_seconds": 30,
        "monitor_window": 10,
        "monitor_min_samples": 4,
        "release_watch_samples": 6,
        "rate_limit_per_minute": 0,  # the tests send bursts
    } | overrides
    return Settings(
        _env_file=None,
        backends_path=path,
        releases_path=releases,
        **values,  # type: ignore[arg-type]
    )


@pytest.fixture
def store() -> MemoryStore:
    return MemoryStore(500)


@pytest.fixture
def client(tmp_path: Path, store: MemoryStore):
    with TestClient(create_app(make_settings(tmp_path), store=store)) as client:
        yield client


def chat(client: TestClient, message: str = STANDARD):
    return client.post("/v1/chat", json={"message": message})


def health(client: TestClient) -> dict:
    return client.get("/v1/health").json()


def releases(client: TestClient) -> dict[str, dict]:
    return {r["name"]: r for r in health(client)["releases"]}


def canary(client: TestClient, version: str, percent: object, name: str = SMALL):
    return client.post(
        f"/v1/operator/models/{name}/canary",
        json={"version": version, "percent": percent},
        headers=AUTH,
    )


def stop(client: TestClient, name: str = SMALL):
    return client.post(f"/v1/operator/models/{name}/canary/stop", headers=AUTH)


def deploy(client: TestClient, version: str, name: str = SMALL):
    return client.post(
        f"/v1/operator/models/{name}/release",
        json={"version": version},
        headers=AUTH,
    )


# --- the split ---


def test_bucket_is_fixed_for_a_request_id():
    request_id = ids(1)[0]
    assert canary_bucket(request_id) == canary_bucket(UUID(str(request_id)))
    assert all(0 <= canary_bucket(i) < 100 for i in ids(500))


@pytest.mark.parametrize(
    ("request_id", "bucket"),
    [
        # Worked out by hand: SHA-256 of the 16 ID bytes, the first 8 bytes
        # big-endian, mod 100. Hashing fewer bytes or another modulus changes
        # every one of these.
        ("00000000-0000-4000-8000-000000000000", 32),
        ("12345678-1234-4234-8234-123456789abc", 15),
        ("ffffffff-ffff-4fff-bfff-ffffffffffff", 87),
        ("6f1c2a9e-3b4d-4e5f-9a1b-2c3d4e5f6a7b", 82),
    ],
)
def test_known_request_ids_get_known_buckets(request_id: str, bucket: int):
    assert canary_bucket(UUID(request_id)) == bucket


@pytest.mark.parametrize(
    ("percent", "tolerance"),
    # 20,000 fixed IDs. One standard error is 0.07 points at 1% and 99%, and
    # 0.35 points at 50%; each tolerance is a few of those.
    [(1, 0.005), (10, 0.01), (50, 0.015), (99, 0.005)],
)
def test_the_share_matches_the_percent(percent: int, tolerance: float):
    picked = [in_canary(canary_bucket(i), percent) for i in ids(20_000, seed=84)]
    assert abs(sum(picked) / 20_000 - percent / 100) < tolerance


def test_no_share_and_full_share():
    buckets = [canary_bucket(i) for i in ids(200)]
    assert not any(in_canary(b, 0) for b in buckets)
    assert all(in_canary(b, 100) for b in buckets)


def test_raising_the_percent_only_moves_stable_requests():
    for request_id in ids(2000):
        bucket = canary_bucket(request_id)
        if in_canary(bucket, 10):
            assert in_canary(bucket, 30)


def test_canary_guard_trips_once_when_the_window_fails():
    guard = CanaryGuard(window=10, min_samples=4, threshold=0.5)
    assert [guard.record("v2", True) for _ in range(5)] == [False] * 3 + [True, False]
    guard.reset()
    assert not any(guard.record("v2", False) for _ in range(10))
    # A new canary version starts a fresh window.
    assert guard.record("v3", True) is False
    assert guard.outcomes == deque([True])


# --- the events ---


@pytest.mark.parametrize(
    "fields",
    [
        {"canary_percent": 0},  # a canary with no share
        {"canary": None},  # a share with no canary
        {"canary": "v2-good"},  # the version served
        {"canary_percent": 101},
        {"status": None},  # a canary event keeps the model's status
        {"action": "deployed"},  # and only a canary event carries one
    ],
)
def test_inconsistent_canary_events_are_refused(fields):
    event = {
        "at": "2026-11-30T12:00:00Z",
        "backend": SMALL,
        "action": "canary_set",
        "version": "v2-good",
        "actor": "operator",
        "reason": "test",
        "revision": 1,
        "canary": "v3",
        "canary_percent": 10,
        "status": "stable",
    }
    ReleaseEvent.model_validate(event)
    with pytest.raises(ValidationError):
        ReleaseEvent.model_validate(event | fields)


# --- the operator routes ---


def test_a_canary_takes_its_share_of_one_models_requests(client):
    assert canary(client, "v2-good", 30).status_code == 200
    state = releases(client)
    assert (state[SMALL]["canary"], state[SMALL]["canary_percent"]) == ("v2-good", 30)
    assert (state[SMALL]["version"], state[SMALL]["status"]) == ("base", "stable")
    assert state[LARGE]["canary"] is None
    on_canary = 0
    for _ in range(60):
        result = chat(client).json()
        trace = result["trace"]
        # The request's bucket decides, so it can be checked from its ID.
        expected = in_canary(canary_bucket(UUID(result["id"])), 30)
        assert trace["canary"] is expected
        assert trace["version_id"] == ("v2-good" if expected else "base")
        on_canary += expected
    assert 0 < on_canary < 60
    # The other model has no canary.
    for _ in range(10):
        trace = chat(client, COMPLEX).json()["trace"]
        assert (trace["model"], trace["version_id"], trace["canary"]) == (
            LARGE,
            "base",
            False,
        )


def test_the_share_can_change_and_the_canary_can_stop(client):
    canary(client, "v2-good", 10)
    assert canary(client, "v2-good", 100).status_code == 200
    assert all(chat(client).json()["trace"]["canary"] for _ in range(10))
    assert stop(client).status_code == 200
    assert releases(client)[SMALL]["canary"] is None
    assert not any(chat(client).json()["trace"]["canary"] for _ in range(10))
    actions = [e["action"] for e in health(client)["release_history"]]
    assert actions == ["canary_set", "canary_set", "canary_stopped"]


def test_canary_requests_are_refused_when_they_make_no_sense(client):
    assert canary(client, "v9", 10).status_code == 404
    assert canary(client, "base", 10).status_code == 409  # already served
    assert canary(client, "v2-good", 10).status_code == 200
    assert canary(client, "v2-good", 10).status_code == 409  # nothing changes
    assert canary(client, "v2-good", 0).status_code == 422
    assert canary(client, "v2-good", 101).status_code == 422
    assert canary(client, "v2-good", "10").status_code == 422  # strict int
    assert stop(client, LARGE).status_code == 409  # no canary to stop


@pytest.mark.parametrize("path", ["canary", "canary/stop"])
def test_canary_routes_need_the_token(client, path):
    url = f"/v1/operator/models/{SMALL}/{path}"
    body = {"version": "v2-good", "percent": 10}
    assert client.post(url, json=body).status_code == 401
    wrong = {"Authorization": "Bearer " + "x" * 40}
    assert client.post(url, json=body, headers=wrong).status_code == 401
    assert releases(client)[SMALL]["canary"] is None


def test_no_canary_during_a_watch(client):
    deploy(client, "v2-good")
    response = canary(client, "v3-good", 10)
    assert response.status_code == 409
    assert "watch" in response.json()["detail"]
    for _ in range(6):
        chat(client)
    assert releases(client)[SMALL]["status"] == "stable"
    assert canary(client, "v3-good", 10).status_code == 200


def test_promoting_deploys_the_canary_and_ends_it(client):
    canary(client, "v2-good", 20)
    assert deploy(client, "v2-good").status_code == 200
    state = releases(client)[SMALL]
    assert (state["version"], state["status"], state["canary"]) == (
        "v2-good",
        "watching",
        None,
    )
    assert state["rollback_target"] == "base"
    traces = [chat(client).json()["trace"] for _ in range(6)]
    assert {(t["version_id"], t["canary"]) for t in traces} == {("v2-good", False)}
    assert releases(client)[SMALL]["status"] == "stable"


def test_a_rollback_ends_the_canary(client):
    deploy(client, "v2-good")
    for _ in range(6):
        chat(client)
    canary(client, "v3-good", 50)
    rollback = client.post(f"/v1/operator/models/{SMALL}/rollback", headers=AUTH)
    assert rollback.status_code == 200
    state = releases(client)[SMALL]
    assert (state["version"], state["canary"]) == ("base", None)


# --- isolation from stable traffic ---


def test_a_failing_canary_stops_itself_and_never_disables_stable(client):
    canary(client, "v2-bad-format", 50)
    traces = [chat(client).json()["trace"] for _ in range(60)]
    on_canary = [t for t in traces if t["canary"]]
    assert on_canary and on_canary[0]["format_check"] == "failed"
    # Every stable reply is fine, and the canary stopped after a few.
    assert all(t["format_check"] == "passed" for t in traces if not t["canary"])
    assert len(on_canary) < 10
    state = releases(client)[SMALL]
    assert (state["version"], state["status"], state["canary"]) == (
        "base",
        "stable",
        None,
    )
    now = health(client)
    assert now["interventions"] == []
    small = {m["name"]: m for m in now["monitor"]}[SMALL]
    assert small["disabled_by_controller"] is False
    assert small["format_failures"] == 0
    stopped = now["release_history"][-1]
    assert (stopped["action"], stopped["actor"]) == ("canary_stopped", "controller")
    assert "kept failing" in stopped["reason"]


def test_a_canary_whose_calls_fail_leaves_stable_serving(client):
    """@verness's repro: canary calls that raise must not feed the controller."""
    canary(client, "v2-outage", 50)
    responses = [chat(client) for _ in range(40)]
    assert [r.status_code for r in responses] == [200] * 40
    traces = [r.json()["trace"] for r in responses]
    # A failed canary call falls back to the other model, like any failed call.
    assert any(t["model"] == LARGE for t in traces)
    now = health(client)
    assert now["interventions"] == []
    assert releases(client)[SMALL]["canary"] is None
    usage = {u["name"]: u for u in now["usage"]}[SMALL]
    # Usage describes stable traffic only.
    assert usage["failed_calls"] == 0
    assert usage["attempted_calls"] == sum(
        t["model"] == SMALL and not t["canary"] for t in traces
    )


def test_a_fault_on_the_model_leaves_its_canary_alone(client):
    canary(client, "v2-good", 100)
    body = {"model": SMALL, "fault": "bad_format", "rate": 1}
    assert client.post("/v1/faults", json=body, headers=AUTH).status_code == 200
    traces = [chat(client).json()["trace"] for _ in range(5)]
    assert all(t["canary"] and t["format_check"] == "passed" for t in traces)


def test_an_outcome_from_an_older_canary_is_not_counted(tmp_path):
    settings = make_settings(tmp_path)
    gateway = Gateway(settings, MockJevRouter(settings.intents_path))
    gateway.releases.apply(gateway.releases.plan_canary(SMALL, "v3-good", 10, "test"))
    older = gateway.releases.backends[SMALL]
    for _ in range(10):
        gateway._canary_outcome(older, "v2-bad-format", failed=True)
    assert gateway.releases.state[SMALL].canary == "v3-good"
    assert gateway.canary_guards[SMALL].outcomes == deque()


def test_an_outcome_from_a_stopped_canary_is_not_counted_after_a_restart(tmp_path):
    settings = make_settings(tmp_path)
    gateway = Gateway(settings, MockJevRouter(settings.intents_path))
    gateway.releases.apply(
        gateway.releases.plan_canary(SMALL, "v2-bad-format", 10, "t")
    )
    _, _, is_canary = gateway.releases.pick(SMALL, 0)
    old = gateway.releases.canary_backends[SMALL]
    assert old is not None and is_canary
    # The same version is stopped and started again while a call is in flight.
    gateway.releases.apply(gateway.releases.plan_canary_stop(SMALL, "t", "operator"))
    gateway.releases.apply(
        gateway.releases.plan_canary(SMALL, "v2-bad-format", 10, "t")
    )
    for _ in range(10):
        gateway._canary_outcome(old, "v2-bad-format", failed=True)
    assert gateway.releases.state[SMALL].canary == "v2-bad-format"
    assert gateway.canary_guards[SMALL].outcomes == deque()


# --- storage and restarts ---


def test_a_restart_keeps_the_canary(tmp_path, store):
    settings = make_settings(tmp_path)
    with TestClient(create_app(settings, store=store)) as client:
        canary(client, "v2-good", 100)
    with TestClient(create_app(settings, store=store)) as client:
        state = releases(client)[SMALL]
        assert (state["canary"], state["canary_percent"]) == ("v2-good", 100)
        assert (state["version"], state["status"]) == ("base", "stable")
        trace = chat(client).json()["trace"]
        assert (trace["version_id"], trace["canary"]) == ("v2-good", True)
        # Restoring writes nothing new.
        assert len(store.release_events) == 1


def test_a_stopped_canary_stays_stopped_after_a_restart(tmp_path, store):
    settings = make_settings(tmp_path)
    with TestClient(create_app(settings, store=store)) as client:
        canary(client, "v2-bad-format", 50)
        for _ in range(40):
            chat(client)
        assert releases(client)[SMALL]["canary"] is None
    with TestClient(create_app(settings, store=store)) as client:
        assert releases(client)[SMALL]["canary"] is None


def test_a_saved_canary_gone_from_the_catalog_starts_on_base(tmp_path, caplog):
    store = MemoryStore(100)
    with TestClient(create_app(make_settings(tmp_path), store=store)) as client:
        canary(client, "v2-good", 10)
    other = tmp_path / "other"
    other.mkdir()
    catalog = {SMALL: {"v3-good": CATALOG[SMALL]["v3-good"]}}
    with TestClient(create_app(make_settings(other, catalog), store=store)) as client:
        assert releases(client)[SMALL]["canary"] is None
    assert "not in the catalog" in caplog.text


class FailingReleaseStore(MemoryStore):
    async def save_release_events(self, items: Sequence[ReleaseEvent]) -> None:
        raise ConnectionError("database down")


def test_a_canary_that_cannot_be_saved_is_not_started(tmp_path):
    store = FailingReleaseStore(100)
    with TestClient(create_app(make_settings(tmp_path), store=store)) as client:
        assert canary(client, "v2-good", 100).status_code == 503
        assert releases(client)[SMALL]["canary"] is None
        assert chat(client).json()["trace"]["canary"] is False


def test_canary_calls_are_counted_apart_from_stable_usage(client):
    canary(client, "v2-good", 100)
    for _ in range(3):
        assert chat(client).json()["trace"]["canary"] is True
    gateway = client.app.state.gateway
    assert gateway.canary_usage[SMALL].completed_calls == 3
    assert gateway.usage[SMALL].attempted_calls == 0
    assert {u["name"]: u for u in health(client)["usage"]}[SMALL][
        "completed_calls"
    ] == 0


def test_qwen_spend_metrics_add_canary_calls(client):
    """Canary calls are real spend: the token and cost series add them to the
    model's stable calls, while /v1/health's usage stays stable only."""
    gateway = client.app.state.gateway
    stable, canary_calls = gateway.usage[SMALL], gateway.canary_usage[SMALL]
    stable.input_tokens, stable.output_tokens = 100, 20
    stable.estimated_cost_usd = 0.5
    canary_calls.input_tokens, canary_calls.output_tokens = 40, None
    canary_calls.estimated_cost_usd = 0.25
    # The large model's only tokens came from a canary.
    gateway.canary_usage[LARGE].output_tokens = 7
    text = client.get("/metrics").text
    assert (
        'gateway_qwen_tokens_total{direction="input",model="qwen3-1.7b"} 140.0' in text
    )
    assert (
        'gateway_qwen_tokens_total{direction="output",model="qwen3-1.7b"} 20.0' in text
    )
    assert 'gateway_qwen_estimated_cost_usd_total{model="qwen3-1.7b"} 0.75' in text
    assert 'gateway_qwen_tokens_total{direction="output",model="qwen3-4b"} 7.0' in text
    assert 'direction="input",model="qwen3-4b"' not in text
    assert 'gateway_qwen_estimated_cost_usd_total{model="qwen3-4b"}' not in text
    small = {u["name"]: u for u in health(client)["usage"]}[SMALL]
    assert (small["input_tokens"], small["estimated_cost_usd"]) == (100, 0.5)


def test_metrics_compare_versions_per_model(client):
    canary(client, "v2-good", 100)
    chat(client)
    chat(client, COMPLEX)
    text = client.get("/metrics").text
    assert (
        'gateway_version_requests_total{format_check="passed",'
        'model="qwen3-1.7b",role="canary",version="v2-good"} 1.0'
    ) in text
    assert (
        'gateway_version_requests_total{format_check="passed",'
        'model="qwen3-4b",role="stable",version="base"} 1.0'
    ) in text
