"""The Jev route-order experiment: does swapping the two route options change
Jev's route? Run by hand with a real TypeSafe key.

    uv run python scripts/evaluate_jev_order.py run --out results/jev_order.jsonl \\
        --max-calls 1300 [--per-intent 4] [--repeats 2] [--concurrency 4] \\
        [--timeout 15] [--max-errors-in-a-row 10]
    uv run python scripts/evaluate_jev_order.py summarize results/jev_order.jsonl

`run` sends the gateway's own Jev request (`jev.py`: model, both questions, all
78 labels) for messages from the dev split (data/banking77_split.csv), once
with `standard` listed first and once with `complex` first, `--repeats` times
each. Only the order of the two route options differs. Calls run in a seeded
random order, never one derived from message text. Each call attempt is one
JSON line keyed by the message's `source_row`, without its text.

Budget: `--per-intent 4 --repeats 2` is 308 messages, 1,232 calls, so 1,300
leaves a little room for failed attempts; the full split is 1,989 messages,
7,956 calls. `--repeats` must be at least 2, because the result compares calls
in the same order.

The first line records the settings, including the timeout and a hash of each
order's questions. A rerun with the same settings resumes; other settings are
refused. `--max-calls` and `--max-errors-in-a-row` are not part of that match,
so a spent budget can be raised on a rerun (with the same --out). Only
answered calls count as done, so a rerun retries calls that failed (timeouts,
429, 5xx, bad answers); there are no retries within a run. A line saying a call
was started is saved before the call is sent, and every started call, answered
or not, counts toward `--max-calls` across reruns, so calls cut off by Ctrl-C
are charged too. The run stops on a 401, or after `--max-errors-in-a-row`
failures in a row. A line cut off by a kill is dropped and its call redone.

`summarize` prints the measures from the position-bias proposal (#86), each
as {mean, low, high, n} with a 95% bootstrap interval that resamples messages,
keeping each message's calls together. Every measure uses only messages with
answered calls in both orders and gives both orders equal weight (the
same-order disagreement is taken in each order, then averaged), so calls lost
in one order cannot fake a bias. The result is the flip rate minus the
same-order disagreement: a flip only points to order bias if it happens more
often than two calls in the same order disagree. It needs two answered calls
in each order, so the verdict is "inconclusive" when that interval covers 0,
when fewer than MIN_MESSAGES messages have that many (the result's own n), or
when under MIN_PAIRED_COVERAGE of the sampled messages are in the result
(two answered calls in each order), not just one in each. For a model that
ignores order, a conclusive verdict still comes up in about 8% of runs, not 5%.
TypeSafe does not document that criteria order reaches the model, so a
difference near 0 also fits order being ignored.

Reply mode (the reply check, #133)
----------------------------------
The reply check sends Jev the message and the reply, and asks route, intent
and `fit` ("does the reply answer the question?"). The same experiment runs on
it: `run --mode reply --replies results/replies.jsonl` calls `check_reply` for
each message that has a reply in that file, once with the route options and
the fit options in the gateway's order (`standard` first, `fits` first) and
once with both reversed (`complex` first, `does_not_fit` first). The order
names stay `standard_first` and `complex_first`. A call counts as answered
only when both its route and its fit answer are valid. `summarize` prints the
route measures as above, and the same measures for `fit` under "fit"
(`fits` plays the part of `standard`).

The replies come from `generate-replies`, which runs the real Qwen backends
(APP_VLLM_* settings, so on the CPU instance with the GPU host up) or, with
`--mock`, the mocks, and builds the reply the customer would get (the policy
card text, or the fixed no-match or apology text). It needs no Jev key and makes no
paid call. The replies file holds reply text, so it stays under results/ (git
ignores it) and is never committed; the results of `run` hold none. `run`
pins the replies file's SHA-256, so a changed file is refused on a rerun.

    uv run python scripts/evaluate_jev_order.py generate-replies \\
        --out results/replies.jsonl --target small [--per-intent 4] [--mock]
    uv run python scripts/evaluate_jev_order.py run --mode reply \\
        --replies results/replies.jsonl --out results/jev_order_reply.jsonl \\
        --max-calls 1300 [--per-intent 4] [--repeats 2]
    uv run python scripts/evaluate_jev_order.py summarize \\
        results/jev_order_reply.jsonl

The key comes from APP_JEV_API_KEY (environment or env/.env) and is never
printed or saved.
"""

