"""The #185 spike: read Qwen3-1.7B's activations from vLLM itself.

Option A in #185 turns on vLLM's hidden-state extraction so the probe can run
live. Before building it, this checks on the dev split that:

1. turning extraction on leaves the replies, their tokens and their token
   confidence as they were (against the saved run, and against a control rerun
   of the served model without extraction, which shows how much a rerun moves
   on its own);
2. it works with the reply's JSON schema (structured outputs) and with
   logprobs, as the gateway sends them;
3. vLLM's layer IDs line up with transformers' `model.layers.16`, the probe's
   layer, and the trained probe keeps its AUROC on vLLM's own activations;
4. and what it costs: latency and the size of each request's file.

Runs on the GPU host, against `compose.gpu-spike.yml` (see docs/PROBE.md,
"Live spike"). Each request goes through the gateway's own `VLLMBackend`, so
the request body is the gateway's, plus `kv_transfer_params`. vLLM writes one
safetensors file per request into RAM (`/dev/shm`); `run` reads it, keeps only
the vector at the intent label's last token, and deletes the file at once.

    uv run --extra probe python scripts/spike_hidden_states.py run \\
        eval/dev-small-completions.jsonl --base-url http://127.0.0.1:8003 \\
        --out eval/spike-dev-completions.jsonl \\
        --vectors data/cache/probe/spike-dev.npz
    uv run --extra probe python scripts/spike_hidden_states.py run \\
        eval/dev-small-completions.jsonl --base-url http://PRIVATE_IP:8001 \\
        --no-extract --limit 400 --out eval/control-dev-completions.jsonl
    uv run python scripts/spike_hidden_states.py compare \\
        eval/dev-small-completions.jsonl --spike eval/spike-dev-completions.jsonl \\
        --vectors data/cache/probe/spike-dev.npz \\
        --control eval/control-dev-completions.jsonl \\
        --dev-npz data/cache/probe/dev.npz --probe data/cache/probe/probe.npz \\
        --out eval/spike.json

The completions files hold reply text (`*completions*.jsonl`, ignored by git);
the `.npz` and the comparison hold numbers only.
"""

import argparse
import asyncio
import fcntl
import importlib
import importlib.util
import json
import os
import statistics
import subprocess
import sys
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import numpy as np
from pydantic import TypeAdapter

from app_assignment_1.config import get_settings
from app_assignment_1.evaluation import Message
from app_assignment_1.labels import load_labels
from app_assignment_1.probe import auroc
from app_assignment_1.probe_modellens import (
    DEFAULT_MODEL,
    DEFAULT_REVISION,
    INTENT_VALUE,
)
from app_assignment_1.schemas import BackendConfig, PolicyCard
from app_assignment_1.vllm import VLLMBackend, build_system_prompt

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CSV = ROOT / "data" / "banking77_split.csv"
# The layer IDs compose.gpu-spike.yml asks vLLM to save, in that order.
DEFAULT_LAYER_IDS = (15, 16, 17)


def load_script(name: str) -> ModuleType:
    """Import another script in scripts/ by name (they are not a package)."""
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    if spec is None or spec.loader is None:
        raise ImportError(name)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


probe_gate = load_script("probe_gate")
run_eval = load_script("run_eval")


