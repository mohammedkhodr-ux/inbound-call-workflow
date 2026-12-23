"""Deterministic closure-consent evidence from the final transcript (plan task 9).

Transcript text is untrusted data. Consent exists only when an agent asks a specific closure
question naming the exact ticket and the caller's immediately following turn is a conservative
explicit affirmation. Task 7 remains the final ownership, consent, and state guard.
"""

import re

from dda_call_center.models import ConsentEvidence, TranscriptTurn
from dda_call_center.services.tickets import is_explicit_affirmation

_CALLER_SPEAKERS = frozenset({"user", "caller", "customer"})
_AGENT_SPEAKERS = frozenset({"assistant", "agent", "voice_agent"})
_CLOSURE_TERMS = (
    "close",
    "closing",
    "closure",
    "resolve",
    "resolved",
    "resolution",
    "اغلق",
    "إغلاق",
    "اغلاق",
    "إقفال",
    "اقفال",
    "حل التذكرة",
)
_QUESTION_STARTS = (
    "should",
    "shall",
    "would",
    "could",
    "can",
    "may",
    "do",
    "did",
    "is",
    "are",
    "هل",
    "أهل",
    "امكان",
    "إمكان",
)


def _speaker(turn: TranscriptTurn) -> str:
    return turn.speaker.strip().casefold().replace("-", "_").replace(" ", "_")


def _is_caller(turn: TranscriptTurn) -> bool:
    return _speaker(turn) in _CALLER_SPEAKERS


def _is_agent(turn: TranscriptTurn) -> bool:
    return _speaker(turn) in _AGENT_SPEAKERS


def _names_ticket(text: str, ticket_id: str) -> bool:
    """Match the complete identifier, not a prefix of a different ticket."""

    return re.search(
        rf"(?<![\w]){re.escape(ticket_id)}(?![\w])",
        text,
        flags=re.IGNORECASE,
    ) is not None


def _is_specific_closure_question(text: str, ticket_id: str) -> bool:
    if not _names_ticket(text, ticket_id):
        return False
    normalized = text.casefold()
    if not any(term in normalized for term in _CLOSURE_TERMS):
        return False
    if "?" in text or "؟" in text:
        return True
    start = text.strip().lstrip("\"'“”‘’ ").casefold()
    return any(start.startswith(f"{word} ") or start == word for word in _QUESTION_STARTS)


def evaluate_closure_consent(
    transcript: list[TranscriptTurn], ticket_id: str
) -> ConsentEvidence | None:
    """Return evidence only for an exact-ticket question and final explicit affirmation.

    The latest closure question for the ticket controls the outcome. A later caller turn revokes
    an earlier affirmative, so a final decline or ambiguity can never be bypassed by an earlier
    "yes". Injected, tool-authored, non-adjacent, different-ticket, silent, and declined responses
    produce no evidence.
    """

    if not ticket_id:
        return None
    question_indexes = [
        index
        for index, turn in enumerate(transcript)
        if _is_agent(turn) and _is_specific_closure_question(turn.text, ticket_id)
    ]
    if not question_indexes:
        return None

    question_index = question_indexes[-1]
    answer_index = question_index + 1
    if answer_index >= len(transcript):
        return None
    answer_turn = transcript[answer_index]
    if not _is_caller(answer_turn):
        return None
    if any(_is_caller(turn) for turn in transcript[answer_index + 1 :]):
        return None
    if not is_explicit_affirmation(answer_turn.text):
        return None

    question_turn = transcript[question_index]
    return ConsentEvidence(
        ticket_id=ticket_id,
        question=question_turn.text,
        answer=answer_turn.text,
        turn_index=answer_index,
    )
