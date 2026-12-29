"""The public research controller and its stored policy."""

from __future__ import annotations
import json
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, Self
from uuid import UUID
import pytest
import firecrawl_skill.research_store.orchestration.resume as resume_module
import firecrawl_skill.research_store.research_controller as controller_module
import firecrawl_skill.research_store.research_controller_cli as cli_module
import firecrawl_skill.research_store.research_controller_contract as controller_contract
from firecrawl_skill.research_domain.models import (
    CoverageLedger,
    MechanicalStatus,
    OverallCoverageStatus,
    ResearchQuestion,
)
from firecrawl_skill.research_store.budget_policy import conservative_research_spec
from firecrawl_skill.research_store.orchestration.commands import RunResearchCommand
from firecrawl_skill.research_store.orchestration.resume import run_resume
from firecrawl_skill.research_store.reporting.construction import LocalSynthesisService
from firecrawl_skill.research_store.research_controller import (
    ResearchWorkflowController,
)
from firecrawl_skill.research_store.research_controller_contract import (
    DELIVERY_SELF_SYNTHESIZED,
    DIRECTIVE_SCHEMA_VERSION,
    DISPOSITION_BLOCKED,
    DISPOSITION_CANCELLED,
    DISPOSITION_COMPLETED,
    DISPOSITION_FAILED,
    DISPOSITION_PARTIAL,
    RESULT_SCHEMA_VERSION,
    RUNTIME_RESULT_SCHEMA_VERSION,
    ControllerBlockedError,
    ControllerBoundError,
    ControllerConfig,
    ProgressGuard,
    ResearchResult,
    WorkflowDirective,
    terminal_disposition,
    validate_public_run_id,
)
from firecrawl_skill.research_store.retained_review_service import RetainedReviewService
from firecrawl_skill.research_store.run_service import (
    RunStatus,
    is_transition_permitted,
)
from firecrawl_skill.research_store.smart_search_application import canonical_plan
from firecrawl_skill.research_store.stages import StageResult
from datetime import datetime, timezone


PUBLIC_ID = "fr_00000000000000000000000000000001"


@pytest.fixture(autouse=True)
def _no_other_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """These controllers have no database; test_whole_runs.py covers the real hold."""
    hold = nullcontext(SimpleNamespace(alive=lambda: True, check=lambda: None))
    config = SimpleNamespace(database_url="")
    monkeypatch.setattr(ResearchWorkflowController, "config", config, raising=False)
    monkeypatch.setattr(controller_module, "hold_run", lambda *_args: hold)
    monkeypatch.setattr(controller_module, "run_is_held", lambda *_args: False)


def _status(state: str, revision: int = 3) -> RunStatus:
    return RunStatus(
        id=UUID("00000000-0000-0000-0000-000000000001"),
        external_id=PUBLIC_ID,
        state=state,
        lifecycle_revision=revision,
        reopened_from_revision=None,
        execution_mode="deterministic_debug",
        objective="controller contract",
        declared_outcome=None,
        completed_at=None,
        error=None,
    )


@pytest.mark.parametrize(
    ("state", "disposition"),
    [
        ("completed", DISPOSITION_COMPLETED),
        ("partial", DISPOSITION_PARTIAL),
        ("failed", DISPOSITION_FAILED),
        ("cancelled", DISPOSITION_CANCELLED),
    ],
)
def test_terminal_disposition_is_typed(state: str, disposition: str) -> None:
    assert terminal_disposition(state) == disposition


@pytest.mark.parametrize(
    "value",
    [
        "00000000-0000-0000-0000-000000000001",
        "fr_1",
        "fc_00000000000000000000000000000001",
        "fr_not-a-uuid",
    ],
)
def test_public_controller_boundary_rejects_internal_identity(value: str) -> None:
    with pytest.raises(ValueError, match="public fr_<uuid>"):
        validate_public_run_id(value)


def test_public_controller_boundary_accepts_fr_identity() -> None:
    assert validate_public_run_id(PUBLIC_ID) == PUBLIC_ID


def test_created_run_can_fail_when_authoritative_planning_fails() -> None:
    assert is_transition_permitted("created", "failed")


def test_planning_invocation_identity_is_restart_stable_and_external() -> None:
    run_id = UUID("00000000-0000-0000-0000-000000000001")
    first = ResearchWorkflowController._planning_external_invocation_id(run_id)
    second = ResearchWorkflowController._planning_external_invocation_id(run_id)
    assert first == second
    assert first.startswith("fc_")
    assert len(first) == 35


