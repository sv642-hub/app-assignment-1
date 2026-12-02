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
from app_assignment_1.probe_modellens import Reading, gateway_system_prompt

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
        "system_prompt_sha256": sha256(gateway_system_prompt().encode()),
        "option_set_version": load_labels(
            get_settings().labels_path
        ).option_set_version,
    } | header_change
    header = {key: value for key, value in header.items() if value is not None}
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
    """Layer 8's `label` vector carries correctness; `last` and `prompt` are
    noise. Of the token confidence candidates, `label_min` carries a little
    signal and the others none."""

    mocked = False

    def __init__(self, correct):
        self.correct = correct
        self.rng = random.Random(0)
        self.calls = 0

    def read(self, prompt, reply, layers):
        self.calls += 1
        right = self.correct[prompt]
        vectors = {}
        has_label = '"intent": ""' not in reply
        for layer in layers:
            vectors["last", layer] = [self.rng.gauss(0, 1) for _ in range(4)]
            vectors["prompt", layer] = [self.rng.gauss(0, 1) for _ in range(4)]
            if not has_label:
                continue
            signal = [self.rng.gauss(0, 1) for _ in range(4)]
            if layer == 8:
                signal[0] += 3.0 if right else -3.0
            vectors["label", layer] = signal
        confidences = {"reply_mean": self.rng.random()}
        if has_label:
            confidences |= {
                "label_joint": self.rng.random(),
                "label_mean": self.rng.random(),
                "label_min": min(1.0, 0.3 * right + 0.7 * self.rng.random()),
            }
        return Reading(vectors, confidences)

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
        "predicted",
        "confidence",
        *(f"conf_{c}" for c in ("label_joint", "label_mean", "label_min")),
        "conf_reply_mean",
        *(f"{p}_{layer}" for p in ("last", "label", "prompt") for layer in (4, 8, 12)),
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
    # No label, so no label confidences either; the reply score is still there.
    assert np.isnan(arrays["conf_label_joint"][1])
    assert np.isfinite(arrays["conf_reply_mean"][1])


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


def write_large(path, dev_path, right):
    """A large-model run of the same dev split; `right(row)` says if it was."""
    lines = dev_path.read_text().splitlines()
    header = json.loads(lines[0]) | {"target": "large", "completions": False}
    out = [json.dumps(header)]
    for line in lines[1:]:
        item = json.loads(line)
        predicted = item["gold"] if right(item["row"]) else "unknown"
        out.append(
            json.dumps(
                {
                    "type": "item",
                    "row": item["row"],
                    "gold": item["gold"],
                    "predicted": predicted,
                    "error": None,
                }
            )
        )
    path.write_text("\n".join(out) + "\n")


def test_gate_controls(runs, capsys):
    tmp, correct = runs
    extract(tmp / "train.jsonl", tmp / "train.npz", correct)
    extract(tmp / "dev.jsonl", tmp / "dev.npz", correct)
    write_large(tmp / "large.jsonl", tmp / "dev.jsonl", lambda row: True)
    out, probe = tmp / "gate.json", tmp / "probe.npz"
    argv = ["gate", str(tmp / "train.npz"), str(tmp / "dev.npz"), "--steps", "200"]
    argv += ["--large", str(tmp / "large.jsonl"), "--probe-out", str(probe)]
    assert probe_gate.main([*argv, "--out", str(out)]) == 0
    controls = json.loads(out.read_text())["controls"]
    # The prompt position carries no signal here, so its probe cannot pass.
    assert controls["prompt_position"]["report"]["run_info"]["pooling"] == (
        "prompt token"
    )
    assert not controls["prompt_position"]["report"]["passed"]
    # The strongest candidate is picked on train, then gated on dev.
    token = controls["token_confidence"]
    assert token["strongest_on_train"] == "conf_label_min"
    assert set(token["train_auroc"]) == {
        "confidence",
        "conf_label_joint",
        "conf_label_mean",
        "conf_label_min",
        "conf_reply_mean",
    }
    assert token["gate"]["report"]["run_info"]["token_confidence_method"].startswith(
        "lowest probability"
    )
    assert token["vllm_agreement"]["rows"] == 140
    # A probe that reads correctness beats the prior and stays strong within
    # each predicted intent.
    assert controls["within_intent"]["probe_auroc"] > 0.9
    curve = {row["rate"]: row for row in controls["escalation_curve"]}
    assert curve[0.5]["probe_wrong_caught"] > curve[0.5]["token_wrong_caught"]
    # The large model is always right here, so escalating the probe's lowest
    # scores raises accuracy more than escalating token confidence's.
    routed = controls["routing"]
    assert routed["best_possible"] == 1.0
    assert routed["escalation_hurts"] == 0
    by_rate = {row["rate"]: row for row in routed["curve"]}
    assert by_rate[0.3]["probe_accuracy"] > by_rate[0.3]["token_accuracy"]
    assert by_rate[0.3]["probe_accuracy"] > routed["small_accuracy"]
    with np.load(probe) as saved:
        assert saved["weights"].shape == (4,)
        assert json.loads(str(saved["meta"]))["layer"] == 8
    printed = capsys.readouterr().out
    assert "strongest on train: conf_label_min" in printed
    assert "routing: small" in printed


