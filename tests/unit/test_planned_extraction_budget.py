"""Extraction budgets for planned acquisition."""

from __future__ import annotations
from contextlib import AbstractContextManager
from datetime import datetime, timezone
import os
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4
import pytest
from firecrawl_skill.research_domain import serialize_model
from firecrawl_skill.research_store.acquisition.candidate_ranking import (
    CandidateBudget,
    check_corpus_budget,
)
from firecrawl_skill.research_store.budget_policy import (
    DEFAULT_POLICY,
    conservative_research_spec,
)
from firecrawl_skill.research_store.candidate_budget_outcomes import (
    CandidateBudgetHardRejected,
)
from firecrawl_skill.research_store.candidate_policy_service import (
    BudgetDecision,
    CandidatePolicyError,
    CandidatePolicyService,
    pre_extraction_scope,
)
from firecrawl_skill.research_store.planned_acquisition import (
    DeterministicPlannedAcquisitionStage,
    DeterministicPlannedTemporalAcquisitionService,
)
from firecrawl_skill.research_store.postgres import PostgresUnitOfWork, migrate
from firecrawl_skill.research_store.read_models import (
    CandidateOccurrenceRecord,
    CandidateRecord,
)
from firecrawl_skill.research_store.run_budget_authority import (
    bind_planned_acquisition_budget_authority,
    load_persisted_candidate_budget,
    load_planned_extraction_attempt_limit,
)
from firecrawl_skill.research_store.smart_search_application import evaluate_budget
from firecrawl_skill.research_store.stages import StageOutcome


TEST_DSN = os.environ.get("RESEARCH_STORE_TEST_DATABASE_URL") or ""


POSTGRES = pytest.mark.skipif(
    not TEST_DSN,
    reason="requires explicit disposable PostgreSQL test DSN",
)


class _SearchResponses:
    def __init__(self, executed: list[str]) -> None:
        self.executed = executed

    def queries_before_this_round(self, run_id: UUID) -> list[str]:
        del run_id
        return list(self.executed)

    def failed_searches(self, run_id: UUID) -> list[Any]:
        del run_id
        return []


class _ExtractionAttempts:
    def __init__(self, attempted: int, succeeded: int) -> None:
        self.attempted = attempted
        self.succeeded = succeeded

    def count_for_run(self, run_id: UUID) -> int:
        del run_id
        return self.attempted

    def list_attempts_for_run(
        self,
        run_id: UUID,
        *,
        limit: int,
        offset: int,
    ) -> list[dict[str, Any]]:
        del run_id, limit, offset
        return [
            {
                "candidate_id": uuid4(),
                "exit_status": "succeeded" if index < self.succeeded else "failed",
            }
            for index in range(self.attempted)
        ]


class _Snapshots:
    @staticmethod
    def resume_assets_for_run(_run_id: UUID) -> list[tuple[Any, ...]]:
        return []


class _Uow(AbstractContextManager):
    def __init__(self, executed: list[str], attempted: int, succeeded: int) -> None:
        self.search_responses = _SearchResponses(executed)
        self.extraction_attempts = _ExtractionAttempts(attempted, succeeded)
        self.snapshots = _Snapshots()

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        return None


