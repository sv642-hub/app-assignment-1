"""The live probe as an escalation scorer: its weights, token IDs, the scoring
server client and the wiring into the gateway."""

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
    assert asyncio.run(probe.score("card", reply)) == pytest.approx(0.5)
    assert bodies == [
        {
            "model": "qwen3-1.7b-probe",
            "input": probe_input(reply),
            "encoding_format": "float",
        }
    ]
    # No token IDs: nothing is sent.
    assert asyncio.run(probe.score("card", scored(ids=False))) is None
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
        asyncio.run(probe.score("card", scored()))


def test_scorer_raises_timeout_error_on_a_timeout() -> None:
    def handler(request):
        raise httpx.ReadTimeout("slow")

    with pytest.raises(TimeoutError):
        asyncio.run(vllm_scorer(handler).score("card", scored()))


async def _mock_score(reply):
    return await MockProbeScorer().score("card", reply)


def test_mock_scorer_returns_the_mock_confidence() -> None:
    assert asyncio.run(_mock_score(scored(confidence=0.3))) == 0.3
    assert asyncio.run(_mock_score(scored(confidence=None))) is None


# --- the gateway --------------------------------------------------------------


class JevDownRouter:
    async def route(self, message):
        raise ConnectionError


def run_chat(config, small_score=0.9, scorer=None):
    """One request through the app; returns the response body, the models
    called and the metrics text."""
    calls: list[str] = []

    async def small(message):
        calls.append(SMALL)
        return ScoredReply(
            intent="unknown", reply="", policy_facts=[], label_confidence=small_score
        )

    async def big(message):
        calls.append(LARGE)
        return ScoredReply(intent="unknown", reply="", policy_facts=[])

    with TestClient(create_app(config, JevDownRouter())) as client:
        gateway = client.app.state.gateway
        gateway.backends[0].generate = small
        gateway.backends[1].generate = big
        if scorer is not None:
            gateway.install_probe_scorer(scorer)
        body = client.post("/v1/chat", json={"message": "card"}).json()
        return body, calls, client.get("/metrics").text


def test_the_probe_signal_runs_the_mock_scorer_and_records_its_latency() -> None:
    body, calls, text = run_chat(
        settings(escalation_signal="probe"), small_score=0.3, scorer=MockProbeScorer()
    )
    assert calls == [SMALL, LARGE]
    assert body["trace"]["escalation_signal"] == "probe"
    assert 'gateway_probe_latency_seconds_count{status="ok"} 1.0' in text


def test_the_probe_signal_is_not_used_unless_chosen() -> None:
    body, calls, text = run_chat(settings(), small_score=0.3)
    assert calls == [SMALL]
    assert body["trace"]["escalation_signal"] == "token_confidence"
    assert 'gateway_probe_latency_seconds_count{status="ok"} 0.0' in text


def test_a_failing_probe_leaves_the_small_reply() -> None:
    class Down:
        async def score(self, message, reply):
            raise ProbeError("down")

    body, calls, text = run_chat(
        settings(escalation_signal="probe"), small_score=0.3, scorer=Down()
    )
    assert calls == [SMALL]
    assert 'gateway_probe_latency_seconds_count{status="error"} 1.0' in text


def test_real_qwen_with_the_probe_signal_needs_the_scoring_url() -> None:
    real = {
        "provider_mode": "real",
        "vllm_small_base_url": "http://small.test/v1",
        "vllm_large_base_url": "http://large.test/v1",
        "vllm_api_key": "k" * 16,
    }
    with pytest.raises(ValidationError, match="APP_PROBE_BASE_URL"):
        settings(escalation_signal="probe", **real)
    assert settings(
        escalation_signal="probe", probe_base_url="http://probe.test/v1", **real
    )
    assert settings(**real).probe_base_url is None
