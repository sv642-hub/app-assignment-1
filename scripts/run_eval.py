"""Run the offline evaluation and score the results.

    # One model called directly: real vLLM (needs VLLM_API_KEY), or the mock
    uv run python scripts/run_eval.py run --target small \\
        --base-url http://GPU_PRIVATE_IP:8001 --out eval/test-small.jsonl
    uv run python scripts/run_eval.py run --target large --mock \\
        --out eval/mock-large.jsonl

    # The whole gateway, through POST /v1/chat on a stack you run yourself
    uv run python scripts/run_eval.py run --target gateway --out eval/test-gateway.jsonl

    # Score one or more results files (--top N: worst intents and mistakes);
    # combine small and large into the oracle
    uv run python scripts/run_eval.py score eval/test-small.jsonl \\
        eval/test-large.jsonl --top 10
    uv run python scripts/run_eval.py oracle eval/test-small.jsonl eval/test-large.jsonl

    # The dev split for the linear probe: also keep each raw completion and
    # its tokens (reply text: keep the file out of git)
    uv run python scripts/run_eval.py run --target small \\
        --base-url http://GPU_PRIVATE_IP:8001 --dataset-csv data/banking77_split.csv \\
        --split dev --save-completion --out eval/dev-small-completions.jsonl

    # The gateway's low-confidence escalation replayed at several thresholds,
    # from a small and a large run of the dev split (pick the threshold there)
    uv run python scripts/run_eval.py escalation eval/dev-small.jsonl \\
        eval/dev-large.jsonl

Datasets: `--dataset banking77-test` (the default) is the official Banking77
test set, 3,080 messages, downloaded at a pinned commit and checked against its
SHA-256, then cached in data/cache/ (ignored by git). `--dataset-csv PATH` is any
CSV with `text` and `intent` columns, such as the fresh set. Add `--split dev`
for a CSV with a `split` column, such as the dev split, to keep only those rows.

The files are sorted by intent, so `--limit N` covers only the first few
intents. For a quick check across all of them, use `--sample N` (with
`--seed`, 6700 by default): N messages spread evenly over the intents, the
same ones every time.

Results are JSONL: one `run` line with the settings, then one `item` line per
message, keyed by its row in the dataset. They hold no message text and no
reply text, except with --save-completion (see below). A run that stops can be
started again with the same command, from the same git commit; it skips the
rows already in the file.

--save-completion (small and large targets only) adds two fields to each
answered item: `completion`, the model's output exactly as vLLM returned it,
and `completion_tokens`, the text of each token it generated, from vLLM's
logprobs. The linear probe reads activations for that exact text
(docs/PROBE.md). The completion is reply text and may quote the message, so
keep these files out of git: name them *completions*.jsonl, which .gitignore
skips. The mock has no raw completion, so both are null.

Failed calls come in two kinds, and both count as wrong:
- Final: what a customer would have got. Invalid output from the model
  (`BackendOutputError`), `unavailable` for a 503 from the gateway, or
  `HTTP422` (or `HTTP413`) for a message the gateway refuses, such as an
  empty one. The small and large targets refuse the same messages with
  `HTTP422`, so every target scores the same rows. A rerun keeps these.
- Retried: a problem with the harness or the stack, such as a timeout, a
  refused connection, or any other status (401, 404, 429, 502). A rerun sends
  these messages again.

The gateway target changes the stack it runs against (the monitor counts every
reply, and requests are stored), so it refuses any host but localhost unless
--allow-remote is given. Never run it on the deployment testers use. Turn the
gateway's rate limit off on that stack (APP_RATE_LIMIT_PER_MINUTE=0), or most
calls get a 429 and have to be sent again.
"""

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from pydantic import TypeAdapter, ValidationError

from app_assignment_1.backends import MockBackend
from app_assignment_1.evaluation import (
    BANKING77_SHA256,
    BANKING77_URL,
    CACHE_DIR,
    Dataset,
    Message,
    confusions,
    escalation_sweep,
    oracle,
    parse_banking77,
    parse_labelled_csv,
    reply_format_errors,
    score,
    sha256,
    stratified_sample,
)
from app_assignment_1.intents import load_intents
from app_assignment_1.labels import UNKNOWN, LabelSet, load_labels
from app_assignment_1.schemas import (
    BackendConfig,
    BackendReply,
    ChatRequest,
    PolicyCard,
)
from app_assignment_1.vllm import BackendOutputError, VLLMBackend, build_system_prompt

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config"
ROUTES = {"small": "standard", "large": "complex"}
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")

