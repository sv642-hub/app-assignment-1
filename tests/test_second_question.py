"""A message with a second question: the reply asks for it separately."""

from fastapi.testclient import TestClient

from app_assignment_1.api import create_app
from app_assignment_1.config import Settings
from app_assignment_1.intents import load_intents, other_matches
from app_assignment_1.no_match import second_question_note

BOTH = "I lost my card and my transfer has not arrived."


def chat(message: str) -> dict:
    app = create_app(Settings(_env_file=None, rate_limit_per_minute=0))
    with TestClient(app) as client:
        return client.post("/v1/chat", json={"message": message}).json()


def test_other_matches_finds_the_second_topic() -> None:
    intents = load_intents(Settings(_env_file=None).intents_path)
    assert other_matches(intents, BOTH, "lost_or_stolen_card") == [
        "transfer_not_received_by_recipient"
    ]
    assert other_matches(intents, "I lost my card", "lost_or_stolen_card") == []


def test_reply_asks_for_the_other_question_separately() -> None:
    body = chat(BOTH)
    assert body["reply"].endswith(second_question_note(_other(body["intent"])))
    assert "separate message" in body["reply"]


def test_single_question_reply_is_unchanged() -> None:
    assert "separate message" not in chat("I lost my card")["reply"]


def test_note_shows_only_the_intent_name() -> None:
    assert "transfer not received by recipient" in second_question_note(
        "transfer_not_received_by_recipient"
    )


def _other(answered: str) -> str:
    return (
        "transfer_not_received_by_recipient"
        if answered == "lost_or_stolen_card"
        else "lost_or_stolen_card"
    )