class _RunService:
    def __init__(self, *, attempted: int = 0, succeeded: int = 0) -> None:
        self.attempted = attempted
        self.succeeded = succeeded
        self.executed: list[str] = []
        self.transitions: list[tuple[Any, ...]] = []
        self.candidates: dict[UUID, CandidateRecord] = {}
        self.occurrences: dict[UUID, list[CandidateOccurrenceRecord]] = {}

    def uow_factory(self) -> _Uow:
        return _Uow(self.executed, self.attempted, self.succeeded)

    def seed_result(self, result: Any) -> None:
        """Store what this round's own search found."""
        observed = datetime(2026, 9, 14, tzinfo=timezone.utc)
        for occurrence in result.candidates:
            candidate_id = occurrence.candidate_id
            url = occurrence.canonical_url or occurrence.original_url or ""
            self.candidates[candidate_id] = CandidateRecord(
                candidate_id=candidate_id,
                run_id=occurrence.run_id,
                canonical_url=url,
                canonical_url_sha256="a" * 64,
                original_url=occurrence.original_url or url,
                title=occurrence.title,
                snippet=occurrence.snippet,
                domain="example.test",
                backend="firecrawl",
                published_at=None,
                date_signals={},
                backend_metadata={},
                recurrence_count=1,
                duplicate_group_id=None,
                first_seen_at=observed,
                last_seen_at=observed,
                created_at=observed,
                independence_assessment=None,
            )
            self.occurrences.setdefault(candidate_id, []).append(occurrence)

    def list_candidate_occurrence_records(
        self,
        candidate_id: UUID,
        *,
        run_id: UUID,
    ) -> list[CandidateOccurrenceRecord]:
        del run_id
        return list(self.occurrences.get(candidate_id, ()))

    def get_candidate_record(
        self, candidate_id: UUID, *, run_id: UUID
    ) -> CandidateRecord:
        del run_id
        return self.candidates[candidate_id]

    def transition(self, *args: Any, **kwargs: Any) -> None:
        self.transitions.append((args, kwargs))


class _CoverageService:
    def apply_candidate_identified(self, *args: Any, **kwargs: Any) -> None:
        raise AssertionError("coverage mutation is not expected in this regression")


class _AcquisitionService(DeterministicPlannedTemporalAcquisitionService):
    """Return more candidates than admitted to prove stage-side hard-cap defense."""

    def __init__(
        self,
        candidate_count: int = 20,
        *,
        url_template: str = "https://example.test/evidence/{index}",
        generic_indexes: frozenset[int] = frozenset(),
    ) -> None:
        self.generic_indexes = generic_indexes
        self.candidate_count = candidate_count
        self.url_template = url_template
        self.calls: list[dict[str, Any]] = []
        self.last_result: Any | None = None

    def execute_search(self, run_id: UUID, query_text: str, **kwargs: Any) -> Any:
        self.calls.append({"run_id": run_id, "query_text": query_text, **kwargs})
        response_id = uuid4()
        candidates = []
        for index in range(self.candidate_count):
            candidate_id = uuid4()
            url = (
                f"https://example.test/hub/topic-{index}"
                if index in self.generic_indexes
                else self.url_template.format(index=index)
            )
            candidates.append(
                CandidateOccurrenceRecord(
                    occurrence_id=uuid4(),
                    candidate_id=candidate_id,
                    run_id=run_id,
                    search_response_id=response_id,
                    plan_id=None,
                    plan_query_id=None,
                    rank=index + 1,
                    query_text=query_text,
                    canonical_url=url,
                    original_url=url,
                    source_url=None,
                    final_url=None,
                    title=None,
                    snippet=None,
                    raw_item={},
                )
            )
        result = SimpleNamespace(
            status="succeeded",
            search_response_id=response_id,
            candidate_count=len(candidates),
            candidates=candidates,
            search_response={},
        )
        self.last_result = result
        return result


class _CandidatePolicyService:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.replay: dict[str, Any] | None = None
        self.check_id = uuid4()

    def settled_selection(
        self,
        run_id: UUID,
        lifecycle_revision: int | None = None,
    ) -> dict[str, Any] | None:
        del run_id, lifecycle_revision
        if self.replay is None:
            return None
        return self.replay

    def evaluate_pre_extraction(
        self,
        run_id: UUID,
        invocation_id: UUID | None,
        rankings: list[dict[str, Any]],
        selected_candidate_ids: list[UUID],
        budget: CandidateBudget,
        *,
        lifecycle_revision: int | None = None,
    ) -> Any:
        del invocation_id
        result = check_corpus_budget(
            len(rankings), 0, 0, len(selected_candidate_ids), budget=budget
        )
        self.calls.append(
            {
                "run_id": run_id,
                "rankings": list(rankings),
                "selected_candidate_ids": list(selected_candidate_ids),
                "budget": budget,
                "lifecycle_revision": lifecycle_revision,
                "result": result,
            }
        )
        scope = pre_extraction_scope(rankings, selected_candidate_ids)
        self.replay = {
            "check_id": self.check_id,
            "scope": scope,
            "content_sha256": "f" * 64,
        }
        return BudgetDecision(self.check_id, "pre_extraction", result, "f" * 64)


