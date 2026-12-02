"""The live probe: Jev's fallback (escalation while Jev is out) and support
(background scores next to Jev's intent answer)."""

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app_assignment_1.api import create_app
from app_assignment_1.confidence import ScoredReply
from app_assignment_1.config import Settings
from app_assignment_1.probe_live import (
    MockProbeScorer,
    ProbeError,
    ProbeWeights,
    VLLMProbeScorer,
    label_token_index,
    load_weights,
    probe_input,
)

ROOT = Path(__file__).resolve().parents[1]
SMALL, LARGE = "qwen3-1.7b", "qwen3-4b"


def settings(**overrides: object) -> Settings:
    return Settings(_env_file=None, **overrides)  # type: ignore[arg-type]


class JevDown:
    async def route(self, message):
        raise ConnectionError


class FakeScorer:
    """Returns a set score, or raises, and counts its calls."""

    mocked = True
    threshold = 0.5

    def __init__(self, score=0.9, error=None):
        self.value = score
        self.error = error
        self.calls = 0

    async def score(self, reply, timeout):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.value


def weights(size=4, passed=True, **extra) -> ProbeWeights:
    fields = {
        "model": "m",
        "served_model": SMALL,
        "layer": 16,
        "representation": "r",
        "hidden_size": size,
        "bias": 0.0,
        "weights": [1.0] * size,
        "score": "s",
        "escalation_threshold": 0.5,
        "escalation_share_on_dev": 0.3,
        "gate": {"passed": passed},
    }
    return ProbeWeights(**(fields | extra))


def tokens_for(intent: str) -> tuple[str, list[str]]:
    text = json.dumps({"intent": intent, "reply": "", "policy_facts": []})
    return text, [text[i : i + 3] for i in range(0, len(text), 3)] + ["<eot>"]


def scored(intent="card_arrival", confidence=0.9, ids=True) -> ScoredReply:
    text, tokens = tokens_for(intent)
    return ScoredReply(
        intent=intent,
        reply="",
        policy_facts=[],
        label_confidence=confidence,
        raw_completion=text,
        completion_token_texts=tokens,
        prompt_token_ids=[1, 2, 3] if ids else None,
        completion_token_ids=list(range(100, 100 + len(tokens))) if ids else None,
    )


# --- weights and token positions -------------------------------------------


def test_committed_weights_load_and_passed_their_gate() -> None:
    for name in ("probe.json", "probe-layer27.json"):
        probe = load_weights(ROOT / "config" / name)
        assert probe.hidden_size == len(probe.weights) == 2048
        assert probe.gate["passed"] is True
        assert probe.served_model == SMALL
        assert 0 < probe.escalation_threshold < 1
    assert load_weights(ROOT / "config" / "probe.json").layer == 16


def test_weights_that_failed_the_gate_or_have_the_wrong_size_are_refused() -> None:
    with pytest.raises(ValidationError, match="gate"):
        weights(passed=False)
    with pytest.raises(ValidationError, match="hidden_size"):
        weights(size=4, weights=[1.0, 2.0])
    with pytest.raises(ValidationError):
        weights(weights=[1.0, float("nan"), 0.0, 0.0])


def test_probability_is_the_sigmoid_of_the_dot_product() -> None:
    probe = weights(bias=-1.0)
    assert probe.probability([0.25, 0.25, 0.25, 0.25]) == pytest.approx(0.5)
    assert probe.probability([1000.0] * 4) == pytest.approx(1.0)
    assert probe.probability([-1000.0] * 4) == pytest.approx(0.0)
    with pytest.raises(ProbeError):
        probe.probability([1.0])


def test_label_token_is_the_last_token_of_the_intent_value() -> None:
    text, tokens = tokens_for("card_arrival")
    index = label_token_index(text, tokens)
    assert index is not None
    assert '"card_arrival' in "".join(tokens[: index + 1])
    assert '"card_arrival' not in "".join(tokens[:index])
    assert label_token_index(text, ["x", *tokens[1:]]) is None
    assert label_token_index('{"reply": ""}', ['{"reply": ""}']) is None


def test_probe_input_is_the_prompt_then_the_reply_up_to_the_label() -> None:
    reply = scored()
    ids = probe_input(reply)
    assert ids is not None
    index = label_token_index(reply.raw_completion, reply.completion_token_texts)
    assert ids == [1, 2, 3, *range(100, 100 + index + 1)]
    assert probe_input(scored(ids=False)) is None
    odd = reply.model_copy(update={"completion_token_ids": [1]})
    assert probe_input(odd) is None


