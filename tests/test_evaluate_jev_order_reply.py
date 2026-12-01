"""Reply mode of the Jev order experiment: the reply check's questions in both
option orders, against a fake TypeSafe server, plus the reply generator."""

import asyncio
import importlib.util
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app_assignment_1.api import create_app
from app_assignment_1.backends import MockBackend
from app_assignment_1.banking77 import Example, load_split
from app_assignment_1.config import Settings
from app_assignment_1.intents import load_intents
from app_assignment_1.jev import (
    FIT_CRITERIA,
    ROUTE_CRITERIA,
    TypeSafeJevRouter,
    build_reply_questions,
)
from app_assignment_1.labels import load_labels
from app_assignment_1.schemas import BackendConfig, BackendReply, PolicyCard
from app_assignment_1.vllm import BackendCallError, BackendOutputError

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "evaluate_jev_order_reply", ROOT / "scripts" / "evaluate_jev_order.py"
)
assert spec and spec.loader
script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(script)

LABELS = load_labels(ROOT / "config" / "labels.json")
EXAMPLES = [Example(f"secret message {i}", "card_arrival", "dev", i) for i in range(5)]
REPLIES = {i: f"secret reply {i}" for i in range(5)}
META = {
    "messages": 5,
    "repeats": 2,
    "seed": 1,
    "max_calls": 1000,
    "max_errors_in_a_row": 1000,
    "mode": "reply",
}
Pick = Callable[[list[str]], str]


def server(route: Pick, fit: Pick, seen: list[dict[str, Any]] | None = None):
    """Answers route and fit with the pick of the options in the order sent."""

    def answer(choice: str, options: list[str]) -> dict[str, Any]:
        return {
            "type": "choice",
            "choice": choice,
            "confidence": 0.8,
            "probabilities": {name: float(name == choice) for name in options},
        }

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if seen is not None:
            seen.append(body)
        sent = body["questions"]
        route_order = list(sent["route"]["criteria"])
        fit_order = list(sent["fit"]["criteria"])
        intents = list(sent["intent"]["criteria"])
        answers = {
            "route": answer(route(route_order), route_order),
            "fit": answer(fit(fit_order), fit_order),
            "intent": answer(intents[0], intents),
        }
        usage = {"input_tokens": 3100, "output_tokens": 20}
        return httpx.Response(
            200, json={"model": "jev-1.14.0", "answers": answers, "usage": usage}
        )

    return httpx.MockTransport(handler)


def run(
    out: Path,
    transport: httpx.MockTransport,
    meta: dict[str, Any] = META,
    replies: dict[int, str] | None = None,
) -> int:
    settings = Settings(_env_file=None, jev_api_key="tsk-test")
    return asyncio.run(
        script.run_experiment(
            out,
            EXAMPLES,
            meta,
            settings,
            LABELS,
            3,
            transport,
            replies=REPLIES if replies is None else replies,
        )
    )


def summary(out: Path) -> dict[str, Any]:
    return script.summarize(script.read_records(out))


def test_the_default_reply_questions_are_unchanged_and_reversing_flips_two() -> None:
    default = build_reply_questions(LABELS)
    reverse = build_reply_questions(LABELS, reverse_options=True)

    assert list(default["route"]["criteria"]) == ["standard", "complex"]
    assert list(default["fit"]["criteria"]) == ["fits", "does_not_fit"]
    assert list(reverse["route"]["criteria"]) == ["complex", "standard"]
    assert list(reverse["fit"]["criteria"]) == ["does_not_fit", "fits"]
    assert reverse["route"]["criteria"] == {
        k: ROUTE_CRITERIA[k] for k in ("complex", "standard")
    }
    assert reverse["fit"]["criteria"] == {
        k: FIT_CRITERIA[k] for k in ("does_not_fit", "fits")
    }
    # Same wording and the same intent order, which option_set_version covers.
    assert default["intent"] == reverse["intent"]
    assert default["route"]["instructions"] == reverse["route"]["instructions"]
    # The shared route criteria were not changed in place.
    assert list(ROUTE_CRITERIA) == ["standard", "complex"]
    assert build_reply_questions(LABELS) == default


def test_the_router_flag_sends_the_reversed_order() -> None:
    seen: list[dict[str, Any]] = []
    transport = server(lambda o: o[0], lambda o: o[0], seen)

    async def go(reverse: bool) -> None:
        async with httpx.AsyncClient(
            base_url="http://jev.test", transport=transport
        ) as client:
            router = TypeSafeJevRouter(
                client, "m", LABELS, reverse_reply_options=reverse
            )
            await router.check_reply("a message", "a reply")

    asyncio.run(go(False))
    asyncio.run(go(True))
    assert list(seen[0]["questions"]["route"]["criteria"]) == ["standard", "complex"]
    assert list(seen[1]["questions"]["route"]["criteria"]) == ["complex", "standard"]
    assert list(seen[1]["questions"]["fit"]["criteria"]) == ["does_not_fit", "fits"]


