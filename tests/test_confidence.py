"""Token confidence for the intent label (confidence.py)."""

import json
import math

import pytest

from app_assignment_1.confidence import label_confidence

CONTENT = json.dumps({"intent": "card_arrival", "reply": "Soon.", "policy_facts": []})


def split(content: str, cuts: list[int]) -> list[str]:
    bounds = [0, *cuts, len(content)]
    return [content[a:b] for a, b in zip(bounds, bounds[1:], strict=False)]


def tokens(pieces: list[str], logprobs: list[float]) -> list[dict[str, object]]:
    return [{"token": p, "logprob": lp} for p, lp in zip(pieces, logprobs, strict=True)]


def test_joint_probability_of_the_label_tokens() -> None:
    start = CONTENT.index("card_arrival")
    pieces = split(CONTENT, [start, start + 4, start + 12])
    score = label_confidence(CONTENT, tokens(pieces, [-9.0, -0.5, -0.25, -9.0]))
    assert score == pytest.approx(math.exp(-0.75))


def test_a_token_that_holds_the_closing_quote_still_counts() -> None:
    start = CONTENT.index("card_arrival")
    # "card", then '_arrival", "' runs past the value into the next key.
    pieces = split(CONTENT, [start, start + 4, start + 16])
    score = label_confidence(CONTENT, tokens(pieces, [-9.0, -0.5, -0.25, -9.0]))
    assert score == pytest.approx(math.exp(-0.75))


def test_tokens_that_do_not_spell_the_content_give_no_score() -> None:
    assert label_confidence(CONTENT, tokens(["{}"], [-0.1])) is None


def test_the_end_of_turn_token_after_the_content_is_dropped() -> None:
    # Real vLLM (v0.33.0, Qwen3) ends the logprobs with `<|im_end|>`, which is
    # not in the content. Seen on both models on 2026-11-29; before this every
    # real reply scored None.
    start = CONTENT.index("card_arrival")
    pieces = [*split(CONTENT, [start, start + 4, start + 12]), "<|im_end|>"]
    logprobs = [-9.0, -0.5, -0.25, -9.0, -0.01]
    score = label_confidence(CONTENT, tokens(pieces, logprobs))
    assert score == pytest.approx(math.exp(-0.75))


@pytest.mark.parametrize(
    "pieces",
    [
        # Extra text that is not after the content.
        ["<|im_end|>", CONTENT],
        # A token that straddles the end of the content.
        [CONTENT[:-1], CONTENT[-1] + "<|im_end|>"],
        # Tokens that spell something else that only starts like the content.
        [CONTENT[:-1] + "!", "<|im_end|>"],
    ],
)
def test_other_extra_tokens_still_give_no_score(pieces: list[str]) -> None:
    assert label_confidence(CONTENT, tokens(pieces, [-0.1] * len(pieces))) is None


@pytest.mark.parametrize(
    "bad",
    [
        [{"token": "x"}],
        [{"logprob": -1.0}],
        ["not a dict"],
        [{"token": CONTENT, "logprob": "nope"}],
    ],
)
def test_malformed_tokens_give_no_score(bad: list[object]) -> None:
    assert label_confidence(CONTENT, bad) is None


def test_no_intent_value_gives_no_score() -> None:
    content = json.dumps({"reply": "Soon."})
    assert label_confidence(content, tokens([content], [-0.1])) is None


def test_nan_logprob_gives_no_score() -> None:
    assert label_confidence(CONTENT, tokens([CONTENT], [math.nan])) is None


def test_minus_infinity_is_probability_zero() -> None:
    assert label_confidence(CONTENT, tokens([CONTENT], [-math.inf])) == 0.0


def test_positive_logprob_gives_no_score() -> None:
    content = '{"intent":"card_arrival"}'
    start = content.index("card_arrival")
    tokens = [
        {"token": content[:start], "logprob": -0.1},
        {"token": "card_arrival", "logprob": 1000},
        {"token": content[start + 12 :], "logprob": -0.1},
    ]
    assert label_confidence(content, tokens) is None


def test_a_huge_integer_logprob_gives_no_score() -> None:
    start = CONTENT.index("card_arrival")
    pieces = split(CONTENT, [start, start + 12])
    for huge in (-(10**400), 10**400):
        block = tokens(pieces, [-0.1, -0.1, -0.1])
        block[1]["logprob"] = huge
        assert label_confidence(CONTENT, block) is None


@pytest.mark.parametrize("flag", [True, False])
def test_a_boolean_logprob_gives_no_score(flag: bool) -> None:
    start = CONTENT.index("card_arrival")
    pieces = split(CONTENT, [start, start + 12])
    block = tokens(pieces, [-0.1, -0.1, -0.1])
    block[1]["logprob"] = flag
    assert label_confidence(CONTENT, block) is None


def test_an_intent_key_that_appears_twice_gives_no_score() -> None:
    twice = '{"intent":"card_arrival","intent":"lost_or_stolen_card","reply":""}'
    block = [{"token": twice[i], "logprob": -0.1} for i in range(len(twice))]
    assert label_confidence(twice, block) is None
