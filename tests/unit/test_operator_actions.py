"""Decisions handed to a human and how runs resume from them."""

from __future__ import annotations
import json
from datetime import datetime, timezone
from typing import Any
from uuid import UUID
import pytest
from firecrawl_skill.research_store.coverage_gap_authority import (
    CoverageGapAuthorityError,
    active_coverage_gap,
)
from firecrawl_skill.research_store.operator_action_service import (
    ACTION_BUDGET,
    OPERATOR_ACTION_POLICY_VERSION,
    OperatorActionRecord,
)
from types import SimpleNamespace
from typing import cast
from uuid import uuid4
from firecrawl_skill.research_store.candidate_budget_outcomes import (
    CandidateBudgetAdmissionContext,
    CandidateBudgetHardRejected,
    CandidateBudgetOverrideRequired,
    classify_persisted_completion_admission,
)
from firecrawl_skill.research_store.orchestration import resume as resume_module
from firecrawl_skill.research_store.orchestration.commands import RunResearchCommand
from firecrawl_skill.research_store.orchestration.ports import ResumeCounts
from firecrawl_skill.research_store.orchestration.resume import run_resume
from firecrawl_skill.research_store.orchestrator import OrchestratorResult
from firecrawl_skill.research_store.smart_result import (
    SMART_FAILURE_EXIT,
    SMART_RESUMABLE_EXIT,
    SMART_SUCCESS_EXIT,
    OperatorActionOrchestratorResult,
    smart_cli_disposition,
)
from firecrawl_skill.research_store.asset_promotion_models import AssetPromotionError
from firecrawl_skill.research_store.retrieval.projection import (
    checkpoint_indexing_stage as stage_module,
)
from firecrawl_skill.research_store.retrieval.projection.checkpoint_indexing_stage import (
    CheckpointIndexingStage,
)
import importlib.util
from importlib.machinery import SourceFileLoader
from pathlib import Path
from firecrawl_skill.research_store.research_controller_cli import build_parser


class _Runs:
    def __init__(self, events: list[dict[str, Any]]) -> None:
        self.events = events
        self.calls: list[tuple[int, int]] = []

    def list_events(
        self,
        _run_id: UUID,
        *,
        limit: int,
        offset: int,
    ) -> list[dict[str, Any]]:
        self.calls.append((limit, offset))
        return self.events[offset : offset + limit]


class _Uow:
    def __init__(self, events: list[dict[str, Any]]) -> None:
        self.runs = _Runs(events)


def _event(sequence: int, event_type: str, payload: dict[str, Any] | None = None):
    return {
        "sequence_number": sequence,
        "event_type": event_type,
        "payload": payload or {},
    }


def test_temporal_scope_authority_reads_beyond_first_event_page() -> None:
    run_id = UUID("00000000-0000-0000-0000-000000000001")
    events = [_event(index, "unrelated.event") for index in range(1, 151)]
    gap = {
        "kind": "temporal_coverage_gap",
        "coverage_revision": 7,
        "reason": "late authoritative gap",
    }
    events.append(
        _event(
            151,
            "evidence.temporal_coverage_gap",
            {"temporal_coverage_gap": gap},
        )
    )
    uow = _Uow(events)

    assert active_coverage_gap(uow, run_id, "temporal_coverage_gap") == gap
    assert uow.runs.calls == [(100, 0), (100, 100)]


def test_later_temporal_resolution_clears_gap_across_pages() -> None:
    run_id = UUID("00000000-0000-0000-0000-000000000002")
    gap = {
        "kind": "temporal_coverage_gap",
        "coverage_revision": 3,
        "reason": "gap before later resolution",
    }
    events = [
        _event(
            1,
            "evidence.temporal_coverage_gap",
            {"temporal_coverage_gap": gap},
        )
    ]
    events.extend(_event(index, "unrelated.event") for index in range(2, 151))
    events.append(_event(151, "evidence.temporal_coverage_resolved"))
    uow = _Uow(events)

    assert active_coverage_gap(uow, run_id, "temporal_coverage_gap") is None
    assert uow.runs.calls == [(100, 0), (100, 100)]


