"""Smoke test for one real vLLM server."""

import argparse
import asyncio
import os
from pathlib import Path

import httpx
from pydantic import TypeAdapter

from app_assignment_1.evaluation import reply_format_errors
from app_assignment_1.labels import LabelSet, load_labels
from app_assignment_1.schemas import BackendConfig, BackendReply, PolicyCard
from app_assignment_1.service import check_reply
from app_assignment_1.vllm import (
    BackendCallError,
    BackendOutputError,
    BackendTimeoutError,
    VLLMBackend,
    build_system_prompt,
)

CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"


def clean_key(key: str | None) -> str | None:
    """The key stripped, as the gateway stores it (#132): vLLM compares
    "Bearer <key>" exactly, and a CRLF key file read with $(cat file) keeps
    its "\\r". None if blank. Never put the key in an error message."""
    key = (key or "").strip()
    if not key:
        return None
    if not all("!" <= char <= "~" for char in key):
        raise SystemExit(
            "The vLLM API key must be printable ASCII with no spaces or control "
            "characters inside it"
        )
    return key


def check(
    route: str, reply: BackendReply, labels: LabelSet, cards: dict[str, PolicyCard]
) -> list[str]:
    """Fail as the gateway would; return notes on what the gateway discards.

    The gateway's format check (`reply_format_errors`, the same rules the eval
    runner uses) decides: the intent, the facts and the reply built from the
    card. The model's own text is never shown, so since #131 a blank, long or
    placeholder text does not fail the reply; it is only noted here, as the
    gateway counts it in gateway_discarded_text_problems_total."""
    if reply.intent != "card_arrival":
        raise SystemExit(f"{route}: expected card_arrival, got {reply.intent!r}")
    errors = reply_format_errors(reply, labels, cards)
    if errors:
        raise SystemExit(f"{route}: the gateway would fail it: {', '.join(errors)}")
    problems = check_reply(reply.reply)
    if problems:
        return [f"the model's own text has {', '.join(problems)} (discarded)"]
    return []


async def main() -> None:
    """Call a vLLM server once and check the reply."""
    parser = argparse.ArgumentParser(description="Verify one live vLLM endpoint.")
    parser.add_argument("--route", choices=("standard", "complex"), required=True)
    parser.add_argument("--base-url", required=True, help="Server URL without /v1")
    parser.add_argument("--model", required=True, help="Model name exposed by vLLM")
    parser.add_argument(
        "--api-key",
        default=os.environ.get("VLLM_API_KEY"),
        help="vLLM API key (default: the VLLM_API_KEY environment variable)",
    )
    parser.add_argument(
        "--simulate",
        choices=("ok", "unavailable", "slow", "invalid_json"),
        help="Select a local stub response. Failure modes exit with an error.",
    )
    args = parser.parse_args()
    api_key = clean_key(args.api_key)
    base_url = httpx.URL(args.base_url)
    if base_url.query:
        parser.error("Pass the stub mode with --simulate instead of a URL query.")

    labels = load_labels(CONFIG_DIR / "labels.json")
    cards = TypeAdapter(dict[str, PolicyCard]).validate_json(
        (CONFIG_DIR / "policy_cards.json").read_text()
    )
    configs = TypeAdapter(list[BackendConfig]).validate_json(
        (CONFIG_DIR / "backends.json").read_text()
    )
    config = next(config for config in configs if config.route == args.route)

    try:
        async with httpx.AsyncClient(
            base_url=base_url,
            params={"simulate": args.simulate} if args.simulate else None,
            headers={"Authorization": f"Bearer {api_key}"} if api_key else None,
            timeout=0.5 if args.simulate == "slow" else 60.0,
        ) as client:
            backend = VLLMBackend(
                config,
                client,
                model=args.model,
                system_prompt=build_system_prompt(labels, cards),
                labels=labels,
                cards=cards,
            )
            reply = await backend.generate("When will my new bank card arrive?")
    except (BackendCallError, BackendTimeoutError, BackendOutputError) as exc:
        raise SystemExit(f"{args.route}: {type(exc).__name__}: {exc}") from None

    notes = check(args.route, reply, labels, cards)
    print(f"{args.route}: {args.model} returned a reply the gateway accepts.")
    for note in notes:
        print(f"{args.route}: note: {note}")
    print(reply.model_dump_json(indent=2))


if __name__ == "__main__":
    asyncio.run(main())
