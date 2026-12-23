"""Localized email and SMS templates for post-call notifications (plan task 10).

Every template renders the grounded call summary and the signed, expiring survey link in real
Arabic and English. Templates never receive credentials, and the only URL they embed is the
survey link the caller passes in — a signed, expiring token that carries no PII. An unexpected
language value falls back to English so a notification never fails wrap-up over copy.
"""

_ARABIC = "ar"
_ENGLISH = "en"


def resolve_language(value: str) -> str:
    """Return `"ar"` for Arabic, `"en"` for anything else (the safe default)."""

    return _ARABIC if value.strip().lower() == _ARABIC else _ENGLISH