def test_malformed_temporal_gap_event_fails_closed() -> None:
    run_id = UUID("00000000-0000-0000-0000-000000000003")
    uow = _Uow(
        [
            _event(
                1,
                "evidence.temporal_coverage_gap",
                {"temporal_coverage_gap": "not-an-object"},
            )
        ]
    )

    with pytest.raises(CoverageGapAuthorityError, match="temporal_coverage_gap"):
        active_coverage_gap(uow, run_id, "temporal_coverage_gap")


def test_public_action_timestamps_are_iso_strings_and_plain_json_serializable() -> None:
    created_at = datetime(2026, 8, 27, 12, 34, 56, 123456, tzinfo=timezone.utc)
    resolved_at = datetime(2026, 8, 27, 12, 40, 1, tzinfo=timezone.utc)
    record = OperatorActionRecord(
        id=UUID("00000000-0000-0000-0000-000000000010"),
        action_id="oa_00000000000000000000000000000010",
        run_id=UUID("00000000-0000-0000-0000-000000000011"),
        public_run_id="fr_00000000000000000000000000000011",
        lifecycle_revision=3,
        kind=ACTION_BUDGET,
        status="resolved",
        policy_version=OPERATOR_ACTION_POLICY_VERSION,
        authority_fingerprint="a" * 64,
        creation_payload={"public": {"authorization_required": True}},
        created_at=created_at,
        resolution_id=UUID("00000000-0000-0000-0000-000000000012"),
        resolution_actor="issue313-operator",
        resolution_reason="approve bounded soft exception",
        resolution_payload={"decision": "approved"},
        resolved_at=resolved_at,
    )

    public = record.to_public_dict()

    assert public["created_at"] == created_at.isoformat()
    assert public["resolved_at"] == resolved_at.isoformat()
    assert isinstance(public["created_at"], str)
    assert isinstance(public["resolved_at"], str)
    assert json.loads(json.dumps(public)) == public


@pytest.mark.parametrize(
    ("state", "outcome", "error", "expected"),
    [
        ("completed", "completed", None, SMART_SUCCESS_EXIT),
        ("partial", "partial", None, SMART_SUCCESS_EXIT),
        ("completed", "resumed", None, SMART_FAILURE_EXIT),
        ("partial", "resumed", None, SMART_FAILURE_EXIT),
        ("failed", "failed", None, SMART_FAILURE_EXIT),
        ("cancelled", "cancelled", None, SMART_FAILURE_EXIT),
        ("indexing", "checkpoint", None, SMART_RESUMABLE_EXIT),
        ("indexing", "resumable", None, SMART_RESUMABLE_EXIT),
        ("indexing", "operator_action_required", None, SMART_RESUMABLE_EXIT),
        ("failed", "failed", "boom", SMART_FAILURE_EXIT),
    ],
)
def test_canonical_smart_result_to_exit_mapping(
    state: str, outcome: str, error: str | None, expected: int
) -> None:
    result = OrchestratorResult(
        run_id=uuid4(), final_state=state, outcome=outcome, error=error
    )
    assert smart_cli_disposition(result).exit_code == expected


def test_unknown_nonterminal_result_fails_closed() -> None:
    result = OrchestratorResult(
        run_id=uuid4(), final_state="indexing", outcome="mystery", error=None
    )
    disposition = smart_cli_disposition(result)
    assert disposition.exit_code == SMART_FAILURE_EXIT
    assert disposition.next_action == "inspect_unrecognized_result"


class _Policy:
    def __init__(self, checks):
        self._checks = checks

    def list_checks(self, run_id: UUID):
        return self._checks


