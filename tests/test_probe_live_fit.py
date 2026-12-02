"""scripts/probe_live_fit.py: the final norm, then the export."""

import argparse
import importlib.util
import json
import sys
from pathlib import Path

import numpy as np
import pytest

from app_assignment_1.probe_live import ProbeWeights

ROOT = Path(__file__).resolve().parents[1]


def load_script():
    spec = importlib.util.spec_from_file_location(
        "probe_live_fit", ROOT / "scripts" / "probe_live_fit.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["probe_live_fit"] = module
    spec.loader.exec_module(module)
    return module


fit = load_script()


def test_rms_norm_matches_the_formula_and_keeps_nan_rows() -> None:
    x = np.array([[3.0, 4.0], [np.nan, np.nan]])
    weight = np.array([1.0, 2.0])
    out = fit.rms_norm(x, weight, 0.0)
    scale = 1 / np.sqrt((9 + 16) / 2)
    assert out[0] == pytest.approx([3 * scale, 8 * scale])
    assert np.isnan(out[1]).all()


def test_normalize_then_export_writes_weights_the_gateway_loads(tmp_path) -> None:
    rng = np.random.default_rng(0)
    hidden = 4
    raw = rng.normal(size=(20, hidden)).astype(np.float32)
    source = tmp_path / "dev.npz"
    np.savez(
        source,
        meta=np.array(json.dumps({"model": "m"})),
        row=np.arange(20),
        label_16=raw,
    )
    normed = tmp_path / "dev-norm.npz"
    weight = np.full(hidden, 2.0)
    args = argparse.Namespace(source=source, out=normed)
    assert fit.normalize(args, weights=(weight, 1e-6)) == 0
    with np.load(normed) as data:
        assert json.loads(str(data["meta"]))["final_norm"]["eps"] == 1e-6
        assert data["row"].tolist() == list(range(20))
        assert data["label_16"] == pytest.approx(
            fit.rms_norm(raw, weight, 1e-6), rel=1e-5
        )
    probe = tmp_path / "probe.npz"
    np.savez(
        probe,
        weights=np.ones(hidden),
        bias=np.array(0.5),
        meta=np.array(json.dumps({"layer": 16, "l2": 0.01})),
    )
    gate = tmp_path / "gate.json"
    report = {
        "passed": True,
        "probe_auroc": 0.98,
        "probe_auroc_low": 0.97,
        "probe_auroc_high": 0.99,
        "token_auroc": 0.68,
    }
    gate.write_text(
        json.dumps({"primary": {"report": report, "choice": {"cv_auroc": 0.97}}})
    )
    out = tmp_path / "probe.json"
    export = argparse.Namespace(probe=probe, dev=normed, gate=gate, out=out)
    assert fit.export(export) == 0
    loaded = ProbeWeights.model_validate_json(out.read_text())
    assert loaded.layer == 16
    assert loaded.bias == 0.5
    with np.load(normed) as data:
        scores = data["label_16"].astype(np.float64) @ np.ones(hidden) + 0.5
    # About 30% of dev scores fall under the threshold.
    below = np.mean([fit.sigmoid(s) < loaded.escalation_threshold for s in scores])
    assert below == pytest.approx(0.3, abs=0.06)


def test_export_refuses_a_dev_file_that_was_not_normalized(tmp_path) -> None:
    dev = tmp_path / "dev.npz"
    np.savez(dev, meta=np.array("{}"), label_16=np.ones((2, 2)))
    probe = tmp_path / "probe.npz"
    np.savez(
        probe,
        weights=np.ones(2),
        bias=np.array(0.0),
        meta=np.array(json.dumps({"layer": 16, "l2": 1})),
    )
    gate = tmp_path / "gate.json"
    gate.write_text(json.dumps({"primary": {"report": {}, "choice": {}}}))
    args = argparse.Namespace(probe=probe, dev=dev, gate=gate, out=tmp_path / "o")
    with pytest.raises(SystemExit, match="normalize"):
        fit.export(args)