class Capture(httpx.AsyncBaseTransport):
    """Adds `kv_transfer_params` to each chat request (unless `extract` is
    off) and keeps each response's JSON by its user message, so concurrent
    calls can be told apart. Everything else passes through unchanged."""

    def __init__(self, inner: httpx.AsyncBaseTransport, extract: bool):
        """Wrap `inner`, the transport that really sends the request."""
        self.inner = inner
        self.extract = extract
        self.responses: dict[str, dict[str, Any]] = {}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Send the request, rewritten for a chat call, and keep its answer."""
        if not request.url.path.endswith("/chat/completions"):
            return await self.inner.handle_async_request(request)
        body = json.loads(request.content)
        if self.extract:
            body["kv_transfer_params"] = {"include_output_tokens": True}
        key = body["messages"][-1]["content"]
        headers = [
            (name, value)
            for name, value in request.headers.raw
            if name.lower() != b"content-length"
        ]
        sent = httpx.Request(
            request.method,
            request.url,
            headers=headers,
            json=body,
            extensions=request.extensions,
        )
        response = await self.inner.handle_async_request(sent)
        content = await response.aread()
        try:
            self.responses[key] = json.loads(content)
        except ValueError:
            pass
        kept = [
            (name, value)
            for name, value in response.headers.raw
            if name.lower() not in (b"content-length", b"content-encoding")
        ]
        return httpx.Response(
            response.status_code, headers=kept, content=content, request=request
        )


def label_token(tokens: Sequence[str]) -> int | None:
    """Index of the last generated token of the intent value, by the same rule
    as `ModelLensExtractor.label_token_span`: the first token whose end reaches
    the value's end. None without an intent value."""
    text = "".join(tokens)
    match = INTENT_VALUE.search(text)
    if match is None or match.end(1) == match.start(1):
        return None
    end = 0
    for index, token in enumerate(tokens):
        end += len(token)
        if end >= match.end(1):
            return index
    return None


def response_tokens(response: dict[str, Any]) -> list[str]:
    """The generated tokens' text from a chat response's logprobs."""
    try:
        content = response["choices"][0]["logprobs"]["content"]
        return [str(entry["token"]) for entry in content]
    except (KeyError, IndexError, TypeError):
        return []


def read_states(path: Path) -> tuple[np.ndarray, np.ndarray]:
    """A vLLM hidden-states file: hidden states [tokens, layers, hidden] as
    float32, and token IDs. Needs torch and safetensors (the probe extra)."""
    load_file = importlib.import_module("safetensors.torch").load_file
    tensors = load_file(str(path))
    states = tensors["hidden_states"].float().numpy()
    ids = tensors["token_ids"].numpy()
    return states, ids


async def wait_for_write(lock: Path) -> bool:
    """True once vLLM's writer has released its exclusive lock on `lock`
    (or there is no lock file, when the connector runs without locks); False
    after `WRITE_TIMEOUT_SECONDS`."""
    deadline = time.monotonic() + WRITE_TIMEOUT_SECONDS
    try:
        handle = lock.open()
    except FileNotFoundError:
        return True
    with handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                if time.monotonic() > deadline:
                    return False
                await asyncio.sleep(0.005)
                continue
            fcntl.flock(handle, fcntl.LOCK_UN)
            return True


def git_commit() -> str | None:
    """The checkout's commit, recorded in the header like run_eval does."""
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"], capture_output=True, text=True, cwd=ROOT
        )
    except OSError:
        return None
    return out.stdout.strip() or None


# How long to wait for vLLM to finish writing a file before giving up on it.
WRITE_TIMEOUT_SECONDS = 30.0

STATS = (
    "file_tokens",
    "prompt_tokens",
    "completion_tokens",
    "label_index",
    "ids_match",
    "file_bytes",
    "read_ms",
    "write_wait_ms",
)


