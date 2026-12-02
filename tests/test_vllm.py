"""Exercise the vLLM client without a model server."""

import asyncio
import json
import math
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import TypeAdapter

from app_assignment_1.confidence import ScoredReply
from app_assignment_1.labels import UNKNOWN, load_labels
from app_assignment_1.schemas import BackendConfig, BackendReply, PolicyCard
from app_assignment_1.vllm import (
    UNCARDED_MAX_FACTS,
    BackendCallError,
    BackendOutputError,
    BackendTimeoutError,
    VLLMBackend,
    build_reply_schema,
    build_system_prompt,
)

LABELS = load_labels(Path("config/labels.json"))
CARDS = TypeAdapter(dict[str, PolicyCard]).validate_json(
    Path("config/policy_cards.json").read_text()
)
MESSAGE = "When will my new bank card arrive?"
REPLY = BackendReply(
    intent="card_arrival", reply="Within 5 business days.", policy_facts=[]
)


def generate(
    handler: Callable[[httpx.Request], httpx.Response], return_token_ids: bool = False
) -> BackendReply:
    async def run() -> BackendReply:
        config = BackendConfig(name="qwen3-1.7b", route="standard", latency_ms=0)
        async with httpx.AsyncClient(
            headers={"Authorization": "Bearer test-key"},
            base_url="http://vllm.test",
            transport=httpx.MockTransport(handler),
        ) as client:
            backend = VLLMBackend(
                config,
                client,
                model="served-qwen",
                system_prompt=build_system_prompt(LABELS, {}),
                labels=LABELS,
                cards={},
                return_token_ids=return_token_ids,
            )
            return await backend.generate(MESSAGE)

    return asyncio.run(run())


def test_request_and_valid_reply() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"

        assert request.headers["Authorization"] == "Bearer test-key"

        assert request.url.path == "/v1/chat/completions"
        body = json.loads(request.content)
        assert body["model"] == "served-qwen"

        assert body["max_tokens"] == 512
        assert body["temperature"] == 0.0
        assert body["chat_template_kwargs"] == {"enable_thinking": False}
        assert body["logprobs"] is True

        system, user = body["messages"]
        assert system["role"] == "system"
        assert "Allowed intents:" in system["content"]
        assert user == {"role": "user", "content": MESSAGE}

        response_format = body["response_format"]
        assert response_format["type"] == "json_schema"
        schema = response_format["json_schema"]["schema"]
        assert schema == build_reply_schema(LABELS, {})
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": REPLY.model_dump_json()}}]},
        )

    reply = generate(handler)
    assert (
        BackendReply.model_validate(reply.model_dump(include=set(REPLY.model_fields)))
        == REPLY
    )
    # No logprobs in the response: the reply still counts, without a score.
    assert reply.label_confidence is None
    assert "enum" not in BackendReply.model_json_schema()["properties"]["intent"]


def test_http_503_is_a_call_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": MESSAGE})

    with pytest.raises(BackendCallError, match=r"^Backend returned HTTP 503$"):
        generate(handler)


def test_http_401_is_a_call_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "Unauthorized"})

    with pytest.raises(BackendCallError, match=r"^Backend returned HTTP 401$"):
        generate(handler)


@pytest.mark.parametrize(
    ("cause", "expected", "message"),
    [
        (httpx.ConnectError, BackendCallError, "Backend request failed"),
        (httpx.ReadTimeout, BackendTimeoutError, "Backend call timed out"),
    ],
)
def test_transport_failure(
    cause: type[httpx.RequestError], expected: type[Exception], message: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise cause(MESSAGE, request=request)

    with pytest.raises(expected, match=f"^{message}$"):
        generate(handler)


@pytest.mark.parametrize(
    "content",
    [None, '{"intent": "card_arrival",', '{"intent": "card_arrival"}'],
    ids=["null", "truncated-json", "missing-fields"],
)
def test_invalid_completion_is_an_output_error(content: str | None) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"choices": [{"message": {"content": content}}]}
        )

    with pytest.raises(BackendOutputError, match=r"^Backend returned invalid output$"):
        generate(handler)


