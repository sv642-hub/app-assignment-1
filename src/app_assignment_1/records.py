"""Records the gateway writes for the semantic monitor.

Only the Jev assessment is defined so far. The backend response record waits on
the open points in PR 45 (see docs/JEV_QWEN_INTEGRATION_PLAN.md). Nothing in the
gateway writes these records yet; they will be saved through `Store`.
"""

import math
from collections.abc import Collection, Sequence
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from app_assignment_1.schemas import StrictModel

ROUTE_OPTIONS = frozenset({"standard", "complex"})
# The order both routers show the route options in today. Randomizing it is
# proposed in #86; each record says which order its call used.
ROUTE_ORDER = ("standard", "complex")
# Jev gives each probability to two decimals, so each value can be off by up to
# 0.005 and the total by up to 0.005 per option: 0.39 for the 78 intent labels.
MIN_PROBABILITY_TOTAL_TOLERANCE = 0.05
ROUNDING_ERROR_PER_OPTION = 0.005
# Two options can share the top probability. Allow for rounding when comparing.
TIE_TOLERANCE = 1e-9


def probability_total_tolerance(options: int) -> float:
    """How far from 1 the rounded probabilities of `options` options may add up."""
    return max(MIN_PROBABILITY_TOTAL_TOLERANCE, ROUNDING_ERROR_PER_OPTION * options)


class JevAssessment(StrictModel):
    """One answer to one question in a Jev call.

    Each message gets one combined Jev call with two Choice questions, `route`
    and `intent`, so a normal request writes two records with the same
    `call_id`. Latency and tokens belong to the whole call: count them once per
    `call_id`. The record never stores the customer's message.
    """

    request_id: UUID
    # Created by the gateway for each Jev HTTP call. Both answers share it.
    call_id: UUID
    question: Literal["route", "intent"]
    status: Literal["ok", "timeout", "error", "skipped"]
    finished_at: AwareDatetime
    mocked: bool
    # Which labels Jev chose from. Answers are only comparable within one set.
    option_set_version: str = Field(min_length=1)
    # Measured by the gateway for the whole call.
    latency_ms: float | None = Field(default=None, ge=0)
    # A short code such as rate_limited, never provider message text.
    error_type: str | None = Field(default=None, min_length=1)
    # Why Jev was not called. error_type stays empty, because nothing failed.
    skip_reason: Literal["circuit_open"] | None = None
    jev_model: str | None = Field(default=None, min_length=1)  # e.g. jev-1.14.0
    provider_request_id: str | None = None  # x-typesafe-request-id, if present
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    choice: str | None = None
    confidence: float | None = Field(default=None, ge=0, le=1)
    probabilities: dict[str, float] | None = None
    # The order the options were shown in, when the router reports it. Only
    # route records carry it: the intent options follow the label file, whose
    # order is part of `option_set_version`. None means unknown, for example
    # a failed call.
    option_order: list[str] | None = None

    @model_validator(mode="after")
    def check_status(self) -> "JevAssessment":
        """Check the status agrees with the fields set on the record."""
        if self.option_order is not None:
            if self.question != "route":
                raise ValueError("Only route records carry an option order")
            check_route_order(self.option_order)
        if (self.error_type is not None) != (self.status in ("timeout", "error")):
            raise ValueError("error_type is set exactly when the call failed")
        if (self.skip_reason is not None) != (self.status == "skipped"):
            raise ValueError("skip_reason is set exactly when Jev was skipped")
        answer = (self.choice, self.confidence, self.probabilities)
        if self.status != "ok":
            if any(value is not None for value in answer):
                raise ValueError("Only an ok answer has a choice")
            if self.status == "skipped":
                call_details = (
                    self.latency_ms,
                    self.jev_model,
                    self.provider_request_id,
                    self.input_tokens,
                    self.output_tokens,
                )
                if any(value is not None for value in call_details):
                    raise ValueError("A skipped question made no call")
            return self
        if any(value is None for value in answer):
            raise ValueError(
                "An ok answer needs a choice, confidence and probabilities"
            )
        if (
            self.jev_model is None
            or self.input_tokens is None
            or self.output_tokens is None
        ):
            raise ValueError("An ok answer needs the model and token counts")
        assert self.choice is not None and self.probabilities is not None
        check_probabilities(self.choice, self.probabilities)
        if self.question == "route":
            check_options(self, ROUTE_OPTIONS)
        return self


def check_route_order(order: Sequence[str] | None) -> None:
    """Raise unless `order` is None or each route option exactly once."""
    if order is not None and (
        len(order) != len(ROUTE_OPTIONS) or set(order) != ROUTE_OPTIONS
    ):
        raise ValueError("The route order lists standard and complex once each")


def check_probabilities(choice: str, probabilities: dict[str, float]) -> None:
    """Raise unless the probabilities are valid and the choice is a top option."""
    values = list(probabilities.values())
    if not all(math.isfinite(value) and 0 <= value <= 1 for value in values):
        raise ValueError("Each probability must be a number from 0 to 1")
    tolerance = probability_total_tolerance(len(values)) + TIE_TOLERANCE
    if abs(sum(values) - 1) > tolerance:
        raise ValueError("Probabilities must add up to about 1")
    if choice not in probabilities:
        raise ValueError("The choice must be one of the options")
    if probabilities[choice] < max(values) - TIE_TOLERANCE:
        raise ValueError("The choice must have the highest probability")