def _check(*, hard=(), soft=(), overridden=()):
    return {
        "id": str(uuid4()),
        "phase": "completion_admission",
        "lifecycle_revision": 7,
        "scope": {"subject_ids": [str(uuid4())]},
        "content_sha256": "a" * 64,
        "hard_violations": [{"limit_name": name} for name in hard],
        "soft_violations": [{"limit_name": name} for name in soft],
        "overridden_limits": list(overridden),
    }


def test_soft_completion_admission_is_typed_from_persisted_check() -> None:
    run_id = uuid4()
    outcome = classify_persisted_completion_admission(
        _Policy([_check(soft=("max_generic_page_share",))]), run_id, 7
    )
    assert isinstance(outcome, CandidateBudgetOverrideRequired)
    assert outcome.context.run_id == run_id
    assert outcome.context.lifecycle_revision == 7
    assert outcome.context.scope_fingerprint == "a" * 64
    assert outcome.context.violated_limits == ("max_generic_page_share",)


def test_hard_completion_admission_is_distinct_and_non_overridable() -> None:
    outcome = classify_persisted_completion_admission(
        _Policy([_check(hard=("max_total_bytes",), soft=("max_generic_page_share",))]),
        uuid4(),
        7,
    )
    assert isinstance(outcome, CandidateBudgetHardRejected)
    assert outcome.context.violated_limits == ("max_total_bytes",)


def test_exact_soft_override_removes_operator_action() -> None:
    outcome = classify_persisted_completion_admission(
        _Policy(
            [
                _check(
                    soft=("max_generic_page_share",),
                    overridden=("max_generic_page_share",),
                )
            ]
        ),
        uuid4(),
        7,
    )
    assert outcome is None


def test_stale_revision_check_cannot_authorize_current_revision() -> None:
    outcome = classify_persisted_completion_admission(
        _Policy([_check(soft=("max_generic_page_share",))]), uuid4(), 8
    )
    assert outcome is None


class _ResumeState:
    def counts(self, _run_id: UUID) -> ResumeCounts:
        return ResumeCounts(waves=2, attempts=3, assets=1)

    def authorized_queries(self, _run_id: UUID) -> list[dict[str, Any]]:
        return []

    def completed_candidates(self, _run_id: UUID) -> set[str]:
        return set()

    def assets(self, _run_id: UUID) -> list[dict[str, Any]]:
        return [{"chunk_ids": [str(uuid4())]}]

    def packet_revision(self, _run_id: UUID) -> int:
        return 1


class _AdmissionOrchestrator:
    def __init__(self, failure: Exception) -> None:
        self.failure = failure
        self.failed_errors: list[str] = []
        self.orchestrator_config = SimpleNamespace(
            max_adaptive_cycles=4,
            execution_mode="autonomous_local",
        )

    def _refresh(self, _run_id: UUID) -> tuple[str, int]:
        return "indexing", 7

    def _execute_stage(self, stage_name: str, *_args: Any) -> Any:
        assert stage_name == "indexing"
        raise self.failure

    def _checkpoint(self, *_args: Any) -> None:
        return None

    def _failed_result(self, run_id: UUID, error: str) -> OrchestratorResult:
        self.failed_errors.append(error)
        return OrchestratorResult(
            run_id=run_id,
            final_state="failed",
            outcome="failed",
            error=error,
        )


def _admission_context(run_id: UUID) -> CandidateBudgetAdmissionContext:
    return CandidateBudgetAdmissionContext(
        run_id=run_id,
        lifecycle_revision=7,
        check_id=uuid4(),
        scope={"subject_ids": [str(uuid4())]},
        scope_fingerprint="b" * 64,
        violated_limits=("max_per_asset_contribution_chunks",),
    )