import argparse
import asyncio
import hashlib
import json
import random
import statistics
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from contextlib import AsyncExitStack
from itertools import combinations, product
from pathlib import Path
from time import perf_counter
from typing import Any

import httpx
from pydantic import TypeAdapter, ValidationError

from app_assignment_1.backends import Backend, MockBackend
from app_assignment_1.banking77 import SPLIT_PATH, Example, load_split
from app_assignment_1.config import Settings
from app_assignment_1.evaluation import reply_format_errors
from app_assignment_1.intents import load_intents
from app_assignment_1.jev import (
    ROUTE_CRITERIA,
    JevCallError,
    TypeSafeJevRouter,
    build_questions,
    build_reply_questions,
    create_jev_http_client,
)
from app_assignment_1.labels import UNKNOWN, LabelSet, load_labels
from app_assignment_1.no_match import no_match_reply
from app_assignment_1.real_backends import open_vllm_backends
from app_assignment_1.schemas import BackendConfig, BackendReply, PolicyCard
from app_assignment_1.service import FALLBACK_REPLY, UNCARDED_REPLY
from app_assignment_1.vllm import BackendCallError, BackendOutputError

ROOT = Path(__file__).resolve().parent.parent
ORDERS = {
    "standard_first": ("standard", "complex"),
    "complex_first": ("complex", "standard"),
}
SEED = 6700
RESAMPLES = 2000
MAX_CONCURRENCY = 16
# Below these the verdict is "inconclusive", whatever the interval says. With
# fewer messages the bootstrap interval is too narrow (a simulated order-blind
# model fell outside it in 17 of 100 runs at 30 messages, 9 at 100).
MIN_MESSAGES = 100
MIN_PAIRED_COVERAGE = 0.9
MAX_TIMEOUT = 29.9  # Settings needs the request deadline to exceed the timeout + 15
# Settings that must match to resume. The budget and the error limit may change.
RESUME_KEYS_NOT_PINNED = ("max_calls", "max_errors_in_a_row")

Record = dict[str, Any]
Orders = dict[str, list[Record]]  # a message's answered calls, by order


class Stopped(Exception):
    """The run stopped early: a 401, too many errors in a row, or the budget."""


def questions_for(labels: LabelSet, order: str, mode: str = "route") -> dict[str, Any]:
    """The Jev questions with the route options in the given order."""
    if mode == "reply":
        # The reply check's questions; the second arm reverses route and fit.
        return build_reply_questions(labels, reverse_options=order == "complex_first")
    questions = build_questions(labels)
    questions["route"]["criteria"] = {
        name: ROUTE_CRITERIA[name] for name in ORDERS[order]
    }
    return questions


def questions_sha256(labels: LabelSet, mode: str = "route") -> dict[str, str]:
    """Pins the wording and the option order each order sends."""
    return {
        order: hashlib.sha256(
            json.dumps(questions_for(labels, order, mode)).encode()
        ).hexdigest()
        for order in ORDERS
    }


def sample(examples: Sequence[Example], per_intent: int | None) -> list[Example]:
    """Pick examples per intent, or all of them when no limit is set."""
    if per_intent is None:
        return list(examples)
    by_intent: dict[str, list[Example]] = defaultdict(list)
    for example in examples:
        by_intent[example.intent].append(example)
    rng = random.Random(SEED)
    chosen = []
    for intent in sorted(by_intent):
        rows = by_intent[intent]
        rng.shuffle(rows)
        chosen += rows[:per_intent]
    return chosen


