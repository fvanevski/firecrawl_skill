"""Decisions handed to a human and how runs resume from them."""

from __future__ import annotations
import json
from datetime import datetime, timezone
from typing import Any
from uuid import UUID
import pytest
from firecrawl_skill.research_store import orchestrator as orchestrator_module
from firecrawl_skill.research_store.selected_pages import PagesToRead
from firecrawl_skill.research_store.coverage_gap_authority import (
    CoverageGapAuthorityError,
    active_coverage_gap,
)
from firecrawl_skill.research_store.operator_action_service import (
    ACTION_CURATION,
    OPERATOR_ACTION_POLICY_VERSION,
    OperatorActionRecord,
)
from types import SimpleNamespace
from typing import cast
from uuid import uuid4
from firecrawl_skill.research_store.candidate_budget_outcomes import (
    CandidateBudgetAdmissionContext,
    CandidateBudgetHardRejected,
    classify_persisted_completion_admission,
)
from firecrawl_skill.research_store.orchestration import resume as resume_module
from firecrawl_skill.research_store.orchestration.commands import RunResearchCommand
from firecrawl_skill.research_store.orchestration.ports import ResumeCounts
from firecrawl_skill.research_store.orchestration.resume import run_resume
from firecrawl_skill.research_store.orchestrator import OrchestratorResult
from firecrawl_skill.research_store.asset_promotion_models import AssetPromotionError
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
        kind=ACTION_CURATION,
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


class _Policy:
    def __init__(self, checks):
        self._checks = checks

    def list_checks(self, run_id: UUID):
        return self._checks


def _check(*limits: str, revision: int = 7) -> dict[str, Any]:
    return {
        "id": str(uuid4()),
        "phase": "completion_admission",
        "lifecycle_revision": revision,
        "scope": {"subject_ids": [str(uuid4())]},
        "content_sha256": "a" * 64,
        "violations": [{"limit_name": name} for name in limits],
    }


def test_pages_over_a_limit_are_rejected_with_the_limit_named() -> None:
    run_id = uuid4()
    outcome = classify_persisted_completion_admission(
        _Policy([_check("max_total_bytes")]), run_id, 7
    )
    assert isinstance(outcome, CandidateBudgetHardRejected)
    assert outcome.context.run_id == run_id
    assert outcome.context.scope_fingerprint == "a" * 64
    assert outcome.context.violated_limits == ("max_total_bytes",)


def test_a_check_of_an_older_revision_says_nothing_about_this_one() -> None:
    policy = _Policy([_check("max_total_bytes")])
    assert classify_persisted_completion_admission(policy, uuid4(), 8) is None


class _ResumeState:
    def counts(self, _run_id: UUID) -> ResumeCounts:
        return ResumeCounts(waves=2, attempts=3, assets=1)

    def authorized_queries(self, _run_id: UUID) -> list[dict[str, Any]]:
        return []

    def pages_to_read(self, _run_id: UUID) -> PagesToRead:
        return PagesToRead(requests=[], coverage_items={}, already_stored=1)

    def evidence_is_due(self, _run_id: UUID) -> bool:
        return False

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
        violated_limits=("max_candidates",),
    )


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

    assert result.run_id == run_id
    assert result.final_state == "failed"
    assert result.outcome == "failed"
    assert result.error == str(failure)
    assert orchestrator.failed_errors == [str(failure)]
    assert "candidate budget hard limit rejected" in orchestrator.failed_errors[0]
    assert "max_candidates" in orchestrator.failed_errors[0]


def test_the_named_check_decides_not_another_one_of_the_same_revision() -> None:
    rejected, accepted = _check("max_candidates"), _check()
    policy = _Policy([rejected, accepted])

    def outcome(check: dict[str, Any]) -> CandidateBudgetHardRejected | None:
        return classify_persisted_completion_admission(
            policy, uuid4(), 7, check_id=UUID(check["id"])
        )

    assert isinstance(outcome(rejected), CandidateBudgetHardRejected)
    assert outcome(accepted) is None


def test_an_ordinary_lock_error_fails_the_stage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(*_args, **_kwargs):
        raise AssetPromotionError("unrelated failure")

    monkeypatch.setattr(orchestrator_module, "lock_evidence", refuse)
    stage = orchestrator_module.IndexingStage(cast(Any, SimpleNamespace(uow_factory=1)))

    result = stage.execute(uuid4(), 7, None, "indexing", {})

    assert result.error == "evidence lock failed: unrelated failure"
    assert result.outcome.value == "terminal"


def test_evidence_uses_only_pages_that_were_locked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kept_chunk, dropped_chunk = uuid4(), uuid4()
    seal = SimpleNamespace(id=uuid4(), seal_revision=1, chunk_ids=(kept_chunk,))
    monkeypatch.setattr(orchestrator_module, "lock_evidence", lambda *_a, **_k: seal)
    stage = orchestrator_module.IndexingStage(cast(Any, SimpleNamespace(uow_factory=1)))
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


@pytest.mark.parametrize("command", ["approve", "resolve", "fork"])
def test_a_run_offers_no_decision_other_than_choosing_pages(command: str) -> None:
    with pytest.raises(SystemExit):
        build_parser().parse_args([command, "oa_" + "a" * 32])