def _chosen(policy: _CandidatePolicyService) -> set[str]:
    """Return the pages the last page-selection check was asked to accept."""
    if not policy.calls:
        return set()
    return {str(value) for value in policy.calls[-1]["selected_candidate_ids"]}


def _candidate_budget(
    max_attempts: int,
    *,
    max_candidates: int = 40,
) -> CandidateBudget:
    return CandidateBudget(
        max_candidates=max_candidates,
        max_exploratory_extraction_attempts=max_attempts,
    )


def _budget(
    spec,
    *,
    planning_attempts: int,
    candidate_attempts: int,
    candidate_max_candidates: int = 40,
) -> dict[str, Any]:
    snapshot = DEFAULT_POLICY.evaluate(
        spec,
        spec_revision=1,
        run_revision=0,
    ).to_dict()
    caps = snapshot["effective_caps"]
    caps["max_search_branches"] = 1
    caps["results_per_branch"] = 20
    caps["max_extraction_attempts"] = planning_attempts
    caps["max_successful_extractions"] = planning_attempts
    return bind_planned_acquisition_budget_authority(
        snapshot,
        _candidate_budget(
            candidate_attempts,
            max_candidates=candidate_max_candidates,
        ),
    )


def _context(
    *,
    planning_attempts: int,
    candidate_attempts: int,
    candidate_max_candidates: int = 40,
) -> dict[str, Any]:
    spec = conservative_research_spec("issue 339 budget authority", "general")
    return {
        "spec": serialize_model(spec),
        "search_plan_id": str(uuid4()),
        "authoritative_budget": _budget(
            spec,
            planning_attempts=planning_attempts,
            candidate_attempts=candidate_attempts,
            candidate_max_candidates=candidate_max_candidates,
        ),
        "search_plan": {
            "queries": [
                {
                    "query_id": str(uuid4()),
                    "query": "issue 339 authoritative evidence",
                    "facet": "authority",
                    "priority": 1,
                    "target_question_ids": [str(spec.questions[0].question_id)],
                    "target_claim_ids": [],
                }
            ]
        },
        "coverage_items": [],
    }


def _execute(
    *,
    planning_attempts: int,
    candidate_attempts: int,
    attempted: int = 0,
) -> tuple[Any, _AcquisitionService, dict[str, Any], set[str]]:
    run_service = _RunService(attempted=attempted)
    acquisition = _AcquisitionService()
    policy = _CandidatePolicyService()
    stage = DeterministicPlannedAcquisitionStage(
        run_service,
        acquisition,
        _CoverageService(),
        object(),
        SimpleNamespace(),
        candidate_policy_service=policy,
    )
    context = _context(
        planning_attempts=planning_attempts,
        candidate_attempts=candidate_attempts,
    )
    result = stage.execute(
        uuid4(),
        run_revision=3,
        coverage_revision=None,
        run_state="acquiring",
        context=context,
    )
    return result, acquisition, context, _chosen(policy)


@pytest.mark.parametrize(
    ("planning_attempts", "candidate_attempts"),
    [(18, 10), (10, 18)],
)
def test_stricter_extraction_authority_caps_planned_scheduling(
    planning_attempts: int,
    candidate_attempts: int,
) -> None:
    result, acquisition, context, chosen = _execute(
        planning_attempts=planning_attempts,
        candidate_attempts=candidate_attempts,
    )

    assert result.outcome is StageOutcome.CONTINUE
    assert len(acquisition.calls) == 1
    assert acquisition.calls[0]["selection_limit"] == 10
    assert context["effective_planned_extraction_attempt_cap"] == 10
    assert context["extraction_attempt_count"] == 10
    assert len(chosen) == 10