def pinned(meta: Record) -> Record:
    """The run settings that must match when a run is resumed."""
    return {k: v for k, v in meta.items() if k not in RESUME_KEYS_NOT_PINNED}


def read_records(path: Path, repair: bool = False) -> list[Record]:
    """The file's lines; a cut-off last line is skipped (and removed if
    `repair`). A broken line anywhere else is an error."""
    lines = path.read_text().splitlines()
    records = []
    for number, line in enumerate(lines, 1):
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            if number != len(lines):
                raise ValueError(f"{path} line {number} is not JSON") from None
            if repair:
                path.write_text("".join(f"{line}\n" for line in lines[:-1]))
    return records


async def call_once(
    router: TypeSafeJevRouter,
    example: Example,
    order: str,
    repeat: int,
    reply: str | None = None,
    timeout: float | None = None,
) -> Record:
    """One call. With `reply`, the reply check's call about message and reply."""
    record: Record = {
        "row": example.source_row,
        "intent": example.intent,
        "order": order,
        "repeat": repeat,
    }
    start = perf_counter()
    try:
        if reply is None:
            result = await router.route(example.text)
        else:
            checked = await router.check_reply(example.text, reply, timeout)
    except JevCallError as error:
        latency = round((perf_counter() - start) * 1000)
        return record | {"error": error.error_type, "latency_ms": latency}
    latency = round((perf_counter() - start) * 1000)
    if reply is not None:
        # Answered only when both the route and the fit answer are valid.
        return record | {
            "error": checked.route.error_type or checked.fit.error_type,
            "route": checked.route.choice,
            "p_standard": (checked.route.probabilities or {}).get("standard"),
            "fit": checked.fit.choice,
            "p_fits": (checked.fit.probabilities or {}).get("fits"),
            "intent_choice": checked.intent.choice,
            "route_order": list(router.reply_questions["route"]["criteria"]),
            "fit_order": list(router.reply_questions["fit"]["criteria"]),
            "jev_model": checked.jev_model,
            "input_tokens": checked.input_tokens,
            "output_tokens": checked.output_tokens,
            "latency_ms": latency,
        }
    return record | {
        "error": result.route.error_type,
        "route": result.route.choice,
        "p_standard": (result.route.probabilities or {}).get("standard"),
        "intent_choice": result.intent.choice,
        "route_order": result.route_order,
        "jev_model": result.jev_model,
        "input_tokens": result.input_tokens,
        "output_tokens": result.output_tokens,
        "latency_ms": latency,
    }


