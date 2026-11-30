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
        data/cache/probe/dev.npz --out eval/probe-gate.json

`extract` reads each message from the split CSV and the reply exactly as vLLM
generated it, runs the model once per reply, and saves several layers at two
positions: the intent label's last token (`label`, the primary position) and
the reply's last token (`last`). It also checks that re-encoding each reply
gives the tokens vLLM generated. The `.npz` holds activations, rows, labels
and confidences, but no text.

`gate` drops replies without an intent value and repeated prompts, picks the
layer and penalty on train only (`probe_fit.choose_layer`), then calls
`probe.run_gate` once on dev. It writes the `GateReport`, the same gate
without replies the model called `unknown` (Banking77 has no gold
`unknown`), the cross-validation table and what was dropped.
"""

import argparse
import json
import sys
import time
from collections.abc import Sequence
from functools import partial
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
    ProbeExample,
    normalize_prompt,
    run_gate,
)
from app_assignment_1.probe_fit import choose_layer, fit_probe
from app_assignment_1.probe_modellens import (
    DEFAULT_MODEL,
    DEFAULT_REVISION,
    POSITIONS,
)
from app_assignment_1.schemas import ChatRequest

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CSV = ROOT / "data" / "banking77_split.csv"
# Qwen3-1.7B has layers 0-27. Every few layers, plus the last, keeps the files
# small; fixed before any real run.
DEFAULT_LAYERS = (4, 8, 12, 14, 16, 18, 20, 22, 24, 27)
END_OF_TURN = "<|im_end|>"
TOKEN_CONFIDENCE_METHOD = (
    "joint probability of the intent label's tokens, raw vLLM logprobs (confidence.py)"
)


def read_completions(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """A `run_eval.py --save-completion` file: its header and its items.

    A rerun row replaces the earlier one, as in `run_eval.read_results`.
    """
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
    if not header.get("completions"):
        raise SystemExit(f"{path} was run without --save-completion")
    if header.get("target") != "small" or header.get("mocked"):
        raise SystemExit(f"{path} is not a real small-model run")
    return header, [items[row] for row in sorted(items)]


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
    arrays: dict[str, Any] = {}
    token_mismatches = 0
    label_missing = 0
    start = time.monotonic()
    for index, item in enumerate(items):
        reply = item["completion"]
        vectors = extractor.extract_positions(
            prompt_of(messages[item["row"]]), reply, layers
        )
        for (position, layer), vector in vectors.items():
            key = f"{position}_{layer}"
            if key not in arrays:
                arrays[key] = np.full((len(items), len(vector)), np.nan, np.float16)
            arrays[key][index] = vector
        if ("label", layers[0]) not in vectors:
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
        "layers": list(layers),
        "positions": list(POSITIONS),
        "items": len(items),
        "label_missing": label_missing,
        "token_mismatches": token_mismatches,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(
        args.out,
        meta=np.array(json.dumps(meta)),
        row=np.array([item["row"] for item in items]),
        correct=np.array([item["predicted"] == item["gold"] for item in items]),
        predicted_unknown=np.array([item["predicted"] == UNKNOWN for item in items]),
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
) -> tuple[list[ProbeExample], list[list[float]], dict[str, int]]:
    """Examples and their vectors for one position and layer.

    Drops rows with no vector there (no intent value in the reply), prompts
    in `exclude`, and later copies of a repeated prompt; counts each.
    """
    examples: list[ProbeExample] = []
    vectors: list[list[float]] = []
    seen: set[str] = set()
    dropped = {"no_label": 0, "in_other_set": 0, "repeated": 0, "unknown": 0}
    for index, row in enumerate(arrays["row"]):
        if skip_unknown and arrays["predicted_unknown"][index]:
            dropped["unknown"] += 1
            continue
        vector = arrays[key][index].astype(np.float64)
        if not np.isfinite(vector).all():
            dropped["no_label"] += 1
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
                token_confidence=float(arrays["confidence"][index]),
            )
        )
        vectors.append(vector.tolist())
    return examples, vectors, dropped


def saved_layers(
    arrays: dict[str, Any], position: str, wanted: Sequence[int] | None
) -> list[int]:
    """The layers saved at `position`, limited to `wanted` if given."""
    layers = sorted(
        int(key.split("_", 1)[1]) for key in arrays if key.startswith(f"{position}_")
    )
    return [layer for layer in layers if not wanted or layer in wanted]


def gate_once(
    train_arrays: dict[str, Any],
    dev_arrays: dict[str, Any],
    train_messages: dict[int, Message],
    dev_messages: dict[int, Message],
    args: argparse.Namespace,
    run_info: dict[str, Any],
    skip_unknown: bool,
) -> dict[str, Any]:
    """Choose the layer on train, then run the gate once on dev."""
    position = args.position
    layers = saved_layers(train_arrays, position, args.layers)
    missing = set(layers) - set(saved_layers(dev_arrays, position, args.layers))
    if not layers or missing:
        raise SystemExit(f"{position} activations are missing for some layers")
    # Which dev rows are used does not depend on the layer: a reply without
    # an intent value has no `label` vector at any layer.
    dev, _, _ = build_set(
        dev_arrays, dev_messages, f"{position}_{layers[0]}", skip_unknown=skip_unknown
    )
    dev_prompts = {normalize_prompt(e.prompt) for e in dev}
    by_layer = {}
    train: list[ProbeExample] = []
    train_dropped: dict[str, int] = {}
    for layer in layers:
        train, vectors, train_dropped = build_set(
            train_arrays,
            train_messages,
            f"{position}_{layer}",
            exclude=dev_prompts,
            skip_unknown=skip_unknown,
        )
        by_layer[layer] = np.asarray(vectors)
    labels = [e.correct for e in train]
    choice = choose_layer(by_layer, labels, folds=args.folds, steps=args.steps)
    dev, dev_vectors, dev_dropped = build_set(
        dev_arrays,
        dev_messages,
        f"{position}_{choice.layer}",
        skip_unknown=skip_unknown,
    )
    lookup = {
        normalize_prompt(e.prompt): v for e, v in zip(dev, dev_vectors, strict=True)
    }
    lookup |= {
        normalize_prompt(e.prompt): v.tolist()
        for e, v in zip(train, by_layer[choice.layer], strict=True)
    }
    report: GateReport = run_gate(
        train,
        dev,
        CachedExtractor(lookup),
        GateRunInfo(layer=choice.layer, **run_info),
        trainer=partial(fit_probe, l2=choice.l2, steps=args.steps),
    )
    return {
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


def gate(args: argparse.Namespace) -> int:
    """Choose the layer on train, run the gate on dev, write the result."""
    train_meta, train_arrays = load_set(args.train)
    dev_meta, dev_arrays = load_set(args.dev)
    if train_meta["dataset_sha256"] != dev_meta["dataset_sha256"]:
        raise SystemExit("train and dev come from different split files")
    if train_meta["dataset"] == dev_meta["dataset"]:
        raise SystemExit("train and dev are the same split")
    if train_meta["model"] != dev_meta["model"]:
        raise SystemExit("train and dev were read from different models")
    train_messages = load_messages(args.dataset_csv, train_meta)
    dev_messages = load_messages(args.dataset_csv, dev_meta)
    run_info = {
        "model": train_meta["model"],
        "pooling": f"{args.position} token",
        "token_confidence_method": TOKEN_CONFIDENCE_METHOD,
        "dataset_version": f"{train_meta['dataset']}+{dev_meta['dataset']} "
        f"sha256:{train_meta['dataset_sha256'][:12]}",
    }
    sets = (train_arrays, dev_arrays, train_messages, dev_messages, args, run_info)
    # The secondary gate can lack a class once `unknown` replies are gone;
    # it then records why, and the primary result still stands.
    try:
        secondary = gate_once(*sets, skip_unknown=True)
    except ValueError as error:
        secondary = {"error": str(error)}
    result = {
        "primary": gate_once(*sets, skip_unknown=False),
        "without_unknown": secondary,
        "extract": {"train": train_meta, "dev": dev_meta},
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    for name in ("primary", "without_unknown"):
        part = result[name]
        if "error" in part:
            print(f"{name}: not run: {part['error']}")
            continue
        report = part["report"]
        print(
            f"{name}: layer {part['choice']['layer']} "
            f"(cv AUROC {part['choice']['cv_auroc']:.3f})"
            f"  probe AUROC {report['probe_auroc']:.3f}"
            f" [{report['probe_auroc_low']:.3f}, {report['probe_auroc_high']:.3f}]"
            f"  token AUROC {report['token_auroc']:.3f}"
            f"  difference [{report['difference_low']:.3f}, "
            f"{report['difference_high']:.3f}]"
            f"  passed {report['passed']}"
        )
    return 0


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
    g.add_argument("--position", choices=POSITIONS, default="label")
    g.add_argument("--layers", type=layer_list, help="only these saved layers")
    g.add_argument("--folds", type=int, default=5)
    g.add_argument("--steps", type=int, default=500)
    g.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        return extract(args) if args.command == "extract" else gate(args)
    except ValidationError as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    raise SystemExit(main())