def test_first_position_bias_shows_in_route_and_in_fit(tmp_path: Path) -> None:
    out = tmp_path / "calls.jsonl"
    assert run(out, server(lambda o: o[0], lambda o: o[0])) == 20
    result = summary(out)

    assert result["answered_calls"] == 20
    assert result["flip_minus_same_order"]["mean"] == 1.0
    assert result["first_position_rate"]["mean"] == 1.0
    assert result["fit"]["flip_minus_same_order"]["mean"] == 1.0
    assert result["fit"]["first_position_rate"]["mean"] == 1.0
    assert result["fit"]["standard_rate_gap"]["mean"] == 1.0
    assert result["fit"]["p_standard_gap"]["mean"] == 1.0
    for record in script.read_records(out)[1:]:
        if "start" in record:
            continue
        assert tuple(record["route_order"]) == script.ORDERS[record["order"]]
        reverse = record["order"] == "complex_first"
        assert record["fit_order"] == (
            ["does_not_fit", "fits"] if reverse else ["fits", "does_not_fit"]
        )


def test_an_order_blind_model_gives_no_flips_on_either_question(tmp_path: Path) -> None:
    out = tmp_path / "calls.jsonl"
    run(out, server(lambda o: "complex", lambda o: "does_not_fit"))
    result = summary(out)

    assert result["flip_rate"]["mean"] == 0.0
    assert result["fit"]["flip_rate"]["mean"] == 0.0
    assert result["fit"]["first_position_rate"]["mean"] == 0.5


def test_only_a_fit_bias_does_not_move_the_route(tmp_path: Path) -> None:
    out = tmp_path / "calls.jsonl"
    run(out, server(lambda o: "standard", lambda o: o[0]))
    result = summary(out)

    assert result["flip_rate"]["mean"] == 0.0
    assert result["fit"]["flip_rate"]["mean"] == 1.0


def test_results_hold_no_message_or_reply_text(tmp_path: Path) -> None:
    out = tmp_path / "calls.jsonl"
    run(out, server(lambda o: o[0], lambda o: o[0]))
    text = out.read_text()

    assert "secret" not in text
    assert "mode" in text.splitlines()[0]


def test_the_message_and_the_reply_both_go_to_jev(tmp_path: Path) -> None:
    seen: list[dict[str, Any]] = []
    run(tmp_path / "c.jsonl", server(lambda o: o[0], lambda o: o[0], seen))

    assert len(seen) == 20
    assert {body["state"] for body in seen} == {
        f"secret message {i}\n\nReply the customer received:\nsecret reply {i}"
        for i in range(5)
    }


def test_a_missing_reply_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="needs a reply"):
        run(
            tmp_path / "c.jsonl",
            server(lambda o: o[0], lambda o: o[0]),
            replies={0: "only one"},
        )