def check_options(record: JevAssessment, options: Collection[str]) -> None:
    """Raise unless an ok answer's probabilities cover exactly the options asked.

    The intent options come from the label file, which the record does not
    know, so the caller passes them in.
    """
    if record.status != "ok" or record.probabilities is None:
        return
    if set(record.probabilities) != set(options):
        raise ValueError(f"The {record.question} answer must cover the options asked")


CALL_FIELDS = (
    "request_id",
    "call_id",
    "mocked",
    "latency_ms",
    "jev_model",
    "provider_request_id",
    "input_tokens",
    "output_tokens",
)


def check_call(records: Sequence[JevAssessment]) -> None:
    """Raise unless the records are one route and one intent answer from one call.

    The gateway copies the call's details into both records, even when only one
    answer was valid, so the two must agree on them. Skipping applies to the
    whole call.
    """
    if sorted(record.question for record in records) != ["intent", "route"]:
        raise ValueError("A Jev call has one route and one intent answer")
    first, second = records
    for field in CALL_FIELDS:
        if getattr(first, field) != getattr(second, field):
            raise ValueError(f"Both answers from one call must share {field}")
    if (first.status == "skipped") != (second.status == "skipped"):
        raise ValueError("Jev is skipped for the whole call or not at all")


class ReplyCheck(StrictModel):
    """The second Jev call, made after the model answered.

    Jev sees the customer's message and the reply the customer got, and answers
    the route and intent questions again plus whether the reply fits. The
    `*_first` fields repeat the first call's answers (before the model) so one
    row holds both sides of the comparison. A side is None when that call gave
    no valid answer, and the matching `*_agrees` is then None too, not False.
    The record never stores the message or the reply.
    """

    request_id: UUID
    call_id: UUID
    status: Literal["ok", "timeout", "error"]
    finished_at: AwareDatetime
    mocked: bool
    option_set_version: str = Field(min_length=1)
    latency_ms: float = Field(ge=0)
    error_type: str | None = Field(default=None, min_length=1)
    jev_model: str | None = Field(default=None, min_length=1)
    provider_request_id: str | None = None
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    route_first: str | None = None
    route_second: str | None = None
    intent_first: str | None = None
    intent_second: str | None = None
    # "fits" or "does_not_fit", and Jev's confidence in that answer.
    reply_fit: Literal["fits", "does_not_fit"] | None = None
    reply_fit_confidence: float | None = Field(default=None, ge=0, le=1)
    route_agrees: bool | None = None
    intent_agrees: bool | None = None

    @model_validator(mode="after")
    def check_record(self) -> "ReplyCheck":
        """Check the status agrees with the fields set on the record."""
        if (self.error_type is not None) != (self.status != "ok"):
            raise ValueError("error_type is set exactly when the call failed")
        if self.status != "ok":
            answers = (
                self.route_second,
                self.intent_second,
                self.reply_fit,
                self.reply_fit_confidence,
                self.route_agrees,
                self.intent_agrees,
                self.jev_model,
                self.input_tokens,
                self.output_tokens,
            )
            if any(value is not None for value in answers):
                raise ValueError("A failed call has no second answers")
            return self
        for first, second, agrees, name in (
            (self.route_first, self.route_second, self.route_agrees, "route"),
            (self.intent_first, self.intent_second, self.intent_agrees, "intent"),
        ):
            both = first is not None and second is not None
            if both != (agrees is not None):
                raise ValueError(f"{name}_agrees needs both answers, and only then")
            if both and agrees != (first == second):
                raise ValueError(f"{name}_agrees must match the two answers")
        if (self.reply_fit is None) != (self.reply_fit_confidence is None):
            raise ValueError("reply_fit and its confidence go together")
        if self.jev_model is None or self.input_tokens is None:
            raise ValueError("An ok check needs the model and token counts")
        return self


class ProbeScore(StrictModel):
    """One live probe score of a small-model reply (probe_live.py).

    `use` says why it was scored: `decision` on the request path with the
    escalation switch on probe, `fallback` on the request path while Jev was
    out, or `support` in the background for the monitor. A request-path score
    decided escalation unless it failed. `jev_intent` is Jev's intent answer
    from the same request, when it gave one, so the score sits next to Jev's
    view; `qwen_intent` is the small model's. Neither the message nor the
    reply is stored.
    """

    request_id: UUID
    finished_at: AwareDatetime
    use: Literal["decision", "fallback", "support"]
    mocked: bool
    status: Literal["ok", "no_input", "timeout", "error"]
    latency_ms: float = Field(ge=0)
    score: float | None = Field(default=None, ge=0, le=1)
    threshold: float = Field(gt=0, lt=1)
    qwen_intent: str
    jev_intent: str | None = None
    escalated: bool = False

    @model_validator(mode="after")
    def check_score(self) -> "ProbeScore":
        """A score is there exactly when the call answered."""
        if (self.score is not None) != (self.status == "ok"):
            raise ValueError("score is set exactly when status is ok")
        return self

    @property
    def jev_agrees(self) -> bool | None:
        """Whether Jev's intent matches the small model's; None without Jev."""
        return None if self.jev_intent is None else self.jev_intent == self.qwen_intent
