"""The real Qwen client: one OpenAI-style chat call to vLLM."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx
from loguru import logger

from app_assignment_1.confidence import ScoredReply, label_confidence
from app_assignment_1.labels import UNKNOWN, LabelSet
from app_assignment_1.retry import retry_async
from app_assignment_1.schemas import BackendConfig, BackendReply, PolicyCard

# The most facts an uncarded reply may list. The gateway drops them all;
# the bound only stops the list from running on (see build_reply_schema).
UNCARDED_MAX_FACTS = 3

# HTTP statuses that mean "try again": the server or a proxy in front of it is
# briefly unable, not that this request is wrong.
TRANSIENT_STATUSES = frozenset({429, 502, 503, 504})


class BackendCallError(Exception):
    """The backend returned an HTTP error or the request failed.

    `transient` is True when repeating the call may succeed: a refused or
    reset connection, or a 429, 502, 503 or 504. `retry_after` is the seconds
    the server asked us to wait, when it said.
    """

    def __init__(
        self,
        message: str = "",
        *,
        transient: bool = False,
        retry_after: float | None = None,
    ) -> None:
        """Set the message and the retry hints."""
        super().__init__(message)
        self.transient = transient
        self.retry_after = retry_after


class BackendTimeoutError(TimeoutError):
    """The backend call timed out. Repeating it is allowed."""

    transient = True
    retry_after = None


class BackendOutputError(Exception):
    """The backend returned an invalid completion."""


def is_transient(exc: Exception) -> bool:
    """Whether a failed call is worth repeating."""
    return bool(getattr(exc, "transient", False))


def _retry_after(exc: Exception) -> float | None:
    """The wait a server asked for, in seconds."""
    value = getattr(exc, "retry_after", None)
    return value if isinstance(value, float) else None


def parse_retry_after(
    value: str | None, now: Callable[[], datetime] | None = None
) -> float | None:
    """Seconds to wait from a Retry-After header, in either form: whole
    seconds, or an HTTP date (turned into a delay from the current UTC time;
    a date already past gives 0). Anything unreadable gives None (back off as
    usual). `now` is for tests."""
    if value is None:
        return None
    text = value.strip()
    try:
        seconds = float(text)
    except ValueError:
        seconds = None
    if seconds is not None:
        return seconds if 0 <= seconds < float("inf") else None
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    current = now() if now is not None else datetime.now(UTC)
    return max(0.0, (when - current).total_seconds())


def build_system_prompt(labels: LabelSet, cards: dict[str, PolicyCard]) -> str:
    """Build the classification prompt from the labels and policy cards."""
    label_text = "\n".join(
        f"- {item.label}: {item.description}" for item in labels.items
    )
    card_facts = json.dumps(
        {label: card.facts for label, card in cards.items()},
        ensure_ascii=False,
    )

    return (
        "You are a support assistant for a fictional bank.\n"
        "Choose exactly one intent from the list below. "
        "Choose unknown if the message is ambiguous or no label fits.\n"
        "Return one JSON object with intent, reply, and policy_facts.\n"
        "If the intent is unknown, ask the customer to describe their banking "
        "problem and return an empty policy_facts list.\n"
        "If the intent has a policy card, answer using only that card's facts. "
        "In policy_facts, list only the facts you used, copied from the card.\n"
        "For any other intent, return an empty reply and an empty "
        "policy_facts list.\n\n"
        f"Allowed intents:\n{label_text}\n\n"
        f"Policy card facts by intent:\n{card_facts}"
    )


def build_reply_schema(
    labels: LabelSet, cards: dict[str, PolicyCard]
) -> dict[str, Any]:
    """The JSON schema vLLM constrains each reply to, one branch per case.

    The gateway's format check (service.py, `Gateway._shape`) rejects facts
    that are not on the chosen intent's card. Putting the same rule in the
    schema means the model cannot produce those replies (#125):

    - each intent with a policy card gets its own branch, whose
      `policy_facts` must be one or more of that card's facts, word for word;
    - every other intent shares one branch whose `policy_facts` may list up
      to UNCARDED_MAX_FACTS facts from any card;
    - `unknown` has no `policy_facts`.

    The uncarded branch allows facts because the gateway drops them without
    failing the reply (#127). With an empty list forced instead, the model
    often wanted to cite a neighbouring card's fact after `[`, could not, and
    wrote whitespace until it hit `max_tokens`: 84 large-model cut-offs on
    the #161 test-set run, all on uncarded intents. The bound keeps the list
    from looping.

    Carded and `unknown` replies must be non-empty only because the prompt
    asks the model to write one; the gateway replaces that text, so this can
    change together with the prompt.
    """
    missing = sorted(set(cards) - labels.names)
    if missing:
        raise ValueError(f"Policy cards for unknown labels: {', '.join(missing)}")

    def branch(
        intents: list[str], reply: dict[str, Any], facts: dict[str, Any]
    ) -> dict[str, Any]:
        """One anyOf branch: the intents it covers and its reply and facts rules."""
        return {
            "type": "object",
            "additionalProperties": False,
            "required": ["intent", "reply", "policy_facts"],
            "properties": {
                "intent": {"type": "string", "enum": intents},
                "reply": reply,
                "policy_facts": facts,
            },
        }

    text = {"type": "string", "minLength": 1}
    no_facts = {"type": "array", "items": {"type": "string"}, "maxItems": 0}
    any_card_facts = {
        "type": "array",
        "maxItems": UNCARDED_MAX_FACTS,
        "items": {
            "type": "string",
            "enum": sorted({fact for card in cards.values() for fact in card.facts}),
        },
    }
    carded = [
        branch(
            [name],
            text,
            {
                "type": "array",
                "minItems": 1,
                "items": {"type": "string", "enum": list(cards[name].facts)},
            },
        )
        for name in sorted(cards)
    ]
    uncarded = sorted(labels.names - set(cards) - {UNKNOWN})
    return {
        "anyOf": [
            *carded,
            branch(uncarded, {"type": "string"}, any_card_facts),
            branch([UNKNOWN], text, no_facts),
        ]
    }


class VLLMBackend:
    """A backend that asks a vLLM server for the intent and facts."""

    mocked = False

    def __init__(
        self,
        config: BackendConfig,
        client: httpx.AsyncClient,
        model: str,
        system_prompt: str,
        labels: LabelSet,
        cards: dict[str, PolicyCard],
        retry_attempts: int = 1,
        retry_base_seconds: float = 0.25,
        retry_max_seconds: float = 2.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        return_token_ids: bool = False,
    ) -> None:
        """Keep the HTTP client, model name, prompt and retry settings.
        `return_token_ids` asks vLLM for the prompt's and the reply's token
        IDs, which the live probe needs (probe_live.py)."""
        self.return_token_ids = return_token_ids
        self.retry_attempts = retry_attempts
        self.retry_base_seconds = retry_base_seconds
        self.retry_max_seconds = retry_max_seconds
        self.sleep = sleep
        self.config = config
        self.client = client
        self.model = model
        self.system_prompt = system_prompt
        self.reply_schema = build_reply_schema(labels, cards)

    async def ping(self) -> bool:
        """True if the vLLM server lists its models. No tokens are generated,
        so the readiness check can call it often."""
        try:
            response = await self.client.get("/v1/models", timeout=2)
        except httpx.HTTPError:
            return False
        return response.status_code == 200

    def _log_retry(self, attempt: int, exc: Exception, delay: float) -> None:
        """Say that a failed call will be repeated. Codes only, no text."""
        logger.warning(
            "Backend {} call {} failed ({}); retrying in {:.2f}s",
            self.config.name,
            attempt,
            type(exc).__name__,
            delay,
        )

    async def generate(self, message: str) -> BackendReply:
        """Ask the model for a reply, repeating the call after a transient
        failure (retry.py) and raising the typed error from the last try."""
        response = await retry_async(
            lambda: self._post(message),
            attempts=self.retry_attempts,
            base=self.retry_base_seconds,
            max_wait=self.retry_max_seconds,
            is_transient=is_transient,
            retry_after=_retry_after,
            on_retry=self._log_retry,
            sleep=self.sleep,
        )
        return self._parse(response)

    async def _post(self, message: str) -> httpx.Response:
        """One call to the server. HTTP and transport failures become
        BackendCallError or BackendTimeoutError."""
        try:
            response = await self.client.post(
                "/v1/chat/completions",
                json={
                    "model": self.model,
                    "max_tokens": 512,
                    "temperature": 0.0,
                    # Per-token log probabilities, for the intent's token
                    # confidence (confidence.py).
                    "logprobs": True,
                    "chat_template_kwargs": {"enable_thinking": False},
                    "messages": [
                        {"role": "system", "content": self.system_prompt},
                        {"role": "user", "content": message},
                    ],
                    "response_format": {
                        "type": "json_schema",
                        "json_schema": {
                            "name": "backend_reply",
                            "schema": self.reply_schema,
                        },
                    },
                }
                | ({"return_token_ids": True} if self.return_token_ids else {}),
            )
            response.raise_for_status()
        except httpx.TimeoutException:
            raise BackendTimeoutError("Backend call timed out") from None
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise BackendCallError(
                f"Backend returned HTTP {status}",
                transient=status in TRANSIENT_STATUSES,
                retry_after=parse_retry_after(exc.response.headers.get("Retry-After")),
            ) from None
        except httpx.TransportError:
            # Refused, reset or dropped connection: nothing was answered.
            raise BackendCallError("Backend request failed", transient=True) from None
        except httpx.RequestError:
            raise BackendCallError("Backend request failed") from None
        return response

    def _parse(self, response: httpx.Response) -> BackendReply:
        """Read the reply, its intent confidence and its token counts."""
        try:
            choice = response.json()["choices"][0]
            # A reply cut off at max_tokens is incomplete JSON. Say so, since
            # it needs a different fix from a model that writes bad JSON.
            if choice.get("finish_reason") == "length":
                raise BackendOutputError("Backend reply was cut off at max_tokens")
            content = choice["message"]["content"]
            reply = BackendReply.model_validate_json(content)
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            raise BackendOutputError("Backend returned invalid output") from None
        # A missing or unreadable logprobs block only loses the score.
        logprobs = choice.get("logprobs") if isinstance(choice, dict) else None
        tokens = logprobs.get("content") if isinstance(logprobs, dict) else None
        confidence = (
            label_confidence(content, tokens) if isinstance(tokens, list) else None
        )
        usage: Any = response.json().get("usage")
        return ScoredReply(
            **reply.model_dump(),
            label_confidence=confidence,
            prompt_tokens=_count(usage, "prompt_tokens"),
            completion_tokens=_count(usage, "completion_tokens"),
            raw_completion=content,
            completion_token_texts=_token_texts(tokens),
            prompt_token_ids=_ids(response.json().get("prompt_token_ids")),
            completion_token_ids=_ids(choice.get("token_ids")),
        )


def _ids(value: Any) -> list[int] | None:
    """A list of token IDs from vLLM, or None if absent or odd."""
    if not isinstance(value, list) or not all(
        isinstance(i, int) and not isinstance(i, bool) and i >= 0 for i in value
    ):
        return None
    return value


def _token_texts(tokens: Any) -> list[str] | None:
    """The text of each generated token from vLLM's logprobs, or None if any
    entry is unreadable: a partial list would not line up with the reply."""
    if not isinstance(tokens, list):
        return None
    texts: list[str] = []
    for token in tokens:
        text = token.get("token") if isinstance(token, dict) else None
        if not isinstance(text, str):
            return None
        texts.append(text)
    return texts


def _count(usage: Any, key: str) -> int | None:
    """A token count from vLLM's usage block, or None if absent or odd."""
    value = usage.get(key) if isinstance(usage, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else None