class Recorder:
    """Collects, for each reply, the label vector and the numbers about its
    file. Holds no text."""

    def __init__(
        self,
        layer_ids: Sequence[int],
        shm_dir: Path,
        tokenizer: Any,
        read: Any = read_states,
    ):
        """`shm_dir` is the host directory vLLM writes into; `tokenizer`
        (optional) checks the file's token IDs against the reply's tokens;
        `read` loads a file (tests pass a fake)."""
        self.layer_ids = list(layer_ids)
        self.shm_dir = shm_dir
        self.tokenizer = tokenizer
        self.read = read
        self.rows: list[int] = []
        self.vectors: list[np.ndarray] = []
        self.stats: dict[str, list[float]] = {key: [] for key in STATS}
        self.problems: dict[str, int] = {}

    def problem(self, name: str) -> None:
        """Count one reply whose vector could not be taken."""
        self.problems[name] = self.problems.get(name, 0) + 1

    async def take(self, row: int, response: dict[str, Any] | None) -> None:
        """Wait for vLLM to finish writing the file for one reply, read it,
        delete it and its lock file, and keep the label vector.

        vLLM answers before the file is written. Its connector holds an
        exclusive flock on `<file>.lock` until the write is done (it creates
        the lock before answering), so this takes a shared lock first, as
        vLLM's own `load_hidden_states` does, but without blocking the loop.
        """
        response = response or {}
        params = response.get("kv_transfer_params") or {}
        container_path = params.get("hidden_states_path")
        if not container_path:
            self.problem("no_hidden_states_path")
            return
        path = self.shm_dir / Path(str(container_path)).name
        lock = path.with_name(path.name + ".lock")
        start = time.perf_counter()
        try:
            if not await wait_for_write(lock):
                self.problem("write_timeout")
                return
            waited = time.perf_counter()
            size = path.stat().st_size
            states, ids = self.read(path)
        except (OSError, KeyError) as error:
            self.problem(f"unreadable: {type(error).__name__}")
            return
        finally:
            path.unlink(missing_ok=True)
            lock.unlink(missing_ok=True)
        write_wait_ms = (waited - start) * 1000
        read_ms = (time.perf_counter() - waited) * 1000
        usage = response.get("usage") or {}
        prompt = int(usage.get("prompt_tokens", -1))
        completion = int(usage.get("completion_tokens", -1))
        tokens = response_tokens(response)
        label = label_token(tokens)
        if states.ndim != 3 or states.shape[1] != len(self.layer_ids):
            self.problem(f"shape {list(states.shape)}")
            return
        if label is None or prompt < 0 or prompt + label >= states.shape[0]:
            self.problem("label_outside_file")
            return
        match = -1.0
        if self.tokenizer is not None:
            generated = [self.tokenizer.decode([int(i)]) for i in ids[prompt:]]
            match = float(generated == tokens[: len(generated)])
        self.rows.append(row)
        # A copy: a row of `states` is a view that would keep the whole file's
        # array (about 40 MB) alive for every reply.
        self.vectors.append(states[prompt + label].copy())
        values = (
            states.shape[0],
            prompt,
            completion,
            label,
            match,
            size,
            read_ms,
            write_wait_ms,
        )
        for key, value in zip(STATS, values, strict=True):
            self.stats[key].append(float(value))

    def save(self, path: Path, meta: dict[str, Any]) -> None:
        """Write the vectors and numbers; no text."""
        path.parent.mkdir(parents=True, exist_ok=True)
        hidden = self.vectors[0].shape[-1] if self.vectors else 0
        np.savez_compressed(
            path,
            meta=np.array(json.dumps(meta | {"problems": self.problems})),
            row=np.array(self.rows, dtype=np.int64),
            layer_ids=np.array(self.layer_ids),
            vectors=np.array(self.vectors, dtype=np.float32).reshape(
                len(self.rows), len(self.layer_ids), hidden
            ),
            **{key: np.array(values) for key, values in self.stats.items()},
        )


def load_tokenizer() -> Any:
    """Qwen3-1.7B's tokenizer at the served revision, or None if it cannot be
    loaded (then the token ID check is skipped and says so)."""
    try:
        transformers = importlib.import_module("transformers")
        return transformers.AutoTokenizer.from_pretrained(
            DEFAULT_MODEL, revision=DEFAULT_REVISION
        )
    except Exception as error:  # noqa: BLE001 - optional check, reported
        print(
            f"warning: no tokenizer, token IDs not checked ({error})", file=sys.stderr
        )
        return None


