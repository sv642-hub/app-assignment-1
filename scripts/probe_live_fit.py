"""Fit the probe for the live scoring server, and export it for the gateway.

The live scoring server (`compose.gpu.yml`, `vllm-probe`) runs Qwen3-1.7B in
vLLM's pooling mode and returns the hidden state at the last token it reads.
vLLM's pooling path returns a layer's output after the model's final RMSNorm,
not the raw layer output the offline probe was trained on. This script:

1. `normalize`: applies the final norm (`model.norm.weight`, `rms_norm_eps`
   from the pinned checkpoint) to every activation in a `probe_gate.py
   extract` file, so `probe_gate.py gate` fits and judges the probe on what
   the server returns;
2. `export`: writes the fitted probe, its gate result and an escalation
   threshold chosen on dev to `config/probe.json`, which the gateway reads.

Runs on the GPU host, CPU only (no model is loaded, only the norm's weights):

    uv run --extra probe python scripts/probe_live_fit.py normalize \\
        data/cache/probe/train.npz data/cache/probe/train-norm.npz
    uv run --extra probe python scripts/probe_live_fit.py normalize \\
        data/cache/probe/dev.npz data/cache/probe/dev-norm.npz
    uv run python scripts/probe_gate.py gate data/cache/probe/train-norm.npz \\
        data/cache/probe/dev-norm.npz --layers 16 \\
        --probe-out data/cache/probe/probe-norm-16.npz \\
        --out eval/probe-gate-norm-16.json
    uv run python scripts/probe_live_fit.py export \\
        data/cache/probe/probe-norm-16.npz data/cache/probe/dev-norm.npz \\
        eval/probe-gate-norm-16.json --out config/probe.json

The files hold numbers only.
"""

import argparse
import importlib
import json
import math
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np

from app_assignment_1.probe_modellens import DEFAULT_MODEL, DEFAULT_REVISION

# The share of the small model's replies the probe escalates to the large one,
# chosen on dev in #185: 30% matched the large model answering everything.
ESCALATION_SHARE = 0.3
# Which saved arrays hold activations (`position_layer`).
POSITIONS = ("label_", "prompt_", "last_")


def final_norm_weights(model: str, revision: str) -> tuple[np.ndarray, float]:
    """The final RMSNorm's weight and epsilon from the pinned checkpoint,
    read from the local Hugging Face cache (no model is loaded)."""
    hub = importlib.import_module("huggingface_hub")
    safe_open = importlib.import_module("safetensors").safe_open
    config = json.loads(
        Path(hub.hf_hub_download(model, "config.json", revision=revision)).read_text()
    )
    index_name = "model.safetensors.index.json"
    try:
        index = json.loads(
            Path(hub.hf_hub_download(model, index_name, revision=revision)).read_text()
        )
        shard = index["weight_map"]["model.norm.weight"]
    except Exception:  # noqa: BLE001 - a single-file checkpoint has no index
        shard = "model.safetensors"
    path = hub.hf_hub_download(model, shard, revision=revision)
    with safe_open(path, framework="pt") as weights:
        tensor = weights.get_tensor("model.norm.weight")
    return tensor.float().numpy().astype(np.float64), float(config["rms_norm_eps"])


def rms_norm(vectors: np.ndarray, weight: np.ndarray, eps: float) -> np.ndarray:
    """Qwen3's RMSNorm over the last axis, in float64. Rows that are all NaN
    (no vector there) stay NaN."""
    x = vectors.astype(np.float64)
    scale = 1.0 / np.sqrt(np.mean(x * x, axis=-1, keepdims=True) + eps)
    return np.asarray(x * scale * weight)


