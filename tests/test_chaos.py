"""Chaos runs: the run routes, and how each run measures what happened."""

import asyncio
import functools
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app_assignment_1.api import create_app
from app_assignment_1.chaos import ChaosRuns
from app_assignment_1.config import Settings
from app_assignment_1.schemas import FaultRequest, Intervention, RunSettings

TOKEN = "operator-token-for-tests-only-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
SMALL, LARGE = "qwen3-1.7b", "qwen3-4b"
STANDARD = "my card has not arrived"
COMPLEX = "my card was stolen"


def make_settings(tmp_path: Path, **overrides: object) -> Settings:
    backends = json.loads(Path("config/backends.json").read_text())
    for backend in backends:
        backend["latency_ms"] = 0
    path = tmp_path / "backends.json"
    path.write_text(json.dumps(backends))
    values = {"operator_token": TOKEN, "rate_limit_per_minute": 0} | overrides
    return Settings(_env_file=None, backends_path=path, **values)  # type: ignore[arg-type]


@pytest.fixture
def client(tmp_path: Path):
    with TestClient(create_app(make_settings(tmp_path))) as client:
        yield client


def start(client: TestClient, scenario: str, duration: float = 60):
    return client.post(
        "/v1/faults/runs",
        json={"scenario": scenario, "duration_seconds": duration},
        headers=AUTH,
    )


def send(client: TestClient, message: str, count: int) -> list[int]:
    return [
        client.post("/v1/chat", json={"message": message}).status_code
        for _ in range(count)
    ]


def active(client: TestClient) -> dict:
    return client.get("/v1/faults/runs").json()["active"]


def test_listing_needs_no_token_but_changes_do(client: TestClient) -> None:
    listing = client.get("/v1/faults/runs").json()
    assert listing["active"] is None and listing["runs"] == []
    assert {s["id"] for s in listing["scenarios"]} >= {"small_outage", "both_down"}
    body = {"scenario": "small_outage"}
    assert client.post("/v1/faults/runs", json=body).status_code in (401, 403)
    assert client.delete("/v1/faults/runs/active").status_code in (401, 403)
    assert client.get("/v1/faults/runs").json()["active"] is None


def test_one_run_at_a_time_and_unknown_scenario(client: TestClient) -> None:
    assert start(client, "nope").status_code == 404
    assert start(client, "small_outage").status_code == 200
    assert start(client, "small_bad_format").status_code == 409
    assert client.get("/v1/faults/runs").json()["active"]["scenario"] == "small_outage"


def test_label_swap_needs_a_baseline(client: TestClient) -> None:
    listed = {s["id"]: s for s in client.get("/v1/faults/runs").json()["scenarios"]}
    assert listed["small_label_swap"]["available"] is False
    assert start(client, "small_label_swap").status_code == 409


def test_small_outage_measures_detection_intervention_and_recovery(
    client: TestClient,
) -> None:
    assert start(client, "small_outage").status_code == 200
    assert set(send(client, STANDARD, 12)) == {200}
    run = active(client)
    assert run["detection_seconds"] is not None
    assert run["intervention_seconds"] is not None
    assert run["intervention_seconds"] >= run["detection_seconds"]
    assert run["recovery_seconds"] >= run["detection_seconds"]
    assert run["unavailable"] == 0
    assert run["false_interventions"] == 0
    kinds = [e["kind"] for e in run["events"]]
    assert kinds[0] == "fault_started"
    assert kinds.index("unhealthy") < kinds.index("recovered")
    ended = client.delete("/v1/faults/runs/active", headers=AUTH).json()
    assert ended["state"] == "ended" and ended["end_reason"] == "stopped"
    assert ended["events"][-1]["kind"] == "fault_ended"
    assert client.get("/v1/faults/runs").json()["runs"][0]["id"] == ended["id"]


def test_stopping_clears_the_faults(client: TestClient) -> None:
    start(client, "small_bad_format")
    assert (
        client.post("/v1/chat", json={"message": STANDARD}).json()["trace"][
            "format_check"
        ]
        == "failed"
    )
    client.delete("/v1/faults/runs/active", headers=AUTH)
    client.post(f"/v1/operator/models/{SMALL}/enable", headers=AUTH)
    reply = client.post("/v1/chat", json={"message": STANDARD}).json()
    assert reply["trace"]["format_check"] == "passed"
    assert client.delete("/v1/faults/runs/active", headers=AUTH).status_code == 404


def test_bad_format_counts_failed_replies(client: TestClient) -> None:
    start(client, "small_bad_format")
    send(client, STANDARD, 10)
    run = active(client)
    assert run["format_failed"] >= 5
    assert run["failed_replies"] == run["format_failed"] + run["unavailable"]
    assert run["detection_seconds"] is not None
    assert run["recovery_seconds"] is not None


def test_both_down_counts_503s_and_never_recovers(client: TestClient) -> None:
    start(client, "both_down")
    statuses = send(client, STANDARD, 12)
    assert 503 in statuses
    run = active(client)
    assert run["unavailable"] == statuses.count(503)
    # Detection counts even though the last model is kept, not disabled.
    assert run["detection_seconds"] is not None
    assert run["recovery_seconds"] is None


