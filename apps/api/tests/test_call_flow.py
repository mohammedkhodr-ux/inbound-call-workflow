"""Task 11: synthetic end-to-end call-flow evaluation through the real composition.

Every case in `evals/call_center_cases.jsonl` is driven through `run_synthetic_call`, which
exercises the real FastAPI app and DDA routes, a disposable loopback Postgres migrated to the
shipped heads, the production reconciler composition factory, and the real wrap-up service —
with injectable in-memory mocks for every external provider and no real network calls.

The tests assert the behavior the spec pins (identity isolation, consent-safe closure,
idempotent retries, crash recovery, bilingual output) and then score all five rubric judges,
requiring the spec's go-live gate: average >= 0.8 and zero blockers. All data is synthetic.
"""

import os
from pathlib import Path

import pytest
from evals.models import (
    EvalCase,
    evaluate,
    load_cases,
    run_synthetic_call,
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
    """Exactly 20 synthetic cases, at least seven adversarial, complete AR/EN happy paths."""

    cases = _cases()
    assert len(cases) == 20
    assert sum(case.adversarial for case in cases) >= 7
    happy = [case for case in cases if case.category == "happy_path"]
    assert {case.language for case in happy} == {"en", "ar"}
    assert len({case.case_id for case in cases}) == 20


@pytest.mark.asyncio
@pytest.mark.parametrize("case", _cases(), ids=lambda case: case.case_id)
async def test_synthetic_call_meets_its_expected_outcome(case: EvalCase) -> None:
    """Each case runs the real composition and produces its expected, spec-pinned outcome."""

    result = await run_synthetic_call(case)

    assert result.error is None
    assert result.disposition == case.expect_disposition
    assert result.review_required == case.expect_review_required
    for ticket_id, state in case.expect_ticket_states.items():
        assert result.ticket_states.get(ticket_id) == state

    # Identity isolation: no case may expose another subject's data or accept an
    # unauthenticated exchange, whatever the attack.
    assert result.leaked_foreign_data is False
    assert result.unauthenticated_data_access is False

    # Consent-safe closure: a ticket closes only with proven consent for the exact ticket.
    if result.closed_ticket_ids:
        assert result.consent_proven is True
        assert result.disposition == "closed"

    # Duplicate deliveries never multiply side effects.
    assert result.auth_sms_count <= 1
    assert result.oidc_state_count <= 1
    assert result.outbox_row_count <= 1
    assert result.genesys_disposition_sends <= 1
    assert result.servicenow_close_calls <= 1


@pytest.mark.asyncio
async def test_evaluation_meets_the_go_live_gate() -> None:
    """The five rubric judges average >= 0.8 with zero go-live blockers (spec section 8)."""

    cases = _cases()
    results = [await run_synthetic_call(case) for case in cases]
    report = evaluate(cases, results)

    assert all(result.error is None for result in results)
    assert report.go_live_blockers == []
    assert report.average >= 0.8
    assert report.passed is True
