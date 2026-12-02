"""Confidence scores for the small model's intent, used to escalate to the
large model when the small one looks unsure.

Today the only scorer is token confidence: the joint probability of the
intent label's tokens, from the logprobs vLLM returns with the reply. The
linear probe (probe.py, docs/PROBE.md) is meant to replace it only if it
passes the gate; until then it stays offline.
"""

import json
import math
import re
from collections.abc import Sequence
from typing import Any, Protocol

from app_assignment_1.schemas import BackendReply

# The opening of the intent value in the reply JSON. `intent` is the first
# field of BackendReply, so its tokens come before the reply text.
_INTENT_VALUE = re.compile(r'"intent"\s*:\s*"')


class EscalationScorer(Protocol):
    """A second escalation signal that can stand in for token confidence, such
    as the linear probe (docs/PROBE.md).

    The gateway calls `score` once per standard-route reply that passed the
    format check, with the customer's message and the small model's reply (a
    `ScoredReply` from the real backend). Return a number in [0, 1] where low
    means "the small model is unsure", the same direction as token confidence,
    or None when there is no score. The call runs inside the request, under a
    time limit; raising or timing out counts as no score, and the customer
    keeps the small model's reply. Never log or store the message.
    """

    async def score(self, message: str, reply: BackendReply) -> float | None:
        """Return the score for this reply, or None."""
        ...


class ScoredReply(BackendReply):
    """A backend reply with a confidence score for its intent. Not part of the
    JSON schema sent to the model; the backend fills it from logprobs."""

    label_confidence: float | None = None
    # Token counts from vLLM's usage block, for the request log.
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    # The completion exactly as vLLM returned it, and the text of each token
    # it generated (from logprobs, so the end-of-turn token is last). The
    # offline probe needs both to read the activations the model had
    # (docs/PROBE.md). The gateway never stores or logs them. None from the
    # mock, and the tokens are None when the logprobs are missing or odd.
    raw_completion: str | None = None
    completion_token_texts: list[str] | None = None
    # The token IDs vLLM read and generated, when the backend asked for them
    # (`return_token_ids`, only when the probe scorer is installed). The live
    # probe sends them to its scoring server (probe_live.py). Never stored or
    # logged.
    prompt_token_ids: list[int] | None = None
    completion_token_ids: list[int] | None = None


def intent_value_span(content: str) -> tuple[int, int] | None:
    """Return the character bounds of an unambiguous JSON intent value."""
    matches = _INTENT_VALUE.findall(content)
    if len(matches) != 1:
        # None, or the key twice: the gateway keeps the last one, so the first
        # one's tokens would score a label it drops.
        return None
    match = _INTENT_VALUE.search(content)
    assert match is not None
    start = match.end()
    try:
        # Find where the JSON string ends, escapes included; start - 1 is the
        # opening quote.
        _, end = json.JSONDecoder().raw_decode(content, start - 1)
    except ValueError:
        return None
    # `end` is just past the closing quote; the value itself ends one before.
    end -= 1
    if end <= start:
        return None
    return start, end


def label_confidence(content: str, tokens: Sequence[Any]) -> float | None:
    """Joint probability of the tokens that spell the intent value.

    `tokens` is vLLM's `choices[0].logprobs.content`: one object per output
    token, with `token` and `logprob`. A token counts when any of its
    characters fall inside the intent value, so a token that also holds the
    closing quote still counts. Whole tokens after the end of `content`, such
    as the end-of-turn token vLLM includes, are dropped first. Returns None
    when the tokens do not then spell `content` exactly, a log probability is
    above 0, or the value cannot be found, rather than guess.
    """
    try:
        texts = [str(item["token"]) for item in tokens]
        raw = [item["logprob"] for item in tokens]
        # A JSON true or false is not a log probability (float(False) is 0.0,
        # a score of 1.0).
        if any(isinstance(value, bool) for value in raw):
            return None
        logprobs = [float(value) for value in raw]
    except (KeyError, TypeError, ValueError, OverflowError):
        # OverflowError: a JSON integer too large for a float.
        return None
    # A log probability is never above 0. A larger value is a malformed block,
    # and exp() of it can overflow; better no score than a wrong one.
    if any(logprob > 0 for logprob in logprobs):
        return None
    joined = "".join(texts)
    if joined != content:
        # vLLM's logprobs also hold the token that ended the turn, such as
        # Qwen's `<|im_end|>`, which is not part of the content. Drop whole
        # tokens past the end of the content; any other mismatch, or a token
        # that straddles the end, still gives no score.
        if not joined.startswith(content):
            return None
        length = keep = 0
        while length < len(content):
            length += len(texts[keep])
            keep += 1
        if length != len(content):
            return None
        texts, logprobs = texts[:keep], logprobs[:keep]
    span = intent_value_span(content)
    if span is None:
        return None
    start, end = span
    total = 0.0
    offset = 0
    counted = False
    for text, logprob in zip(texts, logprobs, strict=True):
        token_start, offset = offset, offset + len(text)
        if offset > start and token_start < end:
            if math.isnan(logprob):
                return None
            total += logprob
            counted = True
    if not counted:
        return None
    try:
        return min(1.0, max(0.0, math.exp(total)))
    except OverflowError:
        return None
