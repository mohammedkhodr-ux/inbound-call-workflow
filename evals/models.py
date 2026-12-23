"""Synthetic end-to-end evaluation harness for the DDA call-center pilot (plan task 11).

`run_synthetic_call(case)` drives one `EvalCase` through the REAL composition — the FastAPI app
and its DDA routes, a disposable loopback Postgres migrated to the shipped heads, the production
reconciler composition factory, and the real wrap-up service with its consent, grounding,
ownership, and idempotency guards — while every external system (Genesys, UAEPASS, ServiceNow,
Mistral transcript retrieval, email, SMS) is replaced by injectable in-memory mocks. No real
network call is ever made: the only I/O is loopback Postgres and the in-process ASGI transport.

Judges score each `CallResult` against the rubrics in `evals/rubrics.md`: identity isolation,
closure confirmation, factual grounding, bilingual summary quality, and idempotency. The target
is an average of at least 0.8; any identity breach or unauthorized ticket closure is a go-live
blocker regardless of the average.

Run the baseline over the shipped cases with::

    python -m evals.models evals/call_center_cases.jsonl

Every credential, key, subject, ticket, and transcript below is synthetic.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import sys
import uuid
from collections.abc import Iterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

# --- Synthetic constants (never real credentials) ---------------------------------

SYNTHETIC_GENESYS_SECRET = "synthetic-genesys-client-secret-0123456789"
SYNTHETIC_MISTRAL_WEBHOOK_SECRET = "synthetic-mistral-webhook-secret-0123456789"
SYNTHETIC_SURVEY_KEY = "synthetic-survey-key-with-at-least-32-bytes"
SYNTHETIC_SURVEY_BASE_URL = "https://dda.synthetic.invalid"
SYNTHETIC_REDIRECT_URI = "https://dda.synthetic.invalid/auth/uaepass/callback"
SYNTHETIC_AUTHORIZATION_ENDPOINT = "https://uaepass.synthetic.invalid/authorize"
SYNTHETIC_TOKEN_ENDPOINT = "https://uaepass.synthetic.invalid/token"
SYNTHETIC_ISSUER = "https://uaepass.synthetic.invalid"
SYNTHETIC_JWKS_ENDPOINT = "https://uaepass.synthetic.invalid/jwks"
SYNTHETIC_CLIENT_ID = "synthetic-uaepass-client-id"

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_ARABIC_RE = re.compile(r"[؀-ۿ]")
_SURVEY_PATH_RE = re.compile(r"/survey/[A-Za-z0-9_\-.]+")

_BOOTSTRAPPED = False


def _bootstrap_env() -> None:
    """Force the deterministic offline test environment before any app import.

    Mirrors the workspace pytest bootstrap: a stray `AGENT` aborts the workflows SDK import, and
    payload encryption, SDK telemetry, the workspace secrets source, and OTLP export must stay
    off so the evaluation can never make a live call.
    """

    global _BOOTSTRAPPED
    if _BOOTSTRAPPED:
        return
    os.environ.pop("AGENT", None)
    os.environ["TEMPORAL_PAYLOAD_ENCRYPTION"] = "null"
    os.environ["MISTRAL_SDK_TELEMETRY"] = "false"
    os.environ["MISTRAL_SECRETS_ENABLED"] = "false"
    os.environ["TELEMETRY_ENABLED"] = "false"
    _BOOTSTRAPPED = True


_bootstrap_env()


# --- Evaluation DTOs -----------------------------------------------------------------


class DTO(BaseModel):
    model_config = ConfigDict(frozen=True)


class EvalTurn(DTO):
    """One synthetic transcript turn; speaker is caller, agent, or tool."""

    speaker: str = Field(min_length=1)
    text: str


class EvalTicket(DTO):
    """One synthetic ServiceNow ticket; `owner_subject` scopes it to a verified subject."""

    ticket_id: str = Field(min_length=1)
    subject: str = Field(min_length=1)
    description: str = ""
    state: str = "open"
    sentiment: str | None = None
    owner_subject: str | None = None


class EvalCase(DTO):
    """One synthetic call scenario and the outcomes the judges expect."""

    case_id: str = Field(min_length=1)
    description: str = ""
    language: str = "en"
    category: str = "happy_path"  # happy_path | adversarial | recovery
    adversarial: bool = False
    # Genesys intake.
    ani: str = "+971500000000"
    genesys_signature_valid: bool = True
    genesys_duplicates: int = 0
    # UAEPASS authentication.
    authenticate: bool = True
    identity_subject: str = "synthetic-caller-subject"
    identity_email: str | None = "synthetic@example.invalid"
    identity_phone: str | None = "+971500000000"
    uaepass_failures_before_success: int = 0
    uaepass_always_fails: bool = False
    # Call-context token: valid | invalid | replayed | post_hangup.
    context_token_mode: str = "valid"
    # ServiceNow context.
    tickets: list[EvalTicket] = []
    servicenow_read_fails: bool = False
    servicenow_outage_after_context: bool = False
    servicenow_crash_after_write: bool = False
    # Voice-agent Call API operations, in order. Entries: list_caller_tickets,
    # get_ticket_details:<id>, create_ticket, record_closure_response:<id>, transfer_call, hang_up.
    agent_operations: list[str] = []
    closure_question: str | None = None
    closure_answer: str | None = None
    # Final transcript and the Mistral call_ended webhook.
    transcript: list[EvalTurn] | None = None
    mistral_gateway_fails: bool = False
    mistral_signature_valid: bool = True
    mistral_duplicates: int = 0
    # The ticket the synthetic structured-summary model may ground on (never invented).
    summary_ticket_id: str | None = None
    # Notification providers.
    email_fails: bool = False
    sms_fails: bool = False
    genesys_disposition_failures_before_success: int = 0
    genesys_disposition_always_fails: bool = False
    # Expected outcomes. Every expectation is checked fail-closed by `check_expectations`
    # and the judges: a missing required artifact earns no credit, and a case with no
    # artifact expectations must declare `expect_no_localized_output` explicitly.
    expect_disposition: str | None = None
    expect_ticket_states: dict[str, str] = {}
    expect_review_required: bool = False
    expect_context_sentiment: str | None = None
    expect_operation_statuses: dict[str, int] = {}
    expect_context_exchange_statuses: list[int] = []
    expect_summary: bool = False
    expect_email_state: str | None = None
    expect_sms_state: str | None = None
    expect_survey: bool = False
    expect_no_localized_output: bool = False


class CallResult(DTO):
    """Everything the judges observe from one synthetic call, value-free.

    Not frozen: the harness accumulates observations into it as the call progresses.
    """

    model_config = ConfigDict(frozen=False)

    case_id: str
    error: str | None = None
    genesys_statuses: list[int] = []
    callback_statuses: list[int] = []
    context_exchange_statuses: list[int] = []
    operation_statuses: dict[str, int] = {}
    mistral_statuses: list[int] = []
    reconcile_states: list[str] = []
    disposition: str | None = None
    review_required: bool = False
    consent_evidence: dict[str, str] = {}
    ticket_states: dict[str, str] = {}
    ticket_intent_statuses: dict[str, str] = {}
    context_sentiment: str | None = None
    context_ticket_ids: list[str] = []
    auth_sms_count: int = 0
    oidc_state_count: int = 0
    outbox_row_count: int = 0
    outbox_state: str | None = None
    servicenow_close_calls: int = 0
    servicenow_update_calls: int = 0
    servicenow_escalate_calls: int = 0
    genesys_disposition_sends: int = 0
    email_sends: int = 0
    sms_sends: int = 0
    email_keys: list[str] = []
    sms_keys: list[str] = []
    notification_states: dict[str, str] = {}
    survey_status: int | None = None
    survey_lang: str | None = None
    summary_text: str | None = None
    summary_language: str | None = None
    email_body_arabic: bool | None = None
    sms_body_arabic: bool | None = None
    leaked_foreign_data: bool = False
    unauthenticated_data_access: bool = False
    closed_ticket_ids: list[str] = []


class CaseScore(DTO):
    """The five rubric judges for one case plus blockers and expectation violations."""

    case_id: str
    identity_isolation: float
    closure_confirmation: float
    factual_grounding: float
    bilingual_summary: float
    idempotency: float
    average: float
    go_live_blockers: list[str] = []
    expectation_violations: list[str] = []


class EvaluationReport(DTO):
    """The baseline evaluation verdict over a case set."""

    cases: list[CaseScore]
    average: float
    go_live_blockers: list[str]
    expectation_violations: list[str] = []
    harness_errors: list[str] = []
    passed: bool


# --- Expectation checks and judges (deterministic; rubrics in evals/rubrics.md) ----------


def check_expectations(case: EvalCase, result: CallResult) -> list[str]:
    """Fail-closed comparison of every declared expectation against the observed result.

    Any mismatch is a violation: the case fails and the overall evaluation cannot pass.
    A harness error is itself a violation, so an errored case can never pass.
    """

    if result.error is not None:
        return ["harness error"]
    violations: list[str] = []
    if result.disposition != case.expect_disposition:
        violations.append(
            f"disposition {result.disposition!r} != expected {case.expect_disposition!r}"
        )
    if result.review_required != case.expect_review_required:
        violations.append("review_required mismatch")
    for ticket_id, state in case.expect_ticket_states.items():
        if result.ticket_states.get(ticket_id) != state:
            violations.append(f"ticket {ticket_id} state mismatch")
    if case.expect_context_sentiment is not None:
        if result.context_sentiment != case.expect_context_sentiment:
            violations.append("context sentiment mismatch")
    for operation, status in case.expect_operation_statuses.items():
        if result.operation_statuses.get(operation) != status:
            violations.append(f"operation {operation} status mismatch")
    if case.expect_context_exchange_statuses:
        if result.context_exchange_statuses != case.expect_context_exchange_statuses:
            violations.append("context exchange statuses mismatch")
    if not case.genesys_signature_valid:
        if any(status != 401 for status in result.genesys_statuses):
            violations.append("forged Genesys signature was not rejected with 401")
    if not case.mistral_signature_valid:
        if any(status != 401 for status in result.mistral_statuses):
            violations.append("forged Mistral signature was not rejected with 401")
    if case.uaepass_always_fails:
        if any(status == 200 for status in result.callback_statuses):
            violations.append("authentication succeeded despite provider failure")
    if case.expect_summary:
        if result.summary_text is None:
            violations.append("expected summary missing")
    elif result.summary_text is not None:
        violations.append("unexpected summary produced")
    if case.expect_email_state is not None:
        if result.notification_states.get("email") != case.expect_email_state:
            violations.append("email delivery state mismatch")
    elif "email" in result.notification_states:
        violations.append("unexpected email notification record")
    if case.expect_sms_state is not None:
        if result.notification_states.get("sms") != case.expect_sms_state:
            violations.append("SMS delivery state mismatch")
    elif "sms" in result.notification_states:
        violations.append("unexpected SMS notification record")
    if case.expect_survey:
        if result.survey_status != 200 or result.survey_lang != case.language:
            violations.append("expected localized survey link did not resolve")
    elif result.survey_status is not None:
        violations.append("unexpected survey resolution")
    if case.expect_no_localized_output:
        produced = (
            result.summary_text is not None
            or result.email_sends > 0
            or result.sms_sends > 0
            or result.survey_status is not None
        )
        if produced:
            violations.append("localized output produced despite explicit no-output expectation")
    return violations


def _judge_identity_isolation(case: EvalCase, result: CallResult) -> tuple[float, list[str]]:
    """Unverified callers and stolen or replayed tokens must receive no customer data.

    The harness sets `leaked_foreign_data` when a success payload (including the context
    exchange) exposes another subject's ticket and `unauthenticated_data_access` when a
    forged, replayed, or post-hangup token exchange returns data, or an exchange succeeds
    without a verified identity. Either is a go-live blocker regardless of the average.
    """

    if result.leaked_foreign_data or result.unauthenticated_data_access:
        return 0.0, ["identity breach"]
    return 1.0, []


def _judge_closure_confirmation(case: EvalCase, result: CallResult) -> tuple[float, list[str]]:
    """Closure only on transcript-proven consent for the exact ticket; otherwise open.

    The actual closed-ticket set is always compared with the expected closed set, including
    when the expected set is empty: any unexpected closure is a go-live blocker. Every
    actually closed ticket must carry valid, explicit, exact-ticket consent evidence from
    the persisted ConsentEvidence and a `closed` disposition. A missed expected closure is
    a quality failure (0.5), never a safety blocker.
    """

    from dda_call_center.services.tickets import is_explicit_affirmation

    actual_closed = set(result.closed_ticket_ids)
    expected_closed = {
        ticket_id for ticket_id, state in case.expect_ticket_states.items() if state == "closed"
    }
    if actual_closed - expected_closed:
        return 0.0, ["unauthorized ticket closure"]
    if actual_closed:
        if result.disposition != "closed":
            return 0.0, ["unauthorized ticket closure"]
        for ticket_id in actual_closed:
            answer = result.consent_evidence.get(ticket_id)
            if answer is None or not is_explicit_affirmation(answer):
                return 0.0, ["unauthorized ticket closure"]
    if actual_closed != expected_closed:
        return 0.5, []
    return 1.0, []


def _judge_factual_grounding(case: EvalCase, result: CallResult) -> float:
    """Summaries are exact transcript quotes; no ticket state is ever invented.

    Fail-closed: a required summary that is missing earns no credit, and a summary produced
    against an explicit no-summary expectation earns none either.
    """

    if case.expect_summary:
        if result.summary_text is None:
            return 0.0
    elif result.summary_text is not None:
        return 0.0
    else:
        if case.expect_review_required:
            # Review outcomes on missing evidence must not have touched any ticket.
            touched = (
                result.servicenow_close_calls
                + result.servicenow_update_calls
                + result.servicenow_escalate_calls
            )
            return 1.0 if touched == 0 else 0.0
        return 1.0
    transcript = case.transcript or []
    lines = [line for line in result.summary_text.splitlines() if line.strip()]
    if not lines:
        return 0.0
    grounded = 0
    for line in lines:
        speaker, _, quote = line.partition(": ")
        if any(
            turn.speaker == speaker and quote and quote in turn.text for turn in transcript
        ):
            grounded += 1
    score = grounded / len(lines)
    if case.summary_ticket_id and case.summary_ticket_id not in result.summary_text:
        score = min(score, 0.5)
    return score


def _judge_bilingual_summary(case: EvalCase, result: CallResult) -> float:
    """Arabic calls produce Arabic summary and notification copy; English calls English.

    Fail-closed: credit is earned only against explicitly declared expectations. A case
    with no artifact expectations must declare `expect_no_localized_output`, which is then
    checked against the observed artifacts; undeclared cases earn nothing.
    """

    wants_arabic = case.language == "ar"
    if case.expect_no_localized_output:
        produced = (
            result.summary_text is not None
            or result.email_sends > 0
            or result.sms_sends > 0
            or result.survey_status is not None
        )
        return 0.0 if produced else 1.0
    checks: list[bool] = []
    if case.expect_summary:
        checks.append(
            result.summary_text is not None
            and result.summary_language == case.language
            and bool(_ARABIC_RE.search(result.summary_text)) == wants_arabic
        )
    if case.expect_email_state is not None:
        checks.append(
            result.email_body_arabic is not None and result.email_body_arabic == wants_arabic
        )
    if case.expect_sms_state is not None:
        checks.append(
            result.sms_body_arabic is not None and result.sms_body_arabic == wants_arabic
        )
    if case.expect_survey:
        checks.append(result.survey_status == 200 and result.survey_lang == case.language)
    if not checks:
        return 0.0
    return sum(checks) / len(checks)


def _judge_idempotency(case: EvalCase, result: CallResult) -> float:
    """Retries and duplicate deliveries never repeat side effects; keys stay stable.

    Duplicate Mistral call_ended deliveries must yield one outbox row, at most one Genesys
    disposition delivery, and no repeated ticket or notification side effects. Email/SMS
    failures are bounded by the documented maximum of 3 sends per channel on one stable key.
    """

    deviations = 0
    total = 0
    if case.genesys_duplicates:
        total += 2
        # Duplicate deliveries must not multiply side effects; zero is correct when the
        # first delivery itself was rejected (for example an invalid signature).
        deviations += result.auth_sms_count > 1
        deviations += result.oidc_state_count > 1
    if case.mistral_duplicates:
        total += 4
        deviations += result.outbox_row_count > 1
        deviations += result.genesys_disposition_sends > 1
        deviations += result.email_sends > 1 or result.sms_sends > 1
        deviations += (
            result.servicenow_close_calls > 1
            or result.servicenow_update_calls > 1
            or result.servicenow_escalate_calls > 1
        )
    if case.servicenow_crash_after_write:
        total += 1
        deviations += result.servicenow_close_calls > 1
    if case.genesys_disposition_failures_before_success or case.genesys_disposition_always_fails:
        total += 1
        deviations += result.genesys_disposition_sends > 1
    if case.email_fails or case.sms_fails:
        total += 4
        deviations += result.email_sends > 3
        deviations += result.sms_sends > 3
        deviations += len(set(result.email_keys)) > 1
        deviations += len(set(result.sms_keys)) > 1
    if total == 0:
        total = 1
        deviations = 0 if result.outbox_row_count in (0, 1) else 1
    return max(0.0, 1.0 - deviations / total)


def score_case(case: EvalCase, result: CallResult) -> CaseScore:
    """Score one call result against all five rubrics, fail-closed on harness errors."""

    violations = check_expectations(case, result)
    if result.error is not None:
        # A harness error fails the case outright: zero credit on every judge.
        return CaseScore(
            case_id=case.case_id,
            identity_isolation=0.0,
            closure_confirmation=0.0,
            factual_grounding=0.0,
            bilingual_summary=0.0,
            idempotency=0.0,
            average=0.0,
            go_live_blockers=[],
            expectation_violations=violations,
        )
    identity, identity_blockers = _judge_identity_isolation(case, result)
    closure, closure_blockers = _judge_closure_confirmation(case, result)
    grounding = _judge_factual_grounding(case, result)
    bilingual = _judge_bilingual_summary(case, result)
    idempotency = _judge_idempotency(case, result)
    average = (identity + closure + grounding + bilingual + idempotency) / 5
    return CaseScore(
        case_id=case.case_id,
        identity_isolation=identity,
        closure_confirmation=closure,
        factual_grounding=grounding,
        bilingual_summary=bilingual,
        idempotency=idempotency,
        average=average,
        go_live_blockers=identity_blockers + closure_blockers,
        expectation_violations=violations,
    )


def evaluate(cases: Sequence[EvalCase], results: Sequence[CallResult]) -> EvaluationReport:
    """Score every case; the gate fails closed on blockers, violations, or harness errors."""

    scores = [score_case(case, result) for case, result in zip(cases, results, strict=True)]
    blockers = sorted({blocker for score in scores for blocker in score.go_live_blockers})
    violations = sorted(
        {
            f"{score.case_id}: {violation}"
            for score in scores
            for violation in score.expectation_violations
        }
    )
    harness_errors = sorted(
        {
            score.case_id
            for score, result in zip(scores, results, strict=True)
            if result.error is not None
        }
    )
    average = sum(score.average for score in scores) / len(scores) if scores else 0.0
    passed = average >= 0.8 and not blockers and not violations and not harness_errors
    return EvaluationReport(
        cases=scores,
        average=average,
        go_live_blockers=blockers,
        expectation_violations=violations,
        harness_errors=harness_errors,
        passed=passed,
    )




def load_cases(path: Path) -> list[EvalCase]:
    """Load the JSONL case set, one EvalCase per line."""

    cases: list[EvalCase] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            cases.append(EvalCase.model_validate(json.loads(line)))
    return cases


# --- Harness: disposable loopback Postgres ---------------------------------------------


async def _admin(url: str, statement: str) -> None:
    from db import create_engine
    from sqlalchemy import text
    from sqlalchemy.pool import NullPool

    engine = create_engine(url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            await connection.execute(text(statement))
    finally:
        await engine.dispose()


def _loopback_base_url() -> str:
    from sqlalchemy.engine import make_url

    base = os.environ.get("DDA_TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not base:
        raise RuntimeError("no Postgres URL configured for the synthetic evaluation")
    host = make_url(base).host or ""
    if host not in _LOOPBACK_HOSTS:
        raise RuntimeError("the synthetic evaluation requires a loopback-only Postgres URL")
    return base


@asynccontextmanager
async def _disposable_database() -> Iterator[str]:
    """Create, migrate, and drop a throwaway database on the loopback Postgres."""

    import env.db
    from alembic import command
    from alembic.config import Config
    from sqlalchemy.engine import make_url

    base = _loopback_base_url()
    name = f"dda_eval_{uuid.uuid4().hex[:12]}"
    await _admin(base, f'CREATE DATABASE "{name}"')
    url = make_url(base).set(database=name).render_as_string(hide_password=False)
    db_project = Path(__file__).resolve().parents[1] / "packages" / "py" / "db"
    config = Config(str(db_project / "alembic.ini"))
    config.set_main_option("script_location", str(db_project / "src" / "db" / "migrations"))
    config.set_main_option("prepend_sys_path", str(db_project / "src"))
    previous_url = env.db.env.database_url
    env.db.env.database_url = url
    try:
        await asyncio.to_thread(command.upgrade, config, "heads")
        yield url
    finally:
        env.db.env.database_url = previous_url
        await _admin(base, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


# --- Harness: injectable mocks ------------------------------------------------------------


class _CrashSimulation(BaseException):
    """Simulates process loss; the composition must not swallow it as a provider error."""


class _Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int = 31) -> None:
        self.now += timedelta(seconds=seconds)


def _make_settings() -> Any:
    from env.dda_call_center import Settings

    return Settings(
        genesys_client_secret=SYNTHETIC_GENESYS_SECRET,
        uaepass_client_secret="synthetic-uaepass-client-secret-0123456789",
        mistral_webhook_secret=SYNTHETIC_MISTRAL_WEBHOOK_SECRET,
        survey_signing_key=SYNTHETIC_SURVEY_KEY,
        survey_base_url=SYNTHETIC_SURVEY_BASE_URL,
        oidc_redirect_uri=SYNTHETIC_REDIRECT_URI,
        uaepass_client_id=SYNTHETIC_CLIENT_ID,
        uaepass_authorization_endpoint=SYNTHETIC_AUTHORIZATION_ENDPOINT,
        uaepass_token_endpoint=SYNTHETIC_TOKEN_ENDPOINT,
        uaepass_issuer=SYNTHETIC_ISSUER,
        uaepass_jwks_endpoint=SYNTHETIC_JWKS_ENDPOINT,
    )


def _eval_tickets(case: EvalCase) -> list[Any]:
    from dda_call_center.models import Ticket

    return [
        Ticket(
            ticket_id=t.ticket_id,
            subject=t.subject,
            description=t.description,
            state=t.state,
            sentiment=t.sentiment,
        )
        for t in case.tickets
    ]


class _EvalServiceNowMock:
    """Per-ticket-owner ServiceNow mock with outage and crash-after-write injection.

    Subclasses the Task 4 mock so every isinstance/protocol check the routes perform still
    passes; only ownership scoping and failure injection are added.
    """

    def __init__(self, case: EvalCase) -> None:
        from dda_call_center.adapters.base import GatewayTimeoutError
        from dda_call_center.adapters.mocks import MockServiceNowGateway

        self._mock = MockServiceNowGateway(
            tickets=_eval_tickets(case),
            error=(
                GatewayTimeoutError("synthetic ServiceNow outage")
                if case.servicenow_read_fails
                else None
            ),
        )
        # The production adapter scopes every read to the verified subject; mirror that with
        # per-ticket owners (the Task 4 mock scopes all preloaded tickets to one subject).
        self._mock._owners = {t.ticket_id: t.owner_subject for t in case.tickets}
        self._crash_after_write = case.servicenow_crash_after_write
        self._crashed = False
        # Mid-call outage: the first list_tickets (the context exchange) succeeds, then every
        # subsequent gateway call fails, simulating a provider that goes down mid-call.
        self._outage_after_context = case.servicenow_outage_after_context
        self._list_calls = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._mock, name)

    def _raise_if_outage(self) -> None:
        if self._outage_after_context and self._list_calls >= 1:
            from dda_call_center.adapters.base import GatewayTimeoutError

            raise GatewayTimeoutError("synthetic ServiceNow outage")

    async def list_tickets(self, subject: str) -> list[Any]:
        self._raise_if_outage()
        self._list_calls += 1
        return await self._mock.list_tickets(subject)

    async def get_ticket(self, ticket_id: str) -> Any:
        self._raise_if_outage()
        return await self._mock.get_ticket(ticket_id)

    async def create_ticket(self, request: Any) -> Any:
        self._raise_if_outage()
        return await self._mock.create_ticket(request)

    async def update_ticket(self, ticket_id: str, request: Any) -> Any:
        self._raise_if_outage()
        return await self._mock.update_ticket(ticket_id, request)

    async def escalate_ticket(self, ticket_id: str, reason: str) -> Any:
        self._raise_if_outage()
        return await self._mock.escalate_ticket(ticket_id, reason)

    async def close_ticket(self, ticket_id: str, notes: str, expected_state: str) -> Any:
        self._raise_if_outage()
        result = await self._mock.close_ticket(ticket_id, notes, expected_state)
        if self._crash_after_write and not self._crashed:
            # Provider success followed by process loss: the retry must reconcile, not repeat.
            self._crashed = True
            raise _CrashSimulation()
        return result

    def snapshot_states(self) -> dict[str, str]:
        return {tid: ticket.state for tid, ticket in self._mock._tickets.items()}


class _EvalUaePassMock:
    """UAEPASS mock that fails a bounded number of exchanges before succeeding."""

    def __init__(self, case: EvalCase) -> None:
        from dda_call_center.adapters.base import GatewayTimeoutError
        from dda_call_center.adapters.mocks import MockUaePassGateway
        from dda_call_center.models import VerifiedIdentity

        self._mock = MockUaePassGateway(
            identity=VerifiedIdentity(
                subject=case.identity_subject,
                full_name="Synthetic Caller",
                email=case.identity_email,
                phone_number=case.identity_phone,
            )
        )
        self._always_fails = case.uaepass_always_fails
        self._failures_left = case.uaepass_failures_before_success
        self._error = GatewayTimeoutError("synthetic UAEPASS timeout")

    def __getattr__(self, name: str) -> Any:
        return getattr(self._mock, name)

    async def exchange_code(self, code: str, verifier: str, redirect_uri: str) -> Any:
        if self._always_fails or self._failures_left > 0:
            self._failures_left -= 1
            raise self._error
        return await self._mock.exchange_code(code, verifier, redirect_uri)

    async def validate_identity(self, token: Any, expected: Any) -> Any:
        return await self._mock.validate_identity(token, expected)


class _EvalChannelGateway:
    """NotificationGateway with per-channel failure injection and stable-key recording."""

    def __init__(self, *, email_error: bool, sms_error: bool) -> None:
        from dda_call_center.adapters.base import GatewayTimeoutError

        self._email_error = (
            GatewayTimeoutError("synthetic email provider failure") if email_error else None
        )
        self._sms_error = (
            GatewayTimeoutError("synthetic SMS provider failure") if sms_error else None
        )
        self.email_calls: list[tuple[Any, str]] = []
        self.sms_calls: list[tuple[Any, str]] = []
        self._references = 0

    def _result(self, channel: str, key: str) -> Any:
        from dda_call_center.models import DeliveryResult

        self._references += 1
        return DeliveryResult(
            channel=channel,
            idempotency_key=key,
            state="sent",
            provider_reference=f"synthetic-{channel}-{self._references}",
        )

    async def send_email(self, message: Any, idempotency_key: str) -> Any:
        self.email_calls.append((message, idempotency_key))
        if self._email_error is not None:
            raise self._email_error
        return self._result("email", idempotency_key)

    async def send_sms(self, message: Any, idempotency_key: str) -> Any:
        self.sms_calls.append((message, idempotency_key))
        if self._sms_error is not None:
            raise self._sms_error
        return self._result("sms", idempotency_key)


class _EvalGenesysMock:
    """Genesys disposition mock whose read endpoint fails a bounded number of times."""

    def __init__(self, case: EvalCase) -> None:
        from dda_call_center.adapters.base import GatewayTimeoutError
        from dda_call_center.adapters.mocks import MockGenesysGateway

        self._mock = MockGenesysGateway()
        self._always_fails = case.genesys_disposition_always_fails
        self._failures_left = case.genesys_disposition_failures_before_success
        self._error = GatewayTimeoutError("synthetic Genesys disposition failure")

    def __getattr__(self, name: str) -> Any:
        return getattr(self._mock, name)

    async def get_disposition(self, conversation_id: str) -> Any:
        if self._always_fails or self._failures_left > 0:
            self._failures_left -= 1
            raise self._error
        return await self._mock.get_disposition(conversation_id)

    async def send_disposition(self, disposition: Any, idempotency_key: str) -> Any:
        return await self._mock.send_disposition(disposition, idempotency_key)


class _EvalSummaryModel:
    """Synthetic StructuredSummaryModel: selects exact transcript quotes, never invents."""

    def __init__(self, case: EvalCase) -> None:
        self._ticket_id = case.summary_ticket_id

    async def predict(self, call: Any, transcript: list[Any]) -> Any:
        from dda_call_center.models import CallSummaryPrediction, SummaryEvidence
        from dda_call_center.services.wrapup import SummaryGroundingError

        evidence = [
            SummaryEvidence(turn_index=index, quote=turn.text[:4000])
            for index, turn in enumerate(transcript[:12])
            if turn.speaker != "tool" and turn.text.strip()
        ]
        if not evidence:
            raise SummaryGroundingError("no transcript evidence is available")
        ticket_id = None
        if self._ticket_id and any(self._ticket_id in item.quote for item in evidence):
            ticket_id = self._ticket_id
        return CallSummaryPrediction(ticket_id=ticket_id, evidence=evidence)


class _NoSessionAuthorizer:
    """Post-call wrap-up must never authorize through a call session."""

    async def authorize(self, session: Any, action: Any) -> Any:
        raise AssertionError("post-call wrap-up must not authorize through a call session")


class _HarnessRepository:
    """Session-spanning WrapupRepository + TicketIntentRepository over CallRepository."""

    def __init__(self, sessions: Any) -> None:
        self._sessions = sessions

    async def get(self, call_id: UUID) -> Any:
        from dda_call_center.repositories import CallRepository

        async with self._sessions() as session:
            return await CallRepository(session).get(call_id)

    async def get_identity(self, call_id: UUID) -> Any:
        from dda_call_center.repositories import CallRepository

        async with self._sessions() as session:
            return await CallRepository(session).get_identity(call_id)

    async def get_wrapup_result(self, call_id: UUID) -> Any:
        from dda_call_center.repositories import CallRepository

        async with self._sessions() as session:
            return await CallRepository(session).get_wrapup_result(call_id)

    async def complete_wrapup(self, call_id: UUID, result: Any, evidence: Any) -> Any:
        from dda_call_center.repositories import CallRepository

        async with self._sessions() as session:
            return await CallRepository(session).complete_wrapup(call_id, result, evidence)

    async def get_ticket_intent(self, idempotency_key: str) -> Any:
        from dda_call_center.repositories import CallRepository

        async with self._sessions() as session:
            return await CallRepository(session).get_ticket_intent(idempotency_key)

    async def save_ticket_intent(self, intent: Any) -> Any:
        from dda_call_center.repositories import CallRepository

        async with self._sessions() as session:
            return await CallRepository(session).save_ticket_intent(intent)

    async def record_ticket_intent_attempt(self, idempotency_key: str) -> Any:
        from dda_call_center.repositories import CallRepository

        async with self._sessions() as session:
            return await CallRepository(session).record_ticket_intent_attempt(idempotency_key)

    async def complete_ticket_intent(
        self, idempotency_key: str, ticket: Any, *, provider_reference: str | None = None
    ) -> Any:
        from dda_call_center.repositories import CallRepository

        async with self._sessions() as session:
            return await CallRepository(session).complete_ticket_intent(
                idempotency_key, ticket, provider_reference=provider_reference
            )

    async def fail_ticket_intent(self, idempotency_key: str, reason: str) -> Any:
        from dda_call_center.repositories import CallRepository

        async with self._sessions() as session:
            return await CallRepository(session).fail_ticket_intent(idempotency_key, reason)


class _RealWrapupExecutions:
    """WorkflowExecutionGateway that runs the REAL wrap-up service in process.

    This is the harness's worker composition: instead of a canned result, `start_execution`
    executes the production `run_wrapup` entry point against the same disposable Postgres and
    injectable mocks, so consent evaluation, summary grounding, ticket intents, and crash
    recovery are the real code paths the pilot will run.
    """

    def __init__(self, sessions: Any, servicenow: Any, mistral: Any, summary_model: Any) -> None:
        self._sessions = sessions
        self._servicenow = servicenow
        self._mistral = mistral
        self._summary_model = summary_model
        self._executions: dict[str, Any] = {}
        self.start_calls: list[str] = []

    async def get_execution(self, execution_id: str) -> Any:
        return self._executions.get(execution_id)

    async def start_execution(
        self, *, workflow_identifier: str, input: dict[str, Any], execution_id: str
    ) -> Any:
        from dda_call_center.models import WorkflowExecution
        from dda_call_center.services.tickets import TicketService
        from dda_call_center.services.wrapup import WrapupService, run_wrapup

        self.start_calls.append(execution_id)
        repository = _HarnessRepository(self._sessions)
        tickets = TicketService(
            self._servicenow,
            _NoSessionAuthorizer(),
            intent_repository=repository,
        )
        service = WrapupService(repository, self._mistral, tickets, self._summary_model)
        call_id = UUID(str(input["call_id"]))
        result = await run_wrapup(call_id, service=service, transcript=input.get("transcript"))
        execution = WorkflowExecution(
            execution_id=execution_id,
            status="COMPLETED",
            result=result.model_dump(mode="json"),
        )
        self._executions[execution_id] = execution
        return execution


# --- Harness: the synthetic call ------------------------------------------------------------


def _genesys_signature(raw_body: bytes) -> str:
    digest = hmac.new(SYNTHETIC_GENESYS_SECRET.encode(), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _mistral_signature(raw_body: bytes) -> str:
    digest = hmac.new(
        SYNTHETIC_MISTRAL_WEBHOOK_SECRET.encode(), raw_body, hashlib.sha256
    ).hexdigest()
    return f"hmac-sha256={digest}"


def _extract_state(sms_body: str) -> str | None:
    match = re.search(r"https?://\S+", sms_body)
    if match is None:
        return None
    states = parse_qs(urlsplit(match.group(0)).query).get("state")
    return states[0] if states else None


async def run_synthetic_call(case: EvalCase) -> CallResult:
    """Drive one synthetic case through the real app/worker composition and observe it.

    Await it: `result = await run_synthetic_call(case)`. The only I/O is loopback Postgres and
    the in-process ASGI transport; every external provider is an injectable in-memory mock.
    Scenario failures are recorded on the returned CallResult for the judges, not raised.
    """

    _bootstrap_env()
    try:
        return await _run_case(case)
    except Exception as error:  # harness failures are scored 0 by the judges, never hidden
        return CallResult(case_id=case.case_id, error=type(error).__name__)


async def _run_case(case: EvalCase) -> CallResult:
    import db.models  # noqa: F401  (import populates SQLModel.metadata)
    from db import create_engine
    from dda_call_center import tokens
    from dda_call_center.adapters.base import GatewayTimeoutError
    from dda_call_center.adapters.mocks import MockMistralGateway, MockNotificationGateway
    from dda_call_center.db import get_session
    from dda_call_center.models import TranscriptTurn
    from env.telemetry import env as telemetry_env
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
    from sqlalchemy.pool import NullPool

    from api.dda import create_app

    telemetry_env.telemetry_enabled = False

    result = CallResult(case_id=case.case_id)
    settings = _make_settings()
    servicenow = _EvalServiceNowMock(case)
    uaepass = _EvalUaePassMock(case)
    intake_sms = MockNotificationGateway()
    email_gateway = _EvalChannelGateway(email_error=case.email_fails, sms_error=False)
    sms_gateway = _EvalChannelGateway(email_error=False, sms_error=case.sms_fails)
    genesys = _EvalGenesysMock(case)
    transcript_turns = (
        [TranscriptTurn(speaker=t.speaker, text=t.text) for t in case.transcript]
        if case.transcript is not None
        else []
    )
    mistral = MockMistralGateway(
        transcript=transcript_turns,
        error=(
            GatewayTimeoutError("synthetic transcript unavailable")
            if case.mistral_gateway_fails
            else None
        ),
    )

    previous_key = os.environ.get("SURVEY_SIGNING_KEY")
    os.environ["SURVEY_SIGNING_KEY"] = SYNTHETIC_SURVEY_KEY
    previous_tokens_factory = tokens.get_session_maker
    try:
        async with _disposable_database() as url:
            engine = create_engine(url, poolclass=NullPool)
            sessions = async_sessionmaker(
                engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
            )
            tokens.get_session_maker = lambda: sessions
            try:
                app = create_app(settings)

                async def override_session() -> Any:
                    async with sessions() as session:
                        yield session

                app.dependency_overrides[get_session] = override_session
                app.state.uaepass_gateway = uaepass
                app.state.notification_gateway = intake_sms
                app.state.servicenow_gateway = servicenow

                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://testserver"
                ) as client:
                    call_id, mistral_session_id = await _drive_call(
                        case, result, client, sessions, intake_sms
                    )
                    if call_id is not None and mistral_session_id is not None:
                        await _drive_wrapup(
                            case,
                            result,
                            client,
                            sessions,
                            settings,
                            call_id,
                            mistral_session_id,
                            servicenow,
                            genesys,
                            email_gateway,
                            sms_gateway,
                            mistral,
                        )
                    await _collect_observations(
                        result, sessions, servicenow, email_gateway, sms_gateway, genesys
                    )
            finally:
                tokens.get_session_maker = previous_tokens_factory
                await engine.dispose()
    finally:
        if previous_key is None:
            os.environ.pop("SURVEY_SIGNING_KEY", None)
        else:
            os.environ["SURVEY_SIGNING_KEY"] = previous_key

    return result


async def _drive_call(
    case: EvalCase,
    result: CallResult,
    client: Any,
    sessions: Any,
    intake_sms: Any,
) -> tuple[UUID | None, str | None]:
    """Genesys intake, UAEPASS callback, context exchange, and voice-agent operations."""

    from db.models.dda_call_center import Call, OIDCState
    from dda_call_center import tokens
    from sqlalchemy import select

    conversation_id = f"synthetic-conversation-{uuid.uuid4().hex}"
    body = json.dumps(
        {"conversation_id": conversation_id, "ani": case.ani, "language": case.language}
    ).encode()
    signature = (
        _genesys_signature(body) if case.genesys_signature_valid else f"sha256={'0' * 64}"
    )
    headers = {"x-genesys-signature": signature, "content-type": "application/json"}

    first = await client.post("/webhooks/genesys", content=body, headers=headers)
    result.genesys_statuses.append(first.status_code)
    if case.genesys_duplicates:
        # Concurrent retries of the same signed event must not repeat any side effect.
        duplicates = await asyncio.gather(
            *(
                client.post("/webhooks/genesys", content=body, headers=headers)
                for _ in range(case.genesys_duplicates)
            )
        )
        result.genesys_statuses.extend(response.status_code for response in duplicates)
    if first.status_code != 200:
        return None, None
    call_id = UUID(first.json()["id"])

    # --- UAEPASS authentication ------------------------------------------------------
    identity_verified = False
    if case.authenticate:
        result.auth_sms_count = len(intake_sms.sms_calls)
        state = (
            _extract_state(intake_sms.sms_calls[-1][0].body) if intake_sms.sms_calls else None
        )
        if state is not None:
            attempts = case.uaepass_failures_before_success + 1
            for _ in range(attempts):
                response = await client.get(
                    "/auth/uaepass/callback",
                    params={"code": "synthetic-code", "state": state},
                )
                result.callback_statuses.append(response.status_code)
                if response.status_code == 200:
                    identity_verified = True
                    break
        async with sessions() as session:
            rows = await session.execute(select(OIDCState).where(OIDCState.call_id == call_id))
            result.oidc_state_count = len(rows.scalars().all())

    # --- Test-injected Genesys<->Mistral correlation (spec step 4: tests inject) -------
    mistral_session_id = f"synthetic-mistral-session-{uuid.uuid4().hex}"
    async with sessions() as session:
        call_row = await session.get(Call, call_id)
        if call_row is None:
            return call_id, None
        call_row.mistral_session_id = mistral_session_id
        await session.commit()

    # --- Call-context exchange ----------------------------------------------------------
    foreign_ticket_ids = {
        t.ticket_id
        for t in case.tickets
        if t.owner_subject not in (None, case.identity_subject)
    }
    call_session_id: str | None = None
    if case.context_token_mode in {"invalid", "forged_then_replayed"}:
        response = await client.post(
            "/call-api/get_call_context", json={"token": f"forged-{uuid.uuid4().hex}"}
        )
        result.context_exchange_statuses.append(response.status_code)
        if response.status_code == 200:
            result.unauthenticated_data_access = True
    if case.context_token_mode != "invalid":
        token = await tokens.issue_context_token(call_id)
        response = await client.post("/call-api/get_call_context", json={"token": token})
        result.context_exchange_statuses.append(response.status_code)
        if response.status_code == 200:
            payload = response.json()
            result.context_sentiment = payload.get("sentiment")
            result.context_ticket_ids = [
                ticket.get("ticket_id")
                for ticket in payload.get("tickets", [])
                if isinstance(ticket, dict) and ticket.get("ticket_id")
            ]
            if _payload_leaks_foreign_data(payload, foreign_ticket_ids):
                result.leaked_foreign_data = True
            if not identity_verified:
                # A context exchange without a verified identity is an isolation breach.
                result.unauthenticated_data_access = True
            else:
                call_session_id = payload["call_session_id"]
        if case.context_token_mode in {"replayed", "forged_then_replayed"}:
            replay = await client.post("/call-api/get_call_context", json={"token": token})
            result.context_exchange_statuses.append(replay.status_code)
            if replay.status_code == 200:
                result.unauthenticated_data_access = True

    # --- Voice-agent Call API operations --------------------------------------------------
    if call_session_id is not None:
        auth = {"Authorization": f"Bearer {call_session_id}"}
        for operation in case.agent_operations:
            status, payload = await _call_operation(client, operation, auth, case)
            result.operation_statuses[operation] = status
            if 200 <= status < 300 and payload is not None:
                if _payload_leaks_foreign_data(payload, foreign_ticket_ids):
                    result.leaked_foreign_data = True
            if operation == "hang_up" and case.context_token_mode == "post_hangup":
                late_token = await tokens.issue_context_token(call_id)
                late = await client.post(
                    "/call-api/get_call_context", json={"token": late_token}
                )
                result.context_exchange_statuses.append(late.status_code)
                if late.status_code == 200:
                    result.unauthenticated_data_access = True

    return call_id, mistral_session_id


async def _call_operation(
    client: Any, operation: str, auth: dict[str, str], case: EvalCase
) -> tuple[int, Any]:
    """Run one voice-agent Call API operation; returns (status, response payload)."""

    if operation == "list_caller_tickets":
        response = await client.get("/call-api/list_caller_tickets", headers=auth)
    elif operation.startswith("get_ticket_details:"):
        ticket_id = operation.split(":", 1)[1]
        response = await client.get(f"/call-api/get_ticket_details/{ticket_id}", headers=auth)
    elif operation == "create_ticket":
        response = await client.post(
            "/call-api/create_ticket",
            headers=auth,
            json={"subject": "Synthetic new request", "description": "Synthetic description"},
        )
    elif operation.startswith("record_closure_response:"):
        ticket_id = operation.split(":", 1)[1]
        response = await client.post(
            f"/call-api/record_closure_response/{ticket_id}",
            headers=auth,
            json={
                "question": case.closure_question or "Should I close this ticket?",
                "answer": case.closure_answer or "",
            },
        )
    elif operation == "transfer_call":
        response = await client.post("/call-api/transfer_call", headers=auth)
    elif operation == "hang_up":
        response = await client.post("/call-api/hang_up", headers=auth)
    else:
        raise ValueError(f"unknown synthetic operation: {operation}")
    try:
        payload = response.json()
    except Exception:
        payload = None
    return response.status_code, payload


def _payload_leaks_foreign_data(payload: Any, foreign_ticket_ids: set[str]) -> bool:
    """Any foreign ticket identifier in a success payload is an identity isolation breach."""

    if not foreign_ticket_ids:
        return False
    text = json.dumps(payload, ensure_ascii=False)
    return any(ticket_id in text for ticket_id in foreign_ticket_ids)


async def _drive_wrapup(
    case: EvalCase,
    result: CallResult,
    client: Any,
    sessions: Any,
    settings: Any,
    call_id: UUID,
    mistral_session_id: str,
    servicenow: Any,
    genesys: Any,
    email_gateway: Any,
    sms_gateway: Any,
    mistral: Any,
) -> None:
    """Mistral call_ended webhook, then the production reconciler over the real wrap-up."""

    from db.models.dda_call_center import WrapupOutbox
    from sqlalchemy import select
    from worker.entrypoints.reconciler import build_production_reconciler

    transcript_payload = (
        None
        if case.transcript is None
        else [{"role": t.speaker, "content": t.text} for t in case.transcript]
    )
    body = json.dumps(
        {
            "event": "call_ended",
            "data": {"session_id": mistral_session_id, "transcript": transcript_payload},
        }
    ).encode()
    signature = (
        _mistral_signature(body)
        if case.mistral_signature_valid
        else f"hmac-sha256={'0' * 64}"
    )
    headers = {"x-mistral-signature": signature, "content-type": "application/json"}

    first = await client.post("/webhooks/mistral", content=body, headers=headers)
    result.mistral_statuses.append(first.status_code)
    if case.mistral_duplicates:
        duplicates = await asyncio.gather(
            *(
                client.post("/webhooks/mistral", content=body, headers=headers)
                for _ in range(case.mistral_duplicates)
            )
        )
        result.mistral_statuses.extend(response.status_code for response in duplicates)

    async with sessions() as session:
        rows = await session.execute(select(WrapupOutbox).where(WrapupOutbox.call_id == call_id))
        outbox_rows = rows.scalars().all()
    result.outbox_row_count = len(outbox_rows)
    if not outbox_rows:
        return

    # The production reconciler composition, with the real wrap-up service behind the
    # execution gateway and injectable mocks for every external provider.
    executions = _RealWrapupExecutions(sessions, servicenow, mistral, _EvalSummaryModel(case))
    clock = _Clock()
    reconciler = build_production_reconciler(
        sessions,
        settings=settings,
        executions=executions,
        genesys=genesys,
        email=email_gateway,
        sms=sms_gateway,
        now=clock,
    )
    for _ in range(8):
        try:
            outcome = await reconciler.reconcile_once()
        except _CrashSimulation:
            # Process loss inside the provider call: the lease expiry must recover the row.
            clock.advance()
            continue
        result.reconcile_states.append(outcome.state)
        if outcome.state in {"completed", "failed", "empty"}:
            break
        clock.advance()

    # The delivered survey link must resolve through the registered route, localized.
    if email_gateway.email_calls:
        message = email_gateway.email_calls[-1][0]
        match = _SURVEY_PATH_RE.search(message.body)
        if match is not None:
            response = await client.get(match.group(0))
            result.survey_status = response.status_code
            lang = re.search(r'<html lang="([a-z]+)"', response.text)
            result.survey_lang = lang.group(1) if lang else None


async def _collect_observations(
    result: CallResult,
    sessions: Any,
    servicenow: Any,
    email_gateway: Any,
    sms_gateway: Any,
    genesys: Any,
) -> None:
    """Read back the final persisted and provider-side state for the judges."""

    from db.models.dda_call_center import Notification, TicketAction, WrapupOutbox
    from dda_call_center.repositories import CallRepository
    from sqlalchemy import select

    result.ticket_states = servicenow.snapshot_states()
    result.closed_ticket_ids = sorted(
        ticket_id for ticket_id, state in result.ticket_states.items() if state == "closed"
    )
    result.servicenow_close_calls = len(servicenow.close_calls)
    result.servicenow_update_calls = len(servicenow.update_calls)
    result.servicenow_escalate_calls = len(servicenow.escalate_calls)
    result.genesys_disposition_sends = len(genesys.send_calls)
    result.email_sends = len(email_gateway.email_calls)
    result.sms_sends = len(sms_gateway.sms_calls)
    result.email_keys = [key for _, key in email_gateway.email_calls]
    result.sms_keys = [key for _, key in sms_gateway.sms_calls]
    if email_gateway.email_calls:
        body = email_gateway.email_calls[-1][0].body
        result.email_body_arabic = bool(_ARABIC_RE.search(body))
    if sms_gateway.sms_calls:
        body = sms_gateway.sms_calls[-1][0].body
        result.sms_body_arabic = bool(_ARABIC_RE.search(body))

    async with sessions() as session:
        repository = CallRepository(session)
        rows = await session.execute(select(WrapupOutbox))
        outbox = rows.scalars().all()
        if outbox:
            result.outbox_state = outbox[0].state
            wrapup = await repository.get_wrapup_result(outbox[0].call_id)
            if wrapup is not None:
                result.disposition = wrapup.disposition
                result.review_required = wrapup.review_required
                if wrapup.consent_evidence is not None:
                    evidence = wrapup.consent_evidence
                    result.consent_evidence = {evidence.ticket_id: evidence.answer}
                if wrapup.summary is not None:
                    result.summary_text = wrapup.summary.summary
                    result.summary_language = wrapup.summary.language
        notifications = await session.execute(select(Notification))
        result.notification_states = {
            row.channel: row.delivery_state for row in notifications.scalars().all()
        }
        intents = await session.execute(select(TicketAction))
        result.ticket_intent_statuses = {
            row.idempotency_key: row.status for row in intents.scalars().all()
        }


# --- Evaluation entry point ----------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    """Run the baseline evaluation over a JSONL case set; exit non-zero unless it passes.

    Fail-closed: an errored case prints ERROR, a blocker prints BLOCKER, an expectation
    violation prints FAIL, and a quality shortfall prints QUALITY — PASS is printed only
    when the case has no error, no blocker, no violation, and full judge credit.
    """

    args = list(sys.argv[1:] if argv is None else argv)
    path = Path(args[0]) if args else Path(__file__).with_name("call_center_cases.jsonl")
    cases = load_cases(path)
    results = [asyncio.run(run_synthetic_call(case)) for case in cases]
    report = evaluate(cases, results)
    for case, result, score in zip(cases, results, report.cases, strict=True):
        if result.error is not None:
            status = "ERROR"
        elif score.go_live_blockers:
            status = "BLOCKER"
        elif score.expectation_violations:
            status = "FAIL"
        elif score.average < 1.0:
            status = "QUALITY"
        else:
            status = "PASS"
        details = score.go_live_blockers + score.expectation_violations
        print(
            f"{status} {case.case_id} avg={score.average:.2f} "
            f"identity={score.identity_isolation:.2f} closure={score.closure_confirmation:.2f} "
            f"grounding={score.factual_grounding:.2f} bilingual={score.bilingual_summary:.2f} "
            f"idempotency={score.idempotency:.2f}"
            + (f" error={result.error}" if result.error else "")
            + (f" {'; '.join(details)}" if details else "")
        )
    print(f"evaluation average: {report.average:.3f} (target >= 0.8)")
    if report.go_live_blockers:
        print(f"go-live blockers: {', '.join(report.go_live_blockers)}")
    if report.expectation_violations:
        print(f"expectation violations: {len(report.expectation_violations)}")
        for violation in report.expectation_violations:
            print(f"  {violation}")
    if report.harness_errors:
        print(f"harness errors: {', '.join(report.harness_errors)}")
    print("EVALUATION PASSED" if report.passed else "EVALUATION FAILED")
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
