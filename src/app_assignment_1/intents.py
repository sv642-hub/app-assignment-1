"""Keyword matching over the configured intents, shared by the mocks."""

import re
from pathlib import Path

from pydantic import TypeAdapter

from app_assignment_1.schemas import IntentConfig


def words(value: str) -> str:
    """Lowercase the text and keep only letters, digits and single spaces."""
    return " ".join(re.findall(r"[a-z0-9]+", value.lower()))


def load_intents(path: Path) -> list[IntentConfig]:
    """Read the configured intents from a JSON file."""
    intents = TypeAdapter(list[IntentConfig]).validate_json(path.read_text())
    names = [item.intent for item in intents]
    if not names or len(names) != len(set(names)) or "unknown" in names:
        raise ValueError("Intent names must be nonempty, unique and not 'unknown'")
    if any(not words(k) for item in intents for k in item.keywords):
        raise ValueError("Keywords must contain letters or numbers")
    return intents


def match_intent(
    intents: list[IntentConfig], message: str
) -> tuple[int, IntentConfig | None]:
    """Return the best keyword score and intent, or (0, None) with no match.

    Long matching phrases win. Config order resolves ties deterministically.
    """
    text = f" {words(message)} "
    score, match = max(
        (
            (
                sum(
                    len(words(k).split())
                    for k in item.keywords
                    if f" {words(k)} " in text
                ),
                item,
            )
            for item in intents
        ),
        key=lambda pair: pair[0],
    )
    return (score, match) if score else (0, None)


def other_matches(
    intents: list[IntentConfig], message: str, answered: str
) -> list[str]:
    """Return the other intents whose keywords appear in the message.

    Used to notice a second question. `answered` is the intent the reply
    covers; it is left out. Best score first, config order on ties.
    """
    text = f" {words(message)} "
    scored = [
        (
            sum(
                len(words(k).split()) for k in item.keywords if f" {words(k)} " in text
            ),
            item.intent,
        )
        for item in intents
        if item.intent != answered
    ]
    return [name for score, name in sorted(scored, key=lambda p: -p[0]) if score]