def test_exact_source_reserves_attempt_capacity_ahead_of_earlier_generic_candidates() -> (
    None
):
    run_service = _RunService()
    acquisition = _AcquisitionService(candidate_count=8)
    policy = _CandidatePolicyService()
    stage = DeterministicPlannedAcquisitionStage(
        run_service,
        acquisition,
        _CoverageService(),
        object(),
        SimpleNamespace(),
        candidate_policy_service=policy,
    )
    context = _context(planning_attempts=4, candidate_attempts=4)
    requirement_ids = [uuid4() for _ in range(4)]
    coverage_item_ids = [uuid4() for _ in range(4)]
    exact_urls = [f"https://example.test/evidence/{index}" for index in range(4, 8)]
    context["spec"]["exact_source_requirements"] = [
        {
            "requirement_id": str(requirement_id),
            "canonical_url": exact_url,
        }
        for requirement_id, exact_url in zip(requirement_ids, exact_urls, strict=True)
    ]
    context["coverage_items"] = [
        {
            "coverage_item_id": str(coverage_item_id),
            "item_type": "exact_source_requirement",
            "subject_id": str(requirement_id),
        }
        for requirement_id, coverage_item_id in zip(
            requirement_ids, coverage_item_ids, strict=True
        )
    ]

    result = stage.execute(
        uuid4(),
        run_revision=3,
        coverage_revision=None,
        run_state="acquiring",
        context=context,
    )

    assert result.outcome is StageOutcome.CONTINUE
    assert acquisition.calls[0]["selection_limit"] == 20
    assert context["extraction_attempt_count"] == 4
    selected_ids = _chosen(policy)
    assert acquisition.last_result is not None
    exact_candidates = acquisition.last_result.candidates[4:8]
    exact_candidate_ids = {
        str(candidate.candidate_id) for candidate in exact_candidates
    }
    assert selected_ids == exact_candidate_ids
    rows = {str(row["candidate_id"]): row for row in policy.calls[-1]["rankings"]}
    for candidate, coverage_item_id in zip(
        exact_candidates, coverage_item_ids, strict=True
    ):
        candidate_id = str(candidate.candidate_id)
        targets = rows[candidate_id]["coverage_item_ids"]
        assert str(coverage_item_id) in {str(value) for value in targets}


def test_restart_consumes_persisted_attempts_and_never_schedules_attempt_eleven() -> (
    None
):
    result, acquisition, context, chosen = _execute(
        planning_attempts=18,
        candidate_attempts=10,
        attempted=7,
    )

    assert result.outcome is StageOutcome.CONTINUE
    # The seven pages already tried may fill the top results, so ask past them.
    assert acquisition.calls[0]["selection_limit"] == 7 + 3
    assert context["extraction_attempt_count"] == 10
    assert len(chosen) == 3

    exhausted, exhausted_acquisition, exhausted_context, none = _execute(
        planning_attempts=18,
        candidate_attempts=10,
        attempted=10,
    )
    assert exhausted.outcome is StageOutcome.CONTINUE
    assert exhausted_acquisition.calls == []
    assert exhausted_context["extraction_attempt_count"] == 10
    assert none == set()


def test_restart_fails_closed_if_durable_attempts_already_exceed_reconciled_cap() -> (
    None
):
    result, acquisition, _context_value, _none = _execute(
        planning_attempts=18,
        candidate_attempts=10,
        attempted=11,
    )

    assert result.outcome is StageOutcome.TERMINAL
    assert result.error is not None
    assert "reconciled planned acquisition budget" in result.error
    assert acquisition.calls == []


