"""Localized authentication and post-call SMS templates.

Authentication messages carry only the single-use sign-in link. Post-call bodies carry the
grounded call summary and the signed, expiring survey link in Arabic and English, with the
surrounding copy kept minimal for a text message. No credential or unnecessary PII is ever
interpolated.
"""

from dda_call_center.models import CallSummary
from dda_call_center.templates import resolve_language

SMS_TEMPLATE_VERSION = "call-summary-sms-v1"

_AUTH_BODY_ENGLISH = "Your single-use DDA sign-in link: {authentication_url}"
_AUTH_BODY_ARABIC = (
    "رابط تسجيل الدخول لمرة واحدة إلى هيئة دبي الرقمية: {authentication_url}"
)
_BODY_ENGLISH = (
    "DDA call summary: {summary}\n"
    "Rate your call (link expires 7 days after issue): {survey_url}"
)
_BODY_ARABIC = (
    "ملخص مكالمة هيئة دبي الرقمية: {summary}\n"
    "قيّم مكالمتك (تنتهي صلاحية الرابط بعد 7 أيام من إصداره): {survey_url}"
)


def render_authentication_body(language: str, authentication_url: str) -> str:
    """Render the localized single-use authentication-link SMS body."""

    template = (
        _AUTH_BODY_ARABIC
        if resolve_language(language) == "ar"
        else _AUTH_BODY_ENGLISH
    )
    return template.format(authentication_url=authentication_url)


def render_body(language: str, summary: CallSummary, survey_url: str) -> str:
    """The localized SMS body with the grounded summary and the signed survey link."""

    template = _BODY_ARABIC if resolve_language(language) == "ar" else _BODY_ENGLISH
    return template.format(summary=summary.summary, survey_url=survey_url)