def test_initialize_planning_terminalizes_bounded_planner_failure() -> None:
    status = _status("created", 0)
    failed_status = replace(
        status,
        state="failed",
        lifecycle_revision=1,
        declared_outcome="failed",
        error="controller planning failed: planner rejected query syntax",
    )
    calls: list[str] = []

    class _RunService:
        current: RunStatus

        @classmethod
        def fail(cls, *_args: Any, **_kwargs: Any) -> None:
            calls.append("run_failed")
            cls.current = failed_status

        @classmethod
        def status(cls, **_kwargs: Any) -> RunStatus:
            return cls.current

    _RunService.current = status
    controller: Any = object.__new__(ResearchWorkflowController)
    controller.run_service = _RunService()
    controller._begin_planning_invocation = lambda *_args: SimpleNamespace(
        id=UUID(int=9)
    )
    controller._persist_planning = lambda *_args: (_ for _ in ()).throw(
        ValueError("planner rejected query syntax")
    )
    controller._fail_planning_invocation = lambda *_args: calls.append(
        "invocation_failed"
    )

    with pytest.raises(ControllerBlockedError, match="controller planning failed"):
        controller._initialize_planning(status, SimpleNamespace())

    assert calls == ["invocation_failed", "run_failed"]
    assert controller.run_service.status(run_id=status.id).state == "failed"


def test_persisted_query_identity_is_run_scoped_and_restart_stable() -> None:
    spec = conservative_research_spec("same objective can be rerun", "general")
    queries = [{"query": spec.objective, "facet": "objective"}]
    first_run = UUID("00000000-0000-0000-0000-000000000101")
    second_run = UUID("00000000-0000-0000-0000-000000000102")

    first = canonical_plan(spec, queries, run_id=first_run)
    replay = canonical_plan(spec, queries, run_id=first_run)
    second = canonical_plan(spec, queries, run_id=second_run)

    assert first["queries"][0]["query_id"] == replay["queries"][0]["query_id"]
    assert first["queries"][0]["query_id"] != second["queries"][0]["query_id"]


def test_progress_guard_fails_closed_on_repeated_persisted_state() -> None:
    guard = ProgressGuard(
        ControllerConfig(
            max_actions=10,
            max_repeated_state=2,
            max_deadline_seconds=60,
        )
    )
    status = _status("retrieving")
    guard.observe(status)
    guard.observe(status)
    with pytest.raises(ControllerBoundError, match="without progress"):
        guard.observe(status)


def test_progress_guard_respects_authoritative_deadline_cap() -> None:
    guard = ProgressGuard(ControllerConfig(max_deadline_seconds=10))
    guard.tighten_deadline(4)
    assert guard.deadline_seconds == 4
    guard.tighten_deadline(8)
    assert guard.deadline_seconds == 4


def test_directive_contains_only_public_control_identity() -> None:
    directive = WorkflowDirective(
        schema_version=DIRECTIVE_SCHEMA_VERSION,
        run_id=PUBLIC_ID,
        lifecycle_state="coverage_review",
        lifecycle_revision=7,
        disposition="continue_automatic",
        action_kind="continue",
    ).to_dict()
    assert directive["run_id"] == PUBLIC_ID
    assert directive["result_ready"] is False
    assert "research_spec_id" not in directive
    assert "run_uuid" not in directive
    assert "candidate_budget_check_id" not in directive


def test_partial_result_is_terminal_but_not_objective_satisfied() -> None:
    result = ResearchResult(
        schema_version=RESULT_SCHEMA_VERSION,
        run_id=PUBLIC_ID,
        objective="controller contract",
        lifecycle_state="partial",
        lifecycle_revision=8,
        disposition=DISPOSITION_PARTIAL,
        terminal=True,
        outcome="partial",
        result_ready=True,
        handoff_ready=True,
        objective_satisfied=False,
        limitations=(
            "terminal partial result does not establish objective satisfaction",
        ),
    ).to_dict()
    assert result["terminal"] is True
    assert result["result_ready"] is True
    assert result["objective_satisfied"] is False


@pytest.mark.parametrize(
    "forbidden_parameter",
    ["check_id", "violated_limits", "scope_fingerprint"],
)
def test_operator_actions_hide_generated_internal_parameters(
    forbidden_parameter: str,
) -> None:
    status = _status("coverage_review", 3)
    controller: Any = object.__new__(ResearchWorkflowController)
    controller.run_service = _OperatorRunService()
    controller.operator_actions = _OperatorActions()
    action = {
        "kind": "candidate_budget_override_required",
        "run_id": str(status.id),
        "lifecycle_revision": status.lifecycle_revision,
        "check_id": "00000000-0000-0000-0000-000000000002",
        "scope": {"phase": "completion_admission"},
        "scope_fingerprint": "f" * 64,
        "violated_limits": ["max_chunks"],
    }
    result = SimpleNamespace(
        outcome="operator_action_required",
        operator_action=action,
        error=None,
    )

    directive = controller._response_from_orchestrator(PUBLIC_ID, result).to_dict()

    assert directive["action_kind"] == "candidate_budget_authorization"
    assert forbidden_parameter not in directive
    assert forbidden_parameter not in repr(directive)
    if "action_id" in directive:
        assert directive["action_id"] == "oa_00000000000000000000000000000001"


