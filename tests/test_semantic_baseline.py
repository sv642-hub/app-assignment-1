import importlib.util
from pathlib import Path
from uuid import uuid4

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "semantic_baseline.py"
spec = importlib.util.spec_from_file_location("semantic_baseline", SCRIPT)
baseline = importlib.util.module_from_spec(spec)
spec.loader.exec_module(baseline)


def test_dev_baseline_joins_only_sampled_real_own_route_requests():
    ids = [str(uuid4()) for _ in range(4)]
    header = {
        "type": "run",
        "target": "gateway",
        "dataset": "banking77_split:dev",
        "dataset_sha256": "hash",
        "option_set_version": "labels-test",
    }
    run = [header] + [
        {"type": "item", "row": row, "request_id": key} for row, key in enumerate(ids)
    ]
    trace = {
        "router": "jev",
        "mocked": False,
        "format_check": "passed",
        "model": "qwen3-1.7b",
        "settings_version": "settings-test",
        "prompt_version": "prompt-test",
    }
    requests = [
        {"id": key, "intent": "card_arrival", "trace": trace.copy()} for key in ids
    ]
    requests[3]["trace"]["escalated"] = True
    assessments = [
        {
            "question": "intent",
            "request_id": key,
            "call_id": str(uuid4()),
            "finished_at": "2026-11-30T12:00:00Z",
            "mocked": False,
            "status": "ok",
            "option_set_version": "labels-test",
            "jev_model": "jev",
            "input_tokens": 1,
            "output_tokens": 1,
            "choice": choice,
            "confidence": 1,
            "probabilities": {choice: 1},
        }
        for key, choice in zip(
            ids[:2], ["card_arrival", "lost_or_stolen_card"], strict=True
        )
    ]
    result = baseline.summarize(run, requests, assessments, "hash")
    assert result["pooled"] == {
        "agree": 1,
        "disagree": 1,
        "no_signal": 1,
        "coverage": pytest.approx(2 / 3),
        "disagreement_rate": 0.5,
    }
    assert result["excluded"] == {"fallback_escalation_or_invalid_reply": 1}
    with pytest.raises(ValueError, match="pinned"):
        baseline.summarize(run, requests, assessments, "other")
    requests[1]["trace"]["prompt_version"] = "prompt-changed"
    with pytest.raises(ValueError, match="exactly one gateway version"):
        baseline.summarize(run, requests, assessments, "hash")
