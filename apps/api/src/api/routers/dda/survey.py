"""`GET /survey/{token}` and `POST /survey/{token}`: the localized feedback survey (task 10).

Both routes verify the Task 3 signed, expiring survey token before anything else; invalid,
tampered, or expired tokens answer 403 and reveal nothing. The GET page is a minimal localized
form (Arabic or English, following the call's language, with `dir="rtl"` for Arabic) — no
dashboard. The POST route validates the rating (1–5) and the plain-text comment, stores exactly
one response per call atomically, answers 409 for a duplicate without overwriting the stored
answer, and returns a minimal localized thank-you page.

No credential or unnecessary PII appears in a URL, page, or error: the only interpolated value
is the already-validated token, HTML-escaped into the form action.
"""

import html
from typing import Annotated
from uuid import UUID

from db.models.dda_call_center import Call
from dda_call_center.db import get_session
from dda_call_center.services.notifications import (
    DuplicateSurveyResponseError,
    SurveyValidationError,
    submit_survey,
)
from dda_call_center.templates import resolve_language
from dda_call_center.tokens import InvalidTokenError, verify_survey_token
from fastapi import APIRouter, Depends, Form, HTTPException
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter()

_INVALID_TOKEN_DETAIL = "invalid or expired survey token"


def _verify_token(token: str) -> UUID:
    try:
        return verify_survey_token(token)
    except InvalidTokenError:
        raise HTTPException(status_code=403, detail=_INVALID_TOKEN_DETAIL) from None


async def _call_language(session: AsyncSession, call_id: UUID) -> str:
    call = await session.get(Call, call_id)
    if call is None:
        raise HTTPException(status_code=403, detail=_INVALID_TOKEN_DETAIL)
    return resolve_language(call.language)


def _render_form(language: str, token: str) -> str:
    action = html.escape(f"/survey/{token}", quote=True)
    if language == "ar":
        return f"""<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head><meta charset="utf-8"><title>تقييم المكالمة - هيئة دبي الرقمية</title></head>
<body>
<h1>هيئة دبي الرقمية</h1>
<p>شكرًا لاتصالك بنا. يرجى تقييم مكالمتك.</p>
<form method="post" action="{action}">
<p><label>التقييم (من 1 إلى 5): <input type="number" name="rating" min="1" max="5" required></label></p>
<p><label>تعليق (اختياري): <textarea name="comment" maxlength="2000"></textarea></label></p>
<button type="submit">إرسال التقييم</button>
</form>
</body>
</html>"""
    return f"""<!DOCTYPE html>
<html lang="en" dir="ltr">
<head><meta charset="utf-8"><title>Call rating - Digital Dubai Authority</title></head>
<body>
<h1>Digital Dubai Authority</h1>
<p>Thank you for calling us. Please rate your call.</p>
<form method="post" action="{action}">
<p><label>Rating (1 to 5): <input type="number" name="rating" min="1" max="5" required></label></p>
<p><label>Comment (optional): <textarea name="comment" maxlength="2000"></textarea></label></p>
<button type="submit">Submit rating</button>
</form>
</body>
</html>"""


def _render_thank_you(language: str) -> str:
    if language == "ar":
        return """<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head><meta charset="utf-8"><title>شكرًا لك - هيئة دبي الرقمية</title></head>
<body>
<h1>هيئة دبي الرقمية</h1>
<p>شكرًا لك على تقييمك. ملاحظاتك تساعدنا على التحسين.</p>
</body>
</html>"""
    return """<!DOCTYPE html>
<html lang="en" dir="ltr">
<head><meta charset="utf-8"><title>Thank you - Digital Dubai Authority</title></head>
<body>
<h1>Digital Dubai Authority</h1>
<p>Thank you for your rating. Your feedback helps us improve.</p>
</body>
</html>"""


@router.get(
    "/{token}",
    operation_id="dda_survey_form",
    response_class=HTMLResponse,
    summary="Verify the signed survey token and render the localized rating form",
    description=(
        "Renders the localized feedback survey form (Arabic or English, following the call's "
        "language) after verifying the signed, expiring survey token. Invalid, tampered, or "
        "expired tokens answer 403 and reveal nothing; no credential or unnecessary PII "
        "appears in the page."
    ),
)
async def survey_form(
    token: str,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> HTMLResponse:
    call_id = _verify_token(token)
    language = await _call_language(session, call_id)
    return HTMLResponse(_render_form(language, token))


@router.post(
    "/{token}",
    operation_id="dda_survey_submit",
    response_class=HTMLResponse,
    summary="Verify the signed survey token and store one rating per call",
    description=(
        "Stores the caller's survey response after verifying the signed, expiring token. "
        "Validates the rating (1-5) and the plain-text comment, stores exactly one response "
        "per call atomically, answers 409 for a duplicate without overwriting the stored "
        "answer, and returns a minimal localized thank-you page."
    ),
)
async def survey_submit(
    token: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    rating: Annotated[str, Form()],
    comment: Annotated[str | None, Form()] = None,
) -> HTMLResponse:
    try:
        parsed_rating = int(rating.strip())
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid survey rating") from None
    try:
        response = await submit_survey(token, parsed_rating, comment, session=session)
    except InvalidTokenError:
        raise HTTPException(status_code=403, detail=_INVALID_TOKEN_DETAIL) from None
    except SurveyValidationError as error:
        raise HTTPException(status_code=400, detail=str(error)) from None
    except DuplicateSurveyResponseError:
        raise HTTPException(
            status_code=409, detail="a survey response already exists for this call"
        ) from None
    language = await _call_language(session, response.call_id)
    return HTMLResponse(_render_thank_you(language))
