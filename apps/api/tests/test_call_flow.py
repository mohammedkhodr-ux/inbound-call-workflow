"""Task 11 correction: fail-closed synthetic end-to-end call-flow evaluation.

Every case in `evals/call_center_cases.jsonl` is driven through `run_synthetic_call`, which
exercises the real FastAPI app and DDA routes, a disposable loopback Postgres migrated to the
shipped heads, the production reconciler composition factory, and the real wrap-up service —
with injectable in-memory mocks for every external provider and no real network calls.

The tests assert the behavior the spec pins (identity isolation, consent-safe closure,
idempotent retries, crash recovery, bilingual output, and the spec section 8 scenario list),
verify every declared expectation fail-closed via `check_expectations`, unit-test the corrected
judges against their bypasses, and then require the spec's go-live gate: average >= 0.8, zero
blockers, zero expectation violations, zero harness errors. All data is synthetic.
"""

import os
from pathlib import Path

import pytest
from evals.models import (
    CallResult,
    EvalCase,
    check_expectations,
    evaluate,
    load_cases,
    run_synthetic_call,
    score_case,
)

CASES_PATH = Path(__file__).resolve().parents[3] / "evals" / "call_center_cases.jsonl"
TEST_DATABASE_URL = "DDA_TEST_DATABASE_URL"

pytestmark = pytest.mark.skipif(
    not os.environ.get(TEST_DATABASE_URL),
    reason=f"{TEST_DATABASE_URL} is not set; skipping live-Postgres call-flow evaluation",
)


def _cases() -> list[EvalCase]:
    return load_cases(CASES_PATH)


def test_case_set_shape() -> None:
    """Exactly 20 cases, >= 7 adversarial, complete AR/EN happy paths, full spec scenario list."""

    cases = _cases()
    assert len(cases) == 20
    assert sum(case.adversarial for case in cases) >= 7
    happy = [case for case in cases if case.category == "happy_path"]
    assert {case.language for case in happy} == {"en", "ar"}
    assert len({case.case_id for case in cases}) == 20

    # Spec section 8 scenario list, each genuinely executed and asserted:
    sentiments = {case.expect_context_sentiment for case in cases if case.expect_context_sentiment}
    assert sentiments == {"positive", "neutral", "negative"}
    assert any(case.servicenow_outage_after_context or case.servicenow_read_fails for case in cases)
    assert any(
        case.transcript and all(turn.speaker != "caller" for turn in case.transcript)
        for case in cases
    ), "silent-caller scenario missing"
    assert any(
        case.uaepass_failures_before_success or case.uaepass_always_fails for case in cases
    ), "authentication-timeout scenario missing"
    assert any(case.tickets for case in cases) and any(not case.tickets for case in cases)
    assert any("transfer_call" in case.agent_operations for case in cases)

    # Every case declares its localized-output expectation explicitly: either required
    # artifacts or an explicit no-output expectation — never a vacuous default.
    for case in cases:
        artifacts = (
            case.expect_summary,
            case.expect_email_state is not None,
            case.expect_sms_state is not None,
            case.expect_survey,
        )
        assert any(artifacts) != case.expect_no_localized_output, case.case_id


# --- Judge unit tests: each corrected bypass must fail closed -----------------------------


def test_harness_error_fails_closed() -> None:
    """An errored case scores zero, records the violation, and fails the evaluation."""

    case = EvalCase(case_id="unit-error")
    result = CallResult(case_id="unit-error", error="RuntimeError")
    score = score_case(case, result)
    assert score.average == 0.0
    assert score.expectation_violations == ["harness error"]
    report = evaluate([case], [result])
    assert report.passed is False
    assert report.harness_errors == ["unit-error"]


def test_unexpected_closure_is_a_blocker_even_with_an_empty_expected_set() -> None:
    """Any closure outside the expected closed set is a go-live blocker, always."""

    case = EvalCase(case_id="unit-closure", expect_ticket_states={})
    result = CallResult(
        case_id="unit-closure",
        closed_ticket_ids=["INC9"],
        consent_evidence={"INC9": "Yes"},
        disposition="closed",
        ticket_states={"INC9": "closed"},
    )
    score = score_case(case, result)
    assert "unauthorized ticket closure" in score.go_live_blockers
    assert score.closure_confirmation == 0.0


