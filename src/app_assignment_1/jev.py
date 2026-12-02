"""The real Jev client: one TypeSafe System One call with two Choice questions.

`route` picks standard or complex; `intent` picks one of the 78 labels. Each
answer is checked on its own, so a bad intent answer does not lose the route.
A failure of the whole call raises `JevCallError`, and the gateway falls back to
the rule router. The app uses it when APP_JEV_MODE=real; the Qwen backends stay
mocked until APP_PROVIDER_MODE=real is built.

TypeSafe docs: https://docs.typesafe.ai/primitives/choice and
https://docs.typesafe.ai/api/errors
"""

import math
from typing import Any

import httpx
from pydantic import BaseModel, Field, ValidationError

from app_assignment_1.config import Settings
from app_assignment_1.labels import LabelSet
from app_assignment_1.records import ROUTE_OPTIONS, check_probabilities
from app_assignment_1.router import FIT_OPTIONS, JevAnswer, JevResult, ReplyCheckResult

SYSTEM_ONE_PATH = "/v1/systemone"
REQUEST_ID_HEADER = "x-typesafe-request-id"

ROUTE_INSTRUCTIONS = "How much care does this banking support message need?"
ROUTE_CRITERIA = {
    "standard": (
        "A routine request: a status check, a fee or rate question, or how-to "
        "steps. No money is missing, and there is no fraud or dispute."
    ),
    "complex": (
        "Money that is missing, wrong or charged twice; a lost, stolen or "
        "compromised card; a dispute or refund; or several problems in one "
        "message."
    ),
}
INTENT_INSTRUCTIONS = "Which banking support request is the customer making?"
FIT_INSTRUCTIONS = (
    "The text has a customer's banking support message and then the reply the "
    "customer received. Does the reply answer what the customer asked?"
)
FIT_CRITERIA = {
    "fits": "The reply is about what the customer asked and is a sensible answer.",
    "does_not_fit": (
        "The reply is about something else, ignores the question, or is a "
        "generic no-match or error reply."
    ),
}
REPLY_MARKER = "\n\nReply the customer received:\n"

# Status codes TypeSafe documents. Others are grouped as http_5xx or http_other.
DOCUMENTED_STATUSES = frozenset({400, 401, 413, 415, 422, 429, 529})


class JevCallError(Exception):
    """The whole Jev call failed. `error_type` is a short code; the message
    never holds provider text, the customer's message or the API key."""

    def __init__(self, error_type: str):
        """Keep the short error type, never the provider's text."""
        super().__init__(error_type)
        self.error_type = error_type


class JevTimeout(JevCallError, TimeoutError):
    """The HTTP client gave up waiting. The gateway counts it as jev_timeout."""


class _Usage(BaseModel):
    """Token counts TypeSafe reports for one call."""

    input_tokens: int = Field(ge=0, strict=True)
    output_tokens: int = Field(ge=0, strict=True)


class _SystemOneResponse(BaseModel):
    # Extra top-level fields are ignored, so a new provider field does not fail
    # every call.
    """The part of a TypeSafe system-one response the router reads."""

    model: str = Field(min_length=1, strict=True)
    answers: dict[str, Any]
    usage: _Usage


def build_questions(labels: LabelSet) -> dict[str, Any]:
    """The two Choice questions. Intent options keep the label file's order,
    which is part of `option_set_version`."""
    return {
        "route": {
            "type": "choice",
            "instructions": ROUTE_INSTRUCTIONS,
            "criteria": ROUTE_CRITERIA,
        },
        "intent": {
            "type": "choice",
            "instructions": INTENT_INSTRUCTIONS,
            "criteria": {item.label: item.description for item in labels.items},
        },
    }


def build_reply_questions(
    labels: LabelSet, reverse_options: bool = False
) -> dict[str, Any]:
    """The second call's questions: route and intent again, and reply fit.

    `reverse_options` lists the route options (`complex`, `standard`) and the
    fit options (`does_not_fit`, `fits`) in the opposite order, for the
    order-bias experiment (scripts/evaluate_jev_order.py). The 78 intent
    labels keep their order, which is part of `option_set_version`. The
    default is the order the gateway has always sent.
    """
    questions = build_questions(labels)
    fit_criteria = dict(FIT_CRITERIA)
    if reverse_options:
        questions["route"]["criteria"] = dict(reversed(ROUTE_CRITERIA.items()))
        fit_criteria = dict(reversed(FIT_CRITERIA.items()))
    return questions | {
        "fit": {
            "type": "choice",
            "instructions": FIT_INSTRUCTIONS,
            "criteria": fit_criteria,
        }
    }


def create_jev_http_client(
    settings: Settings, transport: httpx.AsyncBaseTransport | None = None
) -> httpx.AsyncClient:
    """One shared client for the app's lifetime. The caller closes it.

    The gateway's routing deadline is the real limit; this timeout is a backstop
    so an abandoned connection does not linger. No retries, and no redirects,
    so the key is only ever sent to the configured host.
    """
    if settings.jev_api_key is None or not settings.jev_api_key.get_secret_value():
        raise ValueError("The Jev client needs APP_JEV_API_KEY")
    return httpx.AsyncClient(
        base_url=str(settings.jev_base_url),
        headers={"Authorization": f"Bearer {settings.jev_api_key.get_secret_value()}"},
        timeout=httpx.Timeout(settings.jev_timeout_seconds),
        follow_redirects=False,
        transport=transport,
    )


