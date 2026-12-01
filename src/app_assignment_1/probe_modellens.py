"""Real activation extractor for the offline probe, built on ModelLens.

ModelLens (https://github.com/SebastianVillalobosAlva/ModelLens) wraps a
HuggingFace model and captures layer outputs with forward hooks. This module
captures one Qwen3-1.7B decoder layer with it and pools the layer with the
same function ModelLens's own linear probes use
(`modellens.analysis.probing`). It only adapts that to `ActivationExtractor`,
so `train_probe` and `run_gate` in `probe.py` work on real activations.

The text the model reads is rebuilt the way vLLM builds it for the gateway:
the gateway's system prompt, the customer message, the chat template's
generation prompt, then the reply exactly as the model generated it. Nothing
follows the reply, so `last` pooling lands on the reply's final token, not on
the template's closing tokens.

ModelLens, torch and transformers are in the optional `probe` extra and are
imported only by `ModelLensExtractor.from_pretrained`, so the gateway and the
test suite never load them. Nothing here runs in the gateway.
"""

import importlib
import math
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, get_args

from pydantic import TypeAdapter

from app_assignment_1.confidence import intent_value_span
from app_assignment_1.config import get_settings
from app_assignment_1.labels import load_labels
from app_assignment_1.schemas import PolicyCard
from app_assignment_1.vllm import build_system_prompt

Pooling = Literal["last", "mean", "intent_last"]
POOLINGS: tuple[str, ...] = get_args(Pooling)

DEFAULT_MODEL = "Qwen/Qwen3-1.7B"
# The revision vLLM serves on the GPU host (compose.gpu.yml).
DEFAULT_REVISION = "70d244cc86ccca08cf5af4e1e306ecf908b1ad5e"

# The chat_template_kwargs the vLLM backend sends with each request, so the
# template renders the same text vLLM rendered. A test compares this with the
# backend's request; keep the two equal. The backend turns Qwen3's thinking
# off, so the template adds the same empty think block vLLM added.
CHAT_TEMPLATE_KWARGS: dict[str, Any] = {"enable_thinking": False}

# Qwen3ForCausalLM names its decoder layers model.layers.0 to model.layers.27.
LAYER_NAME = "model.layers.{layer}"

MISSING_EXTRA = (
    "ModelLensExtractor needs the probe extra: "
    "uv sync --extra probe (see docs/PROBE.md)."
)

# The reply's intent value in the JSON the model generated. The reply schema
# (vllm.py) always has a string `intent`; a value never contains a raw quote.
INTENT_VALUE = re.compile(r'"intent"\s*:\s*"((?:[^"\\]|\\.)*)"')

# Where `read` takes a layer's activation: `last` is the reply's final token
# (pooled by ModelLens, as `extract` does), `label` the last token of the
# intent value, the primary position proposed in docs/PROBE.md, and `prompt`
# the last token before the reply: what the model had read, before it wrote
# anything. A probe there is the text-only control.
POSITIONS = ("last", "label", "prompt")

# The token confidence candidates `read` computes from the model's own logits,
# as probabilities (docs/PROBE.md, "Proposed decisions"). Raw probabilities,
# before any schema constraint, like vLLM's logprobs.
CONFIDENCES = ("label_joint", "label_mean", "label_min", "reply_mean")


@dataclass(frozen=True)
class Reading:
    """What one forward pass gives: a vector per (position, layer), and each
    token confidence candidate. `label` vectors and the label candidates are
    missing when the reply has no intent value."""

    vectors: dict[tuple[str, int], list[float]]
    confidences: dict[str, float]


