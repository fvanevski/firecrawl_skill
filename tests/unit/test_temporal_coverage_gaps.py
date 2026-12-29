"""Evidence that is not recent enough: detection, recovery and reporting."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timezone
from uuid import uuid4
import pytest
from firecrawl_skill.research_store.selected_pages import PagesToRead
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
from types import SimpleNamespace
from typing import Any
from uuid import UUID
from firecrawl_skill.research_store.orchestration import resume as resume_module
from firecrawl_skill.research_store.orchestration.commands import RunResearchCommand
from firecrawl_skill.research_store.orchestration.ports import ResumeCounts
from firecrawl_skill.research_store.orchestration.resume import (
    _temporal_gap_from_authority,
    run_resume,
)
from firecrawl_skill.research_store.orchestrator import OrchestratorResult
from firecrawl_skill.research_store.read_models import ExtractedAssetRecord
from firecrawl_skill.research_store.stages import StageResult
from firecrawl_skill.research_store.temporal_coverage import (
    TemporalCoverageDiagnostics,
    TemporalCoverageUnsatisfied,
)
from typing import cast
from firecrawl_skill.research_domain.models import MechanicalStatus
from firecrawl_skill.research_store.assessment.coverage import CoverageService
from firecrawl_skill.research_store.corpus_service import CorpusService
from firecrawl_skill.research_store.evidence_preparation_service import (
    EvidencePreparationError,
    EvidencePreparationService,
)
from firecrawl_skill.research_store.semantic_service import SemanticCallService
from firecrawl_skill.research_store.coverage_seed_service import CompleteCoverageService
from firecrawl_skill.research_store.curated_synthesis_service import (
    CuratedSynthesisError,
    CuratedSynthesisService,
)
from firecrawl_skill.research_store.research_controller import (
    ResearchWorkflowController,
)
from firecrawl_skill.research_store.research_controller_contract import (
    DISPOSITION_OPERATOR,
    ControllerBlockedError,
)


CLOCK = datetime(2026, 8, 23, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _held(monkeypatch: pytest.MonkeyPatch) -> None:
    """These services have no database, so there is nothing to hold."""
    monkeypatch.setattr(
        "firecrawl_skill.research_store.curated_synthesis_service.hold_run",
        lambda *_args: nullcontext(object()),
    )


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


class _State:
    def __init__(self, gap: dict[str, Any] | None, waves: int = 2) -> None:
        self.gap = gap
        self.waves = waves

    def counts(self, run_id: UUID) -> ResumeCounts:
        return ResumeCounts(waves=self.waves, attempts=2, assets=1)

    def authorized_queries(self, run_id: UUID) -> list[dict[str, Any]]:
        return []

    def pages_to_read(self, run_id: UUID) -> PagesToRead:
        return PagesToRead(requests=[], coverage_items={}, already_stored=1)

    def evidence_is_due(self, run_id: UUID) -> bool:
        return False

    def assets(self, run_id: UUID) -> list[ExtractedAssetRecord]:
        return []

    def packet_revision(self, run_id: UUID) -> int:
        return 1

    def temporal_coverage_gap(self, run_id: UUID) -> dict[str, Any] | None:
        return self.gap


class _CoverageReviewOrchestrator:
    def __init__(self) -> None:
        self.orchestrator_config = SimpleNamespace(
            max_adaptive_cycles=2,
            execution_mode="autonomous_local",
        )
        self.executed: list[str] = []

    def _refresh(self, run_id: UUID) -> tuple[str, int]:
        return "coverage_review", 5

    def _execute_stage(self, stage_name: str, *_args: Any) -> Any:
        self.executed.append(stage_name)
        raise AssertionError(
            "coverage review must not terminalize an exhausted temporal gap"
        )

    def _checkpoint(self, *_args: Any) -> None:
        return None

    def _failed_result(self, run_id: UUID, error: str) -> OrchestratorResult:
        return OrchestratorResult(
            run_id=run_id,
            final_state="failed",
            outcome="failed",
            error=error,
        )


def test_persisted_temporal_gap_at_cycle_limit_returns_operator_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = uuid4()
    gap = {
        "kind": "temporal_coverage_gap",
        "status": "unsatisfied",
        "recoverable": True,
        "diagnostics": {
            "basis": "freshness",
            "examined_passages": 2,
            "qualifying_passages": 0,
        },
    }
    state = _State(gap, waves=2)
    orchestrator: Any = _CoverageReviewOrchestrator()
    monkeypatch.setattr(
        resume_module,
        "coverage_context",
        lambda *_args: {"coverage_revision": 3},
    )

    result = run_resume(
        orchestrator,
        RunResearchCommand(
            run_id=run_id,
            spec={
                "objective": "latest evidence",
                "freshness_requirements": [{"max_age_days": 5}],
            },
            search_plan={"queries": []},
            max_adaptive_cycles=2,
        ),
        state_port=state,
    )

    assert result.outcome == "operator_action_required"
    assert result.final_state == "coverage_review"
    assert isinstance(result, OperatorActionOrchestratorResult)
    assert result.operator_action is not None
    assert result.operator_action["kind"] == "temporal_coverage_gap"
    assert orchestrator.executed == []
    assert smart_cli_disposition(result).exit_code == SMART_RESUMABLE_EXIT


class _RecordingCorpus:
    """Stand-in corpus service that records the chunk ids it receives."""

    def __init__(self) -> None:
        self.received: list[Any] | None = None
        self.received_run_id: UUID | None = None

    def select_run_passages(
        self,
        run_id: UUID,
        chunk_ids: list[Any],
        *,
        max_tokens: int = 3000,
        max_passages: int = 20,
    ) -> tuple[Any, list[dict[str, Any]]]:
        self.received_run_id = run_id
        self.received = list(chunk_ids)
        # A retrieval-only passage: no publication or update authority, so it
        # can never satisfy a freshness obligation and the gap path is taken.
        passage = [
            {
                "published_at": None,
                "updated_at": None,
                "retrieved_at": "2026-08-01T00:00:00+00:00",
            }
        ]
        return SimpleNamespace(), passage


class _AssetState:
    """Resume state port that returns one asset per persisted chunk id.

    Uses the repository row adapter, which owns chunk identifier validation.
    """

    def __init__(self, chunk_ids: list[Any]) -> None:
        self._chunk_ids = chunk_ids

    def assets(self, run_id: UUID) -> list[ExtractedAssetRecord]:
        return [
            ExtractedAssetRecord.from_repository_row(
                (
                    uuid4(),
                    uuid4(),
                    uuid4(),
                    "https://example.test/asset",
                    [chunk_id],
                    None,
                    None,
                )
            )
            for chunk_id in self._chunk_ids
        ]

    def temporal_coverage_gap(self, run_id: UUID) -> dict[str, Any] | None:
        return None

    def counts(self, run_id: UUID) -> ResumeCounts:
        return ResumeCounts(waves=0, attempts=0, assets=0)

    def authorized_queries(self, run_id: UUID) -> list[dict[str, Any]]:
        return []

    def pages_to_read(self, run_id: UUID) -> PagesToRead:
        return PagesToRead(requests=[], coverage_items={}, already_stored=1)

    def evidence_is_due(self, run_id: UUID) -> bool:
        return False

    def packet_revision(self, run_id: UUID) -> int:
        return 1


def test_temporal_gap_from_authority_normalizes_string_chunk_ids() -> None:
    run_id = uuid4()
    persisted = [str(uuid4()) for _ in range(3)]
    corpus = _RecordingCorpus()
    orchestrator: Any = SimpleNamespace(corpus_service=corpus)
    state_port = _AssetState(persisted)
    spec = {"freshness_requirements": [{"max_age_days": 5}]}

    gap = _temporal_gap_from_authority(
        orchestrator,
        state_port,
        run_id,
        spec,
        coverage_revision=1,
    )

    assert corpus.received_run_id == run_id
    received = corpus.received
    assert received is not None
    assert received == [UUID(value) for value in persisted]
    assert all(isinstance(value, UUID) for value in received)
    assert gap is not None
    assert gap["kind"] == "temporal_coverage_gap"


def test_temporal_gap_from_authority_accepts_uuid_chunk_ids() -> None:
    run_id = uuid4()
    native = [uuid4() for _ in range(2)]
    corpus = _RecordingCorpus()
    orchestrator: Any = SimpleNamespace(corpus_service=corpus)
    state_port = _AssetState(native)
    spec = {"freshness_requirements": [{"max_age_days": 5}]}

    gap = _temporal_gap_from_authority(
        orchestrator,
        state_port,
        run_id,
        spec,
        coverage_revision=1,
    )

    received = corpus.received
    assert received is not None
    assert received == native
    assert all(isinstance(value, UUID) for value in received)
    assert gap is not None


def test_malformed_persisted_chunk_id_fails_closed_before_classification() -> None:
    corpus = _RecordingCorpus()
    orchestrator: Any = SimpleNamespace(corpus_service=corpus)

    with pytest.raises(ValueError, match="chunk_id must be a UUID"):
        _temporal_gap_from_authority(
            orchestrator,
            _AssetState(["not-a-uuid", str(uuid4())]),
            uuid4(),
            {"freshness_requirements": [{"max_age_days": 5}]},
            coverage_revision=1,
        )

    assert corpus.received is None


class _State_typed_resume_dispatch:
    def __init__(self, *, waves: int, evidence_due: bool = False) -> None:
        self.waves = waves
        self.evidence_due = evidence_due
        self.chunk_id = uuid4()

    def counts(self, run_id: UUID) -> ResumeCounts:
        return ResumeCounts(waves=self.waves, attempts=1, assets=1)

    def authorized_queries(self, run_id: UUID) -> list[dict[str, Any]]:
        return []

    def pages_to_read(self, run_id: UUID) -> PagesToRead:
        return PagesToRead(requests=[], coverage_items={}, already_stored=1)

    def evidence_is_due(self, run_id: UUID) -> bool:
        return self.evidence_due

    def assets(self, run_id: UUID) -> list[ExtractedAssetRecord]:
        return [
            ExtractedAssetRecord.retained(
                candidate_id=uuid4(),
                snapshot_id=uuid4(),
                requested_url="https://example.test/resume-fixture",
                chunk_ids=[self.chunk_id],
            )
        ]

    def packet_revision(self, run_id: UUID) -> int:
        return 1

    def temporal_coverage_gap(self, run_id: UUID) -> None:
        return None


class _Orchestrator:
    def __init__(self, evidence_outcome: str) -> None:
        self.evidence_outcome = evidence_outcome
        self.state = "indexing"
        self.revision = 5
        self.executed: list[str] = []
        self.orchestrator_config = SimpleNamespace(
            max_adaptive_cycles=2,
            execution_mode="autonomous_local",
        )

    def _refresh(self, run_id: UUID) -> tuple[str, int]:
        return self.state, self.revision

    def _execute_stage(self, stage_name: str, *_args: Any) -> StageResult:
        self.executed.append(stage_name)
        if stage_name == "indexing":
            self.state = "coverage_review"
            self.revision += 1
            return StageResult.ok("indexing", "indexed")
        if stage_name == "evidence_preparation":
            if self.evidence_outcome == "typed":
                raise TemporalCoverageUnsatisfied(
                    TemporalCoverageDiagnostics(
                        basis="freshness",
                        examined_passages=1,
                        qualifying_passages=0,
                        missing_freshness_authority=1,
                        retrieval_only_passages=1,
                    )
                )
            return StageResult.failed(
                "evidence_preparation",
                "semantic claim extraction failed: malformed structured output",
            )
        raise AssertionError(f"unexpected stage: {stage_name}")

    def _checkpoint(self, *_args: Any) -> None:
        return None

    def _failed_result(self, run_id: UUID, error: str) -> OrchestratorResult:
        return OrchestratorResult(
            run_id=run_id,
            final_state="failed",
            outcome="failed",
            error=error,
        )


def _command(run_id: UUID) -> RunResearchCommand:
    return RunResearchCommand(
        run_id=run_id,
        spec={
            "objective": "latest evidence",
            "time_window": {"start": None, "end": None},
            "freshness_requirements": [{"max_age_days": 5}],
        },
        search_plan={"queries": []},
        max_adaptive_cycles=2,
    )


def test_typed_temporal_exception_dispatches_recoverable_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = uuid4()
    state = _State_typed_resume_dispatch(waves=2, evidence_due=True)
    orchestrator: Any = _Orchestrator("typed")
    persisted: list[dict[str, Any]] = []
    monkeypatch.setattr(
        resume_module,
        "coverage_context",
        lambda *_args: {"coverage_revision": 3},
    )
    monkeypatch.setattr(
        resume_module,
        "_persist_coverage_gap",
        lambda _orchestrator, _run_id, _revision, gap: persisted.append(gap),
    )

    result = run_resume(orchestrator, _command(run_id), state_port=state)

    assert result.outcome == "operator_action_required"
    assert isinstance(result, OperatorActionOrchestratorResult)
    assert result.operator_action is not None
    assert result.operator_action["kind"] == "temporal_coverage_gap"
    assert result.operator_action["diagnostics"]["missing_freshness_authority"] == 1
    assert result.operator_action["automatic_scope_relaxation"] is False
    assert len(persisted) == 1
    assert orchestrator.executed == ["indexing", "evidence_preparation"]


def test_budget_exhaustion_persists_missing_exact_source_gap_before_partial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = uuid4()
    state = _State_typed_resume_dispatch(waves=2)
    orchestrator: Any = _Orchestrator("generic")
    orchestrator.state = "coverage_review"
    persisted: list[dict[str, Any]] = []
    requirement_id = uuid4()
    monkeypatch.setattr(
        resume_module,
        "coverage_context",
        lambda *_args: {"coverage_revision": 3},
    )
    monkeypatch.setattr(
        resume_module,
        "_persist_coverage_gap",
        lambda _orchestrator, _run_id, _revision, gap: persisted.append(gap),
    )
    command = RunResearchCommand(
        run_id=run_id,
        spec={
            "objective": "required exact source",
            "time_window": {"start": None, "end": None},
            "freshness_requirements": [],
            "exact_source_requirements": [
                {
                    "requirement_id": str(requirement_id),
                    "canonical_url": "https://example.com/required",
                }
            ],
        },
        search_plan={"queries": []},
        max_adaptive_cycles=2,
    )

    result = run_resume(orchestrator, command, state_port=state)

    assert result.outcome == "operator_action_required"
    assert isinstance(result, OperatorActionOrchestratorResult)
    assert result.operator_action is not None
    assert result.operator_action["kind"] == "exact_source_coverage_gap"
    assert result.operator_action["automatic_scope_relaxation"] is False
    assert result.operator_action["requirements"] == [
        {
            "requirement_id": str(requirement_id),
            "canonical_url": "https://example.com/required",
            "candidate_ids": [],
            "acquired": False,
            "selected": False,
            "satisfied": False,
            "passage_ids": [],
            "reason": "required_exact_source_not_acquired",
        }
    ]
    assert persisted == [result.operator_action]
    assert orchestrator.executed == []


def test_generic_evidence_error_is_never_reclassified_as_temporal_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = uuid4()
    state = _State_typed_resume_dispatch(waves=2, evidence_due=True)
    orchestrator: Any = _Orchestrator("generic")
    monkeypatch.setattr(
        resume_module,
        "coverage_context",
        lambda *_args: {"coverage_revision": 3},
    )
    monkeypatch.setattr(
        resume_module,
        "_temporal_gap_from_authority",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("generic evidence errors must not be reclassified")
        ),
    )

    result = run_resume(orchestrator, _command(run_id), state_port=state)

    assert result.outcome == "failed"
    assert (
        result.error == "semantic claim extraction failed: malformed structured output"
    )
    assert orchestrator.executed == ["indexing", "evidence_preparation"]


class _Corpus:
    def __init__(self, passages):
        self.passages = passages

    def load_run_passages(self, *_args):
        return self.passages

    def select_run_passages(self, *_args, **_kwargs):
        return (
            SimpleNamespace(mechanical_status=MechanicalStatus.SUCCEEDED),
            self.passages,
        )


def _service(passages):
    return EvidencePreparationService(
        corpus_service=cast(CorpusService, _Corpus(passages)),
        evidence_service=object(),
        coverage_service=cast(CoverageService, object()),
        semantic_service=cast(SemanticCallService, object()),
        config=SimpleNamespace(),
    )


def test_temporal_insufficiency_is_distinct_from_generic_evidence_failure() -> None:
    assert not issubclass(TemporalCoverageUnsatisfied, EvidencePreparationError)


def test_evidence_boundary_raises_typed_gap_with_bounded_diagnostics() -> None:
    run_id = uuid4()
    chunk_id = uuid4()
    candidate_id = uuid4()
    service = _service(
        [
            {
                "chunk_id": chunk_id,
                "published_at": None,
                "updated_at": None,
                "retrieved_at": "2026-08-23T00:00:00Z",
            }
        ]
    )

    with pytest.raises(TemporalCoverageUnsatisfied) as caught:
        service.prepare(
            run_id=run_id,
            run_revision=4,
            spec={
                "time_window": {"start": None, "end": None},
                "freshness_requirements": [{"max_age_days": 5}],
            },
            research_spec_id=uuid4(),
            coverage_revision=3,
            extracted_assets=[
                ExtractedAssetRecord.retained(
                    candidate_id=candidate_id,
                    snapshot_id=uuid4(),
                    requested_url="https://example.test/temporal-fixture",
                    chunk_ids=[chunk_id],
                )
            ],
            coverage_items=[],
        )

    diagnostics = caught.value.diagnostics
    assert diagnostics.basis == "freshness"
    assert diagnostics.examined_passages == 1
    assert diagnostics.qualifying_passages == 0
    assert diagnostics.missing_freshness_authority == 1
    assert diagnostics.retrieval_only_passages == 1
    gap = caught.value.to_gap(coverage_revision=3)
    assert gap["kind"] == "temporal_coverage_gap"
    assert gap["automatic_scope_relaxation"] is False
    assert gap["coverage_revision"] == 3


def test_generic_evidence_failure_remains_generic_when_no_temporal_gap_exists() -> None:
    run_id = uuid4()
    chunk_id = uuid4()
    candidate_id = uuid4()
    service = _service(
        [
            {
                "chunk_id": chunk_id,
                "published_at": None,
                "updated_at": None,
                "retrieved_at": "2026-08-23T00:00:00Z",
            }
        ]
    )

    with pytest.raises(EvidencePreparationError, match="no question or claim"):
        service.prepare(
            run_id=run_id,
            run_revision=4,
            spec={
                "time_window": {"start": None, "end": None},
                "freshness_requirements": [],
            },
            research_spec_id=uuid4(),
            coverage_revision=3,
            extracted_assets=[
                ExtractedAssetRecord.retained(
                    candidate_id=candidate_id,
                    snapshot_id=uuid4(),
                    requested_url="https://example.test/temporal-fixture",
                    chunk_ids=[chunk_id],
                )
            ],
            coverage_items=[],
        )


class _GapRaisingPreparation:
    """Evidence preparation that raises only the typed temporal condition."""

    def prepare(self, **_kwargs: object) -> None:
        raise TemporalCoverageUnsatisfied(
            TemporalCoverageDiagnostics(
                basis="freshness",
                examined_passages=3,
                qualifying_passages=0,
                missing_freshness_authority=3,
            )
        )


class _GenericFailurePreparation:
    """Evidence preparation that fails for a non-temporal reason."""

    def prepare(self, **_kwargs: object) -> None:
        raise EvidencePreparationError("no question or claim")


def _service_curated_temporal_boundary(
    preparation: object,
) -> tuple[CuratedSynthesisService, SimpleNamespace]:
    status = SimpleNamespace(
        state="coverage_review",
        id=uuid4(),
        lifecycle_revision=3,
        execution_mode="operator_led",
    )
    service = CuratedSynthesisService(
        config=SimpleNamespace(generative_model="", database_url=""),
        run_service=SimpleNamespace(uow_factory=lambda: None),
        promotion_service=SimpleNamespace(
            get_active_seal=lambda run_id: SimpleNamespace(
                members={"asset-1"}, membership_sha256="sha256:x"
            )
        ),
        evidence_preparation_service=preparation,
        synthesis_service=SimpleNamespace(),
        coverage_service=cast(
            CompleteCoverageService,
            SimpleNamespace(get_current_revision=lambda run_id: 1),
        ),
    )
    service._status = lambda external_run_id: status  # type: ignore[method-assign]
    service._preflight_semantic = lambda status: {"ready": True}  # type: ignore[method-assign]
    service._research_spec = lambda run_id: {"payload": {}}  # type: ignore[method-assign]
    service._database_research_spec_id = lambda spec_record: uuid4()  # type: ignore[method-assign]
    service._coverage_items = lambda run_id, spec, execution_mode: []  # type: ignore[method-assign]
    service._sealed_assets = lambda run_id, seal: []  # type: ignore[method-assign]
    service._ensure_synthesizing = lambda external_run_id, status: status  # type: ignore[method-assign]
    service._current_packet = lambda run_id, **kwargs: (None, "prepared")  # type: ignore[method-assign]
    return service, status


def test_curated_synthesis_converts_typed_temporal_gap_to_controlled_error() -> None:
    service, _status = _service_curated_temporal_boundary(_GapRaisingPreparation())
    with pytest.raises(
        CuratedSynthesisError, match="temporal evidence coverage unsatisfied"
    ) as excinfo:
        service.synthesize("fr_curated_temporal")
    assert isinstance(excinfo.value.__cause__, TemporalCoverageUnsatisfied)


def test_generic_evidence_failure_remains_generic_in_curated_boundary() -> None:
    service, _status = _service_curated_temporal_boundary(_GenericFailurePreparation())
    with pytest.raises(
        CuratedSynthesisError, match="authoritative evidence preparation failed"
    ) as excinfo:
        service.synthesize("fr_curated_temporal")
    assert isinstance(excinfo.value.__cause__, EvidencePreparationError)
    assert not isinstance(excinfo.value.__cause__, TemporalCoverageUnsatisfied)


RUN_ID = "fr_" + "b" * 32


ACTION_ID = "oa_" + "c" * 32


class _Actions:
    def __init__(self) -> None:
        self.budget_context: Any = None
        self.scope_payload: dict[str, Any] | None = None

    def ensure_budget_action(self, _status: Any, context: Any) -> Any:
        self.budget_context = context
        return SimpleNamespace(kind="candidate_budget_override", action_id=ACTION_ID)

    def ensure_coverage_gap_action(self, _status: Any, payload: dict[str, Any]) -> Any:
        self.scope_payload = dict(payload)
        return SimpleNamespace(kind="scope_change", action_id=ACTION_ID)


def _controller() -> tuple[Any, _Actions]:
    controller: Any = ResearchWorkflowController.__new__(ResearchWorkflowController)
    status = SimpleNamespace(
        id=uuid4(),
        external_id=RUN_ID,
        state="coverage_review",
        lifecycle_revision=7,
        error=None,
    )
    controller.run_service = SimpleNamespace(status=lambda **_kwargs: status)
    actions = _Actions()
    controller.operator_actions = actions
    return controller, actions


def test_temporal_gap_becomes_one_durable_public_operator_action() -> None:
    controller, actions = _controller()
    internal_gap = {
        "kind": "temporal_coverage_gap",
        "automatic_scope_relaxation": False,
        "required_resolution": "acquire qualifying authority or fork scope",
        "coverage_revision": 4,
    }
    result = SimpleNamespace(
        outcome="operator_action_required",
        operator_action=internal_gap,
        error=None,
    )

    directive = controller._response_from_orchestrator(RUN_ID, result)

    assert directive.disposition == DISPOSITION_OPERATOR
    assert directive.action_id == ACTION_ID
    assert actions.scope_payload == internal_gap
    public = directive.to_dict()
    assert "coverage_revision" not in public
    assert "required_resolution" not in public


def test_budget_gap_hides_generated_check_parameters_behind_action_id() -> None:
    controller, actions = _controller()
    check_id = uuid4()
    internal_action = {
        "kind": "candidate_budget_override_required",
        "run_id": str(controller.run_service.status().id),
        "lifecycle_revision": 7,
        "check_id": str(check_id),
        "scope": {"subject_ids": [str(uuid4())]},
        "scope_fingerprint": "a" * 64,
        "violated_limits": ["max_generic_page_share"],
    }
    result = SimpleNamespace(
        outcome="operator_action_required",
        operator_action=internal_action,
        error=None,
    )

    directive = controller._response_from_orchestrator(RUN_ID, result)

    assert directive.disposition == DISPOSITION_OPERATOR
    assert directive.action_id == ACTION_ID
    assert actions.budget_context.check_id == check_id
    public = directive.to_dict()
    for internal in ("check_id", "scope_fingerprint", "violated_limits"):
        assert internal not in public


def test_unknown_internal_operator_action_fails_closed() -> None:
    controller, _actions = _controller()
    result = SimpleNamespace(
        outcome="operator_action_required",
        operator_action={"kind": "future_operator_gate"},
        error=None,
    )
    with pytest.raises(
        ControllerBlockedError, match="unsupported orchestrator operator action"
    ):
        controller._response_from_orchestrator(RUN_ID, result)