# --- the real scorer against a fake pooling server ---------------------------


def vllm_scorer(handler) -> VLLMProbeScorer:
    client = httpx.AsyncClient(
        base_url="http://probe.test", transport=httpx.MockTransport(handler)
    )
    return VLLMProbeScorer(client, weights(bias=-1.0), "qwen3-1.7b-probe")


def test_scorer_sends_token_ids_and_applies_the_weights() -> None:
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"data": [{"embedding": [0.25] * 4}]})

    probe = vllm_scorer(handler)
    reply = scored()
    assert asyncio.run(probe.score(reply, 1.0)) == pytest.approx(0.5)
    assert bodies == [
        {
            "model": "qwen3-1.7b-probe",
            "input": probe_input(reply),
            "encoding_format": "float",
        }
    ]
    # No token IDs: nothing is sent.
    assert asyncio.run(probe.score(scored(ids=False), 1.0)) is None
    assert len(bodies) == 1
    assert probe.threshold == 0.5


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500),
        httpx.Response(200, json={"data": []}),
        httpx.Response(200, json={"data": [{"embedding": [1.0, 2.0]}]}),
        httpx.Response(200, json={"data": [{"embedding": ["a", 1, 1, 1]}]}),
        httpx.Response(200, text="not json"),
    ],
)
def test_scorer_raises_probe_error_on_a_bad_answer(response) -> None:
    probe = vllm_scorer(lambda request: response)
    with pytest.raises(ProbeError):
        asyncio.run(probe.score(scored(), 1.0))


def test_scorer_raises_timeout_error_on_a_timeout() -> None:
    def handler(request):
        raise httpx.ReadTimeout("slow")

    with pytest.raises(TimeoutError):
        asyncio.run(vllm_scorer(handler).score(scored(), 1.0))


async def _mock_score(reply):
    return await MockProbeScorer().score(reply, 1.0)


def test_mock_scorer_returns_the_mock_confidence() -> None:
    assert asyncio.run(_mock_score(scored(confidence=0.3))) == 0.3
    assert asyncio.run(_mock_score(scored(confidence=None))) is None


# --- the gateway --------------------------------------------------------------


def chat(config, router, probe, small_score=0.9, message="card"):
    """One request; returns the body, the models called, and the store."""
    calls = []

    async def small(text):
        calls.append(SMALL)
        return scored("unknown", small_score)

    async def big(text):
        calls.append(LARGE)
        return ScoredReply(intent="unknown", reply="", policy_facts=[])

    with TestClient(create_app(config, router)) as client:
        gateway = client.app.state.gateway
        if probe is not None:
            gateway.probe = probe
        gateway.backends[0].generate = small
        gateway.backends[1].generate = big
        response = client.post("/v1/chat", json={"message": message})
        assert response.status_code == 200
        metrics = client.get("/metrics").text
        store = gateway.store
    # Leaving the client waits for the background scores.
    return response.json(), calls, store, metrics


def test_off_by_default_no_probe_and_no_scores() -> None:
    body, calls, store, _ = chat(settings(), JevDown(), None, small_score=0.2)
    assert body["trace"]["probe_score"] is None
    assert body["trace"]["escalation_signal"] == "token_confidence"
    assert list(store.probe_scores) == []


def test_jev_out_a_low_probe_score_escalates_even_with_escalation_off() -> None:
    probe = FakeScorer(score=0.1)
    config = settings(probe_mode="fallback")
    body, calls, store, metrics = chat(config, JevDown(), probe)
    trace = body["trace"]
    assert calls == [SMALL, LARGE]
    assert trace["router"] == "rule_router"
    assert trace["escalated"] is True
    assert trace["escalation_signal"] == "probe"
    assert trace["probe_score"] == 0.1
    # Token confidence is still reported; it did not decide.
    assert trace["escalation_score"] == 0.9
    assert "probe_escalation" in trace["fallback_reason"]
    [record] = store.probe_scores
    assert record.use == "fallback"
    assert record.status == "ok"
    assert record.escalated is True
    assert record.jev_intent is None
    assert str(record.request_id) == body["id"]
    assert probe.calls == 1
    assert 'gateway_probe_latency_seconds_count{status="ok",use="fallback"} 1.0' in (
        metrics
    )