def normalize(args: argparse.Namespace, weights: Any = None) -> int:
    """Write a copy of an extract file with the final norm applied to every
    activation array. `weights` (weight, eps) is for tests."""
    weight, eps = weights or final_norm_weights(DEFAULT_MODEL, DEFAULT_REVISION)
    with np.load(args.source) as data:
        arrays = {key: data[key] for key in data.files}
    meta = json.loads(str(arrays.pop("meta")))
    changed = []
    for key in list(arrays):
        if key.startswith(POSITIONS):
            # float32: a normalized value is small, but keep the precision.
            arrays[key] = rms_norm(arrays[key], weight, eps).astype(np.float32)
            changed.append(key)
    meta |= {"final_norm": {"eps": eps, "model": f"{DEFAULT_MODEL}@{DEFAULT_REVISION}"}}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(args.out, meta=np.array(json.dumps(meta)), **arrays)
    print(f"{args.out}: final norm applied to {len(changed)} arrays")
    return 0


def sigmoid(value: float) -> float:
    """The logistic function, safe for large values."""
    if value >= 0:
        return 1.0 / (1.0 + math.exp(-value))
    z = math.exp(value)
    return z / (1.0 + z)


def export(args: argparse.Namespace) -> int:
    """Write config/probe.json: weights, bias, the escalation threshold and
    the gate result it was fitted with."""
    with np.load(args.probe) as data:
        weights = data["weights"].astype(np.float64)
        bias = float(data["bias"])
        probe_meta = json.loads(str(data["meta"]))
    gate = json.loads(args.gate.read_text())
    primary = gate["primary"]
    layer = int(probe_meta["layer"])
    with np.load(args.dev) as data:
        vectors = data[f"label_{layer}"].astype(np.float64)
        dev_meta = json.loads(str(data["meta"]))
    if "final_norm" not in dev_meta:
        raise SystemExit(f"{args.dev} was not normalized; run normalize first")
    keep = np.isfinite(vectors).all(axis=1)
    scores = vectors[keep] @ weights + bias
    # Escalate the lowest-scored share: the threshold is that quantile.
    threshold_logit = float(np.quantile(scores, ESCALATION_SHARE))
    report = primary["report"]
    out = {
        "model": f"{DEFAULT_MODEL}@{DEFAULT_REVISION}",
        "served_model": "qwen3-1.7b",
        "layer": layer,
        "representation": f"final RMSNorm of model.layers.{layer}'s output at "
        "the intent label's last token",
        "hidden_size": int(weights.shape[0]),
        "bias": bias,
        "weights": [float(w) for w in weights],
        "score": "probability the small model's intent is right: "
        "sigmoid(weights . vector + bias)",
        "escalation_threshold": sigmoid(threshold_logit),
        "escalation_share_on_dev": ESCALATION_SHARE,
        "gate": {
            "passed": report["passed"],
            "dev_auroc": report["probe_auroc"],
            "dev_auroc_interval": [
                report["probe_auroc_low"],
                report["probe_auroc_high"],
            ],
            "token_confidence_auroc": report["token_auroc"],
            "train_cv_auroc": primary["choice"]["cv_auroc"],
            "l2": probe_meta["l2"],
            "dev_replies": int(keep.sum()),
        },
    }
    args.out.write_text(json.dumps(out, indent=1) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in out.items() if k != "weights"}, indent=2))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Parse the command line and run `normalize` or `export`."""
    parser = argparse.ArgumentParser(description="Fit and export the live probe.")
    sub = parser.add_subparsers(dest="command", required=True)
    n = sub.add_parser("normalize", help="apply the final norm to an extract file")
    n.add_argument("source", type=Path)
    n.add_argument("out", type=Path)
    e = sub.add_parser("export", help="write config/probe.json")
    e.add_argument("probe", type=Path, help="probe_gate.py gate --probe-out file")
    e.add_argument("dev", type=Path, help="the normalized dev extract file")
    e.add_argument("gate", type=Path, help="probe_gate.py gate --out file")
    e.add_argument("--out", type=Path, default=Path("config/probe.json"))
    args = parser.parse_args(argv)
    return normalize(args) if args.command == "normalize" else export(args)


if __name__ == "__main__":
    raise SystemExit(main())
