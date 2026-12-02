"""scripts/spike_hidden_states.py with a fake vLLM server and fake files."""

import argparse
import asyncio
import importlib
import importlib.util
import json
import sys
from pathlib import Path

import httpx
import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]


def load_script():
    spec = importlib.util.spec_from_file_location(
        "spike_hidden_states", ROOT / "scripts" / "spike_hidden_states.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["spike_hidden_states"] = module
    spec.loader.exec_module(module)
    return module


spike = load_script()
gate_tests = importlib.import_module("test_probe_gate")

HIDDEN = 4
LAYERS = [15, 16, 17]
PROMPT_TOKENS = 7


def reply_tokens(intent):
    """A reply split into tokens of three characters, as a fake tokenizer."""
    text = json.dumps({"intent": intent, "reply": "", "policy_facts": []})
    return text, [text[i : i + 3] for i in range(0, len(text), 3)]


class FakeServer:
    """Answers chat calls like vLLM. When the request asks for hidden states,
    it writes a placeholder file under the name vLLM would give, and keeps the
    states for `fake_read`."""

    def __init__(self, shm, answers):
        self.shm = shm
        self.answers = answers
        self.bodies = []
        self.states = {}

    def __call__(self, request):
        body = json.loads(request.content)
        self.bodies.append(body)
        intent = self.answers[body["messages"][-1]["content"]]
        text, tokens = reply_tokens(intent)
        response = {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"content": text},
                    "logprobs": {
                        "content": [{"token": t, "logprob": -0.1} for t in tokens]
                    },
                }
            ],
            "usage": {
                "prompt_tokens": PROMPT_TOKENS,
                "completion_tokens": len(tokens) + 1,
            },
        }
        if "kv_transfer_params" in body:
            name = f"req-{len(self.bodies)}.safetensors"
            count = PROMPT_TOKENS + len(tokens) + 1
            # Each token's vector is its position plus 100 times the layer's
            # slot, so the test can see which token and layer were kept.
            self.states[name] = np.array(
                [[[p + 100 * j] * HIDDEN for j in range(3)] for p in range(count)],
                dtype=np.float32,
            )
            (self.shm / name).write_bytes(b"placeholder")
            (self.shm / f"{name}.lock").write_bytes(b"")
            response["kv_transfer_params"] = {
                "hidden_states_path": f"/dev/shm/hidden_states/{name}"
            }
        return httpx.Response(200, json=response)

    def read(self, path):
        return self.states[path.name], np.arange(3)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("VLLM_API_KEY", "test-key")
    messages = gate_tests.split_messages("dev", 6)
    correct = {m.text.strip(): i % 2 == 0 for i, m in enumerate(messages)}
    saved = tmp_path / "dev-small-completions.jsonl"
    gate_tests.write_run(saved, "dev", messages, correct)
    answers = {}
    for line in saved.read_text().splitlines()[1:]:
        item = json.loads(line)
        message = next(m for m in messages if m.row == item["row"])
        answers[message.text.strip()] = item["predicted"]
    shm = tmp_path / "shm"
    shm.mkdir()
    return tmp_path, saved, shm, answers


def run_args(tmp, saved, shm, extract=True):
    return argparse.Namespace(
        completions=saved,
        base_url="http://vllm.test",
        out=tmp / ("spike" if extract else "control") / "completions.jsonl",
        vectors=tmp / "spike.npz",
        dataset_csv=gate_tests.CSV,
        shm_dir=shm,
        layer_ids=LAYERS,
        extract=extract,
        limit=0,
        concurrency=3,
    )


def test_label_token_is_the_last_token_of_the_intent_value():
    _, tokens = reply_tokens("card_arrival")
    index = spike.label_token(tokens)
    assert '"card_arrival' in "".join(tokens[: index + 1])
    assert '"card_arrival' not in "".join(tokens[:index])
    assert spike.label_token(["{", "}"]) is None


def test_run_adds_the_parameter_keeps_the_label_vector_and_deletes_files(setup):
    tmp, saved, shm, answers = setup
    server = FakeServer(shm, answers)
    recorder = spike.Recorder(LAYERS, shm, tokenizer=None, read=server.read)
    args = run_args(tmp, saved, shm)
    asyncio.run(spike.run_async(args, httpx.MockTransport(server), recorder))
    assert server.bodies
    for body in server.bodies:
        assert body["kv_transfer_params"] == {"include_output_tokens": True}
        # The request is otherwise the gateway's own.
        assert body["response_format"]["type"] == "json_schema"
        assert body["logprobs"] is True
    assert list(shm.iterdir()) == []
    assert recorder.problems == {}
    with np.load(args.vectors) as data:
        assert len(data["row"]) == 6
        assert data["vectors"].shape == (6, 3, HIDDEN)
        for vector, label in zip(data["vectors"], data["label_index"], strict=True):
            # The kept token is the prompt's tokens plus the label's index.
            assert vector[1][0] == PROMPT_TOKENS + label + 100
        extra = data["file_tokens"] - data["prompt_tokens"] - data["completion_tokens"]
        assert set(extra) == {0}
    header = json.loads(args.out.read_text().splitlines()[0])
    assert header["spike"]["extract"] is True
    assert args.out.stat().st_mode & 0o077 == 0


def test_control_run_sends_the_gateways_request_unchanged(setup):
    tmp, saved, shm, answers = setup
    server = FakeServer(shm, answers)
    args = run_args(tmp, saved, shm, extract=False)
    asyncio.run(spike.run_async(args, httpx.MockTransport(server)))
    assert server.bodies
    assert all("kv_transfer_params" not in body for body in server.bodies)
    assert not args.vectors.exists()