def test_reply_carries_the_intent_token_confidence() -> None:
    content = REPLY.model_dump_json()
    start = content.index("card_arrival")
    pieces = [content[:start], "card", "_arrival", content[start + 12 :]]
    tokens = [
        {"token": pieces[0], "logprob": -5.0},
        {"token": pieces[1], "logprob": -0.1},
        {"token": pieces[2], "logprob": -0.2},
        {"token": pieces[3], "logprob": -7.0},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": content}, "logprobs": {"content": tokens}}
                ]
            },
        )

    reply = generate(handler)
    assert reply.label_confidence == pytest.approx(math.exp(-0.3))


def test_reply_is_scored_when_logprobs_end_with_the_end_of_turn_token() -> None:
    # What vLLM v0.33.0 sends for Qwen3 (checked on 2026-11-29): the last
    # logprobs token is `<|im_end|>`, which is not in the content, and each
    # token also has `bytes` and `top_logprobs`.
    content = REPLY.model_dump_json()
    start = content.index("card_arrival")
    pieces = [content[:start], "card", "_arr", "ival", content[start + 12 :]]
    tokens = [
        {
            "token": piece,
            "logprob": lp,
            "bytes": list(piece.encode()),
            "top_logprobs": [],
        }
        for piece, lp in zip(pieces, [-5.0, -0.1, -0.2, -0.05, -7.0], strict=True)
    ]
    tokens.append(
        {"token": "<|im_end|>", "logprob": -0.01, "bytes": None, "top_logprobs": []}
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"content": content},
                        "finish_reason": "stop",
                        "logprobs": {"content": tokens},
                    }
                ]
            },
        )

    reply = generate(handler)
    assert reply.label_confidence == pytest.approx(math.exp(-0.35))
    # The probe needs the exact output and its tokens, end-of-turn included.
    assert isinstance(reply, ScoredReply)
    assert reply.raw_completion == content
    assert reply.completion_token_texts == [*pieces, "<|im_end|>"]


def test_raw_completion_keeps_the_models_spacing() -> None:
    # Re-serialising the parsed reply would change this, and with it the
    # tokens the probe reads.
    content = (
        '{ "intent":"card_arrival",  "reply":"Within 5 business days.",'
        ' "policy_facts":[] }'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"choices": [{"message": {"content": content}}]}
        )

    reply = generate(handler)
    assert isinstance(reply, ScoredReply)
    assert reply.raw_completion == content
    assert reply.completion_token_texts is None  # no logprobs


@pytest.mark.parametrize(
    "tokens",
    [[{"token": "{"}, {"logprob": -0.1}], [{"token": "{"}, "}"], [{"token": None}]],
    ids=["missing-token", "not-an-object", "null-token"],
)
def test_one_odd_logprobs_entry_drops_every_token_text(tokens: list[Any]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"content": REPLY.model_dump_json()},
                        "logprobs": {"content": tokens},
                    }
                ]
            },
        )

    reply = generate(handler)
    assert isinstance(reply, ScoredReply)
    assert reply.completion_token_texts is None


def test_unreadable_logprobs_only_lose_the_score() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"content": REPLY.model_dump_json()},
                        "logprobs": {"content": "not a list"},
                    }
                ]
            },
        )

    reply = generate(handler)
    assert reply.intent == REPLY.intent
    assert reply.label_confidence is None