class ModelLensExtractor:
    """Pools one decoder layer's output into a probe feature vector.

    `lens` is a `modellens.ModelLens` around a causal language model and
    `tokenizer` its HuggingFace tokenizer. Use `from_pretrained` to build both.

    Pooling is done by ModelLens: `last` keeps the final token of the
    formatted prompt and reply, and `mean` averages over all tokens.
    `intent_last` stops the causal forward pass at the last token that
    overlaps the intent label and takes that token's activation. `read`
    takes several positions in one pass: the intent label's last token (the
    primary position in docs/PROBE.md), the reply's last token and the last
    token before the reply.
    """

    mocked = False

    def __init__(
        self,
        lens: Any,
        tokenizer: Any,
        layer: int,
        pooling: Pooling = "last",
        device: str | None = None,
        pool: Callable[[Any, str], Any] | None = None,
        system_prompt: str | None = None,
        to_batch: Callable[[list[int]], Any] | None = None,
        logprobs: Callable[[Any, int, list[int]], list[float]] | None = None,
    ):
        """`system_prompt` is the system message the gateway sent with the
        message (see `gateway_system_prompt`); None leaves it out. `pool`
        defaults to ModelLens's probe pooling, `to_batch` (token IDs to a
        batch of one) to a transformers `BatchEncoding`, and `logprobs` (the
        log probability of each reply token, from the logits) to
        `_reply_logprobs`; tests pass fakes."""
        if layer < 0:
            raise ValueError("layer must be 0 or more.")
        if pooling not in POOLINGS:
            raise ValueError(f"pooling must be one of {POOLINGS}.")
        self.lens = lens
        self.tokenizer = tokenizer
        self.layer = layer
        self.pooling: Pooling = pooling
        self.device = device
        self.pool = pool
        self.system_prompt = system_prompt
        self.to_batch = to_batch
        self.logprobs = logprobs
        self.layer_name = LAYER_NAME.format(layer=layer)
        if self.layer_name not in lens.layer_names():
            raise ValueError(f"Layer '{self.layer_name}' not found.")

    @classmethod
    def from_pretrained(
        cls,
        layer: int,
        pooling: Pooling = "last",
        model_name: str = DEFAULT_MODEL,
        revision: str | None = DEFAULT_REVISION,
        device: str = "cpu",
        system_prompt: str | None = None,
    ) -> "ModelLensExtractor":
        """Load the model and tokenizer from HuggingFace and wrap them.

        `revision` defaults to the one vLLM serves, so the probe reads the
        same weights that produced the replies. `system_prompt` defaults to
        the gateway's (`gateway_system_prompt`); pass "" to leave it out.
        """
        if system_prompt is None:
            system_prompt = gateway_system_prompt()
        try:
            modellens = importlib.import_module("modellens")
            transformers = importlib.import_module("transformers")
        except ImportError as error:
            raise ImportError(MISSING_EXTRA) from error
        tokenizer = transformers.AutoTokenizer.from_pretrained(
            model_name, revision=revision
        )
        model = transformers.AutoModelForCausalLM.from_pretrained(
            model_name, revision=revision, torch_dtype="auto"
        ).to(device)
        lens = modellens.ModelLens(model, backend="huggingface")
        lens.adapter.set_tokenizer(tokenizer)
        return cls(
            lens, tokenizer, layer, pooling, device, system_prompt=system_prompt or None
        )

    def format_parts(self, prompt: str, reply: str) -> tuple[str, str]:
        """The prompt text the model read, and the reply it generated.

        With a chat template, the prompt is the template applied to the
        system and user messages with the generation prompt. Pass the reply
        exactly as the model generated it (the raw completion, including any
        thinking block).
        """
        messages = [{"role": "user", "content": prompt}]
        if self.system_prompt:
            messages.insert(0, {"role": "system", "content": self.system_prompt})
        if getattr(self.tokenizer, "chat_template", None):
            prefix: str = self.tokenizer.apply_chat_template(
                messages,
                tokenize=False,
                add_generation_prompt=True,
                **CHAT_TEMPLATE_KWARGS,
            )
            return prefix, reply
        return "\n".join(m["content"] for m in messages) + "\n", reply

    def format_text(self, prompt: str, reply: str) -> str:
        """The prompt and reply as one string, for reading."""
        return "".join(self.format_parts(prompt, reply))

    def _intent_prefix(self, reply: str) -> tuple[list[int], list[tuple[int, int]]]:
        """Return reply IDs and offsets through the final intent-label token."""
        span = intent_value_span(reply)
        if span is None:
            raise ValueError("Completion has no unambiguous intent value.")
        start, end = span
        encoded = self.tokenizer(
            reply, add_special_tokens=False, return_offsets_mapping=True
        )
        offsets = encoded["offset_mapping"]
        positions = [
            i for i, (left, right) in enumerate(offsets) if right > start and left < end
        ]
        if not positions:
            raise ValueError("Tokenizer offsets do not cover the intent value.")
        stop = positions[-1] + 1
        return encoded["input_ids"][:stop], offsets[:stop]

    def validate_completion_tokens(self, reply: str, saved: list[str]) -> None:
        """Check vLLM token boundaries and decoded IDs up through the intent."""
        ids, offsets = self._intent_prefix(reply)
        pieces = [reply[left:right] for left, right in offsets]
        if pieces != saved[: len(ids)] or any(
            self.tokenizer.decode([token], clean_up_tokenization_spaces=False) != piece
            for token, piece in zip(ids, pieces, strict=True)
        ):
            raise ValueError(
                "vLLM and local tokenizer disagree before the intent token."
            )

    def token_ids(self, prompt: str, reply: str) -> list[int]:
        """Prompt tokens followed by reply tokens.

        The two parts are tokenized separately, the way vLLM saw them: the
        prompt as one sequence, then the generated tokens. Tokenizing the
        joined string could merge tokens across the boundary. Re-encoding
        the reply text can still differ from the IDs the model generated;
        only IDs captured from vLLM would match exactly.
        """
        prefix, reply = self.format_parts(prompt, reply)
        prefix_ids = self.tokenizer(prefix, add_special_tokens=False)["input_ids"]
        if self.pooling == "intent_last":
            reply_ids, _ = self._intent_prefix(reply)
        else:
            reply_ids = self.tokenizer(reply, add_special_tokens=False)["input_ids"]
        return [*prefix_ids, *reply_ids]

    def extract(self, prompt: str, reply: str) -> list[float]:
        """Return the chosen layer's activations for the prompt and reply."""
        tokens = (self.to_batch or _to_batch)(self.token_ids(prompt, reply))
        if self.device is not None:
            tokens = tokens.to(self.device)
        self.lens.attach_layers([self.layer_name])
        self.lens.run(tokens)
        activation = self.lens.get_layer_activation(self.layer_name)
        if activation is None:
            raise RuntimeError(f"No activation captured for {self.layer_name}.")
        pool = self.pool or _modellens_pool()
        # Batch of one: [1, tokens, hidden] pools to [1, hidden].
        pooling = "last" if self.pooling == "intent_last" else self.pooling
        vector: list[float] = pool(activation, pooling)[0].tolist()
        return _finite(vector)

    def reply_token_ids(self, reply: str) -> list[int]:
        """The reply's token IDs, encoded as `token_ids` encodes it."""
        ids: list[int] = self.tokenizer(reply, add_special_tokens=False)["input_ids"]
        return ids

    def reply_token_texts(self, reply: str) -> list[str]:
        """The text of each reply token, to compare with the tokens vLLM
        generated (`completion_tokens` from `run_eval.py --save-completion`,
        without its final `<|im_end|>`)."""
        return [self.tokenizer.decode([i]) for i in self.reply_token_ids(reply)]

    def label_token_index(self, reply: str) -> int | None:
        """Index, among the reply's tokens, of the last token of the intent
        value, or None when the reply has no intent value.

        Each token's end is found by decoding the tokens up to it, so this
        needs no offset mapping from the tokenizer.
        """
        span = self.label_token_span(reply)
        return None if span is None else span[1]

    def label_token_span(self, reply: str) -> tuple[int, int] | None:
        """First and last index, among the reply's tokens, of the tokens that
        spell the intent value, or None when the reply has no intent value.

        A token counts when any of its characters fall inside the value, as
        in `confidence.label_confidence`. Each token's end is found by
        decoding the tokens up to it, so this needs no offset mapping from
        the tokenizer.
        """
        match = INTENT_VALUE.search(reply)
        if match is None or match.end(1) == match.start(1):
            return None
        ids = self.reply_token_ids(reply)
        first = None
        for index in range(len(ids)):
            end = len(self.tokenizer.decode(ids[: index + 1]))
            if first is None and end > match.start(1):
                first = index
            if end >= match.end(1):
                return (index if first is None else first), index
        return None

    def extract_positions(
        self, prompt: str, reply: str, layers: Sequence[int]
    ) -> dict[tuple[str, int], list[float]]:
        """The vectors from `read`: one per (position, layer)."""
        return self.read(prompt, reply, layers).vectors

    def read(self, prompt: str, reply: str, layers: Sequence[int]) -> Reading:
        """Read several layers in one forward pass, at each of `POSITIONS`,
        and the token confidence candidates (`CONFIDENCES`) from its logits.

        `last` is pooled by ModelLens as `extract` does with `last` pooling;
        `label` is the hidden state at the intent value's last token, and is
        left out when the reply has none (see `label_token_span`); `prompt`
        is the hidden state at the last token before the reply. The logits at
        each position give the probability of the next token, so the reply's
        tokens are scored by the positions just before them.
        """
        names = [LAYER_NAME.format(layer=layer) for layer in layers]
        known = set(self.lens.layer_names())
        for name in names:
            if name not in known:
                raise ValueError(f"Layer '{name}' not found.")
        prefix, reply = self.format_parts(prompt, reply)
        prefix_ids = self.tokenizer(prefix, add_special_tokens=False)["input_ids"]
        reply_ids = self.reply_token_ids(reply)
        span = self.label_token_span(reply)
        tokens = (self.to_batch or _to_batch)(prefix_ids + reply_ids)
        if self.device is not None:
            tokens = tokens.to(self.device)
        self.lens.attach_layers(names)
        logits = self.lens.run(tokens)
        pool = self.pool or _modellens_pool()
        vectors: dict[tuple[str, int], list[float]] = {}
        for layer, name in zip(layers, names, strict=True):
            activation = self.lens.get_layer_activation(name)
            if activation is None:
                raise RuntimeError(f"No activation captured for {name}.")
            vectors["last", layer] = _finite(pool(activation, "last")[0].tolist())
            row = activation[0, len(prefix_ids) - 1]
            vectors["prompt", layer] = _finite(row.tolist())
            if span is not None:
                row = activation[0, len(prefix_ids) + span[1]]
                vectors["label", layer] = _finite(row.tolist())
        scores = (self.logprobs or _reply_logprobs)(logits, len(prefix_ids), reply_ids)
        return Reading(vectors, _confidences(scores, span))