def test_jev_out_a_high_probe_score_keeps_the_small_reply() -> None:
    probe = FakeScorer(score=0.9)
    # Token confidence alone would escalate here.
    config = settings(probe_mode="fallback", escalation_enabled=True)
    body, calls, store, _ = chat(config, JevDown(), probe, small_score=0.1)
    assert calls == [SMALL]
    assert body["trace"]["escalated"] is False
    assert body["trace"]["escalation_signal"] == "probe"
    assert [r.escalated for r in store.probe_scores] == [False]


@pytest.mark.parametrize("error", [TimeoutError(), ProbeError("down")])
def test_jev_out_and_probe_down_falls_back_to_token_confidence(error) -> None:
    probe = FakeScorer(error=error)
    config = settings(probe_mode="fallback", escalation_enabled=True)
    body, calls, store, _ = chat(config, JevDown(), probe, small_score=0.1)
    trace = body["trace"]
    assert trace["escalation_signal"] == "token_confidence"
    assert trace["escalated"] is True
    assert "low_confidence_escalation" in trace["fallback_reason"]
    assert trace["probe_score"] is None
    [record] = store.probe_scores
    assert record.status == ("timeout" if isinstance(error, TimeoutError) else "error")
    assert record.score is None


def test_jev_up_scores_in_the_background_next_to_jevs_intent() -> None:
    probe = FakeScorer(score=0.8)
    body, calls, store, _ = chat(
        settings(probe_mode="fallback"), None, probe, small_score=0.1
    )
    trace = body["trace"]
    assert trace["router"] == "mock_jev"
    # Jev is up: the probe does not decide, and the customer never waited.
    assert trace["probe_score"] is None
    assert trace["escalation_signal"] == "token_confidence"
    assert trace["model"] == SMALL
    [record] = store.probe_scores
    assert record.use == "support"
    assert record.score == 0.8
    assert record.qwen_intent == "unknown"
    assert record.jev_agrees == (record.jev_intent == "unknown")


def test_shadow_mode_never_escalates_while_jev_is_out() -> None:
    probe = FakeScorer(score=0.1)
    body, calls, store, _ = chat(settings(probe_mode="shadow"), JevDown(), probe)
    assert calls == [SMALL]
    assert body["trace"]["escalated"] is False
    [record] = store.probe_scores
    assert record.use == "support"


def test_a_large_model_reply_is_not_scored() -> None:
    probe = FakeScorer()
    words = " ".join(["word"] * 60)
    body, calls, store, _ = chat(
        settings(probe_mode="fallback"), JevDown(), probe, message=words
    )
    assert body["trace"]["model"] == LARGE
    assert probe.calls == 0
    assert list(store.probe_scores) == []


def test_mock_stack_runs_the_mock_scorer_end_to_end() -> None:
    config = settings(probe_mode="fallback")
    with TestClient(create_app(config, JevDown())) as client:
        body = client.post("/v1/chat", json={"message": "zzz qqq"}).json()
    # The mock backend's no-match score (0.3) is under the mock threshold.
    assert body["trace"]["probe_score"] == 0.3
    assert body["trace"]["escalated"] is True


def test_real_qwen_with_the_probe_needs_its_url() -> None:
    with pytest.raises(ValidationError, match="APP_PROBE_BASE_URL"):
        settings(
            provider_mode="real",
            vllm_small_base_url="http://10.0.0.1:8001",
            vllm_large_base_url="http://10.0.0.1:8002",
            vllm_api_key="k",
            probe_mode="shadow",
        )


# --- the runtime escalation switch --------------------------------------------

TOKEN = "operator-test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def switch_client(router=None, probe=None, **overrides):
    config = settings(operator_token=TOKEN, **overrides)
    client = TestClient(create_app(config, router))
    client.__enter__()
    gateway = client.app.state.gateway
    if probe is not None:
        gateway.probe = probe
    calls = []

    async def small(text):
        calls.append(SMALL)
        return scored("unknown", 0.9)

    async def big(text):
        calls.append(LARGE)
        return ScoredReply(intent="unknown", reply="", policy_facts=[])

    gateway.backends[0].generate = small
    gateway.backends[1].generate = big
    return client, gateway, calls


def test_switch_needs_the_operator_token() -> None:
    client, _, _ = switch_client()
    try:
        assert client.get("/v1/operator/escalation").status_code == 401
        assert (
            client.post("/v1/operator/escalation", json={"signal": "probe"}).status_code
            == 401
        )
    finally:
        client.__exit__(None, None, None)