async def run_experiment(
    out: Path,
    examples: Sequence[Example],
    meta: Record,
    settings: Settings,
    labels: LabelSet,
    concurrency: int,
    transport: httpx.AsyncBaseTransport | None = None,
    replies: Mapping[int, str] | None = None,
) -> int:
    """Make the calls not yet answered in `out`; returns how many were made.

    `replies` (reply mode) maps a message's `source_row` to its reply; every
    example needs one. `meta` must hold `repeats`, `seed`, `max_calls` and
    `max_errors_in_a_row`.
    Every call is saved as a "start" line before it is sent and counts toward
    `max_calls`; the answer is a second line.
    """
    if meta["repeats"] < 2:
        raise ValueError("repeats must be at least 2")
    if replies is not None and any(e.source_row not in replies for e in examples):
        raise ValueError("every message needs a reply in the replies file")
    if not 1 <= concurrency <= MAX_CONCURRENCY:
        raise ValueError(f"concurrency must be 1 to {MAX_CONCURRENCY}")
    saved: list[Record] = []
    if out.exists() and out.stat().st_size:
        first, *saved = read_records(out, repair=True) or [{}]
        if pinned(first.get("meta", {})) != pinned(meta):
            raise ValueError(f"{out} was made with other settings; use a new --out")
    else:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({"meta": meta}) + "\n")
    done = {
        (r["row"], r["order"], r["repeat"])
        for r in saved
        if "start" not in r and r["error"] is None
    }
    started = sum("start" in r for r in saved)
    budget = meta["max_calls"] - started

    calls = [
        (example, order, repeat)
        for example in examples
        for order in ORDERS
        for repeat in range(meta["repeats"])
        if (example.source_row, order, repeat) not in done
    ]
    random.Random(meta["seed"]).shuffle(calls)
    semaphore = asyncio.Semaphore(concurrency)
    made = 0
    errors_in_a_row = 0
    stop_reason: str | None = None

    async with create_jev_http_client(settings, transport) as client:
        routers = {}
        for order in ORDERS:
            routers[order] = TypeSafeJevRouter(
                client,
                settings.jev_model,
                labels,
                reverse_reply_options=order == "complex_first",
            )
            if replies is None:
                routers[order].questions = questions_for(labels, order)

        with out.open("a") as handle:
            if lacks_final_newline(out):
                handle.write("\n")

            async def one(example: Example, order: str, repeat: int) -> None:
                """Make one call, within the concurrency and budget limits."""
                nonlocal made, errors_in_a_row, stop_reason
                async with semaphore:
                    if stop_reason:
                        return
                    if made >= budget:
                        stop_reason = (
                            f"the call budget ({meta['max_calls']}) is spent; "
                            "raise --max-calls and rerun with the same --out to go on"
                        )
                        return
                    made += 1
                    handle.write(
                        json.dumps(
                            {
                                "start": True,
                                "row": example.source_row,
                                "order": order,
                                "repeat": repeat,
                            }
                        )
                        + "\n"
                    )
                    handle.flush()
                    record = await call_once(
                        routers[order],
                        example,
                        order,
                        repeat,
                        None if replies is None else replies[example.source_row],
                        settings.jev_timeout_seconds,
                    )
                    if record["error"] == "http_401":
                        stop_reason = "Jev answered 401: check APP_JEV_API_KEY"
                        return  # its start line stays and counts
                    handle.write(json.dumps(record) + "\n")
                    handle.flush()
                    if record["error"] is None:
                        errors_in_a_row = 0
                        return
                    errors_in_a_row += 1
                    if errors_in_a_row >= meta["max_errors_in_a_row"] and (
                        not stop_reason
                    ):
                        stop_reason = (
                            f"{errors_in_a_row} failed calls in a row (last: "
                            f"{record['error']}); rerun later to retry them"
                        )

            await asyncio.gather(*(one(*call) for call in calls))
    if stop_reason:
        raise Stopped(f"Stopped after {made} calls: {stop_reason}")
    return made


def customer_reply(
    message: str,
    generated: BackendReply,
    labels: LabelSet,
    cards: Mapping[str, PolicyCard],
) -> str:
    """The text the customer gets for a generated reply, built as
    `Gateway._shape` builds it: the model's own text is never shown.
    tests/test_evaluate_jev_order.py checks this agrees with the gateway."""
    if reply_format_errors(generated, labels, cards):
        return FALLBACK_REPLY
    intent = generated.intent
    if intent == UNKNOWN:
        return no_match_reply(message)
    if intent not in cards:
        return UNCARDED_REPLY
    card = cards[intent]
    facts = [fact for fact in card.facts if fact in generated.policy_facts]
    return card.reply_template.format(facts=" ".join(facts))


def lacks_final_newline(path: Path) -> bool:
    """True if the file has content and its last byte is not a newline, so the
    next record written would be glued onto the last one."""
    with path.open("rb") as raw:
        raw.seek(0, 2)
        if not raw.tell():
            return False
        raw.seek(-1, 2)
        return raw.read(1) != b"\n"


