"""The linear probe in the live gateway: Jev's fallback and support.

The probe estimates whether the small model's intent is right from the model's
own activation at the intent label's last token (docs/PROBE.md). In the gateway
it has two jobs, set by `APP_PROBE_MODE`:

- **Support** (`shadow` and `fallback`): after the customer has the reply, it
  scores each small-model reply in the background, for the monitor, next to
  Jev's intent answer. It never delays the customer.
- **Fallback** (`fallback` only): when Jev is out (the rule router routed the
  message), it scores the small model's reply on the request path, and the
  large model answers too when the score is below the threshold. If the probe
  is slow or down, escalation falls back to token confidence.

`VLLMProbeScorer` asks a separate vLLM server in pooling mode (`vllm-probe`,
`compose.gpu-probe.yml`) for the hidden state at the last token it is given:
the prompt's and the reply's token IDs exactly as the small model's server
returned them, up to the intent label's last token. The model is causal, so
that is the activation the small model had there. The gateway then applies the
weights in `config/probe.json`: 2,048 numbers and a bias. Nothing else runs in
the gateway, and no text is sent but the token IDs.
"""

import json
import math
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Protocol

import httpx
from pydantic import Field, field_validator, model_validator

from app_assignment_1.confidence import intent_value_span
from app_assignment_1.schemas import BackendReply, StrictModel

# Between the mock backend's two keyword scores (0.3 and 0.9), so a mock
# reply with no keyword match counts as unsure.
MOCK_THRESHOLD = 0.5


class ProbeError(Exception):
    """The scoring server failed or gave something unusable."""


class ProbeWeights(StrictModel):
    """The probe as `scripts/probe_live_fit.py export` writes it."""

    model: str = Field(min_length=1)
    served_model: str = Field(min_length=1)
    layer: int = Field(ge=0)
    representation: str
    hidden_size: int = Field(gt=0)
    bias: float = Field(allow_inf_nan=False)
    weights: list[float]
    score: str
    escalation_threshold: float = Field(gt=0, lt=1)
    escalation_share_on_dev: float = Field(gt=0, lt=1)
    gate: dict[str, Any]

    @field_validator("weights")
    @classmethod
    def finite(cls, weights: list[float]) -> list[float]:
        """Every weight must be a finite number."""
        if not all(math.isfinite(w) for w in weights):
            raise ValueError("weights must be finite")
        return weights

    @model_validator(mode="after")
    def sized(self) -> "ProbeWeights":
        """The weights must match the hidden size, and the gate must have
        passed: a probe that did not pass never goes live."""
        if len(self.weights) != self.hidden_size:
            raise ValueError("weights must have hidden_size entries")
        if self.gate.get("passed") is not True:
            raise ValueError("the probe did not pass its gate")
        return self

    def probability(self, vector: Sequence[float]) -> float:
        """sigmoid(weights . vector + bias): the chance the intent is right."""
        if len(vector) != self.hidden_size:
            raise ProbeError("vector has the wrong size")
        logit = self.bias + math.fsum(
            w * x for w, x in zip(self.weights, vector, strict=True)
        )
        if not math.isfinite(logit):
            raise ProbeError("score is not finite")
        if logit >= 0:
            return 1.0 / (1.0 + math.exp(-logit))
        z = math.exp(logit)
        return z / (1.0 + z)


def load_weights(path: Path) -> ProbeWeights:
    """Read and check `config/probe.json`."""
    return ProbeWeights.model_validate(json.loads(path.read_text(encoding="utf-8")))


def label_token_index(content: str, tokens: Sequence[str]) -> int | None:
    """Index of the last generated token that overlaps the intent value, or
    None when the tokens do not spell `content` or there is no single intent
    value. The same tokens `confidence.label_confidence` scores."""
    span = intent_value_span(content)
    if span is None or "".join(tokens)[: len(content)] != content:
        return None
    start, end = span
    position = 0
    last = None
    for index, token in enumerate(tokens):
        token_start, position = position, position + len(token)
        if token_start >= len(content):
            break  # the end-of-turn token, past the content
        if position > start and token_start < end:
            last = index
    return last


def probe_input(reply: BackendReply) -> list[int] | None:
    """The token IDs the scoring server reads: the prompt, then the reply up
    to the intent label's last token. None when the reply has no token IDs
    (a mock, or vLLM sent none) or no intent value."""
    prompt = getattr(reply, "prompt_token_ids", None)
    generated = getattr(reply, "completion_token_ids", None)
    texts = getattr(reply, "completion_token_texts", None)
    content = getattr(reply, "raw_completion", None)
    if not prompt or not generated or not texts or content is None:
        return None
    if len(texts) != len(generated):
        return None
    index = label_token_index(content, texts)
    if index is None:
        return None
    return [*prompt, *generated[: index + 1]]


class ProbeScorer(Protocol):
    """Scores a small-model reply: the chance its intent is right."""

    mocked: bool
    # Below this score the reply counts as unsure (escalated when Jev is out).
    threshold: float

    async def score(self, reply: BackendReply, timeout: float) -> float | None:
        """The probability, or None when the reply cannot be scored (no token
        IDs or no intent value). Raises ProbeError or TimeoutError when the
        scorer fails."""
        ...


class MockProbeScorer:
    """For the mock backends: returns the mock's own keyword confidence (0.9
    for a keyword match, 0.3 for none). It measures nothing; it lets the
    fallback and support paths run end to end without a GPU."""

    mocked = True

    def __init__(self, threshold: float = MOCK_THRESHOLD):
        """`threshold` sits between the mock's two scores by default."""
        self.threshold = threshold

    async def score(self, reply: BackendReply, timeout: float) -> float | None:
        """The mock reply's keyword confidence, if it has one."""
        value = getattr(reply, "label_confidence", None)
        return float(value) if value is not None else None


class VLLMProbeScorer:
    """Asks the `vllm-probe` pooling server for the label token's hidden
    state, then applies the probe's weights."""

    mocked = False

    def __init__(self, client: httpx.AsyncClient, weights: ProbeWeights, model: str):
        """`client` points at the scoring server with the vLLM key; `model` is
        its --served-model-name."""
        self.client = client
        self.weights = weights
        self.model = model
        self.threshold = weights.escalation_threshold

    async def score(self, reply: BackendReply, timeout: float) -> float | None:
        """One embeddings call with the token IDs, then the dot product."""
        ids = probe_input(reply)
        if ids is None:
            return None
        try:
            response = await self.client.post(
                "/v1/embeddings",
                json={"model": self.model, "input": ids, "encoding_format": "float"},
                timeout=timeout,
            )
            response.raise_for_status()
            vector = response.json()["data"][0]["embedding"]
        except httpx.TimeoutException:
            raise TimeoutError("probe call timed out") from None
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError):
            raise ProbeError("probe call failed") from None
        if not isinstance(vector, list) or not all(
            isinstance(x, int | float) and math.isfinite(x) for x in vector
        ):
            raise ProbeError("probe vector is not a list of finite numbers")
        return self.weights.probability(vector)