Item = dict[str, Any]
Call = Callable[[Message], Awaitable[Item]]


def load_config() -> tuple[LabelSet, dict[str, PolicyCard], list[BackendConfig]]:
    """Load the labels, policy cards and backend configs."""
    labels = load_labels(CONFIG / "labels.json")
    cards = TypeAdapter(dict[str, PolicyCard]).validate_json(
        (CONFIG / "policy_cards.json").read_text()
    )
    backends = TypeAdapter(list[BackendConfig]).validate_json(
        (CONFIG / "backends.json").read_text()
    )
    return labels, cards, backends


def banking77_test(labels: LabelSet, cache: Path = ROOT / CACHE_DIR) -> Dataset:
    """Load the Banking77 test set, downloading it to the cache if needed."""
    expected = BANKING77_SHA256["test"]
    path = cache / f"banking77-test-{expected[:12]}.csv"
    if path.exists() and sha256(path.read_bytes()) == expected:
        body = path.read_bytes()
    else:
        response = httpx.get(
            BANKING77_URL.format(name="test"), timeout=30, follow_redirects=True
        )
        body = response.raise_for_status().content
        if sha256(body) != expected:
            raise SystemExit("Banking77 test.csv does not match the pinned SHA-256")
        cache.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
    return Dataset("banking77-test", expected, tuple(parse_banking77(body, labels)))


def csv_dataset(path: Path, labels: LabelSet, split: str | None = None) -> Dataset:
    """Load a `text,intent` CSV as a dataset."""
    body = path.read_bytes()
    try:
        messages = parse_labelled_csv(body, labels, split)
    except ValueError as exc:
        raise SystemExit(f"{path}: {exc}") from None
    name = path.stem if split is None else f"{path.stem}:{split}"
    return Dataset(name, sha256(body), tuple(messages))


def git_commit() -> str:
    """Return the current commit, or `unknown`."""
    try:
        commit = (
            subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, check=True
            )
            .stdout.decode()
            .strip()
        )
        dirty = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=no"],
            cwd=ROOT,
            capture_output=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return commit + ("-dirty" if dirty else "")


def backend_call(
    backend: MockBackend | VLLMBackend,
    labels: LabelSet,
    cards: dict[str, PolicyCard],
    completions: bool = False,
) -> Call:
    """Build the call that sends a message to one backend. With
    `completions`, each item also keeps the raw completion and its tokens."""

    async def call(message: Message) -> Item:
        # The gateway's own input check, so both targets score the same rows:
        # it refuses an empty or over-long message, and strips the rest.
        """Send one message to the backend and return the item."""
        try:
            text = ChatRequest(message=message.text).message
        except ValidationError:
            raise MessageRejected() from None
        start = time.perf_counter()
        generated = await backend.generate(text)
        reply = BackendReply.model_validate(generated)
        errors = reply_format_errors(reply, labels, cards)
        return {
            "latency_ms": round((time.perf_counter() - start) * 1000, 1),
            "model": backend.config.name,
            "raw_intent": reply.intent if reply.intent in labels.names else None,
            "format_ok": not errors,
            "format_errors": errors,
            # Token confidence for the intent (confidence.py), what the gateway
            # compares with APP_ESCALATION_THRESHOLD; None when vLLM's logprobs
            # could not be read. A number, not text.
            "confidence": getattr(generated, "label_confidence", None),
            # What the customer would see: a failed check gets the fallback
            # apology, which carries `unknown`.
            "predicted": UNKNOWN if errors else reply.intent,
        } | (
            {
                "completion": getattr(generated, "raw_completion", None),
                "completion_tokens": getattr(generated, "completion_token_texts", None),
            }
            if completions
            else {}
        )

    return call