class TypeSafeJevRouter:
    """Implements `Router` with one real Jev call per message."""

    mocked = False

    def __init__(
        self,
        client: httpx.AsyncClient,
        model: str,
        labels: LabelSet,
        reverse_reply_options: bool = False,
    ):
        """Keep the HTTP client, the model name, the label set and the option order."""
        self.option_set_version = labels.option_set_version
        self.client = client
        self.model = model
        self.questions = build_questions(labels)
        self.reply_questions = build_reply_questions(labels, reverse_reply_options)
        self.intent_options = frozenset(item.label for item in labels.items)

    async def _post(
        self, state: str, questions: dict[str, Any], timeout: float | None = None
    ) -> tuple[_SystemOneResponse, str | None]:
        """One System One call. Returns the checked body and the request ID.
        `timeout` replaces the shared client's timeout for this call."""
        body = {"model": self.model, "state": state, "questions": questions}
        try:
            if timeout is None:
                response = await self.client.post(SYSTEM_ONE_PATH, json=body)
            else:
                response = await self.client.post(
                    SYSTEM_ONE_PATH, json=body, timeout=timeout
                )
        except httpx.TimeoutException:
            raise JevTimeout("timeout") from None
        except httpx.RequestError:
            raise JevCallError("request_failed") from None
        if response.status_code != 200:
            raise JevCallError(_status_code(response.status_code))
        try:
            payload = response.json()
        except ValueError:
            raise JevCallError("bad_json") from None
        try:
            parsed = _SystemOneResponse.model_validate(payload)
        except ValidationError:
            raise JevCallError("bad_body") from None
        return parsed, response.headers.get(REQUEST_ID_HEADER) or None

    async def route(self, message: str) -> JevResult:
        """Ask TypeSafe the route and intent questions in one call."""
        parsed, request_id = await self._post(message, self.questions)
        return JevResult(
            route=_answer(parsed.answers.get("route"), ROUTE_OPTIONS),
            intent=_answer(parsed.answers.get("intent"), self.intent_options),
            mocked=False,
            jev_model=parsed.model,
            provider_request_id=request_id,
            input_tokens=parsed.usage.input_tokens,
            output_tokens=parsed.usage.output_tokens,
            route_order=list(self.questions["route"]["criteria"]),
        )

    async def check_reply(
        self, message: str, reply: str, timeout: float | None = None
    ) -> ReplyCheckResult:
        """The second call: the message and the reply the customer got. It
        sends both, so it is the slower call: `timeout` is its own limit, not
        the routing call's."""
        parsed, request_id = await self._post(
            f"{message}{REPLY_MARKER}{reply}", self.reply_questions, timeout
        )
        return ReplyCheckResult(
            route=_answer(parsed.answers.get("route"), ROUTE_OPTIONS),
            intent=_answer(parsed.answers.get("intent"), self.intent_options),
            fit=_answer(parsed.answers.get("fit"), FIT_OPTIONS),
            mocked=False,
            jev_model=parsed.model,
            provider_request_id=request_id,
            input_tokens=parsed.usage.input_tokens,
            output_tokens=parsed.usage.output_tokens,
        )


def _status_code(status: int) -> str:
    """Name an HTTP status for the error type, such as `http_500`."""
    if status in DOCUMENTED_STATUSES:
        return f"http_{status}"
    return "http_5xx" if status >= 500 else "http_other"


def _is_number(value: Any) -> bool:
    """Return True for an int or float that is not a bool."""
    return isinstance(value, int | float) and not isinstance(value, bool)


def _answer(raw: Any, options: frozenset[str]) -> JevAnswer:
    """Check one Choice answer. A bad answer becomes `error_type` only."""
    if raw is None:
        return JevAnswer(error_type="missing_answer")
    if not isinstance(raw, dict) or raw.get("type") != "choice":
        return JevAnswer(error_type="wrong_type")
    choice: Any = raw.get("choice")
    confidence: Any = raw.get("confidence")
    probabilities: Any = raw.get("probabilities")
    if (
        not isinstance(choice, str)
        or not _is_number(confidence)
        or not isinstance(probabilities, dict)
        or not all(_is_number(value) for value in probabilities.values())
    ):
        return JevAnswer(error_type="malformed_answer")
    if set(probabilities) != options:
        return JevAnswer(error_type="wrong_options")
    if not (math.isfinite(confidence) and 0 <= confidence <= 1):
        return JevAnswer(error_type="invalid_confidence")
    try:
        check_probabilities(choice, probabilities)
    except ValueError:
        return JevAnswer(error_type="invalid_probabilities")
    return JevAnswer(
        choice=choice,
        confidence=float(confidence),
        probabilities={key: float(value) for key, value in probabilities.items()},
    )
