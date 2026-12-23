"""Localized post-call email templates (plan task 10).

The body carries the grounded call summary and the signed, expiring survey link in Arabic and
English. No credential or unnecessary PII is ever interpolated: the summary is the call content
the verified caller asked for, and the survey URL is the signed token link built by the service.
"""

from dda_call_center.models import CallSummary
from dda_call_center.templates import resolve_language

EMAIL_TEMPLATE_VERSION = "call-summary-email-v1"

_SUBJECT_ENGLISH = "Your Digital Dubai Authority call summary"
_SUBJECT_ARABIC = "ملخص مكالمتك مع هيئة دبي الرقمية"

_BODY_ENGLISH = """Hello,

Thank you for calling the Digital Dubai Authority. Here is the summary of your call:

{summary}

We would value your feedback. Rate your call using this secure link, which expires 7 days after it was issued:
{survey_url}

Digital Dubai Authority"""

_BODY_ARABIC = """مرحبًا،

شكرًا لاتصالك بهيئة دبي الرقمية. إليك ملخص مكالمتك:

{summary}

يسعدنا معرفة رأيك. قيّم مكالمتك عبر هذا الرابط الآمن، الذي تنتهي صلاحيته بعد 7 أيام من إصداره:
{survey_url}

هيئة دبي الرقمية"""


def render_subject(language: str) -> str:
    """The localized subject line; no caller data is interpolated."""

    return _SUBJECT_ARABIC if resolve_language(language) == "ar" else _SUBJECT_ENGLISH


def render_body(language: str, summary: CallSummary, survey_url: str) -> str:
    """The localized body with the grounded summary and the signed survey link."""

    template = _BODY_ARABIC if resolve_language(language) == "ar" else _BODY_ENGLISH
    return template.format(summary=summary.summary, survey_url=survey_url)