def gateway_call(client: httpx.AsyncClient) -> Call:
    """Build the call that sends a message through `/v1/chat`."""

    async def call(message: Message) -> Item:
        """Send one message through the gateway and return the item."""
        start = time.perf_counter()
        response = await client.post("/v1/chat", json={"message": message.text})
        if response.status_code in GatewayAnswered.STATUSES:
            raise GatewayAnswered(response.status_code)
        response.raise_for_status()
        body = response.json()
        trace = body["trace"]
        return {
            "latency_ms": round((time.perf_counter() - start) * 1000, 1),
            "model": trace["model"],
            "route": trace["route"],
            "router": trace["router"],
            "request_id": body.get("id"),
            "prompt_version": trace.get("prompt_version"),
            "settings_version": trace.get("settings_version"),
            "reply_source": trace["reply_source"],
            "format_ok": trace["format_check"] == "passed",
            "format_errors": trace["format_errors"],
            "fallback_reason": trace["fallback_reason"],
            "controller_action": trace["controller_action"],
            "predicted": body["intent"],
        }

    return call


class GatewayAnswered(Exception):
    """The gateway answered with an error status about this message: what the
    customer got.

    503: no backend could answer. 422 or 413: it refused the message (empty,
    or too long). Any other status, such as 401 for a missing token, 404 for a
    wrong --base-url path, 429 or a 502 from the proxy, is about the harness
    or the stack, not the message, so it is retried like a refused
    connection."""

    STATUSES = (413, 422, 503)

    def __init__(self, status: int) -> None:
        """Keep the HTTP status the gateway answered with."""
        super().__init__(status)
        self.code = "unavailable" if status == 503 else f"HTTP{status}"


class MessageRejected(Exception):
    """A direct target refusing a message the gateway would refuse with 422."""

    code = "HTTP422"


# Failures that belong to the system being measured, not to the harness. They
# are kept as results; every other exception is retried on the next run.
FINAL_ERRORS: tuple[type[Exception], ...] = (
    GatewayAnswered,
    MessageRejected,
    BackendOutputError,
)


def error_code(exc: Exception) -> str:
    # The type or status only: provider messages can echo the input.
    """Return a short code for an exception, never its text."""
    if isinstance(exc, GatewayAnswered | MessageRejected):
        return exc.code
    if isinstance(exc, httpx.HTTPStatusError):
        # The status says what to fix: 401 a token, 404 the URL, 429 the
        # gateway's rate limit, 502 the proxy.
        return f"HTTP{exc.response.status_code}"
    return type(exc).__name__


def read_results(path: Path) -> tuple[dict[str, Any], list[Item]]:
    """Read a results file: its header and its items."""
    header: dict[str, Any] | None = None
    items: dict[int, Item] = {}
    lines = path.read_text(encoding="utf-8").splitlines()
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            if number == len(lines):
                # Cut off by a kill or a full disk; a rerun sends that row again.
                print(f"{path}: skipping a cut-off last line", file=sys.stderr)
                continue
            raise SystemExit(f"{path} line {number} is not valid JSON") from None
        if record["type"] == "run":
            header = header or record
        else:
            items[record["row"]] = record  # a rerun row replaces the earlier one
    if header is None:
        raise SystemExit(f"{path} has no run line")
    return header, [items[row] for row in sorted(items)]


async def run_items(
    messages: list[Message],
    call: Call,
    write: Callable[[Item], None],
    concurrency: int,
    model: str | None = None,
) -> None:
    """Send every message with a bounded number in flight and write each item."""
    limit = asyncio.Semaphore(concurrency)
    done = 0

    async def one(message: Message) -> None:
        """Send one message and write its item."""
        nonlocal done
        async with limit:
            item: Item = {"type": "item", "row": message.row, "gold": message.gold}
            try:
                item |= await call(message)
                item["error"] = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                item |= {
                    "model": model,
                    "predicted": None,
                    "error": error_code(exc),
                    "final": isinstance(exc, FINAL_ERRORS),
                }
            write(item)
            done += 1
            if done % 100 == 0 or done == len(messages):
                print(f"  {done}/{len(messages)}", file=sys.stderr)

    await asyncio.gather(*(one(message) for message in messages))