def check_replies_split(replies_meta: Record) -> None:
    """Reply mode joins replies to messages by `source_row`, so the replies must
    come from the split in use. Raises before any call is sent."""
    current = hashlib.sha256(SPLIT_PATH.read_bytes()).hexdigest()
    if replies_meta.get("split_sha256") != current:
        raise ValueError(
            "the replies file was made from another split (or has no "
            "split_sha256); make it again with generate-replies"
        )


def read_replies(path: Path) -> tuple[Record, dict[int, str]]:
    """The replies file: its settings line and the reply for each row."""
    first, *rest = read_records(path)
    return first.get("meta", {}), {r["row"]: r["reply"] for r in rest}


async def generate_replies(
    out: Path,
    examples: Sequence[Example],
    meta: Record,
    backend: Backend,
    labels: LabelSet,
    cards: Mapping[str, PolicyCard],
    concurrency: int,
) -> tuple[int, int]:
    """Save the customer's reply to each message not yet in `out`. Returns
    (saved, failed). A call that fails (timeout, HTTP error) is not saved, and a
    rerun makes it again; invalid model output is saved as the fallback reply,
    which is what the customer would get."""
    if not 1 <= concurrency <= MAX_CONCURRENCY:
        raise ValueError(f"concurrency must be 1 to {MAX_CONCURRENCY}")
    done: set[int] = set()
    if out.exists() and out.stat().st_size:
        first, *saved = read_records(out, repair=True) or [{}]
        if first.get("meta") != meta:
            raise ValueError(f"{out} was made with other settings; use a new --out")
        done = {r["row"] for r in saved}
    else:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({"meta": meta}) + "\n")
    todo = [e for e in examples if e.source_row not in done]
    semaphore = asyncio.Semaphore(concurrency)
    saved_count = failed = 0
    with out.open("a") as handle:
        if lacks_final_newline(out):
            handle.write("\n")

        async def one(example: Example) -> None:
            """Call Jev for one example and save the record."""
            nonlocal saved_count, failed
            async with semaphore:
                try:
                    generated = await backend.generate(example.text)
                    reply = customer_reply(example.text, generated, labels, cards)
                    valid = not reply_format_errors(generated, labels, cards)
                except BackendOutputError:
                    reply, valid = FALLBACK_REPLY, False
                except (BackendCallError, TimeoutError):
                    failed += 1
                    return
                record = {
                    "row": example.source_row,
                    "model": backend.config.name,
                    "valid": valid,
                    "reply": reply,
                }
                handle.write(json.dumps(record) + "\n")
                handle.flush()
                saved_count += 1

        await asyncio.gather(*(one(example) for example in todo))
    return saved_count, failed


def interval(values: Sequence[float]) -> dict[str, float | int] | None:
    """Mean with a 95% percentile bootstrap interval over messages."""
    if not values:
        return None
    rng = random.Random(SEED)
    means = statistics.quantiles(
        (
            statistics.fmean(rng.choices(values, k=len(values)))
            for _ in range(RESAMPLES)
        ),
        n=40,
        method="inclusive",
    )
    return {
        "mean": statistics.fmean(values),
        "low": means[0],
        "high": means[-1],
        "n": len(values),
    }


def percentiles(values: Sequence[float]) -> dict[str, float] | None:
    """p50 and p95 by one rule (`statistics.quantiles`, inclusive)."""
    if not values:
        return None
    if len(values) == 1:
        return {"p50": values[0], "p95": values[0]}
    cuts = statistics.quantiles(values, n=100, method="inclusive")
    return {"p50": cuts[49], "p95": cuts[94]}


def flip(orders: Orders) -> float:
    """Share of cross-order call pairs with different routes. Every pair
    counts, so a message keeps its pairs whichever repeats were answered."""
    pairs = product(orders["standard_first"], orders["complex_first"])
    return statistics.fmean(a["route"] != b["route"] for a, b in pairs)


