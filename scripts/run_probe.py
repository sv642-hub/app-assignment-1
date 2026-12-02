"""Run the offline Qwen activation smoke test or Banking77 probe gate."""

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

from run_eval import ROOT, csv_dataset, load_config, read_results

from app_assignment_1.evaluation import sha256, stratified_sample
from app_assignment_1.probe import (
    MIN_DEV_CLASS_SIZE,
    GateRunInfo,
    ProbeExample,
    run_gate,
)
from app_assignment_1.probe_modellens import (
    DEFAULT_MODEL,
    DEFAULT_REVISION,
    ModelLensExtractor,
)
from app_assignment_1.schemas import ChatRequest
from app_assignment_1.vllm import build_system_prompt

DATASET = ROOT / "data" / "banking77_split.csv"


def load_split(path, split, labels, prompt_hash):
    """Validate provenance and reconstruct requests from the committed split."""
    dataset = csv_dataset(DATASET, labels, split)
    header, items = read_results(path)
    expected = {
        "target": "small",
        "model": "qwen3-1.7b",
        "mocked": False,
        "completions": True,
        "dataset": dataset.name,
        "dataset_sha256": dataset.sha256,
        "dataset_size": len(dataset.messages),
        "option_set_version": labels.option_set_version,
        "system_prompt_sha256": prompt_hash,
    }
    if any(header.get(key) != value for key, value in expected.items()):
        raise ValueError(f"{path}: expected real small-model completions for {split}.")
    messages = dataset.messages
    sample = header.get("sample")
    if sample is not None:
        messages = stratified_sample(messages, sample["size"], sample["seed"])
    if {m.row for m in messages} != {item["row"] for item in items}:
        raise ValueError(f"{path}: finish the declared sample without --limit.")
    examples = []
    excluded = Counter()
    for message, item in zip(messages, items, strict=True):
        if item["row"] != message.row or item["gold"] != message.gold:
            raise ValueError(f"{path}: row or gold label does not match the split.")
        if item.get("error"):
            if not item.get("final"):
                raise ValueError(f"{path}: resume the run to retry row {message.row}.")
            excluded["failed_call"] += 1
            continue
        if (
            item.get("raw_intent") is None
            or item.get("confidence") is None
            or not item.get("completion")
            or not item.get("completion_tokens")
        ):
            excluded["missing_intent_or_confidence_or_tokens"] += 1
            continue
        example = ProbeExample(
            prompt=ChatRequest(message=message.text).message,
            reply=item["completion"],
            correct=item["raw_intent"] == message.gold,
            token_confidence=item["confidence"],
        )
        examples.append((message.row, example, item["completion_tokens"]))
    return examples, header, dict(excluded)


def smoke(extractor):
    """Check finite features and causal isolation from a changed reply suffix."""
    prompt = "My card never arrived."
    prefix = '{"intent":"card_arrival"'
    reply = prefix + ',"reply":"","policy_facts":[]}'
    changed_suffix = prefix + ',"reply":"Different wording","policy_facts":[]}'
    if extractor.token_ids(prompt, reply) != extractor.token_ids(
        prompt, changed_suffix
    ):
        raise ValueError("The extractor included tokens past the intent.")
    first = extractor.extract(prompt, reply)
    second = extractor.extract("I lost my card.", reply)
    if not first or len(first) != len(second) or first == second:
        raise ValueError("Expected two distinct activation vectors of the same size.")
    return {
        "kind": "activation_smoke",
        "model": DEFAULT_MODEL,
        "revision": DEFAULT_REVISION,
        "layer": extractor.layer,
        "pooling": extractor.pooling,
        "hidden_size": len(first),
        "examples": 2,
    }


def main():
    """Run the requested check and print a text-free JSON report."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", default="cpu", help="e.g. cpu, mps or cuda")
    parser.add_argument("--layer", type=int, default=14, help="fix before seeing dev")
    commands = parser.add_subparsers(dest="command", required=True)
    smoke_parser = commands.add_parser("smoke")
    smoke_parser.add_argument("--model-dir", help="local copy of the pinned weights")
    gate = commands.add_parser("gate")
    gate.add_argument("--train", type=Path, required=True)
    gate.add_argument("--dev", type=Path, required=True)
    args = parser.parse_args()

    labels, cards, _ = load_config()
    prompt = build_system_prompt(labels, cards)
    prompt_hash = sha256(prompt.encode())
    try:
        if args.command == "smoke":
            extractor = ModelLensExtractor.from_pretrained(
                layer=args.layer,
                pooling="intent_last",
                model_name=args.model_dir or DEFAULT_MODEL,
                device=args.device,
                system_prompt=prompt,
            )
            result = smoke(extractor)
            if args.model_dir:
                result["revision"] = None
                result["weight_source"] = "local directory"
        else:
            train, train_header, train_excluded = load_split(
                args.train, "train", labels, prompt_hash
            )
            dev, dev_header, dev_excluded = load_split(
                args.dev, "dev", labels, prompt_hash
            )
            for key in ("git_commit", "base_url"):
                if not train_header.get(key) or train_header[key] != dev_header.get(
                    key
                ):
                    raise ValueError(f"Train and dev runs must share {key}.")
            train_examples = [example for _, example, _ in train]
            dev_examples = [example for _, example, _ in dev]
            if len({example.correct for example in train_examples}) != 2:
                raise ValueError("Train needs both correct and wrong examples.")
            correct = sum(example.correct for example in dev_examples)
            if min(correct, len(dev_examples) - correct) < MIN_DEV_CLASS_SIZE:
                raise ValueError(f"Dev needs at least {MIN_DEV_CLASS_SIZE} per class.")
            extractor = ModelLensExtractor.from_pretrained(
                layer=args.layer,
                pooling="intent_last",
                device=args.device,
                system_prompt=prompt,
            )
            for row, example, tokens in train + dev:
                try:
                    extractor.validate_completion_tokens(example.reply, tokens)
                except ValueError as exc:
                    raise ValueError(f"Banking77 row {row}: {exc}") from None
            report = run_gate(
                train_examples,
                dev_examples,
                extractor,
                GateRunInfo(
                    model=f"{DEFAULT_MODEL}@{DEFAULT_REVISION}",
                    layer=args.layer,
                    pooling="intent_last",
                    token_confidence_method="vLLM joint intent probability (raw)",
                    dataset_version=train_header["dataset_sha256"],
                ),
            )
            result = {
                "gate": report.model_dump(mode="json"),
                "train_sample": train_header.get("sample"),
                "dev_sample": dev_header.get("sample"),
                "train_excluded": train_excluded,
                "dev_excluded": dev_excluded,
                "dev_correct": correct,
                "dev_wrong": len(dev_examples) - correct,
                "system_prompt_sha256": prompt_hash,
                "evaluation_commit": train_header["git_commit"],
            }
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        print(f"Probe could not run: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
