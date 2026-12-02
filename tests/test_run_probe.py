"""Exercise the offline runner's split validation without Qwen weights."""

import importlib
import json
from pathlib import Path

import pytest


def test_gate_loads_only_matching_completed_development_rows(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    runner = importlib.import_module("run_probe")
    labels, _, _ = runner.load_config()
    dataset = tmp_path / "banking77_split.csv"
    dataset.write_text(
        "text,intent,split\nWhere is my card?,card_arrival,dev\n"
        "I lost my card.,lost_or_stolen_card,train\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(runner, "DATASET", dataset)
    header = {
        "type": "run",
        "target": "small",
        "model": "qwen3-1.7b",
        "mocked": False,
        "completions": True,
        "dataset": "banking77_split:dev",
        "dataset_sha256": runner.sha256(dataset.read_bytes()),
        "dataset_size": 1,
        "option_set_version": labels.option_set_version,
        "system_prompt_sha256": "prompt_hash",
    }
    item = {
        "type": "item",
        "row": 0,
        "gold": "card_arrival",
        "raw_intent": "card_arrival",
        "predicted": "unknown",
        "format_ok": False,
        "confidence": 0.8,
        "completion": '{"intent":"card_arrival"}',
        "completion_tokens": ['{"', "intent", '":"', "card", "_arrival", '"}'],
    }
    results = tmp_path / "dev-completions.jsonl"
    results.write_text(json.dumps(header) + "\n" + json.dumps(item) + "\n")
    loaded, _, excluded = runner.load_split(results, "dev", labels, "prompt_hash")
    assert loaded[0][1].correct  # Intent accuracy is independent of reply formatting.
    assert excluded == {}
    with pytest.raises(ValueError, match="expected real small-model"):
        runner.load_split(results, "train", labels, "prompt_hash")
    with pytest.raises(ValueError, match="expected real small-model"):
        runner.load_split(results, "dev", labels, "different_prompt")
    results.write_text(json.dumps(header) + "\n")
    with pytest.raises(ValueError, match="finish the declared sample"):
        runner.load_split(results, "dev", labels, "prompt_hash")