def same_order(orders: Orders) -> float | None:
    """Share of same-order call pairs with different routes: each order's
    share on its own, then their mean, so which order lost a call cannot move
    it. None unless both orders have at least two answered calls."""
    shares = []
    for calls in orders.values():
        pairs = [a["route"] != b["route"] for a, b in combinations(calls, 2)]
        if not pairs:
            return None
        shares.append(statistics.fmean(pairs))
    return statistics.fmean(shares)


def excess_flip(orders: Orders) -> float | None:
    """Flip rate minus the same-order disagreement."""
    noise = same_order(orders)
    return None if noise is None else flip(orders) - noise


def order_mean(orders: Orders, field: Callable[[Record], float]) -> list[float]:
    """The mean of a field for each order."""
    return [statistics.fmean(map(field, orders[order])) for order in ORDERS]


def first_position(orders: Orders) -> float:
    """Each order's first-listed rate, then their mean, so an order-blind
    model gives 0.5 however many calls each order lost."""
    return statistics.fmean(
        order_mean(orders, lambda r: r["route"] == ORDERS[r["order"]][0])
    )


def standard_gap(orders: Orders) -> float:
    """Share of standard routes when first minus when second."""
    first, second = order_mean(orders, lambda r: r["route"] == "standard")
    return first - second


def p_standard_gap(orders: Orders) -> float | None:
    """Mean standard probability when first minus when second."""
    if any(r["p_standard"] is None for calls in orders.values() for r in calls):
        return None
    first, second = order_mean(orders, lambda r: r["p_standard"])
    return first - second


def verdict(result: dict[str, Any] | None, coverage: float) -> str:
    """Gates on the result's own n: messages with two answered calls in each
    order, not just one in each. `coverage` is that n over the messages
    sampled."""
    if result is None or result["n"] < MIN_MESSAGES or coverage < MIN_PAIRED_COVERAGE:
        return "inconclusive: too few messages with two answered calls per order"
    if result["low"] <= 0 <= result["high"]:
        return "inconclusive: the interval covers 0"
    if result["low"] > 0:
        return "flips exceed same-order disagreement"
    return "flips fall below same-order disagreement"


def fit_view(records: Sequence[Record]) -> list[Record]:
    """The same records with the fit answer in the route's place, so the route
    measures also score the fit question: `fits` plays `standard`, which is
    listed first in the first order, as `fits` is."""
    view = []
    for r in records:
        if "meta" in r or "start" in r or r["error"] is not None:
            view.append(r)
        else:
            view.append(
                r
                | {
                    "route": "standard" if r["fit"] == "fits" else "complex",
                    "p_standard": r["p_fits"],
                }
            )
    return view


def summarize(records: Sequence[Record]) -> dict[str, Any]:
    """The measures for the route answer; in reply mode also for the fit
    answer, under "fit"."""
    result = summarize_route(records)
    if records and records[0].get("meta", {}).get("mode") == "reply":
        result["fit"] = summarize_route(fit_view(records))
    return result


