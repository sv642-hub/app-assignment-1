"""Run the linear probe's gate on real Qwen3-1.7B activations.

Two steps, both on the GPU host with the probe extra (`uv sync --extra
probe`); see docs/PROBE.md, "Running the gate".

    # 1. Activations for each completions file from `run_eval.py --save-completion`
    uv run python scripts/probe_gate.py extract eval/train-small-completions.jsonl \\
        --device cuda --out data/cache/probe/train.npz
    uv run python scripts/probe_gate.py extract eval/dev-small-completions.jsonl \\
        --device cuda --out data/cache/probe/dev.npz

    # 2. Choose the layer on train by cross-validation, then judge on dev once
    uv run python scripts/probe_gate.py gate data/cache/probe/train.npz \\
        data/cache/probe/dev.npz --large eval/dev-large.jsonl \\
        --probe-out data/cache/probe/probe.npz --out eval/probe-gate.json

`extract` reads each message from the split CSV and the reply exactly as vLLM
generated it, runs the model once per reply, and saves several layers at three
positions: the intent label's last token (`label`, the primary position), the
reply's last token (`last`) and the last token before the reply (`prompt`).
From the same pass it saves the token confidence candidates, computed from
the model's own logits. It also checks that re-encoding each reply gives the
tokens vLLM generated. The `.npz` holds activations, rows, labels, predicted
label numbers and confidences, but no text.

`gate` drops replies without an intent value and repeated prompts, picks the
layer and penalty on train only (`probe_fit.choose_layer`), then calls
`probe.run_gate` once on dev. That primary gate decides; it compares with the
token confidence the gateway uses. The output also has the same gate without
replies the model called `unknown`, and controls that do not change the pass
rule: the probe at the `prompt` position (what the model knew before it
answered), the strongest token confidence candidate on train, the predicted
intent's accuracy prior, AUROC within each predicted intent, the escalation
curve, and, with `--large`, what escalating to Qwen3-4B would do.
"""

import argparse
import json
import math
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from pydantic import ValidationError

from app_assignment_1.config import get_settings
from app_assignment_1.evaluation import Message, parse_labelled_csv, sha256
from app_assignment_1.labels import UNKNOWN, load_labels
from app_assignment_1.probe import (
    GateReport,
    GateRunInfo,
    LinearProbe,
    ProbeExample,
    auroc,
    normalize_prompt,
    run_gate,
)
from app_assignment_1.probe_fit import choose_layer, fit_probe, logits
from app_assignment_1.probe_modellens import (
    CONFIDENCES,
    DEFAULT_MODEL,
    DEFAULT_REVISION,
    POSITIONS,
    gateway_system_prompt,
)
from app_assignment_1.schemas import ChatRequest

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CSV = ROOT / "data" / "banking77_split.csv"
# Qwen3-1.7B has layers 0-27. Every few layers, plus the last, keeps the files
# small; fixed before any real run.
DEFAULT_LAYERS = (4, 8, 12, 14, 16, 18, 20, 22, 24, 27)
END_OF_TURN = "<|im_end|>"
# The token confidence each saved array holds. `confidence` is the score the
# gateway uses, from the run; the others come from `extract`.
CONFIDENCE_METHODS = {
    "confidence": "joint probability of the intent label's tokens, raw vLLM "
    "logprobs (confidence.py)",
    "conf_label_joint": "joint probability of the intent label's tokens, raw, "
    "from the model's logits",
    "conf_label_mean": "mean log probability of the intent label's tokens, "
    "exponentiated, from the model's logits",
    "conf_label_min": "lowest probability among the intent label's tokens, from "
    "the model's logits",
    "conf_reply_mean": "mean log probability of every reply token, "
    "exponentiated, from the model's logits",
}
# vLLM reports only the served name, not the weights' revision; the revision
# is pinned in compose.gpu.yml and assumed, not checked.
SERVED_REVISION = (
    f"not checked: vLLM reports only the served name; {DEFAULT_REVISION} is "
    "the revision compose.gpu.yml pins"
)
# The share of replies escalated, for the escalation curve.
ESCALATION_RATES = (0.05, 0.1, 0.2, 0.3, 0.5)