def test_resume_boundary_returns_same_run_operator_action_for_soft_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = uuid4()
    context = _admission_context(run_id)
    orchestrator: Any = _AdmissionOrchestrator(CandidateBudgetOverrideRequired(context))
    state_port: Any = _ResumeState()
    monkeypatch.setattr(resume_module, "coverage_context", lambda *_args: {})

    result = run_resume(
        orchestrator,
        RunResearchCommand(
            run_id=run_id,
            spec={"objective": "issue 305 soft admission"},
            search_plan={"queries": []},
        ),
        state_port=state_port,
    )

    assert result.run_id == run_id
    assert result.final_state == "indexing"
    assert result.outcome == "operator_action_required"
    assert result.error is None
    action = cast(OperatorActionOrchestratorResult, result).operator_action
    assert action is not None
    assert action["kind"] == "candidate_budget_override_required"
    assert action["run_id"] == str(run_id)
    assert action["lifecycle_revision"] == 7
    assert action["check_id"] == str(context.check_id)
    assert action["scope_fingerprint"] == "b" * 64
    assert action["violated_limits"] == ["max_per_asset_contribution_chunks"]
    assert orchestrator.failed_errors == []
    assert smart_cli_disposition(result).exit_code == SMART_RESUMABLE_EXIT


def test_resume_boundary_keeps_hard_gate_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = uuid4()
    context = _admission_context(run_id)
    failure = CandidateBudgetHardRejected(context)
    orchestrator: Any = _AdmissionOrchestrator(failure)
    state_port: Any = _ResumeState()
    monkeypatch.setattr(resume_module, "coverage_context", lambda *_args: {})

    result = run_resume(
        orchestrator,
        RunResearchCommand(
            run_id=run_id,
            spec={"objective": "issue 305 hard admission"},
            search_plan={"queries": []},
        ),
        state_port=state_port,
    )

    assert failure.outcome == "candidate_budget_hard_rejected"
    assert failure.to_dict()["kind"] == "candidate_budget_hard_rejected"
    assert result.run_id == run_id
    assert result.final_state == "failed"
    assert result.outcome == "failed"
    assert result.error == str(failure)
    assert orchestrator.failed_errors == [str(failure)]
    assert "candidate budget hard limit rejected" in orchestrator.failed_errors[0]
    assert "max_per_asset_contribution_chunks" in orchestrator.failed_errors[0]
    assert smart_cli_disposition(result).exit_code == SMART_FAILURE_EXIT


class _Policy_soft_gate_exact_boundary:
    def __init__(self, checks):
        self.checks = checks

    def list_checks(self, _run_id: UUID):
        return self.checks


def _check_soft_gate_exact_boundary(check_id: UUID, *, soft: bool) -> dict:
    return {
        "id": str(check_id),
        "phase": "completion_admission",
        "lifecycle_revision": 7,
        "scope": {"subject_ids": [str(uuid4())]},
        "content_sha256": check_id.hex * 2,
        "hard_violations": [],
        "soft_violations": ([{"limit_name": "max_generic_page_share"}] if soft else []),
        "overridden_limits": [],
    }


def test_exact_check_id_prevents_stale_soft_check_reclassification() -> None:
    stale_id = uuid4()
    accepted_id = uuid4()
    policy = _Policy_soft_gate_exact_boundary(
        [
            _check_soft_gate_exact_boundary(stale_id, soft=True),
            _check_soft_gate_exact_boundary(accepted_id, soft=False),
        ]
    )

    assert isinstance(
        classify_persisted_completion_admission(policy, uuid4(), 7, check_id=stale_id),
        CandidateBudgetOverrideRequired,
    )
    assert (
        classify_persisted_completion_admission(
            policy, uuid4(), 7, check_id=accepted_id
        )
        is None
    )