def _confidences(
    logprobs: list[float], span: tuple[int, int] | None
) -> dict[str, float]:
    """The token confidence candidates from each reply token's log
    probability, as probabilities. The label ones need the label's span."""
    if not logprobs or not all(math.isfinite(v) and v <= 0 for v in logprobs):
        raise ValueError("Log probabilities must be finite and at most 0.")
    scores = {"reply_mean": math.exp(sum(logprobs) / len(logprobs))}
    if span is not None:
        label = logprobs[span[0] : span[1] + 1]
        scores |= {
            "label_joint": math.exp(sum(label)),
            "label_mean": math.exp(sum(label) / len(label)),
            "label_min": math.exp(min(label)),
        }
    return scores


def _reply_logprobs(logits: Any, start: int, ids: list[int]) -> list[float]:
    """Log probability of each reply token. `logits` is [1, tokens, vocab]
    and the reply starts at `start`; position p predicts token p + 1."""
    try:
        torch = importlib.import_module("torch")
    except ImportError as error:
        raise ImportError(MISSING_EXTRA) from error
    rows = logits[0, start - 1 : start - 1 + len(ids)].float()
    logp = torch.log_softmax(rows, dim=-1)
    index = torch.tensor(ids, device=logp.device).unsqueeze(1)
    values: list[float] = logp.gather(1, index).squeeze(1).tolist()
    return values


