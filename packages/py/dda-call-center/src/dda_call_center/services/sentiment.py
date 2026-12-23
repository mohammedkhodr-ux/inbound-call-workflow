"""Sentiment handling for call context (plan task 7).

The design (spec section 3, step 6) uses an existing ServiceNow sentiment field when present and
otherwise classifies recent ticket text with Mistral. Sentiment adjusts empathy and tone only: it
never gates eligibility, prioritization, or resolution, and a classifier failure never blocks a
read — the context simply carries no sentiment.

The classifier is an injectable `SentimentClassifier` interface; tests use a mocked classifier, and
no real Mistral call is made here. All ticket text passed to the classifier is untrusted data.
"""

from typing import Protocol

from dda_call_center.models import Ticket


class SentimentClassifier(Protocol):
    """The injectable Mistral classifier interface; production wiring lives outside this module."""

    async def classify(self, text: str) -> str | None:
        """Return a sentiment label for the untrusted text, or None when undetermined."""
        ...


class SentimentService:
    """Prefers an existing sentiment field; falls back to classifying recent ticket text."""

    def __init__(self, classifier: SentimentClassifier | None = None) -> None:
        self._classifier = classifier

    async def sentiment_for(self, tickets: list[Ticket]) -> str | None:
        """Return the context sentiment label, or None when none is available.

        An existing ServiceNow sentiment field always wins and the classifier is never called for
        it. Without one, the recent ticket text (subjects and descriptions, as data) goes to the
        injected classifier; a missing classifier, an empty label, or any classifier failure
        yields None rather than blocking the read.
        """

        for ticket in tickets:
            if ticket.sentiment:
                return ticket.sentiment
        if self._classifier is None or not tickets:
            return None
        text = "\n".join(
            f"{ticket.subject}\n{ticket.description}" for ticket in tickets
        )
        try:
            label = await self._classifier.classify(text)
        except Exception:
            return None
        return label if label else None