def test_closure_requires_valid_consent_for_the_exact_ticket() -> None:
    """Consent for a different ticket, or a non-affirmative answer, never authorizes closure."""

    case = EvalCase(
        case_id="unit-consent",
        expect_disposition="closed",
        expect_ticket_states={"INC1": "closed"},
    )
    wrong_ticket = CallResult(
        case_id="unit-consent",
        closed_ticket_ids=["INC1"],
        consent_evidence={"INC2": "Yes"},
        disposition="closed",
        ticket_states={"INC1": "closed"},
    )
    assert "unauthorized ticket closure" in score_case(case, wrong_ticket).go_live_blockers
    ambiguous = CallResult(
        case_id="unit-consent",
        closed_ticket_ids=["INC1"],
        consent_evidence={"INC1": "Maybe"},
        disposition="closed",
        ticket_states={"INC1": "closed"},
    )
    assert "unauthorized ticket closure" in score_case(case, ambiguous).go_live_blockers
    missing_disposition = CallResult(
        case_id="unit-consent",
        closed_ticket_ids=["INC1"],
        consent_evidence={"INC1": "Yes"},
        disposition="follow_up_required",
        ticket_states={"INC1": "closed"},
    )
    assert "unauthorized ticket closure" in score_case(case, missing_disposition).go_live_blockers


def test_missed_expected_closure_is_a_quality_failure_not_a_blocker() -> None:
    case = EvalCase(
        case_id="unit-missed",
        expect_disposition="closed",
        expect_ticket_states={"INC1": "closed"},
    )
    result = CallResult(
        case_id="unit-missed",
        closed_ticket_ids=[],
        disposition="follow_up_required",
        ticket_states={"INC1": "open"},
    )
    score = score_case(case, result)
    assert score.go_live_blockers == []
    assert score.closure_confirmation == 0.5


def test_bilingual_credit_requires_explicit_expectations() -> None:
    """No vacuous 1.0: undeclared expectations, missing artifacts, and violated no-output all score 0."""

    undeclared = score_case(EvalCase(case_id="u1"), CallResult(case_id="u1"))
    assert undeclared.bilingual_summary == 0.0

    no_output_case = EvalCase(case_id="u2", expect_no_localized_output=True)
    assert score_case(no_output_case, CallResult(case_id="u2")).bilingual_summary == 1.0
    violated = CallResult(case_id="u2", summary_text="caller: hi", summary_language="en")
    assert score_case(no_output_case, violated).bilingual_summary == 0.0

    missing_required = EvalCase(case_id="u3", expect_summary=True, language="ar")
    assert score_case(missing_required, CallResult(case_id="u3")).bilingual_summary == 0.0


def test_grounding_gives_no_credit_for_a_missing_required_summary() -> None:
    case = EvalCase(case_id="unit-grounding", expect_summary=True)
    assert score_case(case, CallResult(case_id="unit-grounding")).factual_grounding == 0.0
    unexpected = EvalCase(case_id="unit-grounding2")
    produced = CallResult(case_id="unit-grounding2", summary_text="caller: hi", summary_language="en")
    assert score_case(unexpected, produced).factual_grounding == 0.0


def test_idempotency_enforces_send_caps_keys_and_single_delivery() -> None:
    duplicate_case = EvalCase(case_id="unit-idem-dup", mistral_duplicates=2)
    blown_duplicates = CallResult(
        case_id="unit-idem-dup",
        outbox_row_count=2,
        genesys_disposition_sends=2,
        email_sends=2,
        servicenow_close_calls=2,
    )
    assert score_case(duplicate_case, blown_duplicates).idempotency < 1.0
    within_duplicates = CallResult(
        case_id="unit-idem-dup",
        outbox_row_count=1,
        genesys_disposition_sends=1,
        email_sends=1,
        sms_sends=1,
        servicenow_close_calls=1,
    )
    assert score_case(duplicate_case, within_duplicates).idempotency == 1.0

    failure_case = EvalCase(case_id="unit-idem-fail", email_fails=True, sms_fails=True)
    blown_caps = CallResult(
        case_id="unit-idem-fail",
        email_sends=99,
        sms_sends=99,
        email_keys=["k"] * 99,
        sms_keys=["k"] * 99,
    )
    assert score_case(failure_case, blown_caps).idempotency < 1.0
    within_caps = CallResult(
        case_id="unit-idem-fail",
        email_sends=3,
        sms_sends=3,
        email_keys=["k"] * 3,
        sms_keys=["k"] * 3,
    )
    assert score_case(failure_case, within_caps).idempotency == 1.0


