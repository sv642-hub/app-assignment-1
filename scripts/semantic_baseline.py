"""Measure real Jev/Qwen disagreement on a Banking77 development gateway run."""

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path

from app_assignment_1.records import JevAssessment
from app_assignment_1.semantic import score

DEV_SPLIT = Path("data/banking77_split.csv")


def read_jsonl(path):
    """Return the non-empty lines of a JSON Lines file as a list of objects."""
    with path.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream if line.strip()]


def summarize(run, requests, assessments, dataset_sha256):
    """Count agreement between Jev and each model and return the report dict."""
    header, *items = run
    if (
        header.get("type") != "run"
        or header.get("target") != "gateway"
        or header.get("dataset") != "banking77_split:dev"
        or header.get("dataset_sha256") != dataset_sha256
    ):
        raise ValueError("Use a gateway run from the pinned Banking77 dev split")
    replies = {request["id"]: request for request in requests}
    intent_answers = {}
    for assessment in assessments:
        if assessment["question"] != "intent":
            continue
        answer = JevAssessment.model_validate(assessment)
        key = str(answer.request_id)
        if key in intent_answers:
            raise ValueError(f"Duplicate intent assessment for {key}")
        intent_answers[key] = answer

    counts = {"qwen3-1.7b": Counter(), "qwen3-4b": Counter()}
    excluded = Counter()
    versions = set()
    seen_rows = set()
    seen_ids = set()
    for item in items:
        if item.get("type") != "item" or item["row"] in seen_rows:
            raise ValueError("Expected unique evaluation rows")
        seen_rows.add(item["row"])
        request_id = item.get("request_id")
        if not request_id:
            if not item.get("error"):
                raise ValueError(
                    "Run lacks request IDs. Rerun with current run_eval.py"
                )
            if item.get("final") is not True:
                raise ValueError("Finish or resume the gateway run before measuring")
            excluded["failed_request"] += 1
            continue
        if request_id in seen_ids:
            raise ValueError("Duplicate gateway request ID")
        seen_ids.add(request_id)
        request = replies.get(request_id)
        if request is None:
            excluded["missing_request_export"] += 1
            continue
        trace = request["trace"]
        answer = intent_answers.get(request_id)
        if trace.get("mocked") is not False or (answer and answer.mocked):
            raise ValueError("Baseline requires real Jev and Qwen")
        if (
            trace["router"] != "jev"
            or trace.get("fallback_reason")
            or trace.get("escalated")
            or trace["format_check"] != "passed"
        ):
            excluded["fallback_escalation_or_invalid_reply"] += 1
            continue
        if answer and answer.option_set_version != header.get("option_set_version"):
            raise ValueError("Assessment label set does not match the dev run")
        version = trace.get("settings_version"), trace.get("prompt_version")
        if not all(version):
            raise ValueError("Use a gateway that records settings and prompt versions")
        versions.add(version)
        counts[trace["model"]][
            score(request["intent"], [answer] if answer else [])
        ] += 1

    if len(versions) != 1:
        raise ValueError("Expected eligible samples from exactly one gateway version")
    settings, prompt = versions.pop()

    def rates(samples):
        """Turn agree/disagree/no-signal counts into coverage and disagreement rate."""
        scored = samples["agree"] + samples["disagree"]
        total = scored + samples["no_signal"]
        return {
            "agree": samples["agree"],
            "disagree": samples["disagree"],
            "no_signal": samples["no_signal"],
            "coverage": scored / total if total else None,
            "disagreement_rate": samples["disagree"] / scored if scored else None,
        }

    return {
        "dataset_sha256": dataset_sha256,
        "settings_version": settings,
        "prompt_version": prompt,
        "sample": header.get("sample"),
        "rows": len(items),
        "excluded": dict(excluded),
        "by_model": {model: rates(samples) for model, samples in counts.items()},
        "pooled": rates(sum(counts.values(), Counter())),
    }


def main():
    """Read the run and export files and print the baseline report."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("export_dir", type=Path)
    args = parser.parse_args()
    try:
        report = summarize(
            read_jsonl(args.run),
            read_jsonl(args.export_dir / "requests.jsonl"),
            read_jsonl(args.export_dir / "jev_assessments.jsonl"),
            hashlib.sha256(DEV_SPLIT.read_bytes()).hexdigest(),
        )
    except (OSError, ValueError, KeyError) as exc:
        parser.exit(1, f"Cannot measure semantic baseline: {exc}\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