def test_unrelated_asset_promotion_error_is_not_masked_by_stale_soft_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Checkpoints:
        def __init__(self, *_args, **_kwargs):
            pass

        def ensure(self, *_args, **_kwargs):
            raise AssetPromotionError("unrelated compatibility failure")

    monkeypatch.setattr(stage_module, "IndexCheckpointService", _Checkpoints)
    corpus = SimpleNamespace(
        index=object(),
        embedder=SimpleNamespace(fingerprint="fp"),
    )
    stage = CheckpointIndexingStage(
        SimpleNamespace(uow_factory=object()),
        SimpleNamespace(
            max_index_attempts=5,
            job_lease_seconds=60,
            embedding_batch_size=8,
        ),
        corpus,
    )

    result = stage.execute(uuid4(), 7, None, "indexing", {})

    assert (
        result.error
        == "index checkpoint creation failed: unrelated compatibility failure"
    )
    assert result.outcome.value == "terminal"


def test_evidence_uses_only_pages_that_were_sealed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kept_chunk, dropped_chunk = uuid4(), uuid4()
    checkpoint = SimpleNamespace(
        id=uuid4(), status="active", entity_ids=(kept_chunk,), to_dict=dict
    )

    class _Checkpoints:
        def __init__(self, *_args, **_kwargs):
            pass

        def ensure(self, *_args, **_kwargs):
            return checkpoint

        def finalize(self, *_args, **_kwargs):
            return SimpleNamespace(status="advanced", advanced=True, to_dict=dict)

    monkeypatch.setattr(stage_module, "IndexCheckpointService", _Checkpoints)
    monkeypatch.setattr(stage_module, "IndexWorker", lambda **_kwargs: object())
    monkeypatch.setattr(
        stage_module,
        "drain_index_jobs_result",
        lambda *_args, **_kwargs: SimpleNamespace(
            status="complete", reason="", to_dict=dict
        ),
    )
    stage = CheckpointIndexingStage(
        SimpleNamespace(uow_factory=object()),
        SimpleNamespace(),
        SimpleNamespace(
            index=object(),
            embedder=SimpleNamespace(fingerprint="fp"),
            uow_factory=object(),
        ),
    )
    kept = SimpleNamespace(chunk_ids=(kept_chunk,))
    context = {"extracted_assets": [SimpleNamespace(chunk_ids=(dropped_chunk,)), kept]}

    result = stage.execute(uuid4(), 7, None, "indexing", context)

    assert result.error is None
    assert context["extracted_assets"] == [kept]


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def _load_smart() -> Any:
    path = SCRIPTS / "fsearch_smart"
    loader = SourceFileLoader("issue305_fsearch_smart", str(path))
    spec = importlib.util.spec_from_loader("issue305_fsearch_smart", loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_legacy_smart_name_delegates_without_generated_recovery_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    smart = _load_smart()
    observed: dict[str, Any] = {}

    def fake_execv(path: str, argv: list[str]) -> None:
        observed["path"] = path
        observed["argv"] = list(argv)
        raise RuntimeError("exec intercepted")

    monkeypatch.setattr(smart.os, "execv", fake_execv)
    with pytest.raises(RuntimeError, match="exec intercepted"):
        smart.main(["research objective"])

    target = Path(observed["path"])
    assert target.name == "fresearch"
    assert observed["argv"] == [str(target), "run", "research objective"]

    source = (SCRIPTS / "fsearch_smart").read_text(encoding="utf-8")
    for retired in (
        "candidate-budget",
        "check_id",
        "scope_fingerprint",
        "violated_limits",
        "Next action",
        "--research-run-id",
    ):
        assert retired not in source


def test_soft_budget_authorization_public_cli_needs_only_action_and_human_decision() -> (
    None
):
    parser = build_parser()
    action_id = "oa_" + "a" * 32
    parsed = parser.parse_args(
        [
            "approve",
            action_id,
            "--reason",
            "bounded exception approved",
            "--authorized-by",
            "human",
        ]
    )
    assert parsed.command == "approve"
    assert parsed.action_id == action_id
    assert "check_id" not in vars(parsed)
    assert "scope_fingerprint" not in vars(parsed)
    assert "violated_limits" not in vars(parsed)