def test_planned_pre_extraction_rejects_non_extraction_hard_limit_before_handoff() -> (
    None
):
    run_service = _RunService()
    acquisition = _AcquisitionService(candidate_count=2)
    policy = _CandidatePolicyService()
    stage = DeterministicPlannedAcquisitionStage(
        run_service,
        acquisition,
        _CoverageService(),
        object(),
        SimpleNamespace(),
        candidate_policy_service=policy,
    )
    context = _context(
        planning_attempts=18,
        candidate_attempts=10,
        candidate_max_candidates=1,
    )

    with pytest.raises(CandidateBudgetHardRejected, match="max_candidates"):
        stage.execute(
            uuid4(),
            run_revision=3,
            coverage_revision=None,
            run_state="acquiring",
            context=context,
        )

    assert len(acquisition.calls) == 1
    assert run_service.transitions == []
    assert "raw_ingest_requests" not in context
    assert len(policy.calls) == 1
    assert policy.calls[0]["lifecycle_revision"] == 3
    assert policy.calls[0]["budget"].max_candidates == 1
    assert len(policy.calls[0]["rankings"]) == 2
    assert [item.limit_name for item in policy.calls[0]["result"].violations] == [
        "max_candidates"
    ]


def test_home_and_overview_pages_are_read_like_any_other() -> None:
    acquisition = _AcquisitionService(
        candidate_count=3, generic_indexes=frozenset({0, 1, 2})
    )
    policy = _CandidatePolicyService()
    stage = DeterministicPlannedAcquisitionStage(
        _RunService(),
        acquisition,
        _CoverageService(),
        object(),
        SimpleNamespace(),
        candidate_policy_service=policy,
    )
    context = _context(planning_attempts=18, candidate_attempts=10)

    result = stage.execute(
        uuid4(),
        run_revision=3,
        coverage_revision=None,
        run_state="acquiring",
        context=context,
    )

    assert result.outcome is StageOutcome.CONTINUE
    assert _chosen(policy) == {
        str(item.candidate_id) for item in acquisition.last_result.candidates
    }