async def run_async(
    args: argparse.Namespace, transport: Any = None, recorder: Any = None
) -> int:
    """Send every usable message of the saved run again, through
    `VLLMBackend`, and write a completions file (plus vectors when
    extracting). `transport` and `recorder` are for tests."""
    header, items = probe_gate.read_completions(args.completions)
    messages: dict[int, Message] = probe_gate.load_messages(args.dataset_csv, header)
    prompt_check = probe_gate.check_prompt(args.completions, header)
    todo = [item for item in items if probe_gate.usable(item)]
    if args.limit:
        todo = todo[: args.limit]
    settings = get_settings()
    labels = load_labels(settings.labels_path)
    cards = TypeAdapter(dict[str, PolicyCard]).validate_json(
        settings.policy_cards_path.read_text()
    )
    configs = TypeAdapter(list[BackendConfig]).validate_json(
        settings.backends_path.read_text()
    )
    config = configs[0]
    capture = Capture(transport or httpx.AsyncHTTPTransport(), args.extract)
    client = httpx.AsyncClient(
        base_url=args.base_url,
        timeout=120,
        headers={"Authorization": f"Bearer {run_eval.vllm_key()}"},
        transport=capture,
    )
    backend = VLLMBackend(
        config,
        client,
        model=config.name,
        system_prompt=build_system_prompt(labels, cards),
        labels=labels,
        cards=cards,
    )
    call = run_eval.backend_call(backend, labels, cards, completions=True)
    if recorder is None and args.extract:
        recorder = Recorder(args.layer_ids, args.shm_dir, load_tokenizer())
    out_header = header | {
        "base_url": args.base_url,
        "git_commit": git_commit(),
        "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "system_prompt_sha256": prompt_check["system_prompt_sha256"],
        "spike": {
            "extract": args.extract,
            "layer_ids": list(args.layer_ids) if args.extract else None,
            "of": args.completions.name,
            "concurrency": args.concurrency,
        },
    }
    lines = [json.dumps(out_header)]
    limit = asyncio.Semaphore(args.concurrency)
    done = 0
    start = time.monotonic()

    async def one(item: dict[str, Any]) -> None:
        """Send one message and record its reply and file."""
        nonlocal done
        message = messages[item["row"]]
        text = probe_gate.prompt_of(message)
        async with limit:
            try:
                result: dict[str, Any] = await call(message)
            except Exception as error:  # noqa: BLE001 - recorded per row
                result = {"error": type(error).__name__}
        response = capture.responses.pop(text, None)
        if args.extract:
            await recorder.take(item["row"], response)
        lines.append(
            json.dumps(
                {"type": "item", "row": item["row"], "gold": message.gold} | result
            )
        )
        done += 1
        if done % 100 == 0 or done == len(todo):
            rate = done / max(time.monotonic() - start, 1e-9)
            print(f"  {done}/{len(todo)}  {rate:.1f}/s", file=sys.stderr)

    try:
        await asyncio.gather(*(one(item) for item in todo))
    finally:
        await client.aclose()
        if args.extract:
            # Anything left over (a reply that failed after vLLM wrote its
            # file) is deleted too: the directory is the spike's alone.
            for leftover in args.shm_dir.glob("*.safetensors"):
                leftover.unlink(missing_ok=True)
                recorder.problem("leftover_deleted")
            for lock in args.shm_dir.glob("*.safetensors.lock"):
                lock.unlink(missing_ok=True)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(args.out, 0o600)
    if args.extract:
        meta = {
            "completions": args.out.name,
            "dataset": header["dataset"],
            "items": len(recorder.rows),
            "tokenizer_checked": recorder.tokenizer is not None,
        }
        recorder.save(args.vectors, meta)
        print(json.dumps(meta | {"problems": recorder.problems}, indent=2))
    return 0


def by_row(path: Path) -> tuple[dict[str, Any], dict[int, dict[str, Any]]]:
    """A completions file's header and usable items, by row."""
    header, items = probe_gate.read_completions(path)
    return header, {item["row"]: item for item in items if probe_gate.usable(item)}


def quantiles(values: Sequence[float]) -> dict[str, float] | None:
    """Median, 95th percentile and maximum, or None for no values."""
    if len(values) == 0:
        return None
    ordered = sorted(float(v) for v in values)
    return {
        "median": statistics.median(ordered),
        "p95": ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))],
        "max": ordered[-1],
    }