def vllm_key() -> str:
    """The vLLM key from the environment, stripped as the gateway stores it (#132).

    vLLM compares "Bearer <key>" exactly, and a CRLF key file read with
    $(cat file) keeps its "\\r". Never put the key in an error message.
    """
    key = os.environ.get("VLLM_API_KEY", "").strip()
    if not key:
        raise SystemExit(
            "Set VLLM_API_KEY (on the CPU instance: "
            "export VLLM_API_KEY=$(cat ~/.vllm_api_key))"
        )
    if not all("!" <= char <= "~" for char in key):
        raise SystemExit(
            "VLLM_API_KEY must be printable ASCII with no spaces or control "
            "characters inside it"
        )
    return key


async def run(args: argparse.Namespace) -> int:
    """Run the `run` command: send messages to one target and save the results."""
    labels, cards, backends = load_config()
    dataset = (
        csv_dataset(args.dataset_csv, labels, args.split)
        if args.dataset_csv
        else banking77_test(labels)
    )
    messages = list(dataset.messages)
    if args.limit:
        messages = messages[: args.limit]
    sample = None
    if args.sample:
        messages = stratified_sample(messages, args.sample, args.seed)
        sample = {"size": len(messages), "seed": args.seed}

    header: dict[str, Any] = {
        "type": "run",
        "dataset": dataset.name,
        "dataset_sha256": dataset.sha256,
        "dataset_size": len(dataset.messages),
        "target": args.target,
        # Where the calls went (no key), so a resume can't mix two servers.
        "base_url": None if args.mock else args.base_url,
        "option_set_version": labels.option_set_version,
        # A random sample is its own run: a file never mixes it with others.
        "sample": sample,
        # Whether items keep the raw completion; a file never mixes the two.
        "completions": args.save_completion,
    }
    client: httpx.AsyncClient | None = None
    if args.target == "gateway" and args.save_completion:
        raise SystemExit(
            "--save-completion needs the small or large target: the gateway "
            "does not return the model's raw completion"
        )
    if args.target == "gateway":
        host = urlparse(args.base_url).hostname
        if host not in LOCAL_HOSTS and not args.allow_remote:
            raise SystemExit(
                f"Refusing {host}: the gateway target changes the stack it runs "
                "against. Pass --allow-remote for a stack no one else uses."
            )
        client = httpx.AsyncClient(base_url=args.base_url, timeout=60)
        call = gateway_call(client)
        header |= {"model": "routed", "mocked": None}
    else:
        config = next(b for b in backends if b.route == ROUTES[args.target])
        if args.mock:
            backend: MockBackend | VLLMBackend = MockBackend(
                config, load_intents(CONFIG / "intents.json"), cards
            )
        else:
            if not args.base_url:
                raise SystemExit("--base-url is required for a real model")
            key = vllm_key()
            client = httpx.AsyncClient(
                base_url=args.base_url,
                timeout=60,
                headers={"Authorization": f"Bearer {key}"},
            )
            backend = VLLMBackend(
                config,
                client,
                model=config.name,
                system_prompt=build_system_prompt(labels, cards),
                labels=labels,
                cards=cards,
            )
        call = (
            backend_call(backend, labels, cards, completions=True)
            if args.save_completion
            else backend_call(backend, labels, cards)
        )
        header |= {"model": config.name, "mocked": args.mock}
        if args.save_completion and isinstance(backend, VLLMBackend):
            header["system_prompt_sha256"] = sha256(backend.system_prompt.encode())

    out: Path = args.out
    done_rows: set[int] = set()
    if out.exists():
        old, items = read_results(out)
        keys = (
            "dataset",
            "dataset_sha256",
            "target",
            "base_url",
            "model",
            "mocked",
            "option_set_version",
            "sample",
            "completions",
            "system_prompt_sha256",
        )
        # Files from before --save-completion have no `completions` key.
        if any(
            old.get(key, False if key == "completions" else None) != header.get(key)
            for key in keys
        ):
            raise SystemExit(
                f"{out} holds a different run; use another --out to start a new one"
            )
        commit = git_commit()
        if old.get("git_commit") != commit:
            raise SystemExit(
                f"{out} was started at commit {old.get('git_commit')}, and this "
                f"checkout is at {commit}. Check out that commit to finish it, or "
                "use another --out to start a new run."
            )
        done_rows = {
            item["row"] for item in items if item["error"] is None or item.get("final")
        }
    todo = [m for m in messages if m.row not in done_rows]
    print(
        f"{dataset.name}: {len(messages)} messages, {len(messages) - len(todo)} "
        f"already done, target {args.target} ({header['model']})",
        file=sys.stderr,
    )

    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        body = out.read_bytes()
        if body and not body.endswith(b"\n"):
            start = body.rfind(b"\n") + 1
            try:
                json.loads(body[start:])
            except json.JSONDecodeError:
                # Cut off mid-write: drop it; its row is in `todo` and runs again.
                out.write_bytes(body[:start])
            else:
                # Complete, only missing its newline: keep it.
                out.write_bytes(body + b"\n")
    with out.open("a", encoding="utf-8") as file:
        if not done_rows and out.stat().st_size == 0:
            header |= {
                "git_commit": git_commit(),
                "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
            }
            file.write(json.dumps(header) + "\n")

        def write(item: Item) -> None:
            """Append one result item to the output file."""
            file.write(json.dumps(item) + "\n")
            file.flush()

        try:
            model = None if args.target == "gateway" else header["model"]
            await run_items(todo, call, write, args.concurrency, model)
        finally:
            if client is not None:
                await client.aclose()
    print_scores([out])
    return 0