class _RetainedCorpus:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    def search_assets(
        self,
        query: str,
        *,
        candidate_limit: int,
        **_kwargs: Any,
    ) -> tuple[Any, list[dict[str, str]]]:
        self.calls.append((query, candidate_limit))
        candidates = {
            "first retained facet": [
                {
                    "candidate_id": "00000000-0000-0000-0000-000000000011",
                    "snapshot_id": "00000000-0000-0000-0000-000000000111",
                    "url": "https://example.test/first-a",
                },
                {
                    "candidate_id": "00000000-0000-0000-0000-000000000012",
                    "snapshot_id": "00000000-0000-0000-0000-000000000112",
                    "url": "https://example.test/first-b",
                },
            ],
            "second retained facet": [
                {
                    "candidate_id": "00000000-0000-0000-0000-000000000021",
                    "snapshot_id": "00000000-0000-0000-0000-000000000121",
                    "url": "https://example.test/second",
                }
            ],
        }[query]
        execution = SimpleNamespace(mechanical_status=MechanicalStatus.SUCCEEDED)
        return execution, candidates[:candidate_limit]


class _RetainedSnapshots:
    @staticmethod
    def link_run_asset(*_args: Any, **_kwargs: Any) -> None:
        return None


class _RetainedRuns:
    @staticmethod
    def append_event(*_args: Any, **_kwargs: Any) -> None:
        return None


class _RetainedUow:
    def __init__(self) -> None:
        self.snapshots = _RetainedSnapshots()
        self.runs = _RetainedRuns()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False

    @staticmethod
    def commit() -> None:
        return None


class _RetainedRunService:
    @staticmethod
    def uow_factory() -> _RetainedUow:
        return _RetainedUow()


def _two_question_spec():
    spec = conservative_research_spec("retained allocation", "general")
    return replace(
        spec,
        questions=(
            ResearchQuestion(
                UUID("00000000-0000-0000-0000-000000000201"),
                "first retained facet",
            ),
            ResearchQuestion(
                UUID("00000000-0000-0000-0000-000000000202"),
                "second retained facet",
            ),
        ),
    )


def _retained_service(corpus: _RetainedCorpus, *, limit: int) -> Any:
    service: Any = object.__new__(RetainedReviewService)
    service.corpus_service = corpus
    service.run_service = _RetainedRunService()
    service.controller_config = ControllerConfig(max_retained_candidates=limit)
    return service


def test_retained_selection_allocates_global_cap_across_all_queries() -> None:
    corpus = _RetainedCorpus()
    service = _retained_service(corpus, limit=2)
    bundle: Any = SimpleNamespace(
        budget={"effective_caps": {"max_retrieval_candidates": 2}},
        spec=_two_question_spec(),
        spec_revision=1,
    )

    selection = service._select(_status("retrieving"), bundle)

    assert corpus.calls == [
        ("first retained facet", 1),
        ("second retained facet", 1),
    ]
    assert len(selection) == 2
    assert [item["query_index"] for item in selection] == ["0", "1"]
    assert selection[1]["chunk_id"] == "00000000-0000-0000-0000-000000000021"


def test_retained_selection_fails_closed_when_query_count_exceeds_cap() -> None:
    corpus = _RetainedCorpus()
    service = _retained_service(corpus, limit=1)
    bundle: Any = SimpleNamespace(
        budget={"effective_caps": {"max_retrieval_candidates": 1}},
        spec=_two_question_spec(),
        spec_revision=1,
    )

    with pytest.raises(ControllerBlockedError, match="retained query scope exceeds"):
        service._select(_status("retrieving"), bundle)

    assert corpus.calls == []


def test_retained_packet_uses_persisted_research_spec_row_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    persisted_spec_id = UUID("00000000-0000-0000-0000-000000000301")
    semantic_spec = _two_question_spec()
    assert semantic_spec.research_spec_id != persisted_spec_id
    captured: dict[str, Any] = {}

    class _Coverage:
        @staticmethod
        def rebuild_projection(run_id: UUID) -> Any:
            return CoverageLedger(
                schema_version="coverage-ledger-v1",
                run_id=run_id,
                revision=7,
                items=(),
                overall_status=OverallCoverageStatus.SUFFICIENT,
                mechanical_failures=(),
            )

        @staticmethod
        def create_snapshot(*_args: Any, **_kwargs: Any) -> None:
            return None

    class _Preparation:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        @staticmethod
        def prepare(**kwargs: Any) -> Any:
            captured.update(kwargs)
            return SimpleNamespace(
                packet_revision=3,
                coverage_revision=7,
                coverage_status="sufficient",
            )

    monkeypatch.setattr(
        "firecrawl_skill.research_store.retained_review_service.EvidencePreparationService",
        _Preparation,
    )
    service: Any = object.__new__(RetainedReviewService)
    service.config = SimpleNamespace()
    service.run_service = _RetainedRunService()
    service.corpus_service = SimpleNamespace()
    service.coverage_service = _Coverage()
    service.evidence_service = SimpleNamespace()
    service.semantic_service = SimpleNamespace()
    bundle: Any = SimpleNamespace(
        spec=semantic_spec,
        spec_row_id=persisted_spec_id,
        spec_revision=1,
    )
    selection = [
        {
            "url": "https://example.test/retained",
            "snapshot_id": "00000000-0000-0000-0000-000000000311",
            "chunk_id": "00000000-0000-0000-0000-000000000312",
        }
    ]

    evaluation = service._prepare_evidence(_status("retrieving"), bundle, selection)

    assert captured["research_spec_id"] == persisted_spec_id
    assert captured["research_spec_id"] != semantic_spec.research_spec_id
    assert evaluation.outcome == "sufficient"
    assert evaluation.coverage_revision == 7
    assert evaluation.evidence_packet_revision == 3