def summarize_route(records: Sequence[Record]) -> dict[str, Any]:
    """Measures and intervals for one answer in a run's records."""
    meta = records[0].get("meta", {}) if records else {}
    attempts = [r for r in records if "meta" not in r and "start" not in r]
    answered = [r for r in attempts if r["error"] is None]
    planned = meta.get("messages", 0) * meta.get("repeats", 0)

    by_row: dict[int, Orders] = defaultdict(lambda: {order: [] for order in ORDERS})
    for r in answered:
        by_row[r["row"]][r["order"]].append(r)
    paired = {row: o for row, o in by_row.items() if all(o.values())}
    one_order = len(by_row) - len(paired)
    coverage = len(paired) / meta["messages"] if meta.get("messages") else 0.0

    def per_message(stat: Callable[[Orders], float | None]) -> Any:
        """Interval of a statistic taken per message."""
        return interval([v for v in map(stat, paired.values()) if v is not None])

    by_order = {
        order: {
            "planned": planned,
            "answered": sum(r["order"] == order for r in answered),
            "failed_attempts": dict(
                Counter(
                    r["error"]
                    for r in attempts
                    if r["order"] == order and r["error"] is not None
                )
            ),
        }
        for order in ORDERS
    }
    result = per_message(excess_flip)
    sampled = meta.get("messages") or 0
    headline_coverage = result["n"] / sampled if result and sampled else 0.0
    return {
        "attempts": len(attempts),
        "answered_calls": len(answered),
        "calls_by_order": by_order,
        "messages_sampled": meta.get("messages"),
        "messages_answered_in_both_orders": len(paired),
        "messages_answered_in_one_order_only": one_order,
        "paired_coverage": coverage,
        "headline_coverage": headline_coverage,
        "flip_minus_same_order": result,
        "verdict": verdict(result, headline_coverage),
        "flip_rate": per_message(flip),
        "same_order_disagreement": per_message(same_order),
        "first_position_rate": per_message(first_position),
        "standard_rate_gap": per_message(standard_gap),
        "p_standard_gap": per_message(p_standard_gap),
        "latency_ms_all_attempts": percentiles([r["latency_ms"] for r in attempts]),
        "latency_ms_answered": percentiles([r["latency_ms"] for r in answered]),
        "tokens_per_answered_call": (
            statistics.fmean(r["input_tokens"] + r["output_tokens"] for r in answered)
            if answered
            else None
        ),
    }


def bounded_int(low: int, high: int) -> Callable[[str], int]:
    """An argparse type for an integer in a range."""

    def parse(text: str) -> int:
        """Parse and range-check the text."""
        value = int(text)
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"must be {low} to {high}")
        return value

    return parse


def bounded_float(low: float, high: float) -> Callable[[str], float]:
    """An argparse type for a float in a range."""

    def parse(text: str) -> float:
        """Parse and range-check the text."""
        value = float(text)
        if not low < value <= high:
            raise argparse.ArgumentTypeError(f"must be more than {low}, at most {high}")
        return value

    return parse


