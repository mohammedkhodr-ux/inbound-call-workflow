"""Localized email and SMS templates for authentication and post-call notifications.

Templates render only the message content and the authentication or signed, expiring survey URL
appropriate to each flow, in Arabic and English. Templates never receive credentials, and an
unexpected language value falls back to English so a notification never fails over copy.
"""

_ARABIC = "ar"
_ENGLISH = "en"


def resolve_language(value: str) -> str:
    """Return `"ar"` for Arabic, `"en"` for anything else (the safe default)."""

    return _ARABIC if value.strip().lower() == _ARABIC else _ENGLISH