def _controller_policy_payload() -> dict[str, Any]:
    schema_version = str(
        getattr(
            controller_contract,
            "CONTROLLER_POLICY_SCHEMA_VERSION",
            "research-controller-policy-v1",
        )
    )
    payload: dict[str, Any] = {
        "schema_version": schema_version,
        "retained_only": False,
        "evaluated_at": "2026-08-24T21:00:00+00:00",
    }
    if schema_version == "research-controller-policy-v2":
        payload["curated"] = False
    return payload


class _OperatorRuns:
    def list_events(
        self,
        *_args: Any,
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        event_type = kwargs.get("event_type")
        if event_type == "controller.policy_recorded":
            return [{"payload": _controller_policy_payload()}]
        if event_type == "controller.operator_action_observed":
            return [
                {
                    "payload": {
                        "schema_version": "controller-operator-action-v1",
                        "action_kind": "candidate_budget_authorization",
                        "lifecycle_revision": 3,
                    }
                }
            ]
        return []

    @staticmethod
    def append_event(*_args: Any, **_kwargs: Any) -> None:
        return None


class _MissingPolicyRuns:
    @staticmethod
    def list_events(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        return []


class _NoPackets:
    @staticmethod
    def get_evidence_packet(_run_id):
        return None


class _OperatorUow:
    def __init__(self) -> None:
        self.runs = _OperatorRuns()
        self.evidence_packets = _NoPackets()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False

    @staticmethod
    def commit() -> None:
        return None


class _MissingPolicyUow:
    def __init__(self) -> None:
        self.runs = _MissingPolicyRuns()
        self.evidence_packets = _NoPackets()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False


class _OperatorActions:
    @staticmethod
    def active_for_run(_status: RunStatus) -> Any:
        return SimpleNamespace(
            kind="candidate_budget_authorization",
            action_id="oa_00000000000000000000000000000001",
        )

    @staticmethod
    def ensure_budget_action(_status: RunStatus, context: Any) -> Any:
        assert str(context.check_id) == "00000000-0000-0000-0000-000000000002"
        assert tuple(context.violated_limits) == ("max_chunks",)
        return SimpleNamespace(
            kind="candidate_budget_authorization",
            action_id="oa_00000000000000000000000000000001",
        )


class _OperatorRunService:
    @staticmethod
    def status(**_kwargs: Any) -> RunStatus:
        return _status("coverage_review", 3)

    @staticmethod
    def uow_factory() -> _OperatorUow:
        return _OperatorUow()


class _MissingPolicyRunService:
    @staticmethod
    def status(**_kwargs: Any) -> RunStatus:
        return _status("created", 0)

    @staticmethod
    def uow_factory() -> _MissingPolicyUow:
        return _MissingPolicyUow()


class _ContinueRunService:
    @staticmethod
    def status(**_kwargs: Any) -> RunStatus:
        return _status("coverage_review", 3)

    @staticmethod
    def uow_factory() -> _OperatorUow:
        return _OperatorUow()


class _NoOperatorActions:
    @staticmethod
    def active_for_run(_status: RunStatus) -> None:
        return None

    @staticmethod
    def semantic_fork_child_for_run(_status: RunStatus) -> None:
        return None


class _NoRetainedReview:
    @staticmethod
    def load_evaluation(_run_id: UUID) -> None:
        return None


def test_status_preserves_active_human_authorization_boundary() -> None:
    controller: Any = object.__new__(ResearchWorkflowController)
    controller.run_service = _OperatorRunService()
    controller.operator_actions = _OperatorActions()

    directive = controller.status(PUBLIC_ID)

    assert directive.disposition == "operator_action_required"
    assert directive.action_kind == "candidate_budget_authorization"
    if hasattr(directive, "action_id"):
        assert directive.action_id == "oa_00000000000000000000000000000001"
    assert directive.result_ready is False


def test_result_retains_automatic_continuation_guidance_only_when_authorized() -> None:
    controller: Any = object.__new__(ResearchWorkflowController)
    controller.run_service = _ContinueRunService()
    controller.operator_actions = _NoOperatorActions()
    controller.retained_review = _NoRetainedReview()

    result = controller.result(PUBLIC_ID)

    assert result.schema_version == RESULT_SCHEMA_VERSION
    assert result.disposition == "continue_automatic"
    assert result.action_kind == "continue"
    assert result.action_id is None
    assert "run is nonterminal; continue the same public run" in result.limitations


def test_result_operator_action_guidance_preserves_typed_boundary() -> None:
    controller: Any = object.__new__(ResearchWorkflowController)
    controller.run_service = _OperatorRunService()
    controller.operator_actions = _OperatorActions()

    result = controller.result(PUBLIC_ID)

    assert result.schema_version == RESULT_SCHEMA_VERSION
    assert result.disposition == "operator_action_required"
    assert result.action_kind == "candidate_budget_authorization"
    assert result.action_id == "oa_00000000000000000000000000000001"
    assert all(
        "continue the same public run" not in item for item in result.limitations
    )
    assert any("returned operator action" in item for item in result.limitations)


def test_result_blocked_guidance_does_not_authorize_continuation() -> None:
    controller: Any = object.__new__(ResearchWorkflowController)
    controller.run_service = _MissingPolicyRunService()

    result = controller.result(PUBLIC_ID)

    assert result.schema_version == RESULT_SCHEMA_VERSION
    assert result.disposition == DISPOSITION_BLOCKED
    assert result.action_kind == "inspect_blocker"
    assert result.action_id is None
    assert all("continu" not in item.lower() for item in result.limitations)
    assert any("typed blocker" in item for item in result.limitations)
    assert any("no canonical controller policy" in item for item in result.diagnostics)


def test_continue_missing_controller_policy_returns_blocked_directive() -> None:
    controller: Any = object.__new__(ResearchWorkflowController)
    controller.run_service = _MissingPolicyRunService()
    controller.controller_config = ControllerConfig()

    directive = controller.continue_run(PUBLIC_ID)

    assert directive.disposition == DISPOSITION_BLOCKED
    assert directive.action_kind == "inspect_blocker"
    assert directive.lifecycle_state == "created"
    assert directive.lifecycle_revision == 0
    assert directive.result_ready is False
    assert any(
        "no canonical controller policy" in item for item in directive.diagnostics
    )


class _Issue389StageRepository:
    def __init__(self) -> None:
        self.record: dict[str, Any] = {
            "run_id": _status("synthesizing").id,
            "stage_name": "draft",
            "stage_status": "pending",
            "attempts": 1,
            "evidence_packet_revision": 7,
        }

    def get_synthesis_stage(self, run_id: UUID, stage_name: str) -> dict[str, Any]:
        assert run_id == self.record["run_id"]
        assert stage_name == "draft"
        return dict(self.record)

    def get_synthesis_stages(self, run_id: UUID) -> list[dict[str, Any]]:
        assert run_id == self.record["run_id"]
        return [dict(self.record)]

    def update_synthesis_stage(self, record: dict[str, Any]) -> None:
        self.record = dict(record)

    def advance_failed_attempt_after_semantic_call(
        self,
        run_id: UUID,
        stage_name: str,
        *,
        expected_attempt: int,
        error: str,
    ) -> int | None:
        assert run_id == self.record["run_id"]
        assert stage_name == self.record["stage_name"]
        if self.record["attempts"] != expected_attempt:
            return None
        self.record["stage_status"] = "failed"
        self.record["error"] = error
        self.record["attempts"] += 1
        return int(self.record["attempts"])


class _Issue389SemanticRepository:
    def __init__(self) -> None:
        self.calls: dict[str, dict[str, Any]] = {}

    def list_unusable_answers(self, _run_id: UUID, _base_key: str) -> list[str]:
        return []

    def get_semantic_call_by_idempotency_key(
        self, _run_id: UUID, idempotency_key: str
    ) -> dict[str, Any]:
        try:
            return dict(self.calls[idempotency_key])
        except KeyError:
            raise KeyError(idempotency_key) from None


class _Issue389StageUow:
    def __init__(
        self,
        repository: _Issue389StageRepository,
        semantic_repository: _Issue389SemanticRepository,
    ) -> None:
        self.synthesis_stages = repository
        self.semantic_calls = semantic_repository

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False


class _Issue389StageUowFactory:
    def __init__(self, repository: _Issue389StageRepository) -> None:
        self.repository = repository
        self.semantic_repository = _Issue389SemanticRepository()

    def __call__(self) -> _Issue389StageUow:
        return _Issue389StageUow(self.repository, self.semantic_repository)


def test_failed_synthesis_retries_get_distinct_durable_semantic_identities() -> None:
    repository = _Issue389StageRepository()
    uow_factory = _Issue389StageUowFactory(repository)
    service: Any = object.__new__(LocalSynthesisService)
    run_id = _status("synthesizing").id

    initial = service._stage_semantic_idempotency_key(uow_factory, run_id, 7, "draft")
    service._commit_stage_failure(uow_factory, run_id, "draft", "empty content")
    retry_two = service._stage_semantic_idempotency_key(uow_factory, run_id, 7, "draft")
    service._commit_stage_failure(uow_factory, run_id, "draft", "empty content")
    retry_three = service._stage_semantic_idempotency_key(
        uow_factory, run_id, 7, "draft"
    )

    assert initial == f"{run_id}-r7-draft"
    assert retry_two == f"{run_id}-r7-draft-attempt2"
    assert retry_three == f"{run_id}-r7-draft-attempt3"
    assert repository.record["attempts"] == 3
    assert len({initial, retry_two, retry_three}) == 3


def test_status_blocks_completed_semantic_attempt_without_stage_checkpoint() -> None:
    status = _status("synthesizing", 5)
    repository = _Issue389StageRepository()
    repository.record.update(
        {
            "stage_status": "running",
            "attempts": 2,
            "evidence_packet_revision": 7,
        }
    )
    stage_uow_factory = _Issue389StageUowFactory(repository)
    key = f"{status.id}-r7-draft-attempt2"
    stage_uow_factory.semantic_repository.calls[key] = {
        "stage": "draft",
        "status": "complete",
        "error": None,
    }

    class _RunService:
        @staticmethod
        def status(**_kwargs: Any) -> RunStatus:
            return status

        @staticmethod
        def uow_factory() -> _Issue389StageUow:
            return stage_uow_factory()

    controller: Any = object.__new__(ResearchWorkflowController)
    controller.run_service = _RunService()
    controller.operator_actions = _NoOperatorActions()
    controller.retained_review = _NoRetainedReview()
    controller._load_policy = lambda _status: SimpleNamespace()
    controller._source_compliance = lambda _status: None

    directive = controller.status(PUBLIC_ID)

    assert directive.disposition == DISPOSITION_BLOCKED
    assert directive.action_kind == "inspect_blocker"
    assert any(
        "without a completed stage checkpoint" in item for item in directive.diagnostics
    )


@pytest.mark.parametrize(("rejected_drafts", "blocked"), [(4, False), (5, True)])
def test_status_reports_why_the_citation_check_keeps_rejecting_the_report(
    rejected_drafts: int, blocked: bool
) -> None:
    status = _status("synthesizing", 5)
    repository = _Issue389StageRepository()
    repository.record.update(
        {
            "stage_name": "citation_pass",
            "stage_status": "failed",
            "attempts": 4,
            "evidence_packet_revision": 7,
        }
    )
    checks = [
        {
            "draft_revision": draft,
            "validation_results": [
                {
                    "section_id": "history",
                    "claim_id": "c1",
                    "status": "entailment_mismatch",
                    "issue": f"Draft {draft} invents a date.",
                }
            ],
        }
        # The first draft was checked twice; that is still one rejected draft.
        for draft in (1, *range(1, rejected_drafts + 1))
    ]
    setattr(
        repository,
        "list_rejected_citation_checks",
        lambda _run_id, revision: checks if revision == 7 else [],
    )
    controller: Any = object.__new__(ResearchWorkflowController)
    controller.run_service = SimpleNamespace(
        uow_factory=_Issue389StageUowFactory(repository)
    )

    blocker = controller._synthesis_recoverability_blocker(status)

    if blocked:
        assert blocker == (
            "the citation check rejected 5 drafts of the report; "
            "last objections: history: Draft 5 invents a date."
        )
    else:
        assert blocker is None


def test_status_blocks_running_semantic_attempt_without_stage_checkpoint() -> None:
    status = _status("synthesizing", 5)
    repository = _Issue389StageRepository()
    repository.record.update(
        {
            "stage_status": "running",
            "attempts": 2,
            "evidence_packet_revision": 7,
        }
    )
    stage_uow_factory = _Issue389StageUowFactory(repository)
    key = f"{status.id}-r7-draft-attempt2"
    stage_uow_factory.semantic_repository.calls[key] = {
        "stage": "draft",
        "status": "running",
        "error": None,
    }

    class _RunService:
        @staticmethod
        def status(**_kwargs: Any) -> RunStatus:
            return status

        @staticmethod
        def uow_factory() -> _Issue389StageUow:
            return stage_uow_factory()

    controller: Any = object.__new__(ResearchWorkflowController)
    controller.run_service = _RunService()
    controller.operator_actions = _NoOperatorActions()
    controller.retained_review = _NoRetainedReview()
    controller._load_policy = lambda _status: SimpleNamespace()
    controller._source_compliance = lambda _status: None

    directive = controller.status(PUBLIC_ID)

    assert directive.disposition == DISPOSITION_BLOCKED
    assert directive.action_kind == "inspect_blocker"
    assert any(
        "active semantic attempt running" in item for item in directive.diagnostics
    )


def test_failed_semantic_attempt_reconciles_interrupted_stage_checkpoint() -> None:
    repository = _Issue389StageRepository()
    repository.record["stage_status"] = "failed"
    repository.record["attempts"] = 2
    uow_factory = _Issue389StageUowFactory(repository)
    service: Any = object.__new__(LocalSynthesisService)
    run_id = _status("synthesizing").id
    interrupted_key = f"{run_id}-r7-draft-attempt2"
    uow_factory.semantic_repository.calls[interrupted_key] = {
        "stage": "draft",
        "status": "failed",
        "error": "model returned empty content",
    }

    retry_three = service._stage_semantic_idempotency_key(
        uow_factory, run_id, 7, "draft"
    )

    assert retry_three == f"{run_id}-r7-draft-attempt3"
    assert repository.record["stage_status"] == "failed"
    assert repository.record["attempts"] == 3
    assert repository.record["error"] == "model returned empty content"


class _Issue389ResumeCounts:
    waves = 2
    attempts = 3
    assets = 4


class _Issue389ResumeStatePort:
    @staticmethod
    def counts(_run_id: UUID) -> _Issue389ResumeCounts:
        return _Issue389ResumeCounts()

    @staticmethod
    def authorized_queries(_run_id: UUID) -> list[dict[str, Any]]:
        return []

    @staticmethod
    def packet_revision(_run_id: UUID) -> int:
        return 7


class _Issue389DegradedSynthesisOrchestrator:
    def __init__(self) -> None:
        self.orchestrator_config = SimpleNamespace(
            max_adaptive_cycles=3,
            execution_mode="autonomous_local",
        )
        self.execute_calls = 0

    @staticmethod
    def _refresh(_run_id: UUID) -> tuple[str, int]:
        return "synthesizing", 5

    def _execute_stage(self, stage: str, *_args: Any, **_kwargs: Any) -> StageResult:
        assert stage == "synthesis"
        self.execute_calls += 1
        return StageResult.degraded("synthesis", "draft stage failed")

    @staticmethod
    def _failed_result(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("degraded synthesis must stay resumable")

    @staticmethod
    def _checkpoint(*_args: Any, **_kwargs: Any) -> None:
        return None


def test_continue_bounds_each_degraded_synthesis_retry_to_one_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(resume_module, "coverage_context", lambda *_args: {})
    orchestrator = _Issue389DegradedSynthesisOrchestrator()
    run_id = _status("synthesizing").id

    result = run_resume(
        orchestrator,
        RunResearchCommand(
            run_id=run_id,
            spec={},
            search_plan={},
            max_adaptive_cycles=3,
            context={},
        ),
        state_port=_Issue389ResumeStatePort(),
    )

    assert orchestrator.execute_calls == 1
    assert result.outcome == "resumable"
    assert result.final_state == "synthesizing"
    assert result.wave_count == 2
    assert result.successful_urls == 4


def test_continue_translates_retry_runtime_conflict_to_typed_blocker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    status = _status("synthesizing", 5)
    bundle = SimpleNamespace(
        budget={
            "policy_version": "budget-policy-v1",
            "effective_caps": {
                "max_adaptive_cycles": 3,
                "max_wall_clock_seconds": 60,
            },
        }
    )

    class _Issue389RunService:
        @staticmethod
        def status(**_kwargs: Any) -> RunStatus:
            return status

    monkeypatch.setattr(
        controller_module, "load_planning_bundle", lambda *_args: bundle
    )
    controller: Any = object.__new__(ResearchWorkflowController)
    controller.run_service = _Issue389RunService()
    controller.operator_actions = _NoOperatorActions()
    controller.controller_config = ControllerConfig()
    controller._load_policy = lambda _status: SimpleNamespace(
        retained_only=False,
        curated=False,
        delivery_mode=DELIVERY_SELF_SYNTHESIZED,
    )
    controller._reconcile_planning_invocation = lambda *_args, **_kwargs: None
    controller._source_compliance = lambda _status: None
    controller._resume_existing_orchestrator = lambda *_args, **_kwargs: (
        _ for _ in ()
    ).throw(ValueError("idempotency key was used for another semantic call"))

    directive = controller.continue_run(PUBLIC_ID)

    assert directive.schema_version == DIRECTIVE_SCHEMA_VERSION
    assert directive.run_id == PUBLIC_ID
    assert directive.lifecycle_state == "synthesizing"
    assert directive.lifecycle_revision == 5
    assert directive.disposition == DISPOSITION_BLOCKED
    assert directive.action_kind == "inspect_blocker"
    assert any("idempotency key" in item for item in directive.diagnostics)


def test_cli_runtime_blocker_stays_typed_not_argparse_usage(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class _Issue389Controller:
        @staticmethod
        def continue_run(run_id: str) -> WorkflowDirective:
            assert run_id == PUBLIC_ID
            return WorkflowDirective(
                schema_version=DIRECTIVE_SCHEMA_VERSION,
                run_id=run_id,
                lifecycle_state="synthesizing",
                lifecycle_revision=5,
                disposition=DISPOSITION_BLOCKED,
                action_kind="inspect_blocker",
                diagnostics=("bounded runtime blocker",),
            )

    monkeypatch.setattr(
        controller_module,
        "build_research_controller",
        lambda: _Issue389Controller(),
    )

    exit_code = cli_module.main(["continue", PUBLIC_ID])
    captured = capsys.readouterr()
    payload = json.loads(captured.out)

    assert exit_code == 75
    assert captured.err == ""
    assert payload["schema_version"] == DIRECTIVE_SCHEMA_VERSION
    assert payload["run_id"] == PUBLIC_ID
    assert payload["disposition"] == DISPOSITION_BLOCKED


def test_cli_valid_missing_public_run_is_typed_runtime_result(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class _Issue389Controller:
        @staticmethod
        def status(run_id: str) -> WorkflowDirective:
            assert run_id == PUBLIC_ID
            raise KeyError(run_id)

    monkeypatch.setattr(
        controller_module,
        "build_research_controller",
        lambda: _Issue389Controller(),
    )

    exit_code = cli_module.main(["status", PUBLIC_ID])
    captured = capsys.readouterr()
    payload = json.loads(captured.out)

    assert exit_code == 75
    assert captured.err == ""
    assert payload["schema_version"] == RUNTIME_RESULT_SCHEMA_VERSION
    assert payload["command"] == "status"
    assert payload["run_id"] == PUBLIC_ID
    assert payload["action_id"] is None
    assert payload["disposition"] == DISPOSITION_BLOCKED


def test_cli_valid_missing_public_action_is_typed_runtime_result(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    action_id = "oa_00000000000000000000000000000001"

    class _Issue389Controller:
        @staticmethod
        def action(value: str) -> dict[str, Any]:
            assert value == action_id
            raise KeyError(value)

    monkeypatch.setattr(
        controller_module,
        "build_research_controller",
        lambda: _Issue389Controller(),
    )

    exit_code = cli_module.main(["action", action_id])
    captured = capsys.readouterr()
    payload = json.loads(captured.out)

    assert exit_code == 75
    assert captured.err == ""
    assert payload["schema_version"] == RUNTIME_RESULT_SCHEMA_VERSION
    assert payload["command"] == "action"
    assert payload["run_id"] is None
    assert payload["action_id"] == action_id
    assert payload["disposition"] == DISPOSITION_BLOCKED


def test_cli_invalid_public_run_id_remains_argument_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exc_info:
        cli_module.main(["continue", "not-a-public-run-id"])

    captured = capsys.readouterr()
    assert exc_info.value.code == 2
    assert "usage:" in captured.err
    assert "public fr_<uuid>" in captured.err


RUN_ID = UUID("00000000-0000-0000-0000-000000000001")


def _status_controller_policy_authority() -> RunStatus:
    return RunStatus(
        id=RUN_ID,
        external_id=PUBLIC_ID,
        state="created",
        lifecycle_revision=0,
        reopened_from_revision=None,
        execution_mode="deterministic_debug",
        objective="controller policy authority",
        declared_outcome=None,
        completed_at=None,
        error=None,
    )


class _EvidencePackets:
    @staticmethod
    def get_evidence_packet(_run_id: UUID) -> None:
        return None


class _Runs:
    def __init__(self, policy_payload: dict[str, Any] | None) -> None:
        self.policy_payload = policy_payload

    def list_events(
        self,
        _run_id: UUID,
        *,
        event_type: str,
        limit: int,
        offset: int,
    ) -> list[dict[str, Any]]:
        assert limit >= 1
        assert offset == 0
        if event_type != "controller.policy_recorded" or self.policy_payload is None:
            return []
        return [{"payload": self.policy_payload}]


class _Uow:
    def __init__(self, policy_payload: dict[str, Any] | None) -> None:
        self.runs = _Runs(policy_payload)
        self.evidence_packets = _EvidencePackets()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False


class _RunService:
    def __init__(self, policy_payload: dict[str, Any] | None) -> None:
        self.policy_payload = policy_payload

    @staticmethod
    def status(**_kwargs: Any) -> RunStatus:
        return _status_controller_policy_authority()

    def uow_factory(self) -> _Uow:
        return _Uow(self.policy_payload)


def _controller(policy_payload: dict[str, Any] | None) -> ResearchWorkflowController:
    controller: Any = object.__new__(ResearchWorkflowController)
    controller.run_service = _RunService(policy_payload)
    controller.controller_config = ControllerConfig()
    return controller


def _policy_schema_version() -> str:
    return str(
        getattr(
            controller_contract,
            "CONTROLLER_POLICY_SCHEMA_VERSION",
            "research-controller-policy-v1",
        )
    )


def _valid_policy(**updates: Any) -> dict[str, Any]:
    schema_version = _policy_schema_version()
    payload: dict[str, Any] = {
        "schema_version": schema_version,
        "retained_only": False,
        "evaluated_at": datetime(2026, 8, 24, tzinfo=timezone.utc).isoformat(),
    }
    if schema_version == "research-controller-policy-v2":
        payload["curated"] = False
    payload.update(updates)
    return payload


def test_status_and_continue_agree_when_controller_policy_is_missing() -> None:
    controller = _controller(None)

    status_directive = controller.status(PUBLIC_ID)
    continue_directive = controller.continue_run(PUBLIC_ID)

    assert isinstance(continue_directive, WorkflowDirective)
    for directive in (status_directive, continue_directive):
        assert directive.disposition == DISPOSITION_BLOCKED
        assert directive.action_kind == "inspect_blocker"
        assert directive.lifecycle_state == "created"
        assert directive.lifecycle_revision == 0
        assert directive.result_ready is False
        assert any(
            "no canonical controller policy" in item for item in directive.diagnostics
        )


@pytest.mark.parametrize(
    "payload",
    [
        {
            key: value
            for key, value in _valid_policy().items()
            if key != "retained_only"
        },
        _valid_policy(retained_only="false"),
        _valid_policy(retained_only=0),
        _valid_policy(retained_only=None),
    ],
)
def test_load_policy_rejects_missing_or_non_boolean_retained_only(
    payload: dict[str, Any],
) -> None:
    controller = _controller(payload)

    with pytest.raises(
        ControllerBlockedError,
        match="retained-only policy is malformed",
    ):
        controller._load_policy(_status_controller_policy_authority())


def test_status_fails_closed_for_malformed_retained_only_policy() -> None:
    controller = _controller(_valid_policy(retained_only="false"))

    directive = controller.status(PUBLIC_ID)

    assert directive.disposition == DISPOSITION_BLOCKED
    assert directive.action_kind == "inspect_blocker"
    assert any(
        "retained-only policy is malformed" in item for item in directive.diagnostics
    )