def test_no_fault_baseline_has_no_interventions(client: TestClient) -> None:
    start(client, "no_fault")
    send(client, STANDARD, 8)
    send(client, COMPLEX, 8)
    run = active(client)
    assert run["detection_seconds"] is None
    assert run["intervention_seconds"] is None
    assert run["false_interventions"] == 0
    assert run["replies"] == 16


def test_run_saves_the_settings_it_ran_with(client: TestClient) -> None:
    run = start(client, "small_outage").json()
    assert run["settings"]["window"] == 20
    assert run["settings"]["min_samples"] == 5
    assert run["faulted_models"] == [SMALL]


# --- the measurements, with the gateway's hooks called by hand ---


def in_loop(test):
    """Run an async test body on an event loop (the suite has no async plugin)."""

    @functools.wraps(test)
    def run() -> None:
        asyncio.run(test())

    return run


class Fixture:
    def __init__(self) -> None:
        self.now = 0.0
        self.faults: list[FaultRequest] = []
        self.cleared = 0
        self.runs = ChaosRuns(
            lambda: self.now,
            self.faults.append,
            self._clear,
            lambda: RunSettings(
                window=20,
                min_samples=5,
                failure_threshold=0.5,
                cooldown_seconds=60,
                semantic_actions_enabled=False,
                semantic_baseline=0.0,
            ),
            lambda: [],
            lambda: True,
        )

    def _clear(self) -> None:
        self.cleared += 1


def disable(model: str, action: str = "disabled") -> Intervention:
    return Intervention.model_validate(
        {
            "at": "2026-12-01T00:00:00Z",
            "backend": model,
            "action": action,
            "reason": "test",
        }
    )


@in_loop
async def test_a_pass_before_detection_is_not_recovery() -> None:
    f = Fixture()
    f.runs.start("small_outage", 60)
    f.now = 1
    f.runs.reply(LARGE, True)  # a fallback reply before the monitor tripped
    f.now = 3
    f.runs.unhealthy(SMALL, "failure rate 100% over last 5 calls")
    assert f.runs.active is not None and f.runs.active.recovery is None
    f.now = 4
    f.runs.reply(SMALL, True)  # the faulted model does not count
    f.runs.reply(LARGE, True)  # detected, but nothing has acted yet
    assert f.runs.active.recovery is None
    f.now = 5
    f.runs.intervention(disable(SMALL))
    f.now = 6
    f.runs.reply(LARGE, True)
    run = f.runs.stop()
    assert run.detection_seconds == 3
    assert run.intervention_seconds == 5
    assert run.recovery_seconds == 6
    assert run.replies == 4


@in_loop
async def test_no_recovery_without_an_intervention() -> None:
    """B3 with semantic actions off: detected, never acted on, so the large
    model's good replies are not a recovery."""
    f = Fixture()
    f.runs.start("small_label_swap", 60)
    f.now = 2
    f.runs.semantic_status(SMALL, "above_baseline")
    f.now = 3
    f.runs.reply(LARGE, True)
    run = f.runs.stop()
    assert run.detection_seconds == 2 and run.recovery_seconds is None


@in_loop
async def test_label_swap_needs_the_mock_jev() -> None:
    f = Fixture()
    f.runs._jev_mocked = lambda: False
    listed = {s.id: s for s in f.runs.scenarios()}
    assert listed["small_label_swap"].available is False
    assert listed["small_outage"].available is True


@in_loop
async def test_no_detection_leaves_recovery_blank() -> None:
    f = Fixture()
    f.runs.start("small_outage", 60)
    f.now = 2
    f.runs.reply(LARGE, True)
    run = f.runs.stop()
    assert run.detection_seconds is None and run.recovery_seconds is None


@in_loop
async def test_semantic_detection_is_only_above_baseline() -> None:
    f = Fixture()
    f.runs.start("small_label_swap", 60)
    for status, now in (("collecting", 1), ("normal", 2), ("above_baseline", 5)):
        f.now = now
        f.runs.semantic_status(SMALL, status)
    f.runs.semantic_status(SMALL, "above_baseline")  # no change, no new event
    run = f.runs.stop()
    assert run.detection_seconds == 5
    assert [e.detail for e in run.events if e.kind == "semantic_status"] == [
        "collecting",
        "normal",
        "above_baseline",
    ]


@in_loop
async def test_disabling_the_other_model_is_a_false_intervention() -> None:
    f = Fixture()
    f.runs.start("small_outage", 60)
    f.runs.intervention(disable(LARGE))
    f.runs.intervention(disable(SMALL, "kept_last_backend"))
    f.now = 2
    f.runs.intervention(disable(SMALL))
    run = f.runs.stop()
    assert run.false_interventions == 1
    assert run.intervention_seconds == 2


@in_loop
async def test_a_run_ends_on_its_own_and_clears_the_faults() -> None:
    f = Fixture()
    f.runs.start("small_outage", 0.01)
    assert f.faults and f.runs.active is not None
    await asyncio.sleep(0.1)
    assert f.runs.active is None
    assert f.runs.finished[-1].end_reason == "duration"
    assert f.cleared == 2  # at the start and at the end