def _fmt(value: float | None, digits: int = 3) -> str:
    """Format a number, or a dash if it is None."""
    return "-" if value is None else f"{value:.{digits}f}"


def is_direct(header: dict[str, Any]) -> bool:
    """A model called directly, so rows keep its answer before the check."""
    return header["target"] in ("small", "large")


def print_scores(paths: list[Path], top: int = 0) -> None:
    """Print the scores of one or more result files."""
    labels, _, _ = load_config()
    for path in paths:
        header, items = read_results(path)
        direct = is_direct(header)
        result = score(items, labels, direct=direct)
        low, high = result["accuracy_95ci"]
        sample = header.get("sample")
        expected = sample["size"] if sample else header["dataset_size"]
        coverage = f"{result['messages']}/{expected}"
        if sample:
            coverage += f" (sample of {header['dataset_size']}, seed {sample['seed']})"
        print(
            f"{path.name}: {header['dataset']}, target {header['target']} "
            f"({header['model']}{', mock' if header.get('mocked') else ''})\n"
            f"  messages {coverage}  accuracy {_fmt(result['accuracy'])} "
            f"(95% CI {_fmt(low)}-{_fmt(high)})  macro F1 {_fmt(result['macro_f1'])}\n"
            f"  errors {result['errors'] or 0}  format failures "
            f"{result['format_failures']}  predicted unknown "
            f"{result['predicted_unknown']}  models {result['models']}\n"
            f"  latency p50 {_fmt(result['latency_ms_p50'], 0)} ms  "
            f"p95 {_fmt(result['latency_ms_p95'], 0)} ms"
        )
        if result["format_errors_by_type"]:
            print(f"  format errors by type {result['format_errors_by_type']}")
        if result["intent_accuracy_before_check"] is not None:
            print(
                "  intent accuracy before the format check "
                f"{_fmt(result['intent_accuracy_before_check'])}  right intents "
                f"lost to the check {result['lost_to_format_check']}"
            )
        if top:
            worst = sorted(result["per_class_recall"].items(), key=lambda kv: kv[1])
            lowest = ", ".join(f"{label} {r:.2f}" for label, r in worst[:top])
            print(f"  lowest recall: {lowest}")
            print("  most common mistakes (gold -> answer, count):")
            for gold, answer, n in confusions(items, top, direct=direct):
                print(f"    {gold} -> {answer or '(no valid label)'}  {n}")
        retry = sum(bool(i.get("error")) and not i.get("final") for i in items)
        if result["messages"] < expected or retry:
            print(
                f"  incomplete ({retry} failed calls to retry): rerun the same "
                "command to finish it"
            )
        limited = sum(i.get("error") == "HTTP429" and not i.get("final") for i in items)
        if limited:
            print(
                f"  {limited} calls got a 429 from the gateway's rate limit: start "
                "the stack with APP_RATE_LIMIT_PER_MINUTE=0 (README, Offline "
                "evaluation), then rerun"
            )