def read_completions(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """A `run_eval.py --save-completion` file: its header and its items.

    A rerun row replaces the earlier one, as in `run_eval.read_results`.
    """
    header, items = read_run(path)
    if not header.get("completions"):
        raise SystemExit(f"{path} was run without --save-completion")
    if header.get("target") != "small" or header.get("mocked"):
        raise SystemExit(f"{path} is not a real small-model run")
    return header, items


def read_run(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Any `run_eval.py run` file: its header and its items, by row."""
    header: dict[str, Any] | None = None
    items: dict[int, dict[str, Any]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        if record["type"] == "run":
            header = header or record
        else:
            items[record["row"]] = record
    if header is None:
        raise SystemExit(f"{path} has no run header")
    return header, [items[row] for row in sorted(items)]


def small_model_name() -> str:
    """The small model's served name, the first entry in the backends config."""
    backends = json.loads(get_settings().backends_path.read_text(encoding="utf-8"))
    return str(backends[0]["name"])


def check_prompt(path: Path, header: dict[str, Any]) -> dict[str, Any]:
    """Refuse a run whose system prompt differs from the one `extract` would
    rebuild from this checkout, since the activations would then come from a
    prompt vLLM never saw. Uses the run's prompt hash when it has one, else
    its labels' option set version (which leaves the policy cards unchecked).
    Returns what was checked, for the meta."""
    prompt_sha = sha256(gateway_system_prompt().encode())
    labels_version = load_labels(get_settings().labels_path).option_set_version
    fix = "check out the run's commit before extracting"
    if header.get("system_prompt_sha256"):
        if header["system_prompt_sha256"] != prompt_sha:
            raise SystemExit(f"{path} used a different system prompt; {fix}")
        checked = "system_prompt_sha256"
    elif header.get("option_set_version"):
        if header["option_set_version"] != labels_version:
            raise SystemExit(f"{path} used a different label set; {fix}")
        checked = "option_set_version (labels only; policy cards not checked)"
    else:
        raise SystemExit(f"{path} records no prompt hash or option set version")
    return {
        "system_prompt_sha256": prompt_sha,
        "option_set_version": labels_version,
        "prompt_check": checked,
    }


def load_messages(csv_path: Path, header: dict[str, Any]) -> dict[int, Message]:
    """The split's messages by row, after checking the CSV is the one the run
    used (same SHA-256) and finding the split from the run's dataset name."""
    body = csv_path.read_bytes()
    if sha256(body) != header["dataset_sha256"]:
        raise SystemExit(f"{csv_path} is not the file the run used")
    name = str(header["dataset"])
    if ":" not in name:
        raise SystemExit(f"{name} is not a split of {csv_path.name}")
    split = name.rsplit(":", 1)[1]
    labels = load_labels(get_settings().labels_path)
    return {m.row: m for m in parse_labelled_csv(body, labels, split)}


def label_numbers() -> dict[str, int]:
    """Each label's place in config/labels.json, to save predictions as numbers."""
    labels = load_labels(get_settings().labels_path)
    return {item.label: index for index, item in enumerate(labels.items)}


def prompt_of(message: Message) -> str:
    """The message as the run sent it: the gateway's input check strips it."""
    return ChatRequest(message=message.text).message


def usable(item: dict[str, Any]) -> bool:
    """A reply the probe can use: no error, a completion and a confidence."""
    return (
        item.get("error") is None
        and bool(item.get("completion"))
        and item.get("confidence") is not None
    )


def extract(args: argparse.Namespace, extractor: Any = None) -> int:
    """Save activations for one completions file. `extractor` is for tests."""
    header, items = read_completions(args.completions)
    messages = load_messages(args.dataset_csv, header)
    prompt = check_prompt(args.completions, header)
    items = [item for item in items if usable(item)]
    if args.limit:
        items = items[: args.limit]
    if not items:
        raise SystemExit(f"{args.completions} has no usable replies")
    layers = tuple(args.layers)
    if extractor is None:
        from app_assignment_1.probe_modellens import ModelLensExtractor

        extractor = ModelLensExtractor.from_pretrained(
            layer=layers[0], device=args.device
        )
    arrays: dict[str, Any] = {
        f"conf_{name}": np.full(len(items), np.nan) for name in CONFIDENCES
    }
    token_mismatches = 0
    label_missing = 0
    start = time.monotonic()
    for index, item in enumerate(items):
        reply = item["completion"]
        reading = extractor.read(prompt_of(messages[item["row"]]), reply, layers)
        for (position, layer), vector in reading.vectors.items():
            key = f"{position}_{layer}"
            if key not in arrays:
                arrays[key] = np.full((len(items), len(vector)), np.nan, np.float16)
            arrays[key][index] = vector
        for name, value in reading.confidences.items():
            arrays[f"conf_{name}"][index] = value
        if ("label", layers[0]) not in reading.vectors:
            label_missing += 1
        generated = list(item.get("completion_tokens") or [])
        if generated[-1:] == [END_OF_TURN]:
            generated = generated[:-1]
        if extractor.reply_token_texts(reply) != generated:
            token_mismatches += 1
        if (index + 1) % 200 == 0 or index + 1 == len(items):
            rate = (index + 1) / max(time.monotonic() - start, 1e-9)
            print(f"  {index + 1}/{len(items)}  {rate:.1f}/s", file=sys.stderr)
    meta = {
        "completions": args.completions.name,
        "dataset": header["dataset"],
        "dataset_sha256": header["dataset_sha256"],
        "run_git_commit": header.get("git_commit"),
        "model": f"{DEFAULT_MODEL}@{DEFAULT_REVISION}",
        "served_model": header.get("model"),
        "served_revision": SERVED_REVISION,
        **prompt,
        "layers": list(layers),
        "positions": list(POSITIONS),
        "confidences": list(CONFIDENCES),
        "items": len(items),
        "label_missing": label_missing,
        "token_mismatches": token_mismatches,
    }
    numbers = label_numbers()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(
        args.out,
        meta=np.array(json.dumps(meta)),
        row=np.array([item["row"] for item in items]),
        correct=np.array([item["predicted"] == item["gold"] for item in items]),
        predicted_unknown=np.array([item["predicted"] == UNKNOWN for item in items]),
        predicted=np.array([numbers.get(item["predicted"], -1) for item in items]),
        confidence=np.array([float(item["confidence"]) for item in items]),
        **arrays,
    )
    print(json.dumps(meta, indent=2))
    if token_mismatches:
        print(
            f"warning: {token_mismatches} of {len(items)} replies re-encode to "
            "different tokens than vLLM generated (docs/PROBE.md)",
            file=sys.stderr,
        )
    return 0


class CachedExtractor:
    """Looks up a saved activation vector by prompt; real, so not mocked."""

    mocked = False

    def __init__(self, vectors: dict[str, list[float]]):
        """`vectors` maps each normalized prompt to its saved vector."""
        self.vectors = vectors

    def extract(self, prompt: str, reply: str) -> list[float]:
        """Return the saved vector for this prompt."""
        return self.vectors[normalize_prompt(prompt)]


def load_set(path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """A saved `.npz` from `extract`: its meta and its arrays."""
    with np.load(path) as data:
        arrays = {key: data[key] for key in data.files if key != "meta"}
        meta = json.loads(str(data["meta"]))
    return meta, arrays


def build_set(
    arrays: dict[str, Any],
    messages: dict[int, Message],
    key: str,
    exclude: set[str] | frozenset[str] = frozenset(),
    skip_unknown: bool = False,
    confidence: str = "confidence",
) -> tuple[list[ProbeExample], list[list[float]], list[int], dict[str, int]]:
    """Examples, their vectors and their indices in `arrays`, for one
    position and layer, scored with the `confidence` array.

    Drops rows with no vector there (no intent value in the reply, saved as
    all NaN), rows whose vector has an infinite or partly missing value (a
    float16 overflow, counted apart as `non_finite`), rows with no score in
    `confidence`, prompts in `exclude`, and later copies of a repeated
    prompt; counts each.
    """
    examples: list[ProbeExample] = []
    vectors: list[list[float]] = []
    indices: list[int] = []
    seen: set[str] = set()
    dropped = {
        "no_label": 0,
        "non_finite": 0,
        "no_confidence": 0,
        "in_other_set": 0,
        "repeated": 0,
        "unknown": 0,
    }
    for index, row in enumerate(arrays["row"]):
        if skip_unknown and arrays["predicted_unknown"][index]:
            dropped["unknown"] += 1
            continue
        vector = arrays[key][index].astype(np.float64)
        if np.isnan(vector).all():
            dropped["no_label"] += 1
            continue
        if not np.isfinite(vector).all():
            dropped["non_finite"] += 1
            continue
        score = float(arrays[confidence][index])
        if not math.isfinite(score):
            dropped["no_confidence"] += 1
            continue
        prompt = prompt_of(messages[int(row)])
        normal = normalize_prompt(prompt)
        if normal in exclude:
            dropped["in_other_set"] += 1
            continue
        if normal in seen:
            dropped["repeated"] += 1
            continue
        seen.add(normal)
        examples.append(
            ProbeExample(
                prompt=prompt,
                reply="",
                correct=bool(arrays["correct"][index]),
                token_confidence=score,
            )
        )
        vectors.append(vector.tolist())
        indices.append(index)
    return examples, vectors, indices, dropped


def saved_layers(
    arrays: dict[str, Any], position: str, wanted: Sequence[int] | None
) -> list[int]:
    """The layers saved at `position`, limited to `wanted` if given."""
    layers = sorted(
        int(key.split("_", 1)[1]) for key in arrays if key.startswith(f"{position}_")
    )
    return [layer for layer in layers if not wanted or layer in wanted]


@dataclass
class Sets:
    """Both splits' arrays and messages, and the run's settings."""

    train: dict[str, Any]
    dev: dict[str, Any]
    train_messages: dict[int, Message]
    dev_messages: dict[int, Message]
    args: argparse.Namespace
    run_info: dict[str, Any]


@dataclass
class Fitted:
    """The probe one gate trained, and its scores on the dev rows it used."""

    probe: LinearProbe
    layer: int
    l2: float
    dev_indices: list[int]
    dev_logits: list[float]
    dev_confidence: list[float]
    dev_correct: list[bool]


def gate_once(
    sets: Sets,
    position: str,
    skip_unknown: bool = False,
    confidence: str = "confidence",
) -> tuple[dict[str, Any], Fitted]:
    """Choose the layer on train, then run the gate once on dev."""
    args = sets.args
    layers = saved_layers(sets.train, position, args.layers)
    missing = set(layers) - set(saved_layers(sets.dev, position, args.layers))
    if not layers or missing:
        raise SystemExit(f"{position} activations are missing for some layers")
    # Which dev rows are used does not depend on the layer: a reply without
    # an intent value has no `label` vector at any layer.
    dev, _, _, _ = build_set(
        sets.dev,
        sets.dev_messages,
        f"{position}_{layers[0]}",
        skip_unknown=skip_unknown,
        confidence=confidence,
    )
    dev_prompts = {normalize_prompt(e.prompt) for e in dev}
    by_layer = {}
    train: list[ProbeExample] = []
    train_dropped: dict[str, int] = {}
    for layer in layers:
        train, vectors, _, train_dropped = build_set(
            sets.train,
            sets.train_messages,
            f"{position}_{layer}",
            exclude=dev_prompts,
            skip_unknown=skip_unknown,
            confidence=confidence,
        )
        by_layer[layer] = np.asarray(vectors)
    labels = [e.correct for e in train]
    choice = choose_layer(by_layer, labels, folds=args.folds, steps=args.steps)
    dev, dev_vectors, dev_indices, dev_dropped = build_set(
        sets.dev,
        sets.dev_messages,
        f"{position}_{choice.layer}",
        skip_unknown=skip_unknown,
        confidence=confidence,
    )
    lookup = {
        normalize_prompt(e.prompt): v for e, v in zip(dev, dev_vectors, strict=True)
    }
    lookup |= {
        normalize_prompt(e.prompt): v.tolist()
        for e, v in zip(train, by_layer[choice.layer], strict=True)
    }
    fitted: list[LinearProbe] = []

    def trainer(features: list[list[float]], correct: list[bool]) -> LinearProbe:
        """Fit with the chosen penalty, and keep the probe."""
        probe = fit_probe(features, correct, l2=choice.l2, steps=args.steps)
        fitted.append(probe)
        return probe

    run_info = sets.run_info | {
        "pooling": f"{position} token",
        "token_confidence_method": CONFIDENCE_METHODS[confidence],
    }
    report: GateReport = run_gate(
        train,
        dev,
        CachedExtractor(lookup),
        GateRunInfo(layer=choice.layer, **run_info),
        trainer=trainer,
    )
    summary = {
        "report": report.model_dump(),
        "choice": {
            "layer": choice.layer,
            "l2": choice.l2,
            "cv_auroc": choice.auroc,
            "table": choice.table,
        },
        "train": {
            "examples": len(train),
            "correct": sum(labels),
            "dropped": train_dropped,
        },
        "dev": {
            "examples": len(dev),
            "correct": sum(e.correct for e in dev),
            "dropped": dev_dropped,
        },
    }
    result = Fitted(
        probe=fitted[0],
        layer=choice.layer,
        l2=choice.l2,
        dev_indices=dev_indices,
        dev_logits=logits(fitted[0], np.asarray(dev_vectors)),
        dev_confidence=[e.token_confidence for e in dev],
        dev_correct=[e.correct for e in dev],
    )
    return summary, result


def attempt(run: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """Run one control; if it cannot run (too few of a class, say), record why."""
    try:
        return run()
    except ValueError as error:
        return {"error": str(error)}


def candidate_aurocs(arrays: dict[str, Any]) -> dict[str, float]:
    """AUROC of each saved token confidence on the rows that have it."""
    scores = {}
    for key in CONFIDENCE_METHODS:
        if key not in arrays:
            continue
        values = np.asarray(arrays[key], dtype=np.float64)
        keep = np.isfinite(values)
        labels = [bool(v) for v in arrays["correct"][keep]]
        if 0 < sum(labels) < len(labels):
            scores[key] = auroc(values[keep].tolist(), labels)
    return scores


def agreement(arrays: dict[str, Any]) -> dict[str, Any] | None:
    """How close the model's own joint label probability is to vLLM's, which
    the gateway uses. Far apart would mean the two engines read differently."""
    if "conf_label_joint" not in arrays:
        return None
    ours = np.asarray(arrays["conf_label_joint"], dtype=np.float64)
    vllm = np.asarray(arrays["confidence"], dtype=np.float64)
    keep = np.isfinite(ours) & np.isfinite(vllm)
    gap = np.abs(ours[keep] - vllm[keep])
    if not len(gap):
        return None
    return {
        "rows": int(keep.sum()),
        "median_gap": float(np.median(gap)),
        "p95_gap": float(np.quantile(gap, 0.95)),
        "within_0.05": float(np.mean(gap <= 0.05)),
    }


def prior_and_within(
    train: dict[str, Any], dev: dict[str, Any], fitted: Fitted
) -> dict[str, Any] | None:
    """The predicted intent's accuracy on train as a score, and AUROC within
    each predicted intent (weighted by size) for the probe and token
    confidence, on the dev rows the gate used."""
    if "predicted" not in train or "predicted" not in dev:
        return None
    totals: dict[int, list[int]] = {}
    for label, right in zip(train["predicted"], train["correct"], strict=True):
        count = totals.setdefault(int(label), [0, 0])
        count[0] += int(right)
        count[1] += 1
    base = float(np.mean(train["correct"]))
    predicted = [int(dev["predicted"][i]) for i in fitted.dev_indices]
    prior = [totals[p][0] / totals[p][1] if p in totals else base for p in predicted]
    groups: dict[int, list[int]] = {}
    for position, label in enumerate(predicted):
        groups.setdefault(label, []).append(position)
    weighted = {"probe": 0.0, "token": 0.0}
    rows = 0
    for members in groups.values():
        labels = [fitted.dev_correct[k] for k in members]
        if not 0 < sum(labels) < len(labels):
            continue
        rows += len(members)
        weighted["probe"] += len(members) * auroc(
            [fitted.dev_logits[k] for k in members], labels
        )
        weighted["token"] += len(members) * auroc(
            [fitted.dev_confidence[k] for k in members], labels
        )
    return {
        "prior_auroc": auroc(prior, fitted.dev_correct),
        "within_intent": {
            "rows": rows,
            "probe_auroc": weighted["probe"] / rows if rows else None,
            "token_auroc": weighted["token"] / rows if rows else None,
        },
    }


def lowest(scores: Sequence[float], share: float) -> set[int]:
    """The positions of the lowest-scored `share` of `scores`."""
    count = round(share * len(scores))
    return set(sorted(range(len(scores)), key=lambda k: scores[k])[:count])


def escalation_curve(fitted: Fitted) -> list[dict[str, float]]:
    """At each escalation rate, the share of wrong replies each score sends
    to the large model (escalating the lowest-scored replies)."""
    wrong = [k for k, right in enumerate(fitted.dev_correct) if not right]
    curve = []
    for rate in ESCALATION_RATES:
        row = {"rate": rate}
        for name, scores in (
            ("probe", fitted.dev_logits),
            ("token", fitted.dev_confidence),
        ):
            sent = lowest(scores, rate)
            row[f"{name}_wrong_caught"] = (
                sum(k in sent for k in wrong) / len(wrong) if wrong else 0.0
            )
        curve.append(row)
    return curve


def routing(
    path: Path, dev: dict[str, Any], dev_meta: dict[str, Any], fitted: Fitted
) -> dict[str, Any]:
    """What escalating to Qwen3-4B would do on the dev rows the gate used:
    accuracy when the lowest-scored replies get the large model's answer
    instead. A failed large call counts as wrong."""
    header, items = read_run(path)
    if header.get("target") != "large" or header.get("mocked"):
        raise SystemExit(f"{path} is not a real large-model run")
    if (header.get("dataset"), header.get("dataset_sha256")) != (
        dev_meta["dataset"],
        dev_meta["dataset_sha256"],
    ):
        raise SystemExit(f"{path} is not a run of the same dev split")
    large = {
        item["row"]: item.get("error") is None and item["predicted"] == item["gold"]
        for item in items
    }
    rows = [int(dev["row"][i]) for i in fitted.dev_indices]
    big = [large.get(row, False) for row in rows]
    small = fitted.dev_correct
    count = len(rows)
    pairs = list(zip(small, big, strict=True))
    result: dict[str, Any] = {
        "rows": count,
        "missing_in_large_run": sum(row not in large for row in rows),
        "small_accuracy": sum(small) / count,
        "large_accuracy": sum(big) / count,
        "best_possible": sum(s or b for s, b in pairs) / count,
        "escalation_helps": sum(not s and b for s, b in pairs),
        "escalation_hurts": sum(s and not b for s, b in pairs),
        "curve": [],
    }
    for rate in ESCALATION_RATES:
        row: dict[str, float] = {"rate": rate}
        for name, scores in (
            ("probe", fitted.dev_logits),
            ("token", fitted.dev_confidence),
        ):
            sent = lowest(scores, rate)
            right = sum(big[k] if k in sent else small[k] for k in range(count))
            row[f"{name}_accuracy"] = right / count
        result["curve"].append(row)
    return result


def save_probe(path: Path, fitted: Fitted, meta: dict[str, Any]) -> None:
    """Write the primary probe's weights, so it can be used without refitting.
    It takes the raw `label` vector at its layer; higher logits mean more
    likely correct."""
    path.parent.mkdir(parents=True, exist_ok=True)
    np.savez(
        path,
        weights=np.asarray(fitted.probe.weights),
        bias=np.asarray(fitted.probe.bias),
        meta=np.array(
            json.dumps(
                {
                    "model": meta["model"],
                    "position": "label",
                    "layer": fitted.layer,
                    "l2": fitted.l2,
                    "score": "logit; higher means more likely correct",
                }
            )
        ),
    )


def gate(args: argparse.Namespace) -> int:
    """Choose the layer on train, run the gate on dev, add the controls,
    and write the result."""
    train_meta, train_arrays = load_set(args.train)
    dev_meta, dev_arrays = load_set(args.dev)
    if train_meta["dataset_sha256"] != dev_meta["dataset_sha256"]:
        raise SystemExit("train and dev come from different split files")
    if train_meta["dataset"] == dev_meta["dataset"]:
        raise SystemExit("train and dev are the same split")
    if not str(train_meta["dataset"]).endswith(":train"):
        raise SystemExit(f"the first file must be train, not {train_meta['dataset']}")
    if not str(dev_meta["dataset"]).endswith(":dev"):
        raise SystemExit(f"the second file must be dev, not {dev_meta['dataset']}")
    if train_meta["model"] != dev_meta["model"]:
        raise SystemExit("train and dev were read from different models")
    expected = small_model_name()
    served = (train_meta.get("served_model"), dev_meta.get("served_model"))
    if served != (expected, expected):
        raise SystemExit(
            f"train and dev must both be replies from {expected}; "
            f"they are from {served[0]} and {served[1]}"
        )
    for key in ("system_prompt_sha256", "option_set_version"):
        if train_meta.get(key) != dev_meta.get(key):
            raise SystemExit(f"train and dev differ in {key}")
    sets = Sets(
        train=train_arrays,
        dev=dev_arrays,
        train_messages=load_messages(args.dataset_csv, train_meta),
        dev_messages=load_messages(args.dataset_csv, dev_meta),
        args=args,
        run_info={
            "model": train_meta["model"],
            "dataset_version": f"{train_meta['dataset']}+{dev_meta['dataset']} "
            f"sha256:{train_meta['dataset_sha256'][:12]}",
        },
    )
    primary, fitted = gate_once(sets, "label")
    controls: dict[str, Any] = {}
    if saved_layers(train_arrays, "prompt", args.layers):
        controls["prompt_position"] = attempt(lambda: gate_once(sets, "prompt")[0])
    aurocs = candidate_aurocs(train_arrays)
    strongest = max(aurocs, key=lambda key: aurocs[key])
    token: dict[str, Any] = {
        "train_auroc": aurocs,
        "strongest_on_train": strongest,
        "vllm_agreement": agreement(dev_arrays),
    }
    if strongest != "confidence":
        token["gate"] = attempt(
            lambda: gate_once(sets, "label", confidence=strongest)[0]
        )
    controls["token_confidence"] = token
    prior = prior_and_within(train_arrays, dev_arrays, fitted)
    if prior is not None:
        controls |= prior
    controls["escalation_curve"] = escalation_curve(fitted)
    if args.large:
        controls["routing"] = routing(args.large, dev_arrays, dev_meta, fitted)
    result = {
        "primary": primary,
        "without_unknown": attempt(
            lambda: gate_once(sets, "label", skip_unknown=True)[0]
        ),
        "controls": controls,
        "served_revision": SERVED_REVISION,
        "extract": {"train": train_meta, "dev": dev_meta},
    }
    if args.probe_out:
        save_probe(args.probe_out, fitted, train_meta)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print_summary(result)
    return 0


def report_line(name: str, part: dict[str, Any]) -> str:
    """One line for a gate result, or why it did not run."""
    if "error" in part:
        return f"{name}: not run: {part['error']}"
    report = part["report"]
    return (
        f"{name}: layer {part['choice']['layer']} "
        f"(cv AUROC {part['choice']['cv_auroc']:.3f})"
        f"  probe AUROC {report['probe_auroc']:.3f}"
        f" [{report['probe_auroc_low']:.3f}, {report['probe_auroc_high']:.3f}]"
        f"  token AUROC {report['token_auroc']:.3f}"
        f"  difference [{report['difference_low']:.3f}, "
        f"{report['difference_high']:.3f}]"
        f"  passed {report['passed']}"
    )


def print_summary(result: dict[str, Any]) -> None:
    """Print the gate results and the controls in short."""
    print(report_line("primary", result["primary"]))
    print(report_line("without_unknown", result["without_unknown"]))
    controls = result["controls"]
    if "prompt_position" in controls:
        print(report_line("prompt position", controls["prompt_position"]))
    token = controls["token_confidence"]
    aurocs = ", ".join(f"{k} {v:.3f}" for k, v in token["train_auroc"].items())
    print(f"token confidence on train: {aurocs}")
    print(f"  strongest on train: {token['strongest_on_train']}")
    if "gate" in token:
        print(report_line("against the strongest", token["gate"]))
    if "prior_auroc" in controls:
        within = controls["within_intent"]
        line = f"intent prior AUROC {controls['prior_auroc']:.3f}; within intent: "
        if within["rows"]:
            line += (
                f"({within['rows']} rows) probe {within['probe_auroc']:.3f}, "
                f"token {within['token_auroc']:.3f}"
            )
        else:
            line += "no predicted intent has both right and wrong replies"
        print(line)
    for row in controls["escalation_curve"]:
        print(
            f"escalate {row['rate']:.0%}: wrong caught, probe "
            f"{row['probe_wrong_caught']:.1%}, token {row['token_wrong_caught']:.1%}"
        )
    if "routing" in controls:
        routed = controls["routing"]
        print(
            f"routing: small {routed['small_accuracy']:.3f}, large "
            f"{routed['large_accuracy']:.3f}, best possible "
            f"{routed['best_possible']:.3f}"
        )
        for row in routed["curve"]:
            print(
                f"  escalate {row['rate']:.0%}: accuracy, probe "
                f"{row['probe_accuracy']:.3f}, token {row['token_accuracy']:.3f}"
            )


def layer_list(text: str) -> list[int]:
    """Parse `4,8,12` into layer numbers."""
    try:
        layers = [int(part) for part in text.split(",") if part.strip()]
    except ValueError:
        raise argparse.ArgumentTypeError("layers are whole numbers") from None
    if not layers or min(layers) < 0:
        raise argparse.ArgumentTypeError("give one or more layers, 0 or more")
    return layers


def main(argv: Sequence[str] | None = None) -> int:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    e = commands.add_parser("extract", help="save activations for one split")
    e.add_argument("completions", type=Path)
    e.add_argument("--dataset-csv", type=Path, default=DEFAULT_CSV)
    e.add_argument("--layers", type=layer_list, default=list(DEFAULT_LAYERS))
    e.add_argument("--device", default="cuda")
    e.add_argument("--limit", type=int, help="only the first N replies (a trial)")
    e.add_argument("--out", type=Path, required=True)
    g = commands.add_parser("gate", help="choose the layer on train, judge on dev")
    g.add_argument("train", type=Path)
    g.add_argument("dev", type=Path)
    g.add_argument("--dataset-csv", type=Path, default=DEFAULT_CSV)
    g.add_argument("--layers", type=layer_list, help="only these saved layers")
    g.add_argument("--folds", type=int, default=5)
    g.add_argument("--steps", type=int, default=500)
    g.add_argument("--large", type=Path, help="a run_eval large-model run of dev")
    g.add_argument("--probe-out", type=Path, help="where to save the probe")
    g.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        return extract(args) if args.command == "extract" else gate(args)
    except ValidationError as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    raise SystemExit(main())