def test_routing_refuses_a_run_of_another_split(runs):
    tmp, correct = runs
    extract(tmp / "train.jsonl", tmp / "train.npz", correct)
    extract(tmp / "dev.jsonl", tmp / "dev.npz", correct)
    write_large(tmp / "large.jsonl", tmp / "train.jsonl", lambda row: True)
    argv = ["gate", str(tmp / "train.npz"), str(tmp / "dev.npz"), "--steps", "50"]
    with pytest.raises(SystemExit, match="same dev split"):
        probe_gate.main(
            [*argv, "--large", str(tmp / "large.jsonl"), "--out", str(tmp / "g.json")]
        )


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
    examples, vectors, indices, dropped = probe_gate.build_set(
        arrays, messages, "label_8", exclude={"exchange rate?"}
    )
    assert [e.prompt for e in examples] == ["Where is my card?"]
    assert vectors == [[1.0, 0.0]]
    assert indices == [0]
    assert dropped == {
        "no_label": 1,
        "non_finite": 0,
        "no_confidence": 0,
        "in_other_set": 1,
        "repeated": 1,
        "unknown": 0,
    }
    *_, dropped = probe_gate.build_set(arrays, messages, "label_8", skip_unknown=True)
    assert dropped["unknown"] == 1
    arrays["conf_label_min"] = np.array([np.nan, 0.5, 0.5, 0.5])
    examples, *_, dropped = probe_gate.build_set(
        arrays, messages, "label_8", confidence="conf_label_min"
    )
    # Row 0 has no score there, so row 1, its repeat, is kept instead.
    assert [e.token_confidence for e in examples] == [0.5, 0.5]
    assert dropped["no_confidence"] == 1


@pytest.mark.parametrize(
    ("change", "match"),
    [
        ({"completions": False}, "without --save-completion"),
        ({"target": "gateway"}, "not a real small-model run"),
        ({"mocked": True}, "not a real small-model run"),
        ({"dataset_sha256": "0" * 64}, "not the file the run used"),
        ({"dataset": "fresh"}, "not a split"),
        ({"system_prompt_sha256": "0" * 64}, "different system prompt"),
        (
            {"system_prompt_sha256": None, "option_set_version": "labels-old"},
            "different label set",
        ),
        (
            {"system_prompt_sha256": None, "option_set_version": None},
            "no prompt hash or option set version",
        ),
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


def test_extract_falls_back_to_the_option_set_and_says_so(runs):
    tmp, correct = runs
    messages = split_messages("dev", 3)
    path = tmp / "old.jsonl"
    write_run(path, "dev", messages, correct, system_prompt_sha256=None)
    extract(path, tmp / "old.npz", correct)
    meta, _ = probe_gate.load_set(tmp / "old.npz")
    assert meta["prompt_check"].startswith("option_set_version")
    assert meta["served_revision"].startswith("not checked")


def test_gate_refuses_train_and_dev_swapped(runs):
    tmp, correct = runs
    extract(tmp / "train.jsonl", tmp / "train.npz", correct)
    extract(tmp / "dev.jsonl", tmp / "dev.npz", correct)
    argv = ["gate", str(tmp / "dev.npz"), str(tmp / "train.npz")]
    with pytest.raises(SystemExit, match="first file must be train"):
        probe_gate.main([*argv, "--out", str(tmp / "g.json")])


def resave(path, **meta_change):
    """Rewrite a saved `.npz` with some meta fields changed."""
    meta, arrays = probe_gate.load_set(path)
    np.savez_compressed(path, meta=np.array(json.dumps(meta | meta_change)), **arrays)


@pytest.mark.parametrize(
    ("change", "match"),
    [
        ({"served_model": "qwen3-4b"}, "both be replies from qwen3-1.7b"),
        ({"served_model": None}, "both be replies from qwen3-1.7b"),
        ({"system_prompt_sha256": "0" * 64}, "differ in system_prompt_sha256"),
        ({"option_set_version": "labels-old"}, "differ in option_set_version"),
    ],
)
def test_gate_refuses_runs_from_another_model_or_prompt(runs, change, match):
    tmp, correct = runs
    extract(tmp / "train.jsonl", tmp / "train.npz", correct)
    extract(tmp / "dev.jsonl", tmp / "dev.npz", correct)
    resave(tmp / "dev.npz", **change)
    argv = ["gate", str(tmp / "train.npz"), str(tmp / "dev.npz")]
    with pytest.raises(SystemExit, match=match):
        probe_gate.main([*argv, "--out", str(tmp / "g.json")])


def test_small_model_name_matches_the_backends_config():
    assert probe_gate.small_model_name() == "qwen3-1.7b"


def test_build_set_counts_an_overflow_apart_from_a_missing_label():
    messages = {0: Message(0, "a", "card_arrival"), 1: Message(1, "b", "card_arrival")}
    arrays = {
        "row": np.array([0, 1]),
        "correct": np.array([True, False]),
        "predicted_unknown": np.array([False, False]),
        "confidence": np.array([0.1, 0.2]),
        # A value past float16's largest (65,504) is saved as inf.
        "label_8": np.array([[np.inf, 0.0], [np.nan, np.nan]], np.float16),
    }
    examples, *_, dropped = probe_gate.build_set(arrays, messages, "label_8")
    assert examples == []
    assert (dropped["non_finite"], dropped["no_label"]) == (1, 1)