def cmd_score(args: argparse.Namespace) -> int:
    """Run the `score` command."""
    if args.json:
        labels, _, _ = load_config()
        report = {}
        for path in args.files:
            header, items = read_results(path)
            report[str(path)] = {
                "run": header,
                "score": score(items, labels, direct=is_direct(header)),
                "confusions": confusions(
                    items, args.top or 20, direct=is_direct(header)
                ),
            }
        print(json.dumps(report, indent=2))
    else:
        print_scores(args.files, args.top)
    return 0


def read_pair(
    small_path: Path, large_path: Path
) -> tuple[dict[str, Any], list[Item], dict[str, Any], list[Item]]:
    """A small and a large results file over the same messages."""
    small_header, small = read_results(small_path)
    large_header, large = read_results(large_path)
    if (small_header["target"], large_header["target"]) != ("small", "large"):
        raise SystemExit("Pass the small results first, then the large results")
    for key in ("dataset", "dataset_sha256", "option_set_version", "mocked", "sample"):
        if small_header.get(key) != large_header.get(key):
            raise SystemExit(f"The two results differ in {key}")
    return small_header, small, large_header, large


def cmd_oracle(args: argparse.Namespace) -> int:
    """Run the `oracle` command."""
    labels, _, _ = load_config()
    small_header, small, large_header, large = read_pair(args.small, args.large)
    try:
        combined = oracle(small, large)
    except ValueError as exc:
        raise SystemExit(f"{exc}: run both targets over the same rows") from None
    result = score(combined, labels, direct=True)
    large_share = sum(item.get("model") == large_header["model"] for item in combined)
    print(
        f"oracle over {small_header['model']} and {large_header['model']}: "
        f"accuracy {_fmt(result['accuracy'])}  macro F1 {_fmt(result['macro_f1'])}  "
        f"large model on {large_share}/{len(combined)} messages"
    )
    retry = sum(bool(i.get("error")) and not i.get("final") for i in [*small, *large])
    if retry:
        print(f"  {retry} failed calls to retry: rerun both targets first")
    if args.out:
        header = {
            **small_header,
            "target": "oracle",
            "model": "oracle",
            # The two runs can come from different commits; keep both.
            "git_commit": {
                "small": small_header.get("git_commit"),
                "large": large_header.get("git_commit"),
            },
        }
        lines = [json.dumps(header)] + [json.dumps(item) for item in combined]
        args.out.write_text("\n".join(lines) + "\n")
    return 0


DEFAULT_THRESHOLDS = (0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 0.95, 0.99)


def parse_thresholds(text: str) -> list[float]:
    """Parse a comma-separated list of thresholds."""
    try:
        values = [float(part) for part in text.split(",") if part.strip()]
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a list of numbers: {text}") from None
    if not values or any(not 0 <= v <= 1 for v in values):
        raise argparse.ArgumentTypeError("thresholds are numbers from 0 to 1")
    return sorted(set(values))