def main() -> None:
    """Run the command line."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run")
    run.add_argument("--out", type=Path, required=True)
    run.add_argument(
        "--mode",
        choices=("route", "reply"),
        default="route",
        help="route: the routing call; reply: the reply check (needs --replies)",
    )
    run.add_argument(
        "--replies",
        type=Path,
        help="reply mode: the file `generate-replies` wrote; only its messages run",
    )
    run.add_argument(
        "--max-calls",
        type=bounded_int(1, 100_000),
        required=True,
        help="most call attempts this --out may ever make, reruns included",
    )
    run.add_argument(
        "--per-intent", type=bounded_int(1, 10_000), help="all messages if unset"
    )
    run.add_argument("--repeats", type=bounded_int(2, 10), default=2)
    run.add_argument("--concurrency", type=bounded_int(1, MAX_CONCURRENCY), default=4)
    run.add_argument(
        "--timeout",
        type=bounded_float(0, MAX_TIMEOUT),
        default=15,
        help=f"seconds, more than 0 and at most {MAX_TIMEOUT}",
    )
    run.add_argument("--max-errors-in-a-row", type=bounded_int(1, 1000), default=10)
    generate = sub.add_parser(
        "generate-replies",
        help="make the replies for reply mode with the Qwen backends (no Jev call)",
    )
    generate.add_argument("--out", type=Path, required=True)
    generate.add_argument("--target", choices=("small", "large"), required=True)
    generate.add_argument("--mock", action="store_true", help="use the mock backend")
    generate.add_argument(
        "--per-intent", type=bounded_int(1, 10_000), help="all messages if unset"
    )
    generate.add_argument(
        "--concurrency", type=bounded_int(1, MAX_CONCURRENCY), default=4
    )
    show = sub.add_parser("summarize")
    show.add_argument("path", type=Path)
    args = parser.parse_args()

    if args.command == "summarize":
        print(json.dumps(summarize(read_records(args.path)), indent=2))
        return

    if args.command == "generate-replies":
        generate_command(args)
        return

    if (args.mode == "reply") != (args.replies is not None):
        sys.exit("--replies goes with --mode reply, and only with it")
    try:
        # Built, not copied, so the timeout gets Settings' own checks.
        settings = Settings(jev_timeout_seconds=args.timeout)
    except ValidationError as error:
        sys.exit(f"Bad settings: {error.errors()[0]['msg']}")
    labels = load_labels(ROOT / "config" / "labels.json")
    examples = sample(load_split("dev"), args.per_intent)
    replies: dict[int, str] | None = None
    extra: Record = {}
    if args.mode == "reply":
        try:
            replies_meta, replies = read_replies(args.replies)
            check_replies_split(replies_meta)
        except (OSError, ValueError, KeyError) as error:
            sys.exit(f"Cannot read {args.replies}: {error}")
        examples = [e for e in examples if e.source_row in replies]
        if not examples:
            sys.exit("No sampled message has a reply in the replies file")
        extra = {
            "mode": "reply",
            "replies_sha256": hashlib.sha256(args.replies.read_bytes()).hexdigest(),
            "replies_model": replies_meta.get("model"),
        }
    meta = {
        "jev_model": settings.jev_model,
        "option_set_version": labels.option_set_version,
        "questions_sha256": questions_sha256(labels, args.mode),
        "split_sha256": hashlib.sha256(SPLIT_PATH.read_bytes()).hexdigest(),
        "per_intent": args.per_intent,
        "messages": len(examples),
        "repeats": args.repeats,
        "seed": SEED,
        "timeout_seconds": settings.jev_timeout_seconds,
        "max_calls": args.max_calls,
        "max_errors_in_a_row": args.max_errors_in_a_row,
    } | extra
    try:
        made = asyncio.run(
            run_experiment(
                args.out,
                examples,
                meta,
                settings,
                labels,
                args.concurrency,
                replies=replies,
            )
        )
    except (ValueError, Stopped) as error:
        sys.exit(str(error))
    print(f"Made {made} calls; saved to {args.out}")


def generate_command(args: argparse.Namespace) -> None:
    """`generate-replies`: Qwen backends only, no Jev call and no Jev key."""
    labels = load_labels(ROOT / "config" / "labels.json")
    config_dir = ROOT / "config"
    cards = TypeAdapter(dict[str, PolicyCard]).validate_json(
        (config_dir / "policy_cards.json").read_text()
    )
    configs = TypeAdapter(list[BackendConfig]).validate_json(
        (config_dir / "backends.json").read_text()
    )
    route = {"small": "standard", "large": "complex"}[args.target]
    config = next(c for c in configs if c.route == route)
    examples = sample(load_split("dev"), args.per_intent)
    meta = {
        "model": config.name,
        "mocked": args.mock,
        "option_set_version": labels.option_set_version,
        "split_sha256": hashlib.sha256(SPLIT_PATH.read_bytes()).hexdigest(),
        "per_intent": args.per_intent,
        "messages": len(examples),
        "seed": SEED,
    }

    async def go() -> tuple[int, int]:
        """Run every call and return how many were saved and how many failed."""
        async with AsyncExitStack() as stack:
            if args.mock:
                backend: Backend = MockBackend(
                    config.model_copy(update={"latency_ms": 0}),
                    load_intents(config_dir / "intents.json"),
                    cards,
                )
            else:
                settings = Settings()
                backend = next(
                    b
                    for b in await open_vllm_backends(settings, stack)
                    if b.config.name == config.name
                )
            return await generate_replies(
                args.out, examples, meta, backend, labels, cards, args.concurrency
            )

    try:
        saved, failed = asyncio.run(go())
    except (ValueError, OSError) as error:
        sys.exit(str(error))
    print(f"Saved {saved} replies, {failed} failed; replies are in {args.out}")
    if failed:
        sys.exit("Some calls failed; rerun with the same --out to retry them")


if __name__ == "__main__":
    main()