def share(flags: Sequence[bool]) -> float:
    """The share of true values."""
    return sum(flags) / len(flags)


def agreement(
    saved: dict[int, dict[str, Any]], other: dict[int, dict[str, Any]]
) -> dict[str, Any]:
    """How far a rerun's replies are from the saved run's, on shared rows."""
    rows = sorted(set(saved) & set(other))
    if not rows:
        return {"rows": 0}
    gaps = [
        abs(float(saved[r]["confidence"]) - float(other[r]["confidence"])) for r in rows
    ]
    return {
        "rows": len(rows),
        "same_completion": share(
            [saved[r]["completion"] == other[r]["completion"] for r in rows]
        ),
        "same_tokens": share(
            [
                saved[r].get("completion_tokens") == other[r].get("completion_tokens")
                for r in rows
            ]
        ),
        "same_intent": share(
            [saved[r]["predicted"] == other[r]["predicted"] for r in rows]
        ),
        "confidence_gap": quantiles(gaps),
        "confidence_gap_over_0_05": share([g > 0.05 for g in gaps]),
    }


def latency(items: dict[int, dict[str, Any]]) -> dict[str, float] | None:
    """Latency quantiles in milliseconds, from the items."""
    return quantiles(
        [float(i["latency_ms"]) for i in items.values() if "latency_ms" in i]
    )