@pytest.mark.parametrize("bad", [1000, 0.5])
def test_positive_logprob_keeps_the_reply_and_loses_the_score(bad: float) -> None:
    content = REPLY.model_dump_json()
    start = content.index("card_arrival")
    tokens = [
        {"token": content[:start], "logprob": -0.1},
        {"token": "card_arrival", "logprob": bad},
        {"token": content[start + 12 :], "logprob": -0.1},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        body = {"choices": [{"message": {"content": content}}]}
        body["choices"][0]["logprobs"] = {"content": tokens}
        return httpx.Response(200, json=body)

    reply = generate(handler)
    # The validated reply still reaches the caller; only the score is lost.
    assert reply.intent == REPLY.intent
    assert reply.label_confidence is None


@pytest.mark.parametrize("status,expected", [(200, True), (401, False), (500, False)])
def test_ping_reads_the_models_list(status, expected):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        return httpx.Response(status)

    async def run() -> bool:
        config = BackendConfig(name="qwen3-1.7b", route="standard", latency_ms=0)
        async with httpx.AsyncClient(
            base_url="http://vllm.test", transport=httpx.MockTransport(handler)
        ) as client:
            backend = VLLMBackend(
                config,
                client,
                model="served-qwen",
                system_prompt=build_system_prompt(LABELS, {}),
                labels=LABELS,
                cards={},
            )
            return await backend.ping()

    assert asyncio.run(run()) is expected
    assert seen == [("GET", "/v1/models")]


# --- the per-intent reply schema (#125) ---


def branches_by_intent() -> dict[str, dict[str, Any]]:
    schema = build_reply_schema(LABELS, CARDS)
    found: dict[str, dict[str, Any]] = {}
    for branch in schema["anyOf"]:
        for intent in branch["properties"]["intent"]["enum"]:
            assert intent not in found, f"{intent} is in two branches"
            found[intent] = branch
    return found


def test_every_label_is_in_exactly_one_branch() -> None:
    schema = build_reply_schema(LABELS, CARDS)
    # One branch per card, one for the uncarded intents, one for unknown.
    assert len(schema["anyOf"]) == len(CARDS) + 2
    assert set(branches_by_intent()) == LABELS.names
    for branch in schema["anyOf"]:
        assert branch["required"] == ["intent", "reply", "policy_facts"]
        assert branch["additionalProperties"] is False


def test_a_carded_intent_may_only_use_its_own_card() -> None:
    branches = branches_by_intent()
    for name, card in CARDS.items():
        facts = branches[name]["properties"]["policy_facts"]
        assert facts["items"]["enum"] == card.facts
        assert facts["minItems"] == 1
        assert branches[name]["properties"]["intent"]["enum"] == [name]
    # The facts #125 saw on pending_transfer: another card's are not allowed.
    allowed = branches["pending_transfer"]["properties"]["policy_facts"]
    assert not set(allowed["items"]["enum"]) & set(CARDS["card_arrival"].facts)


def test_unknown_has_no_facts() -> None:
    branch = branches_by_intent()[UNKNOWN]
    assert branch["properties"]["policy_facts"]["maxItems"] == 0
    assert branch["properties"]["reply"]["minLength"] == 1


def test_uncarded_intents_may_list_a_few_facts_from_any_card() -> None:
    # Forcing an empty list made the model write whitespace after `[` until it
    # hit max_tokens (#161). The gateway drops these facts (#127).
    branches = branches_by_intent()
    uncarded = LABELS.names - set(CARDS) - {UNKNOWN}
    assert uncarded
    all_facts = {fact for card in CARDS.values() for fact in card.facts}
    for name in uncarded:
        facts = branches[name]["properties"]["policy_facts"]
        assert facts["maxItems"] == UNCARDED_MAX_FACTS
        assert set(facts["items"]["enum"]) == all_facts
        assert "minItems" not in facts


def test_a_card_for_a_label_that_does_not_exist_is_refused() -> None:
    cards = {**CARDS, "not_a_label": CARDS["card_arrival"]}
    with pytest.raises(ValueError, match="not_a_label"):
        build_reply_schema(LABELS, cards)


def test_a_reply_cut_off_at_max_tokens_says_so() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"content": '{"intent": "card_arr'},
                        "finish_reason": "length",
                    }
                ]
            },
        )

    with pytest.raises(BackendOutputError, match="max_tokens"):
        generate(handler)


def test_a_finished_reply_is_not_called_cut_off() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"content": REPLY.model_dump_json()},
                        "finish_reason": "stop",
                    }
                ]
            },
        )

    assert generate(handler).intent == REPLY.intent


def test_token_ids_are_asked_for_only_when_the_probe_needs_them() -> None:
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "prompt_token_ids": [1, 2, 3],
                "choices": [
                    {"message": {"content": REPLY.model_dump_json()}, "token_ids": [7]}
                ],
            },
        )

    reply = generate(handler, return_token_ids=True)
    assert bodies[-1]["return_token_ids"] is True
    assert reply.prompt_token_ids == [1, 2, 3]
    assert reply.completion_token_ids == [7]
    generate(handler)
    assert "return_token_ids" not in bodies[-1]


def test_odd_token_ids_are_dropped() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "prompt_token_ids": [1, "2"],
                "choices": [
                    {
                        "message": {"content": REPLY.model_dump_json()},
                        "token_ids": [True],
                    }
                ],
            },
        )

    reply = generate(handler, return_token_ids=True)
    assert reply.prompt_token_ids is None
    assert reply.completion_token_ids is None
