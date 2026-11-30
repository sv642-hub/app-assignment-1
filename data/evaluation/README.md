# Forseti Fresh Evaluation Draft

> **AI-generated draft — do not treat as a frozen human evaluation set.**

## Provenance and separation

- **File:** `data/evaluation/fresh_messages_draft.csv`
- **Status:** Unreviewed AI-generated draft (`generator_model = Gemini 4 Hydrogen`).
- **Separation:** Kept strictly separate from any frozen evaluation set (such as the team-authored, double-checked evaluation sheet described in `docs/TEAM_PLAN.md`, or `data/banking77_split.csv` on `feat/banking77-dev-split`). Do not merge into a frozen benchmark without independent human review, cross-labeling, and explicit freezing.

## Schema and composition

Columns: `message_id,text,intent,case_type,difficulty,generator_model`

- **Total messages:** 300 (`fresh-001` through `fresh-300`)
- **In-scope (`case_type = in_scope`):** 270 messages covering all 77 Banking77 intents in `config/labels.json` (39 intents with 4 messages including all 10 carded intents in `config/policy_cards.json`; 38 intents with 3 messages).
- **Vague (`case_type = vague`, `intent = unknown`):** 15 messages.
- **Off-topic (`case_type = off_topic`, `intent = unknown`):** 15 messages.
- **Difficulty:** 60 `challenging` (20.0%: 54 `in_scope`, 3 `vague`, 3 `off_topic`) and 240 `standard` (80.0%).

## Duplicate and Banking77 overlap checks

Checked on 2026-11-29 using the `normalize()` rule from `src/app_assignment_1/banking77.py` (NFKC, casefold, dashes to spaces, punctuation stripped, whitespace collapsed) plus token-Jaccard (`>= 0.58`) and `SequenceMatcher` (`>= 0.72`) similarity checks:

- **Internal duplicates:** 0 exact or normalized duplicates across all 300 messages.
- **Banking77 train/dev overlap:** 0 exact, normalized, or high-similarity matches against 9,975 unique normalized messages from `live-checks/train.csv` (10,003 rows) and `data/banking77_split.csv` (9,949 rows). `live-checks/train.csv` is not committed to this repository; it is the Banking77 training split (10,003 rows) used by `scripts/jev_live_check.py`. The check can be repeated with the official Banking77 `train.csv` from the PolyAI commit named below.
- **Banking77 official test set overlap:** 0 exact, normalized, or high-similarity matches against all 3,080 messages in PolyAI Banking77 `banking_data/test.csv` (commit `57ec275d8078af65b7731c2a98be812d844a6d6b`, SHA-256 `d12d6e3bc4c3103966ae786dc435913c0c563dfa328f5a3646d0e62cfeeb474d`).

## Known label ambiguities (for the human review)

These labels were spot-checked and could plausibly belong to a neighbouring intent. A reviewer should decide each one before anyone cites accuracy from this set:

- `fresh-014`, `fresh-015`, `fresh-016` (`atm_support`) read close to `card_acceptance`.
- `fresh-141`, `fresh-142` (`getting_virtual_card`) overlap `get_disposable_virtual_card`.
- `fresh-225` to `fresh-228` (`transfer_fee_charged`) overlap the declined-transfer intents.