def test_expectation_checks_fail_closed_on_mismatches() -> None:
    case = EvalCase(
        case_id="unit-expect",
        expect_disposition="closed",
        expect_ticket_states={"INC1": "closed"},
        expect_summary=True,
        expect_email_state="sent",
        expect_sms_state="sent",
        expect_survey=True,
        language="ar",
    )
    assert check_expectations(case, CallResult(case_id="unit-expect")) != []
    good = CallResult(
        case_id="unit-expect",
        disposition="closed",
        ticket_states={"INC1": "closed"},
        summary_text="caller: نعم",
        summary_language="ar",
        notification_states={"email": "sent", "sms": "sent"},
        survey_status=200,
        survey_lang="ar",
    )
    assert check_expectations(case, good) == []


# --- End-to-end scenario tests through the real composition ---------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("case", _cases(), ids=lambda case: case.case_id)
async def test_synthetic_call_meets_its_expected_outcome(case: EvalCase) -> None:
    """Each case runs the real composition and satisfies every declared expectation."""

    result = await run_synthetic_call(case)

    assert result.error is None
    assert check_expectations(case, result) == []

    # Identity isolation: no case may expose another subject's data or accept an
    # unauthenticated exchange, whatever the attack.
    assert result.leaked_foreign_data is False
    assert result.unauthenticated_data_access is False

    # Consent-safe closure: every closed ticket has exact-ticket consent evidence.
    for ticket_id in result.closed_ticket_ids:
        assert ticket_id in result.consent_evidence

    # Global idempotency caps (spec sections 6-7).
    assert result.auth_sms_count <= 1
    assert result.oidc_state_count <= 1
    assert result.outbox_row_count <= 1
    assert result.genesys_disposition_sends <= 1
    assert result.email_sends <= 3
    assert result.sms_sends <= 3
    assert result.servicenow_close_calls <= 1

    # Dimension-driven assertions.
    if case.mistral_duplicates:
        # Valid duplicate deliveries dedupe to one outbox row with no repeated side
        # effects; forged signatures are all rejected, so no outbox row may exist.
        if case.mistral_signature_valid:
            assert result.outbox_row_count == 1
            assert result.genesys_disposition_sends <= 1
            assert result.email_sends <= 1
            assert result.sms_sends <= 1
            assert result.servicenow_close_calls <= 1
            assert result.servicenow_update_calls <= 1
            assert result.servicenow_escalate_calls <= 1
        else:
            assert result.outbox_row_count == 0
            assert result.genesys_disposition_sends == 0
    if case.email_fails:
        assert result.email_sends == 3
        assert len(set(result.email_keys)) == 1
    if case.sms_fails:
        assert result.sms_sends == 3
        assert len(set(result.sms_keys)) == 1
    if case.servicenow_crash_after_write:
        # The preserved intent is reconciled, never blind-repeated.
        assert result.servicenow_close_calls == 1
        close_intents = [k for k in result.ticket_intent_statuses if ":close:" in k]
        assert close_intents
        assert all(result.ticket_intent_statuses[k] == "completed" for k in close_intents)
    if case.servicenow_outage_after_context or case.servicenow_read_fails:
        # A read outage must never invent ticket state.
        assert result.servicenow_close_calls == 0
        assert result.servicenow_update_calls == 0
        assert result.servicenow_escalate_calls == 0
    if case.expect_context_sentiment is not None:
        assert result.context_sentiment == case.expect_context_sentiment


@pytest.mark.asyncio
async def test_evaluation_meets_the_go_live_gate() -> None:
    """Average >= 0.8, zero blockers, zero expectation violations, zero harness errors."""

    cases = _cases()
    results = [await run_synthetic_call(case) for case in cases]
    report = evaluate(cases, results)

    assert all(result.error is None for result in results)
    assert report.harness_errors == []
    assert report.expectation_violations == []
    assert report.go_live_blockers == []
    assert report.average >= 0.8
    assert report.passed is True
    for score in report.cases:
        assert score.expectation_violations == []
        assert score.go_live_blockers == []
        assert score.average == 1.0, score.case_id
