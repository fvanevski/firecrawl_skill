"""Issue #307 resume semantics for recoverable temporal coverage."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest

from firecrawl_skill.research_store.orchestration import resume as resume_module
from firecrawl_skill.research_store.orchestration.commands import RunResearchCommand
from firecrawl_skill.research_store.orchestration.ports import ResumeCounts
from firecrawl_skill.research_store.orchestration.resume import (
    _temporal_gap_from_authority,
    run_resume,
)
from firecrawl_skill.research_store.orchestrator import OrchestratorResult
from firecrawl_skill.research_store.read_models import ExtractedAssetRecord
from firecrawl_skill.research_store.smart_result import (
    SMART_RESUMABLE_EXIT,
    OperatorActionOrchestratorResult,
    smart_cli_disposition,
)


class _State:
    def __init__(self, gap: dict[str, Any] | None, waves: int = 2) -> None:
        self.gap = gap
        self.waves = waves

    def counts(self, run_id: UUID) -> ResumeCounts:
        return ResumeCounts(waves=self.waves, attempts=2, assets=1)

    def authorized_queries(self, run_id: UUID) -> list[dict[str, Any]]:
        return []

    def completed_candidates(self, run_id: UUID) -> set[str]:
        return set()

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

    def completed_candidates(self, run_id: UUID) -> set[str]:
        return set()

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
