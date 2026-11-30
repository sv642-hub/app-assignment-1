"""scripts/probe_gate.py end to end, with a fake extractor instead of Qwen3."""

import argparse
import importlib.util
import json
import random
from pathlib import Path

import numpy as np
import pytest

from app_assignment_1.config import get_settings
from app_assignment_1.evaluation import Message, parse_labelled_csv, sha256
from app_assignment_1.labels import load_labels
from app_assignment_1.probe import GateReport

ROOT = Path(__file__).resolve().parents[1]
CSV = ROOT / "data" / "banking77_split.csv"


def load_script():
    spec = importlib.util.spec_from_file_location(
        "probe_gate", ROOT / "scripts/probe_gate.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


probe_gate = load_script()


def split_messages(split, count):
    labels = load_labels(get_settings().labels_path)
    return parse_labelled_csv(CSV.read_bytes(), labels, split)[:count]


def reply_for(intent):
    return json.dumps({"intent": intent, "reply": "", "policy_facts": []})


def write_run(path, split, messages, correct, **header_change):
    """A completions file like `run_eval.py --save-completion` writes."""
    rng = random.Random(split)
    header = {
        "type": "run",
        "dataset": f"banking77_split:{split}",
        "dataset_sha256": sha256(CSV.read_bytes()),
        "completions": True,
        "target": "small",
        "mocked": False,
        "model": "qwen3-1.7b",
        "git_commit": "abc",
    } | header_change
    lines = [json.dumps(header)]
    for index, message in enumerate(messages):
        # Wrong replies are either `unknown` or another intent, as on real data.
        wrong = "unknown" if index % 2 else "card_arrival"
        if message.gold == wrong:
            wrong = "exchange_rate"
        predicted = message.gold if correct[message.text.strip()] else wrong
        reply = reply_for(predicted)
        item = {
            "type": "item",
            "row": message.row,
            "gold": message.gold,
            "predicted": predicted,
            "confidence": rng.random(),  # no signal in token confidence
            "error": None,
            "completion": reply,
            "completion_tokens": [*reply, "<|im_end|>"],
        }
        lines.append(json.dumps(item))
    path.write_text("\n".join(lines) + "\n")


class FakeExtractor:
    """Layer 8's `label` vector carries correctness; everything else is noise."""

    mocked = False

    def __init__(self, correct):
        self.correct = correct
        self.rng = random.Random(0)
        self.calls = 0

    def extract_positions(self, prompt, reply, layers):
        self.calls += 1
        vectors = {}
        for layer in layers:
            vectors["last", layer] = [self.rng.gauss(0, 1) for _ in range(4)]
            if '"intent": ""' in reply:
                continue
            signal = [self.rng.gauss(0, 1) for _ in range(4)]
            if layer == 8:
                signal[0] += 3.0 if self.correct[prompt] else -3.0
            vectors["label", layer] = signal
        return vectors

    def reply_token_texts(self, reply):
        return list(reply)


@pytest.fixture
def runs(tmp_path):
    train = split_messages("train", 120)
    dev = split_messages("dev", 140)
    rng = random.Random(5)
    correct = {m.text.strip(): rng.random() < 0.5 for m in [*train, *dev]}
    write_run(tmp_path / "train.jsonl", "train", train, correct)
    write_run(tmp_path / "dev.jsonl", "dev", dev, correct)
    return tmp_path, correct


def extract(path, out, correct):
    args = argparse.Namespace(
        completions=path,
        dataset_csv=CSV,
        layers=[4, 8, 12],
        device="cpu",
        limit=None,
        out=out,
    )
    extractor = FakeExtractor(correct)
    assert probe_gate.extract(args, extractor) == 0
    return extractor


def test_extract_saves_activations_and_no_text(runs):
    tmp, correct = runs
    extract(tmp / "dev.jsonl", tmp / "dev.npz", correct)
    meta, arrays = probe_gate.load_set(tmp / "dev.npz")
    assert meta["items"] == 140
    assert meta["token_mismatches"] == 0
    assert meta["label_missing"] == 0
    assert meta["dataset"] == "banking77_split:dev"
    assert set(arrays) == {
        "row",
        "correct",
        "predicted_unknown",
        "confidence",
        *(f"{p}_{layer}" for p in ("last", "label") for layer in (4, 8, 12)),
    }
    assert arrays["label_8"].shape == (140, 4)
    assert arrays["label_8"].dtype == np.float16
    # Only numbers and booleans: no array holds text.
    assert all(arrays[key].dtype.kind in "biuf" for key in arrays)


def test_extract_counts_token_mismatches_and_missing_labels(runs):
    tmp, correct = runs
    path = tmp / "dev.jsonl"
    lines = path.read_text().splitlines()
    first = json.loads(lines[1])
    first["completion_tokens"] = ["{", "<|im_end|>"]
    second = json.loads(lines[2])
    second["completion"] = '{"intent": ""}'
    second["completion_tokens"] = [*second["completion"], "<|im_end|>"]
    third = json.loads(lines[3])
    third["error"] = "BackendOutputError"
    lines[1:4] = [json.dumps(first), json.dumps(second), json.dumps(third)]
    path.write_text("\n".join(lines) + "\n")
    extractor = extract(path, tmp / "dev.npz", correct)
    meta, arrays = probe_gate.load_set(tmp / "dev.npz")
    # The failed call is left out before extraction.
    assert extractor.calls == meta["items"] == 139
    assert meta["token_mismatches"] == 1
    assert meta["label_missing"] == 1
    assert np.isnan(arrays["label_8"][1]).all()


def test_gate_picks_the_layer_on_train_and_passes_a_real_signal(runs, capsys):
    tmp, correct = runs
    extract(tmp / "train.jsonl", tmp / "train.npz", correct)
    extract(tmp / "dev.jsonl", tmp / "dev.npz", correct)
    out = tmp / "gate.json"
    argv = ["gate", str(tmp / "train.npz"), str(tmp / "dev.npz")]
    assert probe_gate.main([*argv, "--out", str(out), "--steps", "200"]) == 0
    result = json.loads(out.read_text())
    primary = result["primary"]
    assert primary["choice"]["layer"] == 8
    report = GateReport.model_validate(primary["report"])
    assert report.passed
    assert report.run_info.layer == 8
    assert report.run_info.pooling == "label token"
    assert report.train_examples == 120
    assert report.dev_examples == 140
    # The same gate without the replies the model called unknown.
    assert result["without_unknown"]["dev"]["dropped"]["unknown"] > 0
    assert "primary: layer 8" in capsys.readouterr().out


def test_gate_fails_when_only_the_last_token_is_read(runs):
    tmp, correct = runs
    extract(tmp / "train.jsonl", tmp / "train.npz", correct)
    extract(tmp / "dev.jsonl", tmp / "dev.npz", correct)
    out = tmp / "gate.json"
    argv = ["gate", str(tmp / "train.npz"), str(tmp / "dev.npz"), "--position"]
    assert probe_gate.main([*argv, "last", "--out", str(out), "--steps", "100"]) == 0
    assert not json.loads(out.read_text())["primary"]["report"]["passed"]


def test_gate_refuses_the_same_split_twice(runs):
    tmp, correct = runs
    extract(tmp / "dev.jsonl", tmp / "dev.npz", correct)
    argv = ["gate", str(tmp / "dev.npz"), str(tmp / "dev.npz")]
    with pytest.raises(SystemExit, match="same split"):
        probe_gate.main([*argv, "--out", str(tmp / "g.json")])


def test_build_set_drops_repeats_and_prompts_in_the_other_set():
    messages = {
        0: Message(0, "Where is my card?", "card_arrival"),
        1: Message(1, "  where is my CARD? ", "card_arrival"),
        2: Message(2, "Exchange rate?", "exchange_rate"),
        3: Message(3, "Top up failed", "top_up_failed"),
    }
    arrays = {
        "row": np.array([0, 1, 2, 3]),
        "correct": np.array([True, True, False, True]),
        "predicted_unknown": np.array([False, False, True, False]),
        "confidence": np.array([0.1, 0.2, 0.3, 0.4]),
        "label_8": np.array(
            [[1.0, 0.0], [1.0, 0.0], [0.0, 1.0], [np.nan, np.nan]], np.float16
        ),
    }
    examples, vectors, dropped = probe_gate.build_set(
        arrays, messages, "label_8", exclude={"exchange rate?"}
    )
    assert [e.prompt for e in examples] == ["Where is my card?"]
    assert vectors == [[1.0, 0.0]]
    assert dropped == {"no_label": 1, "in_other_set": 1, "repeated": 1, "unknown": 0}
    _, _, dropped = probe_gate.build_set(arrays, messages, "label_8", skip_unknown=True)
    assert dropped["unknown"] == 1


@pytest.mark.parametrize(
    ("change", "match"),
    [
        ({"completions": False}, "without --save-completion"),
        ({"target": "gateway"}, "not a real small-model run"),
        ({"mocked": True}, "not a real small-model run"),
        ({"dataset_sha256": "0" * 64}, "not the file the run used"),
        ({"dataset": "fresh"}, "not a split"),
    ],
)
def test_extract_refuses_the_wrong_run(tmp_path, change, match):
    messages = split_messages("dev", 3)
    path = tmp_path / "run.jsonl"
    correct = {m.text.strip(): True for m in messages}
    write_run(path, "dev", messages, correct, **change)
    with pytest.raises(SystemExit, match=match):
        extract(path, tmp_path / "x.npz", correct)


def test_layer_list_parses_and_rejects():
    assert probe_gate.layer_list("4, 8,12") == [4, 8, 12]
    for bad in ("", "a", "-1"):
        with pytest.raises(argparse.ArgumentTypeError):
            probe_gate.layer_list(bad)


def test_secondary_gate_records_why_it_could_not_run(runs, capsys):
    tmp, correct = runs
    for split in ("train", "dev"):
        path = tmp / f"{split}.jsonl"
        lines = path.read_text().splitlines()
        items = [json.loads(line) for line in lines[1:]]
        for item in items:
            if item["predicted"] != item["gold"]:
                item["predicted"] = "unknown"
        path.write_text("\n".join([lines[0], *map(json.dumps, items)]) + "\n")
        extract(path, tmp / f"{split}.npz", correct)
    out = tmp / "gate.json"
    argv = ["gate", str(tmp / "train.npz"), str(tmp / "dev.npz")]
    assert probe_gate.main([*argv, "--out", str(out), "--steps", "100"]) == 0
    result = json.loads(out.read_text())
    assert "Each class" in result["without_unknown"]["error"]
    assert result["primary"]["report"]["passed"]
    assert "without_unknown: not run" in capsys.readouterr().out
