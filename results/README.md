# Results

Committed results of finished experiment runs, so the numbers in the docs can be checked against the raw data. One section per run, newest first.

Rules for this folder:
- **No message or reply text.** Messages are referred to by their row in a committed dataset (such as `source_row` in `data/banking77_split.csv`). The reply check's replies file (`results/replies*.jsonl`, from `scripts/evaluate_jev_order.py generate-replies`) holds reply text, so git ignores it; never force-add it.
- Exception: `data/evaluation/fresh_300_e2e_results.csv` (from #163) is kept next to its synthetic fresh-set messages and does hold message and reply text (`customer_message`, `reply`). Those messages are written by the team, not real customers, so it is not a privacy problem, but it does not follow the rule above. Results from real or Banking77 messages never get an exception.
- Never edit a committed run file. A new run gets new files and a new section.
- Each section says the date, the command, the settings and what was measured. Do not claim more than the files show.

## Jev route-order and reply-check order runs (December 3, 2026 UTC)

Two runs on the same day: a re-measure of the November 29 route-order run, and the first real run of the same test on the reply check (the second Jev call, which sees the message and the reply).

Files:
- `jev_order_2026-12-03.jsonl` and `jev_order_2026-12-03_summary.json`: the first call. Same layout as the November 29 files below.
- `jev_order_reply_2026-12-03.jsonl` and `jev_order_reply_2026-12-03_summary.json`: the reply check. Its result lines also have `fit`, `p_fits` and `fit_order`, and the summary repeats the measures for the `fit` question under `fit`. No message or reply text.

Run on the CPU instance with main at `d833c05`, real Jev and, for the replies, the real small model (`qwen3-1.7b`):

```bash
uv run python scripts/evaluate_jev_order.py generate-replies --target small --out results/replies.jsonl
uv run python scripts/evaluate_jev_order.py run --mode reply --replies results/replies.jsonl --out results/jev_order_reply.jsonl --max-calls 8000
uv run python scripts/evaluate_jev_order.py run --out results/jev_order.jsonl --max-calls 8000
uv run python scripts/evaluate_jev_order.py summarize results/jev_order_reply.jsonl
uv run python scripts/evaluate_jev_order.py summarize results/jev_order.jsonl
```

The output files were renamed with the date when committed.

Settings: Jev `jev-1.14.0`, option set `labels-9d8ce218d535` (November 29 used `labels-56bbb4503e71`; the `get_physical_card` description changed in between, so the first call's intent question is not identical), seed 6700, 2 repeats, 15 s timeout. Each run: 1,989 dev-split messages x 2 orders x 2 repeats = 7,956 calls, all answered, none failed. Each value has a 95% bootstrap interval over messages.

Route question:

| Measure | First call, Nov 29 | First call, Dec 3 | Reply check, Dec 3 |
| --- | --- | --- | --- |
| Flip rate | 1.76% (1.28–2.26) | 2.01% (1.46–2.59) | 3.57% (2.89–4.35) |
| Same-order disagreement | 1.03% (0.70–1.38) | 0.75% (0.48–1.08) | 1.03% (0.70–1.36) |
| Flip rate minus same-order disagreement | 0.73 pts (0.35–1.13) | 1.26 pts (0.75–1.81) | 2.54 pts (1.89–3.27) |
| Rate of picking the option listed first | 50.0% (49.8–50.3) | 50.2% (49.9–50.4) | 49.4% (49.0–49.8) |
| `standard` rate, standard-first minus complex-first | 0.08 pts (−0.40 to 0.58) | 0.30 pts (−0.25 to 0.85) | −1.18 pts (−1.94 to −0.40) |
| `p_standard`, standard-first minus complex-first | 0.35 pts (0.14–0.56) | 0.31 pts (0.09–0.51) | −0.94 pts (−1.22 to −0.66) |
| Latency p50 / p95 | 77 ms / 114 ms | 80 ms / 140 ms | 81 ms / 141 ms |
| Tokens per call | about 3,119 | about 3,124 | about 3,300 |

Reply check, `fit` question: flip rate 0.65% (0.38–0.98), same-order disagreement 0.38% (0.18–0.63), difference 0.28 pts (0.03–0.58), first-listed option picked 50.1% (50.0–50.3). Jev answered `fits` on 17.5% of calls.

What it means:
- Swapping the order changes the route more often than repeat noise, in both calls, and more in the reply check.
- The reply check shows no preference for the first option. It leans slightly to the option listed second (first-listed picked 49.4%).
- The first call's difference was 0.53 pts higher on December 3 than on November 29 (95% interval 0.05–1.03, paired by message). These runs cannot say whether the label description or Jev changed it.

Limits:
- The reply check reverses the `route` and `fit` options together, so its route flips cannot be put down to route order alone.
- Most replies were the same fixed text. Of the 1,989 replies, 1,307 were the "no policy card" reply, 482 a policy-card reply, 198 a no-match reply and 2 the format fallback (only 10 intents have cards).
- By reply type, the route difference was 1.87 pts (0.83–3.32) on card replies, 3.10 pts (2.18–4.06) on "no policy card" replies and 0.51 pts (0.00–1.52) on no-match replies. This split needs the replies file, which holds reply text and is not committed, so it cannot be recomputed from this folder.
- Replies came from the small model only, and messages from the dev split only.

## Jev route-order run (November 29, 2026)

Does swapping the order of the two route options (`standard`, `complex`) change Jev's route? Proposal in #86, script in #90 (`scripts/evaluate_jev_order.py`).

Files:
- `jev_order.jsonl`: the call log. The first line is the settings (`meta`): Jev model `jev-1.14.0`, option set `labels-56bbb4503e71`, the SHA-256 of the dev split and of each order's questions, seed 6700, 2 repeats, 15 s timeout. Then, for each call, a `start` line (`row`, `order`, `repeat`) written before the call was sent, and a result line with `row`, the gold `intent`, `order`, `repeat`, `error`, Jev's `route`, `p_standard`, `intent_choice`, `route_order`, `jev_model`, `input_tokens`, `output_tokens` and `latency_ms`. No message text.
- `jev_order_summary.json`: the output of `summarize` on that file.

Run on the CPU instance with the real TypeSafe client, over the whole Banking77 dev split:

```bash
uv run python scripts/evaluate_jev_order.py run --out results/jev_order.jsonl --max-calls 8000
uv run python scripts/evaluate_jev_order.py summarize results/jev_order.jsonl
```

What it measured: 1,989 messages, each sent twice with `standard` first and twice with `complex` first: 7,956 calls, all answered, none failed. Each value has a 95% bootstrap interval over messages.

| Measure | Value (95% CI) |
| --- | --- |
| Flip rate (route differs between the two orders) | 1.76% (1.28–2.26) |
| Same-order disagreement (two calls in the same order differ) | 1.03% (0.70–1.38) |
| Flip rate minus same-order disagreement | 0.73 pts (0.35–1.13) |
| Rate of picking the option listed first | 50.0% (49.8–50.3) |
| `standard` rate, standard-first minus complex-first | 0.08 pts (−0.40 to 0.58) |
| `p_standard`, standard-first minus complex-first | 0.35 pts (0.14–0.56) |
| Latency p50 / p95 | 77 ms / 114 ms |
| Tokens per call | about 3,119 |

What it means:
- The script's verdict is "flips exceed same-order disagreement": swapping the order changes the route a little more often than chance repeat noise, by an estimated 0.73 pts (interval 0.35–1.13; about 7 extra flips per 1,000 messages).
- No detectable aggregate first-position preference in the route chosen: Jev picks the option listed first 50.0% of the time (49.8–50.3), and the `standard` rate gap is 0.08 pts (−0.40 to 0.58). The probability does move a little: `p_standard` is 0.35 pts (0.14–0.56) higher when `standard` is listed first, and that interval excludes 0. It is too small to change routes beyond the 0.73-pt flip difference.
- So order matters very little for routing, and the gateway's current order can stay. This covers the route question only, on dev-split messages; the intent answer and the reply check (#165) were not tested here.
