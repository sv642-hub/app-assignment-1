# Results

Committed results of finished experiment runs, so the numbers in the docs can be checked against the raw data. One section per run, newest first.

Rules for this folder:
- **No message or reply text.** Messages are referred to by their row in a committed dataset (such as `source_row` in `data/banking77_split.csv`). The reply check's replies file (`results/replies*.jsonl`, from `scripts/evaluate_jev_order.py generate-replies`) holds reply text, so git ignores it; never force-add it.
- Exception: `data/evaluation/fresh_300_e2e_results.csv` (from #163) is kept next to its synthetic fresh-set messages and does hold message and reply text (`customer_message`, `reply`). Those messages are written by the team, not real customers, so it is not a privacy problem, but it does not follow the rule above. Results from real or Banking77 messages never get an exception.
- Never edit a committed run file. A new run gets new files and a new section.
- Each section says the date, the command, the settings and what was measured. Do not claim more than the files show.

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