def test_a_selection_made_before_a_crash_is_used_without_a_new_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = uuid4()
    run_service = _RunService()
    acquisition = _AcquisitionService(
        candidate_count=2,
    )
    policy = _CandidatePolicyService()
    stage = DeterministicPlannedAcquisitionStage(
        run_service,
        acquisition,
        _CoverageService(),
        object(),
        SimpleNamespace(),
        candidate_policy_service=policy,
    )
    context = _context(planning_attempts=18, candidate_attempts=10)

    def crash(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("stopped before the next state")

    with monkeypatch.context() as patched:
        patched.setattr(run_service, "transition", crash)
        with pytest.raises(RuntimeError, match="stopped before"):
            stage.execute(
                run_id,
                run_revision=3,
                coverage_revision=None,
                run_state="acquiring",
                context=context,
            )
    run_service.seed_result(acquisition.last_result)

    resumed_context = _context(planning_attempts=18, candidate_attempts=10)
    result = stage.execute(
        run_id,
        run_revision=3,
        coverage_revision=None,
        run_state="acquiring",
        context=resumed_context,
    )

    assert result.outcome is StageOutcome.CONTINUE
    assert len(acquisition.calls) == 1
    assert len(policy.calls) == 2
    assert (
        policy.calls[1]["selected_candidate_ids"]
        == policy.calls[0]["selected_candidate_ids"]
    )
    assert resumed_context["extraction_attempt_count"] == 2
    assert len(_chosen(policy)) == 2
    assert len(run_service.transitions) == 1
    assert run_service.transitions[0][0][1] == "extracting"


@POSTGRES
def test_only_an_accepted_selection_is_offered_for_replay() -> None:
    migrate(TEST_DSN)

    def uow_factory() -> PostgresUnitOfWork:
        return PostgresUnitOfWork(TEST_DSN, "issue-339-replay-test-index")

    with uow_factory() as uow:
        run_id = uow.runs.start_run(
            "issue 339 persisted replay authority",
            {
                "external_run_id": f"issue-339-replay-{uuid4()}",
                "execution_mode": "agent_led",
                "metadata": {"test": "issue-339"},
            },
        )

    service = CandidatePolicyService(uow_factory)
    candidate_id = uuid4()
    response_id = uuid4()
    occurrence_id = uuid4()
    coverage_item_id = uuid4()
    rankings = [
        {
            "candidate_id": candidate_id,
            "url_type": "article",
            "decision": "selected",
            "selected_ordinal": 0,
            "search_response_id": response_id,
            "candidate_occurrence_id": occurrence_id,
            "coverage_item_ids": [coverage_item_id],
        }
    ]

    def check(max_candidates: int) -> Any:
        return service.evaluate_pre_extraction(
            run_id,
            None,
            rankings,
            [candidate_id],
            CandidateBudget(max_candidates=max_candidates),
            lifecycle_revision=0,
        )

    rejected = check(0)
    assert not rejected.accepted
    assert service.settled_selection(run_id, 0) is None

    accepted = check(1)
    replay = service.settled_selection(run_id, 0)
    assert replay is not None
    assert replay["check_id"] == accepted.check_id
    assert replay["content_sha256"] == accepted.content_sha256
    assert replay["scope"] == pre_extraction_scope(rankings, [candidate_id])


def test_configured_candidate_limit_is_snapshotted_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = conservative_research_spec("configured candidate budget", "general")
    monkeypatch.setenv("FIRECRAWL_BUDGET_MAX_EXTRACTION_ATTEMPTS", "7")
    snapshot = evaluate_budget(spec, 0)
    monkeypatch.setenv("FIRECRAWL_BUDGET_MAX_EXTRACTION_ATTEMPTS", "2")

    persisted = load_persisted_candidate_budget(snapshot)
    assert persisted.max_exploratory_extraction_attempts == 7
    assert load_planned_extraction_attempt_limit(snapshot) == min(
        int(snapshot["effective_caps"]["max_extraction_attempts"]),
        7,
    )


def test_candidate_policy_reuses_persisted_run_budget_after_runtime_change() -> None:
    spec = conservative_research_spec("completion budget restart", "general")
    snapshot = _budget(spec, planning_attempts=18, candidate_attempts=10)

    class _Runs:
        def get_latest_budget_snapshot(self, run_id: UUID) -> dict[str, Any]:
            del run_id
            return {"snapshot": snapshot}

    persisted = CandidatePolicyService._run_candidate_budget(
        SimpleNamespace(runs=_Runs()),
        uuid4(),
        _candidate_budget(3),
    )
    assert persisted.max_exploratory_extraction_attempts == 10

    admitted = check_corpus_budget(0, 0, 0, 10, budget=persisted)
    rejected = check_corpus_budget(0, 0, 0, 11, budget=persisted)
    assert admitted.accepted
    assert not rejected.accepted
    assert [item.limit_name for item in rejected.violations] == [
        "max_exploratory_extraction_attempts"
    ]


def test_candidate_policy_fails_closed_on_incomplete_persisted_run_authority() -> None:
    spec = conservative_research_spec("incomplete candidate budget", "general")
    snapshot = DEFAULT_POLICY.evaluate(
        spec,
        spec_revision=1,
        run_revision=0,
    ).to_dict()

    class _Runs:
        def get_latest_budget_snapshot(self, run_id: UUID) -> dict[str, Any]:
            del run_id
            return {"snapshot": snapshot}

    with pytest.raises(CandidatePolicyError, match="no candidate_budget authority"):
        CandidatePolicyService._run_candidate_budget(
            SimpleNamespace(runs=_Runs()),
            uuid4(),
            CandidateBudget(),
        )


class _RunService_acquisition_review:
    def __init__(
        self,
        executed: list[str],
        *,
        attempted: int = 0,
        succeeded: int = 0,
    ) -> None:
        self.executed = executed
        self.attempted = attempted
        self.succeeded = succeeded
        self.transitions: list[tuple[Any, ...]] = []

    def uow_factory(self) -> _Uow:
        return _Uow(self.executed, self.attempted, self.succeeded)

    def transition(self, *args: Any, **kwargs: Any) -> None:
        self.transitions.append((args, kwargs))


class _AcquisitionService_acquisition_review(
    DeterministicPlannedTemporalAcquisitionService
):
    """Typed test double for the canonical planned temporal service seam."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def execute_search(self, run_id: UUID, query_text: str, **kwargs: Any) -> Any:
        self.calls.append({"run_id": run_id, "query_text": query_text, **kwargs})
        return SimpleNamespace(
            status="succeeded",
            search_response_id=uuid4(),
            candidate_count=0,
            candidates=[],
            search_response={},
        )


def _budget_acquisition_review(spec) -> dict[str, Any]:
    snapshot = DEFAULT_POLICY.evaluate(
        spec,
        spec_revision=1,
        run_revision=0,
    ).to_dict()
    caps = snapshot["effective_caps"]
    caps["max_search_branches"] = 2
    caps["results_per_branch"] = 3
    caps["max_extraction_attempts"] = 2
    caps["max_successful_extractions"] = 2
    candidate_budget = CandidateBudget()
    snapshot["candidate_budget"] = candidate_budget.to_dict()
    snapshot["planned_acquisition_extraction_authority"] = {
        "schema_version": "planned-acquisition-extraction-authority-v1",
        "planning_max_extraction_attempts": caps["max_extraction_attempts"],
        "candidate_max_exploratory_extraction_attempts": (
            candidate_budget.max_exploratory_extraction_attempts
        ),
        "effective_max_extraction_attempts": min(
            caps["max_extraction_attempts"],
            candidate_budget.max_exploratory_extraction_attempts,
        ),
    }
    return snapshot


def test_planned_stage_uses_persisted_budget_restart_state_and_never_facet_scrape() -> (
    None
):
    run_service = _RunService_acquisition_review(
        executed=["alpha evidence"],
        attempted=1,
        succeeded=0,
    )
    acquisition = _AcquisitionService_acquisition_review()
    stage = DeterministicPlannedAcquisitionStage(
        run_service,
        acquisition,
        _CoverageService(),
        object(),
        SimpleNamespace(),
    )
    spec = conservative_research_spec("review acquisition authority", "general")
    plan_id = uuid4()
    alpha_id = uuid4()
    beta_id = uuid4()
    context = {
        "spec": serialize_model(spec),
        "search_plan_id": str(plan_id),
        "authoritative_budget": _budget_acquisition_review(spec),
        "search_plan": {
            "queries": [
                {
                    "query_id": str(alpha_id),
                    "query": "alpha evidence",
                    "facet": "authority",
                    "priority": 1,
                    "target_question_ids": [str(spec.questions[0].question_id)],
                    "target_claim_ids": [],
                },
                {
                    "query_id": str(beta_id),
                    "query": "beta evidence",
                    "facet": "benchmark_source",
                    "priority": 2,
                    "target_question_ids": [str(spec.questions[0].question_id)],
                    "target_claim_ids": [],
                },
            ]
        },
        "coverage_items": [],
    }

    result = stage.execute(
        uuid4(),
        run_revision=3,
        coverage_revision=None,
        run_state="acquiring",
        context=context,
    )

    assert result.outcome is StageOutcome.CONTINUE
    assert result.error is None
    assert len(acquisition.calls) == 1
    call = acquisition.calls[0]
    assert call["query_text"] == "beta evidence"
    assert call["backend"] == "firecrawl"
    assert call["limit"] == 3
    # One page is left to read, and one already tried may come up first.
    assert call["selection_limit"] == 1 + 1
    assert call["plan_id"] == plan_id
    assert call["plan_query_id"] == beta_id


def test_planned_stage_fails_closed_without_persisted_budget() -> None:
    run_service = _RunService_acquisition_review(executed=[])
    acquisition = _AcquisitionService_acquisition_review()
    stage = DeterministicPlannedAcquisitionStage(
        run_service,
        acquisition,
        _CoverageService(),
        object(),
        SimpleNamespace(),
    )
    spec = conservative_research_spec("missing budget", "general")
    context = {
        "spec": serialize_model(spec),
        "search_plan": {
            "queries": [
                {
                    "query_id": str(uuid4()),
                    "query": "missing budget",
                    "facet": "authority",
                    "priority": 1,
                }
            ]
        },
    }

    result = stage.execute(
        uuid4(),
        run_revision=1,
        coverage_revision=None,
        run_state="acquiring",
        context=context,
    )

    assert result.outcome is StageOutcome.TERMINAL
    assert result.error is not None
    assert "persisted authoritative_budget" in result.error
    assert acquisition.calls == []