def cosine(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """Row-wise cosine similarity of two [n, hidden] arrays."""
    norms = np.linalg.norm(a, axis=1) * np.linalg.norm(b, axis=1)
    return np.asarray((a * b).sum(axis=1) / np.maximum(norms, 1e-12))


def file_summary(data: dict[str, Any], meta: dict[str, Any]) -> dict[str, Any]:
    """What the files held: token counts against the usage block, whether
    their token IDs spell the reply, their size and the time to read them."""
    count = len(data["row"])
    extra = data["file_tokens"] - data["prompt_tokens"] - data["completion_tokens"]
    return {
        "vectors": count,
        "problems": meta.get("problems", {}),
        "file_tokens_minus_prompt_and_completion": quantiles(list(extra)),
        "token_ids_match_reply": share(list(data["ids_match"] == 1))
        if meta.get("tokenizer_checked") and count
        else "not checked",
        "bytes": quantiles(list(data["file_bytes"])),
        "read_and_delete_ms": quantiles(list(data["read_ms"])),
        "wait_for_write_ms": quantiles(list(data["write_wait_ms"])),
    }


def compare(args: argparse.Namespace) -> int:
    """Compare the spike's replies and activations with the saved run, the
    control rerun and the transformers activations, and write the result."""
    _, saved = by_row(args.saved)
    spike_header, spike = by_row(args.spike)
    result: dict[str, Any] = {
        "spike_run": spike_header.get("spike"),
        "spike_vs_saved": agreement(saved, spike),
        "latency_ms": {"saved": latency(saved), "spike": latency(spike)},
    }
    if args.control:
        _, control = by_row(args.control)
        result["control_vs_saved"] = agreement(saved, control)
        result["spike_vs_saved_on_control_rows"] = agreement(
            {r: saved[r] for r in control if r in saved}, spike
        )
        result["latency_ms"]["control"] = latency(control)
    with np.load(args.vectors) as npz:
        data = {key: npz[key] for key in npz.files if key != "meta"}
        meta = json.loads(str(npz["meta"]))
    result["files"] = file_summary(data, meta)
    rows = [int(r) for r in data["row"]]
    vectors = data["vectors"]
    layer_ids = [int(i) for i in data["layer_ids"]]
    _, dev = probe_gate.load_set(args.dev_npz)
    with np.load(args.probe) as npz:
        weights = npz["weights"].astype(np.float64)
        bias = float(npz["bias"])
        probe_meta = json.loads(str(npz["meta"]))
    key = f"label_{probe_meta['layer']}"
    dev_index = {int(r): i for i, r in enumerate(dev["row"])}
    found = [i for i, r in enumerate(rows) if r in dev_index and r in spike]

    def reference(indices: list[int]) -> np.ndarray:
        """Transformers' vectors (of the saved reply) for these spike rows."""
        return np.array(
            [dev[key][dev_index[rows[i]]] for i in indices], dtype=np.float64
        ).reshape(len(indices), -1)

    # Rows where the spike's reply is token for token the saved one: both
    # engines then read the same text, so the vectors should match.
    same = [
        i
        for i in found
        if rows[i] in saved
        and spike[rows[i]].get("completion_tokens")
        == saved[rows[i]].get("completion_tokens")
    ]
    by_layer: dict[str, Any] = {}
    for j, layer_id in enumerate(layer_ids):
        sims = cosine(vectors[same, j].astype(np.float64), reference(same))
        by_layer[str(layer_id)] = quantiles(list(sims))
    best = max(layer_ids, key=lambda i: (by_layer[str(i)] or {}).get("median", -1.0))
    result["layers"] = {
        "compared_rows": len(same),
        "transformers": f"model.layers.{probe_meta['layer']}",
        "cosine_by_vllm_layer_id": by_layer,
        "matching_layer_id": best,
    }
    # The probe as trained on transformers' activations, applied to vLLM's.
    j = layer_ids.index(best)
    correct = [spike[rows[i]]["predicted"] == spike[rows[i]]["gold"] for i in found]
    vllm_logits = vectors[found, j].astype(np.float64) @ weights + bias
    hf_logits = reference(found) @ weights + bias
    confidence = [float(spike[rows[i]]["confidence"]) for i in found]
    result["probe"] = {
        "rows": len(found),
        "note": "correctness is the spike reply's; transformers' vectors are of "
        "the saved reply, so the rows where the two replies differ are not like "
        "for like",
        "auroc_on_vllm_activations": auroc(list(vllm_logits), correct),
        "auroc_on_transformers_activations": auroc(list(hf_logits), correct),
        "auroc_token_confidence": auroc(confidence, correct),
        "logit_correlation": float(np.corrcoef(vllm_logits, hf_logits)[0, 1]),
        "logit_gap": quantiles(list(np.abs(vllm_logits - hf_logits))),
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Parse the command line and run `run` or `compare`."""
    parser = argparse.ArgumentParser(description="The #185 vLLM extraction spike.")
    sub = parser.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run", help="resend the saved run's messages")
    r.add_argument("completions", type=Path, help="the saved dev completions file")
    r.add_argument("--base-url", required=True)
    r.add_argument("--out", type=Path, required=True)
    r.add_argument("--vectors", type=Path, help="where to save the label vectors")
    r.add_argument("--dataset-csv", type=Path, default=DEFAULT_CSV)
    r.add_argument("--shm-dir", type=Path, default=Path("/dev/shm/probe-spike"))
    r.add_argument(
        "--layer-ids", type=probe_gate.layer_list, default=list(DEFAULT_LAYER_IDS)
    )
    r.add_argument("--no-extract", dest="extract", action="store_false")
    r.add_argument("--limit", type=int, default=0)
    # The saved run used run_eval's default, 4.
    r.add_argument("--concurrency", type=int, default=4)
    c = sub.add_parser("compare", help="compare the spike with the saved run")
    c.add_argument("saved", type=Path)
    c.add_argument("--spike", type=Path, required=True)
    c.add_argument("--vectors", type=Path, required=True)
    c.add_argument("--control", type=Path)
    c.add_argument("--dev-npz", type=Path, required=True)
    c.add_argument("--probe", type=Path, required=True)
    c.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "run":
        if args.extract and args.vectors is None:
            parser.error("--vectors is required unless --no-extract")
        return asyncio.run(run_async(args))
    return compare(args)


if __name__ == "__main__":
    raise SystemExit(main())
