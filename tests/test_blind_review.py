import csv
import importlib.util
import io
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "make_blind_review", ROOT / "scripts" / "make_blind_review.py"
)
blind = importlib.util.module_from_spec(spec)
spec.loader.exec_module(blind)


def test_sheet_hides_labels_and_keeps_every_message():
    rows = [
        {"message_id": f"fresh-{i:03d}", "text": f"m{i}", "intent": "card_arrival"}
        for i in range(1, 21)
    ]
    sheet = list(csv.DictReader(io.StringIO(blind.build(rows))))
    assert [r["message_id"] for r in sheet] != [r["message_id"] for r in rows]
    assert sorted(r["message_id"] for r in sheet) == [r["message_id"] for r in rows]
    assert "intent" not in sheet[0]
    assert all(r["reviewer_intent"] == "" for r in sheet)


def test_sheet_order_does_not_depend_on_input_order():
    rows = [{"message_id": f"fresh-{i:03d}", "text": f"m{i}"} for i in range(1, 11)]
    assert blind.build(rows) == blind.build(list(reversed(rows)))


def test_committed_sheet_matches_the_draft():
    with blind.SOURCE.open(encoding="utf-8", newline="") as stream:
        expected = blind.build(list(csv.DictReader(stream)))
    assert blind.TARGET.read_text(encoding="utf-8") == expected