def test_recorder_counts_a_missing_path_and_deletes_an_unreadable_file(tmp_path):
    def broken(path):
        raise KeyError("hidden_states")

    recorder = spike.Recorder(LAYERS, tmp_path, tokenizer=None, read=broken)
    asyncio.run(recorder.take(1, {"choices": []}))
    (tmp_path / "bad.safetensors").write_bytes(b"x")
    params = {"hidden_states_path": "/dev/shm/hidden_states/bad.safetensors"}
    asyncio.run(recorder.take(2, {"kv_transfer_params": params}))
    assert recorder.problems == {"no_hidden_states_path": 1, "unreadable: KeyError": 1}
    assert list(tmp_path.iterdir()) == []


def test_agreement_counts_identical_replies_and_confidence_gaps():
    first = {
        "completion": "a",
        "completion_tokens": ["a"],
        "predicted": "x",
        "confidence": 0.5,
    }
    saved = {1: first, 2: first | {"completion": "b", "completion_tokens": ["b"]}}
    other = {
        1: dict(first),
        2: first | {"completion": "c", "predicted": "z", "confidence": 0.6},
    }
    result = spike.agreement(saved, other)
    assert result["rows"] == 2
    assert result["same_completion"] == 0.5
    assert result["same_intent"] == 0.5
    assert result["confidence_gap_over_0_05"] == 0.5


def test_compare_finds_the_matching_layer_and_scores_the_probe(setup):
    tmp, saved, _, _ = setup
    _, items = spike.probe_gate.read_run(saved)
    rows = [item["row"] for item in items]
    rng = np.random.default_rng(0)
    reference = rng.normal(size=(len(rows), HIDDEN))
    # vLLM's layer ID 16 holds transformers' vectors; 15 and 17 are noise.
    noise = [rng.normal(size=(len(rows), HIDDEN)) for _ in range(2)]
    vectors = np.stack([noise[0], reference, noise[1]], axis=1).astype(np.float32)
    zeros = np.zeros(len(rows))
    np.savez(
        tmp / "spike.npz",
        meta=np.array(json.dumps({"problems": {}, "tokenizer_checked": False})),
        row=np.array(rows),
        layer_ids=np.array(LAYERS),
        vectors=vectors,
        **{name: zeros for name in spike.STATS},
    )
    np.savez(
        tmp / "dev.npz",
        meta=np.array(json.dumps({"model": "m"})),
        row=np.array(rows),
        label_16=reference.astype(np.float16),
    )
    np.savez(
        tmp / "probe.npz",
        weights=np.ones(HIDDEN),
        bias=np.array(0.0),
        meta=np.array(json.dumps({"layer": 16})),
    )
    args = argparse.Namespace(
        saved=saved,
        spike=saved,
        vectors=tmp / "spike.npz",
        control=saved,
        dev_npz=tmp / "dev.npz",
        probe=tmp / "probe.npz",
        out=tmp / "spike.json",
    )
    assert spike.compare(args) == 0
    result = json.loads((tmp / "spike.json").read_text())
    assert result["layers"]["matching_layer_id"] == 16
    cosines = result["layers"]["cosine_by_vllm_layer_id"]
    assert cosines["16"]["median"] == pytest.approx(1, abs=1e-3)
    assert result["spike_vs_saved"]["same_completion"] == 1
    assert result["probe"]["logit_correlation"] == pytest.approx(1, abs=1e-3)


def test_spike_compose_binds_only_to_loopback_and_needs_the_key():
    compose = importlib.import_module("test_compose_ports")
    services = compose._services("compose.gpu-spike.yml")
    assert set(services) == {"vllm-small-spike"}
    service = services["vllm-small-spike"]
    assert service["ports"] == ["127.0.0.1:8003:8000"]
    assert service["environment"]["VLLM_API_KEY"].startswith("${VLLM_API_KEY:?")
    assert service["restart"] == "no"
    speculative = next(
        a for a in service["command"] if a.startswith("--speculative-config=")
    )
    config = json.loads(speculative.split("=", 1)[1])
    ids = config["draft_model_config"]["hf_config"]["eagle_aux_hidden_state_layer_ids"]
    assert ids == list(spike.DEFAULT_LAYER_IDS)


def test_take_waits_for_vllms_write_lock(tmp_path, monkeypatch):
    import fcntl

    monkeypatch.setattr(spike, "WRITE_TIMEOUT_SECONDS", 0.05)
    lock = tmp_path / "a.safetensors.lock"
    lock.write_bytes(b"")
    with lock.open() as writer:
        fcntl.flock(writer, fcntl.LOCK_EX)
        assert asyncio.run(spike.wait_for_write(lock)) is False
    assert asyncio.run(spike.wait_for_write(lock)) is True
    assert asyncio.run(spike.wait_for_write(tmp_path / "none.lock")) is True


def test_take_keeps_a_copy_not_a_view_of_the_file(tmp_path):
    states = np.zeros((10, 3, HIDDEN), dtype=np.float32)
    recorder = spike.Recorder(
        LAYERS, tmp_path, tokenizer=None, read=lambda path: (states, np.arange(10))
    )
    _, tokens = reply_tokens("ab")
    (tmp_path / "f.safetensors").write_bytes(b"x")
    response = {
        "kv_transfer_params": {"hidden_states_path": "/x/f.safetensors"},
        "usage": {"prompt_tokens": 0, "completion_tokens": len(tokens)},
        "choices": [{"logprobs": {"content": [{"token": t} for t in tokens]}}],
    }
    states = np.zeros((len(tokens) + 1, 3, HIDDEN), dtype=np.float32)
    asyncio.run(recorder.take(1, response))
    assert len(recorder.vectors) == 1
    # Keeping a view would hold every reply's whole file in memory.
    assert recorder.vectors[0].base is None
    assert not np.shares_memory(recorder.vectors[0], states)