def cmd_escalation(args: argparse.Namespace) -> int:
    """Run the `escalation` command."""
    labels, _, _ = load_config()
    small_header, small, large_header, large = read_pair(args.small, args.large)
    if not any("confidence" in item for item in small):
        raise SystemExit(
            f"{args.small.name} has no confidence scores: it was run before the "
            "runner recorded them. Run the small target again into a new file."
        )
    try:
        rows = escalation_sweep(small, large, args.thresholds, labels)
    except ValueError as exc:
        raise SystemExit(f"{exc}: run both targets over the same rows") from None
    scored = sum(
        item.get("error") is None
        and item.get("format_ok") is True
        and item.get("confidence") is not None
        for item in small
    )
    small_alone = score(small, labels)["accuracy"]
    large_alone = score(large, labels)["accuracy"]
    test_set = small_header["dataset"] == "banking77-test"
    retry = sum(bool(i.get("error")) and not i.get("final") for i in [*small, *large])
    if args.json:
        report = {
            "small": small_header,
            "large": large_header,
            "small_accuracy": small_alone,
            "large_accuracy": large_alone,
            "scored": scored,
            "messages": len(small),
            "thresholds": rows,
            "test_set": test_set,
            "failed_calls_to_retry": retry,
        }
        print(json.dumps(report, indent=2))
        return 0
    print(
        f"escalation from {small_header['model']} to {large_header['model']} on "
        f"{small_header['dataset']}, {len(small)} messages\n"
        f"  small alone {_fmt(small_alone)}  large alone {_fmt(large_alone)}  "
        f"small replies with a score {scored}/{len(small)} (the rest failed the "
        "call or the format check, or had no score, and never escalate)"
    )
    print("  threshold  accuracy  macro F1  escalated (share)  gained  lost")
    for row in rows:
        share = _fmt(row["large_share"], 2)
        print(
            # As given, not rounded: real scores sit near 1, so thresholds
            # such as 0.999 and 0.9999 must stay apart (the default is 2 places).
            f"  {row['threshold']!s:<9}  {_fmt(row['accuracy']):<8}  "
            f"{_fmt(row['macro_f1']):<8}  {row['escalated']:>9} ({share})  "
            f"{row['gained']:>6}  {row['lost']:>4}"
        )
    if test_set:
        print(
            "  This is the test set. Pick the threshold on the dev split "
            "(--dataset-csv data/banking77_split.csv --split dev) and only "
            "check it here."
        )
    if retry:
        print(f"  {retry} failed calls to retry: rerun both targets first")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Parse the arguments and run the chosen command."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("run", help="send each message to one target")
    p.add_argument("--target", choices=("small", "large", "gateway"), required=True)
    data = p.add_mutually_exclusive_group()
    data.add_argument(
        "--dataset", choices=("banking77-test",), default="banking77-test"
    )
    data.add_argument("--dataset-csv", type=Path, help="CSV with text,intent")
    p.add_argument(
        "--split", help="with --dataset-csv: only rows whose split column is this"
    )
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--base-url", help="vLLM server, or the gateway's public proxy")
    p.add_argument("--mock", action="store_true", help="use the mock model")
    pick = p.add_mutually_exclusive_group()
    pick.add_argument("--limit", type=int, help="only the first N messages")
    pick.add_argument(
        "--sample",
        type=int,
        help="N messages spread evenly over the intents (the files are sorted "
        "by intent, so --limit covers only the first few)",
    )
    p.add_argument("--seed", type=int, default=6700, help="seed for --sample")
    p.add_argument("--concurrency", type=int, default=4)
    p.add_argument("--allow-remote", action="store_true")
    p.add_argument(
        "--save-completion",
        action="store_true",
        help="keep each raw completion and its tokens, for the linear probe "
        "(reply text: keep the file out of git)",
    )

    s = sub.add_parser("score", help="score results files")
    s.add_argument("files", type=Path, nargs="+")
    s.add_argument("--json", action="store_true", help="full scores, per class too")
    s.add_argument(
        "--top",
        type=int,
        default=0,
        help="also list the N lowest-recall intents and the N most common "
        "mistakes (gold intent and the model's answer)",
    )

    o = sub.add_parser("oracle", help="combine small and large results")
    o.add_argument("small", type=Path)
    o.add_argument("large", type=Path)
    o.add_argument("--out", type=Path)

    e = sub.add_parser(
        "escalation",
        help="replay the gateway's low-confidence escalation at several thresholds",
    )
    e.add_argument("small", type=Path)
    e.add_argument("large", type=Path)
    e.add_argument(
        "--thresholds",
        type=parse_thresholds,
        default=list(DEFAULT_THRESHOLDS),
        help="comma-separated, 0 to 1 (default: "
        + ",".join(f"{v:g}" for v in DEFAULT_THRESHOLDS)
        + ")",
    )
    e.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    if args.command == "run":
        if args.split and not args.dataset_csv:
            parser.error("--split needs --dataset-csv")
        if args.target == "gateway":
            args.base_url = args.base_url or "http://127.0.0.1:8080"
            if args.mock:
                parser.error("--mock is for the small and large targets")
        return asyncio.run(run(args))
    if args.command == "score":
        return cmd_score(args)
    if args.command == "escalation":
        return cmd_escalation(args)
    return cmd_oracle(args)


if __name__ == "__main__":
    sys.exit(main())