def test_switch_starts_from_the_settings() -> None:
    for overrides, signal in (
        ({}, "off"),
        ({"escalation_enabled": True}, "token_confidence"),
        ({"escalation_signal": "probe"}, "probe"),
    ):
        client, _, _ = switch_client(**overrides)
        try:
            body = client.get("/v1/operator/escalation", headers=AUTH).json()
            assert body["signal"] == signal
            assert body["probe_fallback"] is False
            assert body["probe_available"] is True
            assert body["changed_at"] is None
        finally:
            client.__exit__(None, None, None)


def test_switching_to_probe_at_runtime_makes_the_probe_decide_with_jev_up() -> None:
    probe = FakeScorer(score=0.1)
    client, gateway, calls = switch_client(probe=probe)
    try:
        before = client.get("/v1/health").json()["settings_version"]
        first = client.post("/v1/chat", json={"message": "card"}).json()
        assert first["trace"]["escalated"] is False
        assert probe.calls == 0
        changed = client.post(
            "/v1/operator/escalation",
            json={"signal": "probe", "reason": "demo"},
            headers=AUTH,
        ).json()
        assert changed["signal"] == "probe"
        assert changed["reason"] == "demo"
        assert changed["changed_at"] is not None
        health = client.get("/v1/health").json()
        assert health["escalation"]["signal"] == "probe"
        assert health["settings_version"] != before
        body = client.post("/v1/chat", json={"message": "card"}).json()
        trace = body["trace"]
        assert trace["router"] == "mock_jev"
        assert trace["escalated"] is True
        assert trace["escalation_signal"] == "probe"
        assert trace["probe_score"] == 0.1
        assert trace["settings_version"] == health["settings_version"]
        assert calls == [SMALL, SMALL, LARGE]
        metrics = client.get("/metrics").text
        assert "gateway_escalation_switch_changes_total 1.0" in metrics
        store = gateway.store
    finally:
        client.__exit__(None, None, None)
    [record] = store.probe_scores
    assert record.use == "decision"
    assert record.escalated is True
    assert record.jev_intent is not None


def test_switching_off_stops_escalation_and_the_fallback() -> None:
    probe = FakeScorer(score=0.1)
    client, _, calls = switch_client(
        router=JevDown(), probe=probe, probe_mode="fallback", escalation_enabled=True
    )
    try:
        assert (
            client.get("/v1/operator/escalation", headers=AUTH).json()
            == (client.get("/v1/health").json()["escalation"])
        )
        client.post(
            "/v1/operator/escalation",
            json={"signal": "off", "probe_fallback": False},
            headers=AUTH,
        )
        body = client.post("/v1/chat", json={"message": "card"}).json()
        assert body["trace"]["escalated"] is False
        # No score on the request path; the background score (APP_PROBE_MODE)
        # still runs for the monitor.
        assert body["trace"]["probe_score"] is None
        assert calls == [SMALL]
        # A field left out keeps its value.
        kept = client.post(
            "/v1/operator/escalation", json={"probe_fallback": True}, headers=AUTH
        ).json()
        assert (kept["signal"], kept["probe_fallback"]) == ("off", True)
        body = client.post("/v1/chat", json={"message": "card"}).json()
        # Jev is out and the fallback is back on: the probe escalates.
        assert body["trace"]["escalated"] is True
        assert body["trace"]["escalation_signal"] == "probe"
    finally:
        client.__exit__(None, None, None)


def test_switch_refuses_the_probe_when_no_scorer_is_configured() -> None:
    client, gateway, _ = switch_client()
    try:
        gateway.probe = None
        response = client.post(
            "/v1/operator/escalation", json={"signal": "probe"}, headers=AUTH
        )
        assert response.status_code == 409
        response = client.post(
            "/v1/operator/escalation", json={"probe_fallback": True}, headers=AUTH
        )
        assert response.status_code == 409
        # Token confidence needs no scorer.
        ok = client.post(
            "/v1/operator/escalation", json={"signal": "token_confidence"}, headers=AUTH
        )
        assert ok.status_code == 200
        assert ok.json()["probe_available"] is False
    finally:
        client.__exit__(None, None, None)


def test_switch_rejects_an_unknown_signal() -> None:
    client, _, _ = switch_client()
    try:
        response = client.post(
            "/v1/operator/escalation", json={"signal": "always"}, headers=AUTH
        )
        assert response.status_code == 422
    finally:
        client.__exit__(None, None, None)