def _finite(vector: list[float]) -> list[float]:
    """Return `vector`, or raise if it is empty or any value is NaN or
    infinite."""
    if not vector or not all(math.isfinite(value) for value in vector):
        raise ValueError("Activations must be finite numbers.")
    return vector


def gateway_system_prompt() -> str:
    """The system prompt the gateway sends to vLLM, built from the same
    labels and policy cards (paths from the gateway's settings)."""
    settings = get_settings()
    cards = TypeAdapter(dict[str, PolicyCard]).validate_json(
        settings.policy_cards_path.read_text()
    )
    return build_system_prompt(load_labels(settings.labels_path), cards)


def _to_batch(ids: list[int]) -> Any:
    """Token IDs as a batch of one, with tensors and an attention mask."""
    try:
        transformers = importlib.import_module("transformers")
    except ImportError as error:
        raise ImportError(MISSING_EXTRA) from error
    data = {"input_ids": [ids], "attention_mask": [[1] * len(ids)]}
    return transformers.BatchEncoding(data, tensor_type="pt")


def _modellens_pool() -> Callable[[Any, str], Any]:
    """ModelLens's pooling for its own probes, so features here match
    `modellens.analysis.probing.train_probe` on the same layer."""
    try:
        probing = importlib.import_module("modellens.analysis.probing")
    except ImportError as error:
        raise ImportError(MISSING_EXTRA) from error
    pool: Callable[[Any, str], Any] = probing._pool
    return pool