def test_a_bad_fit_answer_is_not_an_answered_call(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent = body["questions"]
        route_order = list(sent["route"]["criteria"])
        intents = list(sent["intent"]["criteria"])
        answers = {
            "route": {
                "type": "choice",
                "choice": "standard",
                "confidence": 0.8,
                "probabilities": {n: float(n == "standard") for n in route_order},
            },
            "intent": {
                "type": "choice",
                "choice": intents[0],
                "confidence": 0.8,
                "probabilities": {n: float(n == intents[0]) for n in intents},
            },
        }
        usage = {"input_tokens": 3100, "output_tokens": 20}
        return httpx.Response(
            200, json={"model": "jev-1.14.0", "answers": answers, "usage": usage}
        )

    out = tmp_path / "calls.jsonl"
    run(out, httpx.MockTransport(handler), META | {"max_errors_in_a_row": 1000})
    result = summary(out)

    assert result["answered_calls"] == 0
    assert result["calls_by_order"]["standard_first"]["failed_attempts"] == {
        "missing_answer": 10
    }


def test_the_reply_questions_are_pinned_apart_from_the_route_questions() -> None:
    route = script.questions_sha256(LABELS)
    reply = script.questions_sha256(LABELS, "reply")

    assert set(route) == set(reply)
    assert not set(route.values()) & set(reply.values())
    assert reply["standard_first"] != reply["complex_first"]


# --- generate-replies ---

CONFIG = ROOT / "config"
CARDS = json.loads((CONFIG / "policy_cards.json").read_text())
CARDS = {name: PolicyCard.model_validate(card) for name, card in CARDS.items()}
SMALL = BackendConfig(name="qwen3-1.7b", route="standard", latency_ms=0)


def mock_backend() -> MockBackend:
    return MockBackend(SMALL, load_intents(CONFIG / "intents.json"), CARDS)


def test_the_generated_reply_is_what_the_gateway_would_show() -> None:
    client = TestClient(create_app(Settings(_env_file=None, rate_limit_per_minute=0)))
    examples = script.sample(load_split("dev"), 1)
    shown: set[str] = set()
    with client:
        for example in examples:
            body = client.post("/v1/chat", json={"message": example.text}).json()
            if body["trace"]["model"] != "qwen3-1.7b":
                continue
            generated = asyncio.run(mock_backend().generate(example.text))
            expected = script.customer_reply(example.text, generated, LABELS, CARDS)
            assert body["reply"] == expected
            shown.add(expected)
    # Carded replies, the no-match reply and the uncarded reply are all covered.
    assert len(shown) >= 3


def test_a_format_failure_builds_the_apology() -> None:
    bad = BackendReply(intent="card_arrival", reply="", policy_facts=["made up"])
    unlabeled = BackendReply(intent="not_a_label", reply="x", policy_facts=[])

    assert script.customer_reply("hi", bad, LABELS, CARDS) == script.FALLBACK_REPLY
    assert (
        script.customer_reply("hi", unlabeled, LABELS, CARDS) == script.FALLBACK_REPLY
    )


def generate(
    out: Path, backend: Any, meta: dict[str, Any] | None = None
) -> tuple[int, int]:
    return asyncio.run(
        script.generate_replies(
            out,
            EXAMPLES,
            meta or {"model": "m"},
            backend,
            LABELS,
            CARDS,
            2,
        )
    )


class Flaky:
    """Fails the first call on message 1 with an HTTP error and message 2 with
    invalid output; works afterwards."""

    config = SMALL
    mocked = True

    def __init__(self) -> None:
        self.inner = mock_backend()
        self.calls: dict[str, int] = {}

    async def generate(self, message: str) -> BackendReply:
        self.calls[message] = self.calls.get(message, 0) + 1
        if self.calls[message] == 1:
            if message.endswith("1"):
                raise BackendCallError("down")
            if message.endswith("2"):
                raise BackendOutputError("bad")
        return await self.inner.generate(message)


def test_generation_saves_replies_and_a_rerun_retries_only_failed_calls(
    tmp_path: Path,
) -> None:
    out = tmp_path / "replies.jsonl"
    backend = Flaky()

    assert generate(out, backend) == (4, 1)
    meta, replies = script.read_replies(out)
    assert meta == {"model": "m"}
    assert set(replies) == {0, 2, 3, 4}
    # Invalid output is saved as what the customer would get.
    assert replies[2] == script.FALLBACK_REPLY

    assert generate(out, backend) == (1, 0)
    assert set(script.read_replies(out)[1]) == {0, 1, 2, 3, 4}
    assert generate(out, backend) == (0, 0)


def test_generation_refuses_other_settings_on_a_rerun(tmp_path: Path) -> None:
    out = tmp_path / "replies.jsonl"
    generate(out, mock_backend())

    with pytest.raises(ValueError, match="other settings"):
        generate(out, mock_backend(), {"model": "other"})


def test_the_cli_generates_replies_and_reply_mode_needs_a_replies_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "replies.jsonl"
    monkeypatch.setattr(
        "sys.argv",
        [
            "x",
            "generate-replies",
            "--out",
            str(out),
            "--target",
            "small",
            "--mock",
            "--per-intent",
            "1",
        ],
    )
    script.main()
    meta, replies = script.read_replies(out)
    assert meta["mocked"] is True and len(replies) == 77

    monkeypatch.setattr(
        "sys.argv",
        [
            "x",
            "run",
            "--mode",
            "reply",
            "--out",
            str(tmp_path / "r"),
            "--max-calls",
            "5",
        ],
    )
    with pytest.raises(SystemExit, match="--replies"):
        script.main()


def test_resuming_after_a_final_record_without_a_newline_keeps_the_file_valid(
    tmp_path: Path,
) -> None:
    out = tmp_path / "replies.jsonl"
    generate(out, mock_backend())
    out.write_text(out.read_text().rstrip("\n"))
    # Drop the last saved reply so the rerun has one record to add.
    lines = out.read_text().split("\n")
    last_row = json.loads(lines[-1])["row"]
    out.write_text(
        "\n".join(lines[:-1])
        + "\n"
        + json.dumps({"row": 99, "model": "m", "valid": True, "reply": "x"})
    )
    assert not out.read_text().endswith("\n")

    assert generate(out, mock_backend()) == (1, 0)

    meta, replies = script.read_replies(out)
    assert meta == {"model": "m"}
    assert set(replies) >= {99, last_row}


def test_reply_mode_refuses_replies_from_another_split_before_any_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    replies = tmp_path / "replies.jsonl"
    args = [
        "generate-replies", "--out", str(replies), "--target", "small",
        "--mock", "--per-intent", "1",
    ]  # fmt: skip
    monkeypatch.setattr("sys.argv", ["x", *args])
    script.main()

    def run_reply(out: Path) -> None:
        monkeypatch.setattr(
            "sys.argv",
            ["x", "run", "--mode", "reply", "--replies", str(replies),
             "--out", str(out), "--max-calls", "5"],
        )  # fmt: skip
        script.main()

    # The right split is accepted by the check (it gets as far as needing a key
    # or a server), a stale or missing hash is refused with nothing written.
    for bad in ("0" * 64, None):
        lines = replies.read_text().split("\n")
        meta = json.loads(lines[0])
        meta["meta"].pop("split_sha256", None)
        if bad:
            meta["meta"]["split_sha256"] = bad
        lines[0] = json.dumps(meta)
        replies.write_text("\n".join(lines))
        out = tmp_path / f"out-{bad is None}.jsonl"
        with pytest.raises(SystemExit, match="another split"):
            run_reply(out)
        assert not out.exists()
