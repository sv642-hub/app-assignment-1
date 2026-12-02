"""Build the blind relabel sheet for the fresh evaluation set.

Usage, from the repo root:
    uv run python scripts/make_blind_review.py          # write the sheet
    uv run python scripts/make_blind_review.py --check  # fail if it differs

The sheet lists every message in data/evaluation/fresh_messages_draft.csv
without its draft intent, in a fixed shuffled order, so a reviewer labels it
without seeing the generator's answer (docs/TEAM_PLAN.md, Evaluation set).
"""

import argparse
import csv
import io
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "data" / "evaluation" / "fresh_messages_draft.csv"
TARGET = ROOT / "data" / "evaluation" / "blind_relabel_sheet.csv"
SEED = 6700
COLUMNS = ["message_id", "text", "reviewer_intent", "reviewer", "note"]


def build(rows: list[dict[str, str]], seed: int = SEED) -> str:
    """Return the sheet as CSV text: no draft labels, shuffled with `seed`."""
    order = sorted(rows, key=lambda row: row["message_id"])
    random.Random(seed).shuffle(order)
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=COLUMNS, lineterminator="\n")
    writer.writeheader()
    for row in order:
        writer.writerow({"message_id": row["message_id"], "text": row["text"]})
    return out.getvalue()


def main() -> int:
    """Write the sheet, or with --check compare it with the committed file."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    with SOURCE.open(encoding="utf-8", newline="") as stream:
        text = build(list(csv.DictReader(stream)))
    if args.check:
        current = TARGET.read_text(encoding="utf-8") if TARGET.exists() else ""
        if current != text:
            print(f"{TARGET.relative_to(ROOT)} is out of date", file=sys.stderr)
            return 1
        return 0
    TARGET.write_text(text, encoding="utf-8")
    print(f"Wrote {TARGET.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
