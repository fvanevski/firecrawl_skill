"""Issue #307 deterministic temporal coverage-gap regressions."""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import pytest

from firecrawl_skill.research_store.smart_result import (
    SMART_RESUMABLE_EXIT,
    OperatorActionOrchestratorResult,
    format_temporal_disposition,
    smart_cli_disposition,
)
from firecrawl_skill.research_store.temporal_coverage import (
    diagnose_temporal_coverage,
    temporal_gap_payload,
)

CLOCK = datetime(2026, 8, 23, 12, 0, tzinfo=timezone.utc)


def _publication_spec():
    return {
        "time_window": {"start": "2026-08-18", "end": "2026-08-23"},
        "freshness_requirements": [],
    }


def _freshness_spec():
    return {
        "time_window": {"start": None, "end": None},
        "freshness_requirements": [{"max_age_days": 5}],
    }


def _multi_freshness_spec():
    return {
        "time_window": {"start": None, "end": None},
        "freshness_requirements": [
            {"max_age_days": 30},
            {"max_age_days": 5},
        ],
    }


def test_recent_update_cannot_rescue_old_publication_window() -> None:
    diagnostics = diagnose_temporal_coverage(
        [
            {
                "published_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-08-22T00:00:00Z",
                "retrieved_at": CLOCK,
            }
        ],
        _publication_spec(),
        now=CLOCK,
    )
    assert diagnostics.basis == "publication_window"
    assert diagnostics.qualifying_passages == 0
    assert diagnostics.publication_out_of_window == 1


def test_recent_update_does_satisfy_freshness_basis() -> None:
    diagnostics = diagnose_temporal_coverage(
        [
            {
                "published_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-08-22T00:00:00Z",
                "retrieved_at": CLOCK,
            }
        ],
        _freshness_spec(),
        now=CLOCK,
    )
    assert diagnostics.basis == "freshness"
    assert diagnostics.qualifying_passages == 1


def test_strictest_freshness_obligation_drives_diagnostic() -> None:
    diagnostics = diagnose_temporal_coverage(
        [
            {
                "published_at": "2026-08-13T12:00:00Z",
                "updated_at": "2026-08-14T12:00:00Z",
                "retrieved_at": CLOCK,
            }
        ],
        _multi_freshness_spec(),
        now=CLOCK,
    )

    assert diagnostics.qualifying_passages == 0
    assert diagnostics.violating_passages == 1
    assert diagnostics.stale_freshness_authority == 1


def test_retrieval_only_passage_is_typed_missing_publication_authority() -> None:
    diagnostics = diagnose_temporal_coverage(
        [{"retrieved_at": CLOCK}],
        _publication_spec(),
        now=CLOCK,
    )
    assert diagnostics.qualifying_passages == 0
    assert diagnostics.missing_publication_authority == 1
    assert diagnostics.retrieval_only_passages == 1


OLD = "2026-07-01T00:00:00Z"
FUTURE = "2026-09-01T00:00:00Z"


@pytest.mark.parametrize("value", [OLD, FUTURE])
@pytest.mark.parametrize(
    ("known", "missing_metric"),
    [
        ("published_at", "missing_update_authority"),
        ("updated_at", "missing_publication_authority"),
    ],
)
def test_one_nonqualifying_date_is_unresolved_not_stale(
    known: str, missing_metric: str, value: str
) -> None:
    """The absent date could still qualify, so staleness is not yet proven."""

    diagnostics = diagnose_temporal_coverage(
        [{known: value, "retrieved_at": CLOCK}], _freshness_spec(), now=CLOCK
    )
    assert diagnostics.qualifying_passages == 0
    assert diagnostics.unresolved_passages == 1
    assert diagnostics.violating_passages == 0
    assert getattr(diagnostics, missing_metric) == 1
    assert diagnostics.stale_freshness_authority == 0


@pytest.mark.parametrize("published", [OLD, FUTURE])
@pytest.mark.parametrize("updated", [OLD, FUTURE])
def test_two_nonqualifying_dates_violate_freshness_once(
    published: str, updated: str
) -> None:
    diagnostics = diagnose_temporal_coverage(
        [{"published_at": published, "updated_at": updated, "retrieved_at": CLOCK}],
        _freshness_spec(),
        now=CLOCK,
    )
    assert diagnostics.qualifying_passages == 0
    assert diagnostics.violating_passages == 1
    assert diagnostics.unresolved_passages == 0
    assert diagnostics.stale_freshness_authority == 1


def test_temporal_summary_labels_every_reason_metric() -> None:
    """A diagnostic added later must not silently vanish from the summary."""

    totals = {
        "basis",
        "examined_passages",
        "qualifying_passages",
        "violating_passages",
        "unresolved_passages",
    }
    empty = diagnose_temporal_coverage([], _freshness_spec(), now=CLOCK).to_dict()
    for metric in empty.keys() - totals:
        result = OperatorActionOrchestratorResult(
            run_id=uuid4(),
            final_state="coverage_review",
            outcome="operator_action_required",
            operator_action={
                "kind": "temporal_coverage_gap",
                "diagnostics": {**empty, metric: 1},
            },
        )
        summary = format_temporal_disposition(result)
        assert summary is not None
        assert "reasons=none-recorded" not in summary, metric


def test_temporal_gap_operator_action_is_resumable_and_bounded() -> None:
    diagnostics = diagnose_temporal_coverage(
        [{"retrieved_at": CLOCK}],
        _publication_spec(),
        now=CLOCK,
    )
    action = temporal_gap_payload(diagnostics, coverage_revision=3)
    result = OperatorActionOrchestratorResult(
        run_id=uuid4(),
        final_state="coverage_review",
        outcome="operator_action_required",
        coverage_revision=3,
        wave_count=4,
        successful_urls=1,
        operator_action=action,
    )

    disposition = smart_cli_disposition(result)
    assert disposition.exit_code == SMART_RESUMABLE_EXIT
    assert (
        disposition.next_action == "resolve_temporal_coverage_gap_then_resume_same_run"
    )
    summary = format_temporal_disposition(result)
    assert summary is not None
    assert "qualifying=0/1" in summary
    assert "missing_publication=1" in summary
    assert action["automatic_scope_relaxation"] is False
    assert action["scope_relaxation_requires"] == "persisted_research_spec_revision"
