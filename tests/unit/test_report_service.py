"""Tests for the bounded autonomous-local synthesis service (issue #63)."""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any, cast
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

import pytest

from firecrawl_skill.research_store.domain import (
    SynthesisAttemptClaimConflict,
    SynthesisStageName,
    SynthesisStageRecord,
)
from firecrawl_skill.research_store.reporting.construction import (
    CommercialFallbackError,
    LocalSynthesisService,
    ReportServiceError,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

_VALID_PACKET = {
    "schema_version": "evidence-packet-v1",
    "run_id": "00000000-0000-0000-0000-000000000401",
    "research_spec_id": "00000000-0000-0000-0000-000000000100",
    "coverage_revision": 2,
    "claims": [
        {
            "claim_id": "00000000-0000-0000-0000-000000000102",
            "statement": "The documented behavior is reproducible.",
            "semantic_status": "qualified",
            "uncertainty": "Only one source has been acquired.",
        }
    ],
    "passages": [
        {
            "passage_id": "00000000-0000-0000-0000-000000000601",
            "candidate_id": "00000000-0000-0000-0000-000000000301",
            "snapshot_id": "00000000-0000-0000-0000-000000000602",
            "chunk_id": "00000000-0000-0000-0000-000000000603",
            "text": "The fixture passage records the documented behavior.",
            "source_url": "https://fixture.invalid/docs",
        }
    ],
    "omitted_passages": [],
    "claim_evidence_bindings": [
        {
            "binding_id": "00000000-0000-0000-0000-000000000604",
            "claim_id": "00000000-0000-0000-0000-000000000102",
            "passage_ids": ["00000000-0000-0000-0000-000000000601"],
            "relationship": "qualifies",
            "confidence": 0.7,
            "uncertainty": "Independent replication is missing.",
        }
    ],
    "corroborating_groups": [],
    "contradicting_groups": [],
    "qualifying_groups": [],
    "near_duplicate_groups": [],
    "source_diversity_summary": {"independent_source_count": 1},
    "freshness_summary": {"status": "satisfied"},
    "limitations": ["Independent corroboration remains missing."],
    "unresolved_items": [],
    "independence_assessments": [],
    "retrieval_provenance": [],
}


def _make_mock_uow():
    """Build a mock UOW exposing the canonical named repository roles.

    Returns:
        (mock_uow_factory, mock_uow, records_dict, packet_store)
    """
    mock_uow = MagicMock()
    mock_uow.runs.get_run_status.return_value = {
        "lifecycle_revision": 1,
        "execution_mode": "autonomous_local",
        "state": "synthesizing",
    }

    # Store records in a dict keyed by (run_id, stage_name).
    _records: dict[tuple[str, str], dict] = {}

    def _get_stage(run_id, stage_name):
        key = (str(run_id), stage_name)
        if key not in _records:
            raise KeyError(key)
        return _records[key]

    def _insert_stage(record):
        key = (str(record["run_id"]), record["stage_name"])
        _records[key] = record

    def _update_stage(record):
        key = (str(record["run_id"]), record["stage_name"])
        _records[key] = record

    def _get_stages(run_id):
        return [v for k, v in _records.items() if k[0] == str(run_id)]

    def _rebind_stage(run_id, stage_name, *, expected_revision, new_revision):
        record = _get_stage(run_id, stage_name)
        if record["evidence_packet_revision"] != expected_revision:
            raise ValueError("synthesis stage packet authority changed before rebind")
        if record["stage_status"] not in {"pending", "failed", "completed"}:
            raise ValueError("synthesis stage packet authority changed before rebind")
        record = dict(record)
        record.update(
            {
                "evidence_packet_revision": new_revision,
                "stage_status": "pending",
                "semantic_call_id": None,
                "semantic_artifact_id": None,
                "artifact": None,
                "error": None,
                "attempts": 1,
            }
        )
        _update_stage(record)
        return new_revision

    def _restart_pipeline(run_id, *, expected_revision, new_revision):
        records = _get_stages(run_id)
        required = {"outline", "binding", "draft", "citation_pass", "validation"}
        if {str(record["stage_name"]) for record in records} != required:
            raise ValueError("synthesis pipeline authority is incomplete")
        if any(
            int(record["evidence_packet_revision"]) != expected_revision
            for record in records
        ):
            raise ValueError(
                "synthesis pipeline packet authority changed before restart"
            )
        if any(record["stage_status"] == "running" for record in records):
            raise SynthesisAttemptClaimConflict(
                "synthesis stage attempt is already running"
            )
        for record in records:
            updated = dict(record)
            updated.update(
                {
                    "evidence_packet_revision": new_revision,
                    "stage_status": "pending",
                    "semantic_call_id": None,
                    "semantic_artifact_id": None,
                    "artifact": None,
                    "error": None,
                    "attempts": 1,
                }
            )
            _update_stage(updated)
        return len(records)

    def _close_attempt(run_id, stage_name, *, expected_attempt, error):
        record = _get_stage(run_id, stage_name)
        if record["attempts"] != expected_attempt:
            return None
        if record["stage_status"] == "completed":
            return None
        _update_stage(
            {
                **record,
                "stage_status": "failed",
                "error": error,
                "attempts": expected_attempt + 1,
            }
        )
        return expected_attempt + 1

    mock_uow.synthesis_stages.close_attempt = _close_attempt
    mock_uow.synthesis_stages.get_synthesis_stage = _get_stage
    mock_uow.synthesis_stages.insert_synthesis_stage = _insert_stage
    mock_uow.synthesis_stages.update_synthesis_stage = _update_stage
    mock_uow.synthesis_stages.get_synthesis_stages = _get_stages
    mock_uow.synthesis_stages.restart_synthesis_pipeline_packet_revision = (
        _restart_pipeline
    )
    mock_uow.synthesis_stages.rebind_synthesis_stage_packet_revision = _rebind_stage

    # Evidence packet repository for the validation stage.
    _packet_store: dict[str, int] = {}

    def _get_evidence_packet(run_id, packet_revision=None):
        key = str(run_id)
        if key not in _packet_store:
            return None
        # Return a simple object-like mock with packet_revision attr.
        result = MagicMock()
        result.packet_revision = _packet_store[key]
        return result

    mock_uow.evidence_packets.get_evidence_packet = _get_evidence_packet

    mock_ctx = MagicMock()
    mock_ctx.__enter__ = MagicMock(return_value=mock_uow)
    mock_ctx.__exit__ = MagicMock(return_value=False)
    mock_uow_factory = MagicMock(return_value=mock_ctx)

    return mock_uow_factory, mock_uow, _records, _packet_store


def _make_service(
    mock_packet: dict | None = None,
    run_state: str = "synthesizing",
) -> tuple[LocalSynthesisService, MagicMock, MagicMock, MagicMock]:
    """Build a LocalSynthesisService with mocked dependencies."""
    packet = mock_packet or deepcopy(_VALID_PACKET)

    mock_evidence = MagicMock()
    mock_evidence.export_packet.return_value = packet

    # Call _make_mock_uow ONCE so the factory and mock_uow share the same
    # _records dict used by the closure-based repository methods.
    mock_uow_factory, mock_uow, _records, _packet_store = _make_mock_uow()

    # Pre-populate the packet store so the validation stage can find the
    # current packet revision.
    run_id_str = str(packet.get("run_id", "00000000-0000-0000-0000-000000000401"))
    _packet_store[run_id_str] = cast(int, packet.get("coverage_revision", 1))

    mock_semantic = MagicMock()
    mock_semantic.uow_factory = mock_uow_factory

    mock_config = MagicMock()
    mock_config.embedding_model = "test-model"
    mock_config.generative_model = "test-model"
    mock_config.database_url = "postgresql://localhost/test"
    mock_config.qdrant_url = "http://localhost:6333"
    mock_config.qdrant_api_key = ""
    mock_config.qdrant_collection = "test"
    mock_config.qdrant_alias = "test"
    mock_config.valkey_url = "redis://localhost:6379/0"
    mock_config.blob_root = MagicMock()
    mock_config.embedding_model = "test-model"
    mock_config.embedding_url = ""
    mock_config.embedding_api_key = ""
    mock_config.embedding_revision = "main"
    mock_config.embedding_dimension = 1024
    mock_config.reranker_url = ""
    mock_config.reranker_model = "rerank"
    mock_config.reranker_api_key = ""
    mock_config.reranker_candidate_limit = 40
    mock_config.chunker_name = "hierarchical"
    mock_config.chunker_version = "structural-v1"
    mock_config.chunker_max_tokens = 1000
    mock_config.tokenizer_name = "cl100k_base"
    mock_config.parser_version = "markdown-v1"
    mock_config.normalization_version = "cleanup-v1"
    mock_config.parser_registry_version = "canonical-v1"
    mock_config.max_index_attempts = 5
    mock_config.job_lease_seconds = 300
    mock_config.worker_poll_seconds = 5

    service = LocalSynthesisService(
        semantic_service=mock_semantic,
        evidence_service=mock_evidence,
        config=mock_config,
    )
    return service, mock_evidence, mock_semantic, mock_uow


# ---------------------------------------------------------------------------
# Schema loading tests
# ---------------------------------------------------------------------------


def test_load_schemas_finds_files():
    """Service should load all synthesis schemas from disk."""
    service, _, _, _ = _make_service()
    assert "synthesis-outline-v1.json" in service._schemas
    assert "synthesis-draft-v1.json" in service._schemas
    assert "synthesis-citation-pass-v1.json" in service._schemas
    assert "claim-binding-v1.json" in service._schemas


def test_get_schema_returns_copy():
    """_get_schema should return a copy so mutations don't affect stored schemas."""
    service, _, _, _ = _make_service()
    schema1 = service._get_schema("outline")
    schema2 = service._get_schema("outline")
    schema1["properties"]["test"] = "injected"
    assert "test" not in schema2["properties"]


# ---------------------------------------------------------------------------
# EvidencePacket validation tests
# ---------------------------------------------------------------------------


def test_validate_packet_none_raises():
    service, _, _, _ = _make_service()
    with pytest.raises(ReportServiceError, match="EvidencePacket is None"):
        service._validate_packet(cast(dict[str, Any], None))


def test_validate_packet_wrong_version_raises():
    service, _, _, _ = _make_service()
    bad_packet = dict(_VALID_PACKET)
    bad_packet["schema_version"] = "evidence-packet-v0"
    with pytest.raises(ReportServiceError, match="unsupported EvidencePacket version"):
        service._validate_packet(bad_packet)


def test_validate_packet_no_claims_raises():
    service, _, _, _ = _make_service()
    bad_packet = dict(_VALID_PACKET)
    bad_packet["claims"] = []
    with pytest.raises(ReportServiceError, match="no claims"):
        service._validate_packet(bad_packet)


def test_validate_packet_no_passages_raises():
    service, _, _, _ = _make_service()
    bad_packet = dict(_VALID_PACKET)
    bad_packet["passages"] = []
    with pytest.raises(ReportServiceError, match="no passages"):
        service._validate_packet(bad_packet)


def test_validate_packet_valid():
    """Valid packet should not raise."""
    service, _, _, _ = _make_service()
    service._validate_packet(_VALID_PACKET)  # no exception


# ---------------------------------------------------------------------------
# Commercial fallback tests
# ---------------------------------------------------------------------------


def test_enforce_local_only_allows_local():
    service, _, _, _ = _make_service()
    service._enforce_local_only("local")  # no exception


def test_enforce_local_only_rejects_openai():
    service, _, _, _ = _make_service()
    with pytest.raises(CommercialFallbackError, match="commercial provider 'openai'"):
        service._enforce_local_only("openai")


def test_enforce_local_only_rejects_gemini():
    service, _, _, _ = _make_service()
    with pytest.raises(CommercialFallbackError, match="commercial provider 'gemini'"):
        service._enforce_local_only("gemini")


# ---------------------------------------------------------------------------
# Domain model tests
# ---------------------------------------------------------------------------


def test_synthesis_stage_name_order():
    assert SynthesisStageName.OUTLINE.order == 1
    assert SynthesisStageName.BINDING.order == 2
    assert SynthesisStageName.DRAFT.order == 3
    assert SynthesisStageName.CITATION_PASS.order == 4
    assert SynthesisStageName.VALIDATION.order == 5


def test_synthesis_stage_name_schema_file():
    assert SynthesisStageName.OUTLINE.schema_file == "synthesis-outline-v1.json"
    assert SynthesisStageName.BINDING.schema_file == "claim-binding-v1.json"
    assert SynthesisStageName.DRAFT.schema_file == "synthesis-draft-v1.json"
    assert (
        SynthesisStageName.CITATION_PASS.schema_file
        == "synthesis-citation-pass-v1.json"
    )
    # VALIDATION has no schema file — it does not call an LLM.
    assert SynthesisStageName.VALIDATION.schema_file == ""


def test_synthesis_stage_record_validation():
    """Invalid stage_name should raise ValueError."""
    with pytest.raises(ValueError, match="invalid stage_name"):
        SynthesisStageRecord(
            id=uuid4(),
            run_id=uuid4(),
            stage_name="invalid_stage",
            stage_status="completed",
            semantic_call_id=None,
            semantic_artifact_id=None,
            evidence_packet_revision=1,
            model_name="test",
            prompt_version="v1",
            schema_version=1,
            artifact=None,
            error=None,
            attempts=1,
            created_at=MagicMock(),
            updated_at=MagicMock(),
        )


def test_synthesis_stage_record_invalid_status():
    with pytest.raises(ValueError, match="invalid stage_status"):
        SynthesisStageRecord(
            id=uuid4(),
            run_id=uuid4(),
            stage_name="outline",
            stage_status="invalid_status",
            semantic_call_id=None,
            semantic_artifact_id=None,
            evidence_packet_revision=1,
            model_name="test",
            prompt_version="v1",
            schema_version=1,
            artifact=None,
            error=None,
            attempts=1,
            created_at=MagicMock(),
            updated_at=MagicMock(),
        )


def test_synthesis_stage_record_invalid_revision():
    with pytest.raises(ValueError, match="evidence_packet_revision must be >= 1"):
        SynthesisStageRecord(
            id=uuid4(),
            run_id=uuid4(),
            stage_name="outline",
            stage_status="completed",
            semantic_call_id=None,
            semantic_artifact_id=None,
            evidence_packet_revision=0,
            model_name="test",
            prompt_version="v1",
            schema_version=1,
            artifact=None,
            error=None,
            attempts=1,
            created_at=MagicMock(),
            updated_at=MagicMock(),
        )


# ---------------------------------------------------------------------------
# Pipeline tests (mocked LLM calls)
# ---------------------------------------------------------------------------


def test_run_synthesis_no_model_raises():
    """If no model is provided and execution mode is not deterministic_debug,
    run_synthesis should raise."""
    service, _mock_evidence, _mock_semantic, _mock_uow = _make_service()
    # Default mock_uow returns autonomous_local execution_mode.
    with pytest.raises(ReportServiceError, match="no model configured"):
        service.run_synthesis(
            run_id=UUID(_VALID_PACKET["run_id"]),
            packet_revision=1,
        )


def test_run_synthesis_deterministic_debug_ignores_model_name():
    """Deterministic-debug runs must truthfully record empty model identity
    regardless of any model_name argument — no production LLM produced the
    fixture."""
    service, _, _, mock_uow = _make_service()
    run_id = UUID(_VALID_PACKET["run_id"])

    # Override the mock UOW to report deterministic_debug mode.
    mock_uow.runs.get_run_status.return_value = {
        "lifecycle_revision": 1,
        "execution_mode": "deterministic_debug",
        "state": "synthesizing",
    }

    # Pre-populate all stages as completed so the pipeline short-circuits.
    for stage_name in SynthesisStageName:
        mock_uow.synthesis_stages.update_synthesis_stage(
            {
                "id": str(uuid4()),
                "run_id": str(run_id),
                "stage_name": stage_name.value,
                "stage_status": "completed",
                "semantic_call_id": None,
                "semantic_artifact_id": None,
                "evidence_packet_revision": 1,
                "model_name": "",
                "prompt_version": "v1",
                "schema_version": 1,
                "artifact": {},
                "error": None,
                "attempts": 1,
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
            }
        )

    # Even passing a non-empty model_name must be ignored.
    summary = service.run_synthesis(
        run_id=run_id,
        packet_revision=1,
        model_name="should-be-ignored",
    )

    assert summary["overall_status"] == "completed"
    for stage_key in SynthesisStageName:
        assert summary["stages"][stage_key]["status"] == "skipped"


def test_run_synthesis_skips_completed_stages():
    """Completed stages on the active packet should be skipped on resume."""
    service, _mock_evidence, _mock_semantic, mock_uow = _make_service()
    run_id = UUID(_VALID_PACKET["run_id"])

    # Pre-populate all stages as completed under the active packet authority.
    for stage_name in SynthesisStageName:
        record = {
            "id": str(uuid4()),
            "run_id": str(run_id),
            "stage_name": stage_name.value,
            "stage_status": "completed",
            "semantic_call_id": None,
            "semantic_artifact_id": None,
            "evidence_packet_revision": 2,
            "model_name": "test-model",
            "prompt_version": "v1",
            "schema_version": 1,
            "artifact": {"status": "completed"},
            "error": None,
            "attempts": 1,
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        }
        mock_uow.synthesis_stages.update_synthesis_stage(record)

    # Mock call_structured to return a valid outline.
    mock_result = MagicMock()
    mock_result.error = None
    mock_result.value = {
        "schema_version": "synthesis-outline-v1",
        "run_id": str(run_id),
        "evidence_packet_revision": 2,
        "outline_sections": [],
        "unsupported_claims": [],
    }
    mock_result.semantic_call_id = str(uuid4())
    mock_result.artifact_ids = [str(uuid4())]

    with patch(
        "firecrawl_skill.model_gateway.call_structured", return_value=mock_result
    ):
        summary = service.run_synthesis(
            run_id=run_id,
            packet_revision=2,
            model_name="test-model",
        )

    # All stages should be skipped.
    stages = summary["stages"]
    for stage_key in ("outline", "binding", "draft", "citation_pass"):
        assert stages[stage_key]["status"] == "skipped"
    assert summary["overall_status"] == "completed"


def test_run_synthesis_outline_failure_marks_remaining():
    """If outline fails, remaining stages should be marked failed."""
    service, _mock_evidence, _mock_semantic, _mock_uow = _make_service()

    mock_result = MagicMock()
    mock_result.error = "model timeout"
    mock_result.value = None
    mock_result.semantic_call_id = str(uuid4())
    mock_result.artifact_ids = []

    with patch(
        "firecrawl_skill.model_gateway.call_structured", return_value=mock_result
    ):
        summary = service.run_synthesis(
            run_id=UUID(_VALID_PACKET["run_id"]),
            packet_revision=1,
            model_name="test-model",
        )

    assert summary["overall_status"] == "failed"
    assert summary["stages"]["outline"]["status"] == "failed"
    # Remaining stages should be marked failed too.
    for stage_key in ("binding", "draft", "citation_pass"):
        assert summary["stages"][stage_key]["status"] == "failed"


def test_run_synthesis_resume_retries_failed():
    """Failed stages should be retried on resume."""
    service, _mock_evidence, _mock_semantic, mock_uow = _make_service()
    run_id = UUID(_VALID_PACKET["run_id"])

    # Pre-populate outline as failed and binding as completed on packet 2.
    record = {
        "id": str(uuid4()),
        "run_id": str(run_id),
        "stage_name": "outline",
        "stage_status": "failed",
        "semantic_call_id": None,
        "semantic_artifact_id": None,
        "evidence_packet_revision": 2,
        "model_name": "test-model",
        "prompt_version": "v1",
        "schema_version": 1,
        "artifact": None,
        "error": "model timeout",
        "attempts": 1,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
    }
    mock_uow.synthesis_stages.update_synthesis_stage(record)

    # Binding is completed on the same packet, so it remains reusable.
    binding_record = {
        "id": str(uuid4()),
        "run_id": str(run_id),
        "stage_name": "binding",
        "stage_status": "completed",
        "semantic_call_id": None,
        "semantic_artifact_id": None,
        "evidence_packet_revision": 2,
        "model_name": "test-model",
        "prompt_version": "v1",
        "schema_version": 1,
        "artifact": {"new_packet_revision": 2},
        "error": None,
        "attempts": 1,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
    }
    mock_uow.synthesis_stages.update_synthesis_stage(binding_record)

    # Build per-stage mock results so each stage gets a valid artifact.
    def _make_stage_result(stage_value):
        r = MagicMock()
        r.error = None
        r.value = stage_value
        r.semantic_call_id = str(uuid4())
        r.artifact_ids = [str(uuid4())]
        return r

    outline_result = _make_stage_result(
        {
            "schema_version": "synthesis-outline-v1",
            "run_id": str(run_id),
            "evidence_packet_revision": 2,
            "outline_sections": [],
            "unsupported_claims": [],
        }
    )
    draft_result = _make_stage_result(
        {
            "schema_version": "synthesis-draft-v1",
            "run_id": str(run_id),
            "evidence_packet_revision": 2,
            "report_sections": [],
            "unsupported_claims": [],
            "limitations": [],
        }
    )
    citation_result = _make_stage_result(
        {
            "schema_version": "synthesis-citation-pass-v1",
            "run_id": str(run_id),
            "evidence_packet_revision": 2,
            "draft_revision": 1,
            "pass_status": "passed",
            "validation_results": [],
            "invented_citations": [],
            "unsupported_claims": [],
            "entailment_mismatches": [],
        }
    )
    validation_result = _make_stage_result(
        {
            "validation_status": "valid",
            "is_complete": True,
            "stale_packet": False,
            "current_packet_revision": 2,
            "validation_errors_count": 0,
            "validation_warnings_count": 0,
            "claim_manifest": [],
            "report_hash": "d41d8cd98f00b204e9800998ecf8427e",
        }
    )

    with patch(
        "firecrawl_skill.model_gateway.call_structured",
        side_effect=[
            outline_result,
            draft_result,
            citation_result,
            validation_result,
        ],
    ):
        summary = service.run_synthesis(
            run_id=run_id,
            packet_revision=2,
            model_name="test-model",
        )

    # Outline should now be completed (retried).
    assert summary["stages"]["outline"]["status"] == "completed"
    assert summary["stages"]["binding"]["status"] == "skipped"
    assert summary["overall_status"] == "completed"


def test_get_stage_status_returns_records():
    """get_stage_status should return stage records."""
    service, _, _, _mock_uow = _make_service()
    run_id = UUID(_VALID_PACKET["run_id"])

    # Pre-populate one stage using the same mock UOW the service uses.
    record = {
        "id": str(uuid4()),
        "run_id": str(run_id),
        "stage_name": "outline",
        "stage_status": "completed",
        "semantic_call_id": None,
        "semantic_artifact_id": None,
        "evidence_packet_revision": 1,
        "model_name": "test-model",
        "prompt_version": "v1",
        "schema_version": 1,
        "artifact": {"status": "completed"},
        "error": None,
        "attempts": 1,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
    }
    # Use the service's UOW factory to ensure we're updating the right records dict.
    with service.semantic.uow_factory() as uow:
        uow.synthesis_stages.update_synthesis_stage(record)

    statuses = service.get_stage_status(
        uow_factory=service.semantic.uow_factory,
        run_id=run_id,
    )
    assert len(statuses) == 1
    assert statuses[0]["stage_name"] == "outline"
    assert statuses[0]["stage_status"] == "completed"


def test_get_stage_status_filtered():
    """get_stage_status with stage_name filter should return only that stage."""
    service, _, _, _ = _make_service()
    run_id = UUID(_VALID_PACKET["run_id"])

    statuses = service.get_stage_status(
        uow_factory=service.semantic.uow_factory,
        run_id=run_id,
        stage_name="outline",
    )
    assert len(statuses) == 0  # No outline stage pre-populated


# ---------------------------------------------------------------------------
# Orchestrator integration
# ---------------------------------------------------------------------------


def test_synthesis_stage_delegates_to_report_service():
    """SynthesisStage.execute should delegate to LocalSynthesisService."""
    from firecrawl_skill.research_store.orchestrator import SynthesisStage

    mock_run_service = MagicMock()
    mock_uow_factory, mock_uow, _records, _packet_store = _make_mock_uow()
    mock_run_service.uow_factory = mock_uow_factory
    mock_run_service.evidence_service = MagicMock()
    mock_run_service.evidence_service.export_packet.return_value = deepcopy(
        _VALID_PACKET
    )

    # Pre-populate the packet store so the validation stage can find it.
    run_id_str = str(_VALID_PACKET["run_id"])
    _packet_store[run_id_str] = _VALID_PACKET.get("coverage_revision", 1)

    mock_config = MagicMock()
    mock_config.embedding_model = "test-model"

    stage = SynthesisStage(run_service=mock_run_service, config=mock_config)

    # Pre-populate binding, draft, citation_pass on packet 2 so only outline runs.
    run_id = UUID(_VALID_PACKET["run_id"])
    for sname in ("binding", "draft", "citation_pass"):
        mock_uow.synthesis_stages.update_synthesis_stage(
            {
                "id": str(uuid4()),
                "run_id": str(run_id),
                "stage_name": sname,
                "stage_status": "completed",
                "semantic_call_id": None,
                "semantic_artifact_id": None,
                "evidence_packet_revision": 2,
                "model_name": "test-model",
                "prompt_version": "v1",
                "schema_version": 1,
                "artifact": None,
                "error": None,
                "attempts": 1,
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
            }
        )

    # Mock call_structured to succeed.
    mock_result = MagicMock()
    mock_result.error = None
    mock_result.value = {
        "schema_version": "synthesis-outline-v1",
        "run_id": str(run_id),
        "evidence_packet_revision": 2,
        "outline_sections": [],
        "unsupported_claims": [],
    }
    mock_result.semantic_call_id = str(uuid4())
    mock_result.artifact_ids = [str(uuid4())]

    with patch(
        "firecrawl_skill.model_gateway.call_structured", return_value=mock_result
    ):
        result = stage.execute(
            run_id=run_id,
            run_revision=1,
            coverage_revision=2,
            run_state="synthesizing",
            context={"evidence_packet_revision": 2},
        )

    # The orchestrator should have transitioned to "validating".
    assert result.stage == "synthesis"
    assert result.outcome.value == "continue"  # StageOutcome.CONTINUE


def test_synthesis_stage_handles_report_service_error():
    """SynthesisStage should handle ReportServiceError gracefully."""
    from firecrawl_skill.research_store.orchestrator import SynthesisStage

    mock_run_service = MagicMock()
    mock_run_service.uow_factory = _make_mock_uow()[0]
    mock_run_service.evidence_service = MagicMock()
    mock_run_service.evidence_service.export_packet.return_value = deepcopy(
        _VALID_PACKET
    )

    mock_config = MagicMock()
    mock_config.embedding_model = "test-model"
    mock_config.generative_model = "test-model"

    stage = SynthesisStage(run_service=mock_run_service, config=mock_config)

    # Mock call_structured to fail.
    mock_result = MagicMock()
    mock_result.error = "model timeout"
    mock_result.value = None
    mock_result.semantic_call_id = None
    mock_result.artifact_ids = []

    with patch(
        "firecrawl_skill.model_gateway.call_structured", return_value=mock_result
    ):
        result = stage.execute(
            run_id=UUID(_VALID_PACKET["run_id"]),
            run_revision=1,
            coverage_revision=2,
            run_state="synthesizing",
            context={"evidence_packet_revision": 2},
        )

    assert result.stage == "synthesis"
    # The orchestrator returns DEGRADED when synthesis partially fails.
    assert result.outcome.value == "degraded"


def test_synthesis_stage_wrong_state():
    """SynthesisStage should fail if run_state is not synthesizing."""
    from firecrawl_skill.research_store.orchestrator import SynthesisStage

    mock_run_service = MagicMock()
    mock_config = MagicMock()

    stage = SynthesisStage(run_service=mock_run_service, config=mock_config)
    result = stage.execute(
        run_id=UUID(_VALID_PACKET["run_id"]),
        run_revision=1,
        coverage_revision=2,
        run_state="acquiring",
        context={},
    )

    assert result.stage == "synthesis"
    assert result.error is not None
    assert "requires synthesizing state" in result.error


# ---------------------------------------------------------------------------
# Deterministic unit tests (no network)
# ---------------------------------------------------------------------------


def test_service_creation():
    """Service should be creatable with mocked dependencies."""
    service, _, _, _ = _make_service()
    assert service.config is not None
    assert service._schemas is not None


def test_run_synthesis_packet_not_found():
    """If export_packet returns None, synthesis should fail."""
    service, mock_evidence, _, _ = _make_service()
    mock_evidence.export_packet.return_value = None

    with pytest.raises(
        ReportServiceError,
        match=rf"EvidencePacket revision 1 not found for run {UUID(_VALID_PACKET['run_id'])}",
    ):
        service.run_synthesis(
            run_id=UUID(_VALID_PACKET["run_id"]),
            packet_revision=1,
            model_name="test-model",
        )


def test_binding_stage_uses_injected_service():
    """Binding stage should use an injected ClaimBindingService when provided."""
    mock_binding = MagicMock()
    mock_binding.evaluate_claims.return_value = 5

    service, _, _, mock_uow = _make_service()
    service._binding_service = mock_binding
    packet = deepcopy(_VALID_PACKET)
    packet["claim_evidence_bindings"] = []
    packet["claims"][0]["semantic_status"] = "unassessed"
    packet["_packet_revision"] = 1
    run_id = UUID(_VALID_PACKET["run_id"])

    with service.semantic.uow_factory() as uow:
        service._init_stages(uow, run_id, 1, "test-model", "synthesis-v1", 1)

    with patch.object(service, "_check_cache", return_value=None):
        result = service._run_binding_stage(
            uow_factory=service.semantic.uow_factory,
            run_id=run_id,
            packet=packet,
            model_name="test-model",
            prompt_version="synthesis-v1",
            allow_commercial_fallback=False,
        )

    mock_binding.evaluate_claims.assert_called_once_with(
        run_id=run_id,
        packet_revision=1,
        prompt_version="synthesis-v1",
        model_name="test-model",
        provider="local",
        idempotency_key=f"{run_id}-r1-binding",
        synthesis_attempt=1,
        synthesis_packet_revision=1,
    )
    assert result["status"] == "completed"
    assert result["evidence_packet_revision"] == 5
    record = mock_uow.synthesis_stages.get_synthesis_stage(run_id, "binding")
    assert record["stage_status"] == "completed"


def test_binding_packet_advance_restarts_pipeline_under_new_authority():
    service, mock_evidence, _, mock_uow = _make_service()
    run_id = UUID(_VALID_PACKET["run_id"])
    packet_v1 = deepcopy(_VALID_PACKET)
    packet_v1["claim_evidence_bindings"] = []
    packet_v1["claims"][0]["semantic_status"] = "unassessed"
    packet_v2 = deepcopy(_VALID_PACKET)

    def _export_packet(_run_id, packet_revision):
        payload = packet_v1 if packet_revision == 1 else packet_v2
        return {"packet_revision": packet_revision, "payload": deepcopy(payload)}

    mock_evidence.export_packet.side_effect = _export_packet
    executed: list[tuple[str, int]] = []

    def _execute_stage(**kwargs):
        stage_name = kwargs["stage_name"]
        packet_revision = int(kwargs["packet"]["_packet_revision"])
        executed.append((stage_name, packet_revision))
        with kwargs["uow_factory"]() as uow:
            record = uow.synthesis_stages.get_synthesis_stage(run_id, stage_name)
            service._update_stage(
                uow,
                record,
                status="completed",
                artifact={"evidence_packet_revision": packet_revision},
            )
        return {
            "status": "completed",
            "evidence_packet_revision": (
                2
                if stage_name == "binding" and packet_revision == 1
                else packet_revision
            ),
        }

    with patch.object(service, "_execute_stage", side_effect=_execute_stage):
        summary = service.run_synthesis(
            run_id=run_id,
            packet_revision=1,
            model_name="test-model",
        )

    assert executed[:2] == [("outline", 1), ("binding", 1)]
    assert executed[2:] == [
        ("outline", 2),
        ("binding", 2),
        ("draft", 2),
        ("citation_pass", 2),
        ("validation", 2),
    ]
    assert summary["overall_status"] == "completed"
    for stage_name in SynthesisStageName:
        record = mock_uow.synthesis_stages.get_synthesis_stage(run_id, stage_name.value)
        assert record["stage_status"] == "completed"
        assert record["evidence_packet_revision"] == 2


def test_resume_after_binding_packet_advance_crash_realigns_completed_stages():
    """A fresh process must not skip completed rows from the prior packet."""
    service, mock_evidence, _, mock_uow = _make_service()
    run_id = UUID(_VALID_PACKET["run_id"])
    packet_v2 = deepcopy(_VALID_PACKET)
    mock_evidence.export_packet.return_value = {
        "packet_revision": 2,
        "payload": packet_v2,
    }

    with service.semantic.uow_factory() as uow:
        service._init_stages(uow, run_id, 1, "test-model", "synthesis-v1", 1)
        for stage_name in SynthesisStageName:
            record = uow.synthesis_stages.get_synthesis_stage(run_id, stage_name.value)
            service._update_stage(
                uow,
                record,
                status=(
                    "completed"
                    if stage_name.value in {"outline", "binding"}
                    else "failed"
                ),
                artifact=(
                    {"new_packet_revision": 2}
                    if stage_name.value == "binding"
                    else {"evidence_packet_revision": 1}
                ),
                error=(
                    None
                    if stage_name.value in {"outline", "binding"}
                    else "upstream stage failed before packet restart"
                ),
            )

    executed: list[tuple[str, int]] = []

    def _execute_stage(**kwargs):
        stage_name = kwargs["stage_name"]
        active_revision = int(kwargs["packet"]["_packet_revision"])
        executed.append((stage_name, active_revision))
        with kwargs["uow_factory"]() as uow:
            record = uow.synthesis_stages.get_synthesis_stage(run_id, stage_name)
            service._update_stage(
                uow,
                record,
                status="completed",
                artifact={"evidence_packet_revision": active_revision},
            )
        return {
            "status": "completed",
            "evidence_packet_revision": active_revision,
        }

    with patch.object(service, "_execute_stage", side_effect=_execute_stage):
        summary = service.run_synthesis(
            run_id=run_id,
            packet_revision=2,
            model_name="test-model",
        )

    assert executed == [(stage.value, 2) for stage in SynthesisStageName]
    assert summary["overall_status"] == "completed"
    for stage_name in SynthesisStageName:
        record = mock_uow.synthesis_stages.get_synthesis_stage(run_id, stage_name.value)
        assert record["stage_status"] == "completed"
        assert record["evidence_packet_revision"] == 2


def test_binding_claim_contention_preserves_running_winner():
    service, _, _, mock_uow = _make_service()
    run_id = UUID(_VALID_PACKET["run_id"])
    packet = deepcopy(_VALID_PACKET)
    packet["claim_evidence_bindings"] = []
    packet["claims"][0]["semantic_status"] = "unassessed"
    packet["_packet_revision"] = 1

    with service.semantic.uow_factory() as uow:
        service._init_stages(uow, run_id, 1, "test-model", "synthesis-v1", 1)

    mock_binding = MagicMock()

    def _lose_claim(**_kwargs):
        with service.semantic.uow_factory() as uow:
            record = uow.synthesis_stages.get_synthesis_stage(run_id, "binding")
            service._update_stage(uow, record, status="running")
        raise SynthesisAttemptClaimConflict(
            "synthesis stage attempt is already running"
        )

    mock_binding.evaluate_claims.side_effect = _lose_claim
    service._binding_service = mock_binding

    with (
        patch.object(service, "_check_cache", return_value=None),
        patch.object(service, "_commit_stage_failure") as commit_failure,
        pytest.raises(
            SynthesisAttemptClaimConflict,
            match="synthesis stage attempt is already running",
        ),
    ):
        service._run_binding_stage(
            uow_factory=service.semantic.uow_factory,
            run_id=run_id,
            packet=packet,
            model_name="test-model",
            prompt_version="synthesis-v1",
            allow_commercial_fallback=False,
        )

    commit_failure.assert_not_called()
    record = mock_uow.synthesis_stages.get_synthesis_stage(run_id, "binding")
    assert record["stage_status"] == "running"
    assert record["attempts"] == 1


def test_a_late_binding_answer_cannot_undo_the_next_process():
    service, _, _, mock_uow = _make_service()
    run_id = UUID(_VALID_PACKET["run_id"])
    packet = deepcopy(_VALID_PACKET)
    packet["claim_evidence_bindings"] = []
    packet["claims"][0]["semantic_status"] = "unassessed"
    packet["_packet_revision"] = 1
    with service.semantic.uow_factory() as uow:
        service._init_stages(uow, run_id, 1, "test-model", "synthesis-v1", 1)

    def _answer_late(**_kwargs):
        with service.semantic.uow_factory() as uow:
            uow.synthesis_stages.close_attempt(
                run_id, "binding", expected_attempt=1, error="interrupted"
            )
            record = uow.synthesis_stages.get_synthesis_stage(run_id, "binding")
            service._update_stage(uow, record, status="running")
        raise ValueError("semantic call was already finalized differently")

    service._binding_service = MagicMock()
    service._binding_service.evaluate_claims.side_effect = _answer_late

    with (
        patch.object(service, "_check_cache", return_value=None),
        pytest.raises(ReportServiceError, match="already finalized"),
    ):
        service._run_binding_stage(
            uow_factory=service.semantic.uow_factory,
            run_id=run_id,
            packet=packet,
            model_name="test-model",
            prompt_version="synthesis-v1",
            allow_commercial_fallback=False,
        )

    record = mock_uow.synthesis_stages.get_synthesis_stage(run_id, "binding")
    assert (record["stage_status"], record["attempts"]) == ("running", 2)


def test_binding_packet_restart_contention_preserves_new_packet_winner():
    """An older binding continuation must not fail a concurrent new-packet owner."""
    service, mock_evidence, _, mock_uow = _make_service()
    run_id = UUID(_VALID_PACKET["run_id"])
    packet_v1 = deepcopy(_VALID_PACKET)
    packet_v1["claim_evidence_bindings"] = []
    packet_v1["claims"][0]["semantic_status"] = "unassessed"
    packet_v2 = deepcopy(_VALID_PACKET)

    def _export_packet(_run_id, packet_revision):
        payload = packet_v1 if packet_revision == 1 else packet_v2
        return {"packet_revision": packet_revision, "payload": deepcopy(payload)}

    mock_evidence.export_packet.side_effect = _export_packet

    def _execute_stage(**kwargs):
        stage_name = kwargs["stage_name"]
        with kwargs["uow_factory"]() as uow:
            record = uow.synthesis_stages.get_synthesis_stage(run_id, stage_name)
            service._update_stage(uow, record, status="completed")
        return {
            "status": "completed",
            "evidence_packet_revision": 2 if stage_name == "binding" else 1,
        }

    def _concurrent_restart(*_args, **_kwargs):
        with service.semantic.uow_factory() as uow:
            for stage_name in SynthesisStageName:
                record = uow.synthesis_stages.get_synthesis_stage(
                    run_id, stage_name.value
                )
                rebound = dict(record)
                rebound.update(
                    {
                        "evidence_packet_revision": 2,
                        "stage_status": (
                            "running" if stage_name.value == "draft" else "pending"
                        ),
                        "attempts": 1,
                        "error": None,
                    }
                )
                uow.synthesis_stages.update_synthesis_stage(rebound)
        raise SynthesisAttemptClaimConflict(
            "synthesis pipeline packet authority changed before restart"
        )

    with (
        patch.object(service, "_execute_stage", side_effect=_execute_stage),
        patch.object(
            service,
            "_restart_pipeline_after_binding_packet_advance",
            side_effect=_concurrent_restart,
        ),
        patch.object(service, "_mark_remaining_failed") as mark_remaining_failed,
        pytest.raises(
            SynthesisAttemptClaimConflict,
            match="packet authority changed before restart",
        ),
    ):
        service.run_synthesis(
            run_id=run_id,
            packet_revision=1,
            model_name="test-model",
        )

    mark_remaining_failed.assert_not_called()
    draft = mock_uow.synthesis_stages.get_synthesis_stage(run_id, "draft")
    assert draft["evidence_packet_revision"] == 2
    assert draft["stage_status"] == "running"
    assert draft["attempts"] == 1


def test_binding_packet_restart_helper_propagates_contention():
    service, _, _, mock_uow = _make_service()
    run_id = UUID(_VALID_PACKET["run_id"])
    mock_uow.synthesis_stages.restart_synthesis_pipeline_packet_revision = MagicMock(
        side_effect=SynthesisAttemptClaimConflict(
            "synthesis pipeline packet authority changed before restart"
        )
    )

    with pytest.raises(
        SynthesisAttemptClaimConflict,
        match="packet authority changed before restart",
    ):
        service._restart_pipeline_after_binding_packet_advance(
            service.semantic.uow_factory,
            run_id,
            expected_revision=1,
            new_revision=2,
        )


def test_binding_stage_creates_default_service():
    """When no binding service is injected, a new ClaimBindingService is created."""
    service, _, _, _ = _make_service()

    # No binding service injected — should create one internally.
    assert service._binding_service is None

    run_id = UUID(_VALID_PACKET["run_id"])

    # Pre-populate all other stages as completed so only binding runs.
    with service.semantic.uow_factory() as uow:
        for stage_name in SynthesisStageName:
            if stage_name.value == "binding":
                continue
            record = {
                "id": str(uuid4()),
                "run_id": str(run_id),
                "stage_name": stage_name.value,
                "stage_status": "completed",
                "semantic_call_id": None,
                "semantic_artifact_id": None,
                "evidence_packet_revision": 1,
                "model_name": "test-model",
                "prompt_version": "v1",
                "schema_version": 1,
                "artifact": None,
                "error": None,
                "attempts": 1,
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
            }
            uow.synthesis_stages.update_synthesis_stage(record)

    # Mock call_structured to return a valid claim-binding result.
    mock_result = MagicMock()
    mock_result.error = None
    mock_result.value = {
        "evaluations": [
            {
                "claim_id": _VALID_PACKET["claims"][0]["claim_id"],
                "semantic_status": "supported",
                "bindings": [
                    {
                        "passage_ids": [_VALID_PACKET["passages"][0]["passage_id"]],
                        "relationship": "supports",
                        "confidence": 0.95,
                        "uncertainty": "none",
                    }
                ],
            }
        ]
    }
    mock_result.semantic_call_id = str(uuid4())
    mock_result.artifact_ids = [str(uuid4())]

    with patch(
        "firecrawl_skill.research_store.assessment.binding.call_structured",
        return_value=mock_result,
    ):
        summary = service.run_synthesis(
            run_id=run_id,
            packet_revision=1,
            model_name="test-model",
        )

    # Binding should have completed (it created its own ClaimBindingService).
    assert summary["stages"]["binding"]["status"] == "completed"
    assert service._binding_service is not None


# ---------------------------------------------------------------------------
# Citation-pass stage tests
# ---------------------------------------------------------------------------


def test_citation_pass_stage_exercises_full_pipeline():
    """The citation_pass stage reads the draft artifact from synthesis_stages."""
    service, _, _, mock_uow = _make_service()
    run_id = UUID(_VALID_PACKET["run_id"])

    # Pre-populate outline, binding, and draft as completed on packet 2 so only
    # citation_pass runs.  The draft artifact must contain report_sections
    # so the citation_pass stage can read them from synthesis_stages.
    for sname in ("outline", "binding", "draft"):
        mock_uow.synthesis_stages.update_synthesis_stage(
            {
                "id": str(uuid4()),
                "run_id": str(run_id),
                "stage_name": sname,
                "stage_status": "completed",
                "semantic_call_id": None,
                "semantic_artifact_id": None,
                "evidence_packet_revision": 2,
                "model_name": "test-model",
                "prompt_version": "v1",
                "schema_version": 1,
                "artifact": (
                    {"report_sections": [{"section_id": "s1", "title": "Test"}]}
                    if sname == "draft"
                    else {}
                ),
                "error": None,
                "attempts": 1,
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
            }
        )

    mock_result = MagicMock()
    mock_result.error = None
    mock_result.value = {
        "schema_version": "synthesis-citation-pass-v1",
        "run_id": str(run_id),
        "evidence_packet_revision": 2,
        "draft_revision": 1,
        "pass_status": "passed",
        "validation_results": [],
        "invented_citations": [],
        "unsupported_claims": [],
        "entailment_mismatches": [],
    }
    mock_result.semantic_call_id = str(uuid4())
    mock_result.artifact_ids = [str(uuid4())]

    with patch(
        "firecrawl_skill.model_gateway.call_structured", return_value=mock_result
    ):
        summary = service.run_synthesis(
            run_id=run_id,
            packet_revision=2,
            model_name="test-model",
        )

    assert summary["stages"]["citation_pass"]["status"] == "completed"
    assert summary["overall_status"] == "completed"


def test_citation_pass_stage_reads_draft_from_synthesis_stages():
    """Citation_pass must read report_sections from synthesis_stages, not the packet."""
    service, _, _, mock_uow = _make_service()
    run_id = UUID(_VALID_PACKET["run_id"])

    # Pre-populate outline, binding, and draft as completed on packet 2.
    for sname in ("outline", "binding", "draft"):
        mock_uow.synthesis_stages.update_synthesis_stage(
            {
                "id": str(uuid4()),
                "run_id": str(run_id),
                "stage_name": sname,
                "stage_status": "completed",
                "semantic_call_id": None,
                "semantic_artifact_id": None,
                "evidence_packet_revision": 2,
                "model_name": "test-model",
                "prompt_version": "v1",
                "schema_version": 1,
                "artifact": (
                    {"report_sections": [{"section_id": "s1", "title": "Test"}]}
                    if sname == "draft"
                    else {}
                ),
                "error": None,
                "attempts": 1,
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
            }
        )

    captured_user_prompt: str | None = None

    def capture_call(*args, **kwargs):
        nonlocal captured_user_prompt
        captured_user_prompt = kwargs.get("user_prompt", "")
        mock_result = MagicMock()
        mock_result.error = None
        mock_result.value = {
            "schema_version": "synthesis-citation-pass-v1",
            "run_id": str(run_id),
            "evidence_packet_revision": 2,
            "draft_revision": 1,
            "pass_status": "passed",
            "validation_results": [],
            "invented_citations": [],
            "unsupported_claims": [],
            "entailment_mismatches": [],
        }
        mock_result.semantic_call_id = str(uuid4())
        mock_result.artifact_ids = [str(uuid4())]
        return mock_result

    with patch(
        "firecrawl_skill.model_gateway.call_structured", side_effect=capture_call
    ):
        summary = service.run_synthesis(
            run_id=run_id,
            packet_revision=2,
            model_name="test-model",
        )

    assert captured_user_prompt is not None
    prompt_data = json.loads(captured_user_prompt)
    # The draft_sections in the prompt must come from the draft artifact in
    # synthesis_stages, not from the EvidencePacket.
    assert len(prompt_data["draft_sections"]) == 1
    assert prompt_data["draft_sections"][0]["section_id"] == "s1"
    assert summary["stages"]["citation_pass"]["status"] == "completed"


def test_stored_draft_that_miscites_evidence_is_refused_and_left_unchanged():
    """A stored draft is evidence of what was written, so it is never edited."""
    service, _, _, mock_uow = _make_service()
    run_id = UUID(_VALID_PACKET["run_id"])
    claim_id = _VALID_PACKET["claims"][0]["claim_id"]
    binding = _VALID_PACKET["claim_evidence_bindings"][0]
    passage_id = binding["passage_ids"][0]

    for sname in ("outline", "binding", "draft"):
        artifact = {}
        if sname == "draft":
            artifact = {
                "report_sections": [
                    {
                        "section_id": "supported",
                        "title": "Supported",
                        "body": "Grounded body.",
                        "claim_references": [
                            {
                                "claim_id": claim_id,
                                "passage_ids": [passage_id],
                                "relationship": binding["relationship"],
                            }
                        ],
                    },
                    {
                        "section_id": "unsupported",
                        "title": "Unsupported",
                        "body": "Material explicitly outside the binding.",
                        "claim_references": [
                            {
                                "claim_id": claim_id,
                                "passage_ids": [passage_id],
                                "relationship": "context",
                            }
                        ],
                    },
                ],
                "limitations": [],
            }
        mock_uow.synthesis_stages.update_synthesis_stage(
            {
                "id": str(uuid4()),
                "run_id": str(run_id),
                "stage_name": sname,
                "stage_status": "completed",
                "semantic_call_id": None,
                "semantic_artifact_id": None,
                "evidence_packet_revision": 2,
                "model_name": "test-model",
                "prompt_version": "v1",
                "schema_version": 1,
                "artifact": artifact,
                "error": None,
                "attempts": 1,
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
            }
        )

    stored = deepcopy(
        mock_uow.synthesis_stages.get_synthesis_stage(run_id, "draft")["artifact"]
    )
    with patch("firecrawl_skill.model_gateway.call_structured") as call:
        summary = service.run_synthesis(
            run_id=run_id,
            packet_revision=2,
            model_name="test-model",
        )

    call.assert_not_called()
    assert summary["overall_status"] == "failed"
    assert "does not match its claim bindings in: unsupported" in summary["error"]
    draft = mock_uow.synthesis_stages.get_synthesis_stage(run_id, "draft")
    assert draft["artifact"] == stored


# ---------------------------------------------------------------------------
# Draft stage data-flow tests
# ---------------------------------------------------------------------------


def test_draft_stage_reads_outline_from_synthesis_stages():
    """Draft must read outline_sections from synthesis_stages, not the packet."""
    service, _, _, mock_uow = _make_service()
    run_id = UUID(_VALID_PACKET["run_id"])

    # Pre-populate outline, binding, and citation_pass on packet 2 so only
    # draft runs.
    mock_uow.synthesis_stages.update_synthesis_stage(
        {
            "id": str(uuid4()),
            "run_id": str(run_id),
            "stage_name": "outline",
            "stage_status": "completed",
            "semantic_call_id": None,
            "semantic_artifact_id": None,
            "evidence_packet_revision": 2,
            "model_name": "test-model",
            "prompt_version": "v1",
            "schema_version": 1,
            "artifact": {
                "outline_sections": [
                    {"section_id": "s1", "title": "Test Section", "claims": []}
                ]
            },
            "error": None,
            "attempts": 1,
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        }
    )
    mock_uow.synthesis_stages.update_synthesis_stage(
        {
            "id": str(uuid4()),
            "run_id": str(run_id),
            "stage_name": "binding",
            "stage_status": "completed",
            "semantic_call_id": None,
            "semantic_artifact_id": None,
            "evidence_packet_revision": 2,
            "model_name": "test-model",
            "prompt_version": "v1",
            "schema_version": 1,
            "artifact": {},
            "error": None,
            "attempts": 1,
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        }
    )
    mock_uow.synthesis_stages.update_synthesis_stage(
        {
            "id": str(uuid4()),
            "run_id": str(run_id),
            "stage_name": "citation_pass",
            "stage_status": "completed",
            "semantic_call_id": None,
            "semantic_artifact_id": None,
            "evidence_packet_revision": 2,
            "model_name": "test-model",
            "prompt_version": "v1",
            "schema_version": 1,
            "artifact": {},
            "error": None,
            "attempts": 1,
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        }
    )

    captured_user_prompt: str | None = None

    def capture_call(*args, **kwargs):
        nonlocal captured_user_prompt
        captured_user_prompt = kwargs.get("user_prompt", "")
        mock_result = MagicMock()
        mock_result.error = None
        mock_result.value = {
            "schema_version": "synthesis-draft-v1",
            "run_id": str(run_id),
            "evidence_packet_revision": 2,
            "report_sections": [],
            "unsupported_claims": [],
            "limitations": [],
        }
        mock_result.semantic_call_id = str(uuid4())
        mock_result.artifact_ids = [str(uuid4())]
        return mock_result

    with patch(
        "firecrawl_skill.model_gateway.call_structured", side_effect=capture_call
    ):
        summary = service.run_synthesis(
            run_id=run_id,
            packet_revision=2,
            model_name="test-model",
        )

    assert captured_user_prompt is not None
    prompt_data = json.loads(captured_user_prompt)
    # The outline_sections in the prompt must come from the outline artifact
    # in synthesis_stages, not from the EvidencePacket.
    assert len(prompt_data["outline_sections"]) == 1
    assert prompt_data["outline_sections"][0]["section_id"] == "s1"
    assert summary["stages"]["draft"]["status"] == "completed"


def test_draft_stage_handles_missing_outline_artifact():
    """If the outline artifact is missing, draft should proceed with empty outline."""
    service, _, _, mock_uow = _make_service()
    run_id = UUID(_VALID_PACKET["run_id"])

    # Pre-populate outline, binding, and citation_pass on packet 2 but with
    # no artifact.
    mock_uow.synthesis_stages.update_synthesis_stage(
        {
            "id": str(uuid4()),
            "run_id": str(run_id),
            "stage_name": "outline",
            "stage_status": "completed",
            "semantic_call_id": None,
            "semantic_artifact_id": None,
            "evidence_packet_revision": 2,
            "model_name": "test-model",
            "prompt_version": "v1",
            "schema_version": 1,
            "artifact": None,
            "error": None,
            "attempts": 1,
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        }
    )
    mock_uow.synthesis_stages.update_synthesis_stage(
        {
            "id": str(uuid4()),
            "run_id": str(run_id),
            "stage_name": "binding",
            "stage_status": "completed",
            "semantic_call_id": None,
            "semantic_artifact_id": None,
            "evidence_packet_revision": 2,
            "model_name": "test-model",
            "prompt_version": "v1",
            "schema_version": 1,
            "artifact": {},
            "error": None,
            "attempts": 1,
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        }
    )
    mock_uow.synthesis_stages.update_synthesis_stage(
        {
            "id": str(uuid4()),
            "run_id": str(run_id),
            "stage_name": "citation_pass",
            "stage_status": "completed",
            "semantic_call_id": None,
            "semantic_artifact_id": None,
            "evidence_packet_revision": 2,
            "model_name": "test-model",
            "prompt_version": "v1",
            "schema_version": 1,
            "artifact": {},
            "error": None,
            "attempts": 1,
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        }
    )

    mock_result = MagicMock()
    mock_result.error = None
    mock_result.value = {
        "schema_version": "synthesis-draft-v1",
        "run_id": str(run_id),
        "evidence_packet_revision": 2,
        "report_sections": [],
        "unsupported_claims": [],
        "limitations": [],
    }
    mock_result.semantic_call_id = str(uuid4())
    mock_result.artifact_ids = [str(uuid4())]

    with patch(
        "firecrawl_skill.model_gateway.call_structured", return_value=mock_result
    ):
        summary = service.run_synthesis(
            run_id=run_id,
            packet_revision=2,
            model_name="test-model",
        )

    # Should not raise; proceeds with empty outline_sections.
    assert summary["stages"]["draft"]["status"] == "completed"


# ---------------------------------------------------------------------------
# Local endpoint outage and stale-packet-revision tests
# ---------------------------------------------------------------------------


def test_run_synthesis_outage_marks_failed_and_resume_succeeds():
    """A ConnectionError during outline should mark it failed; resume succeeds."""
    service, _mock_evidence, _mock_semantic, mock_uow = _make_service()
    run_id = UUID(_VALID_PACKET["run_id"])

    # Pre-populate outline as failed on packet 2 to simulate a prior outage.
    record = {
        "id": str(uuid4()),
        "run_id": str(run_id),
        "stage_name": "outline",
        "stage_status": "failed",
        "semantic_call_id": None,
        "semantic_artifact_id": None,
        "evidence_packet_revision": 2,
        "model_name": "test-model",
        "prompt_version": "v1",
        "schema_version": 1,
        "artifact": None,
        "error": "ConnectionError: model endpoint unavailable",
        "attempts": 1,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
    }
    mock_uow.synthesis_stages.update_synthesis_stage(record)

    # Pre-populate binding as completed on packet 2 so it is reusable.
    binding_record = {
        "id": str(uuid4()),
        "run_id": str(run_id),
        "stage_name": "binding",
        "stage_status": "completed",
        "semantic_call_id": None,
        "semantic_artifact_id": None,
        "evidence_packet_revision": 2,
        "model_name": "test-model",
        "prompt_version": "v1",
        "schema_version": 1,
        "artifact": {"new_packet_revision": 2},
        "error": None,
        "attempts": 1,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
    }
    mock_uow.synthesis_stages.update_synthesis_stage(binding_record)

    # First call: simulate ConnectionError on outline retry.
    mock_error = MagicMock()
    mock_error.error = "ConnectionError: model endpoint unavailable"
    mock_error.value = None
    mock_error.semantic_call_id = None
    mock_error.artifact_ids = []

    with patch(
        "firecrawl_skill.model_gateway.call_structured", return_value=mock_error
    ):
        summary = service.run_synthesis(
            run_id=run_id,
            packet_revision=2,
            model_name="test-model",
        )

    # Outline should be marked failed (attempt incremented).
    assert summary["stages"]["outline"]["status"] == "failed"
    assert summary["overall_status"] == "failed"

    # Second call: simulate successful retry after endpoint recovers.
    def _make_stage_result(stage_value):
        r = MagicMock()
        r.error = None
        r.value = stage_value
        r.semantic_call_id = str(uuid4())
        r.artifact_ids = [str(uuid4())]
        return r

    outline_result = _make_stage_result(
        {
            "schema_version": "synthesis-outline-v1",
            "run_id": str(run_id),
            "evidence_packet_revision": 2,
            "outline_sections": [],
            "unsupported_claims": [],
        }
    )
    draft_result = _make_stage_result(
        {
            "schema_version": "synthesis-draft-v1",
            "run_id": str(run_id),
            "evidence_packet_revision": 2,
            "report_sections": [],
            "unsupported_claims": [],
            "limitations": [],
        }
    )
    citation_result = _make_stage_result(
        {
            "schema_version": "synthesis-citation-pass-v1",
            "run_id": str(run_id),
            "evidence_packet_revision": 2,
            "draft_revision": 1,
            "pass_status": "passed",
            "validation_results": [],
            "invented_citations": [],
            "unsupported_claims": [],
            "entailment_mismatches": [],
        }
    )
    validation_result = _make_stage_result(
        {
            "validation_status": "valid",
            "is_complete": True,
            "stale_packet": False,
            "current_packet_revision": 2,
            "validation_errors_count": 0,
            "validation_warnings_count": 0,
            "claim_manifest": [],
            "report_hash": "d41d8cd98f00b204e9800998ecf8427e",
        }
    )

    with patch(
        "firecrawl_skill.model_gateway.call_structured",
        side_effect=[
            outline_result,
            draft_result,
            citation_result,
            validation_result,
        ],
    ):
        summary = service.run_synthesis(
            run_id=run_id,
            packet_revision=2,
            model_name="test-model",
        )

    # Outline should now be completed (retried after recovery).
    assert summary["stages"]["outline"]["status"] == "completed"
    assert summary["stages"]["binding"]["status"] == "skipped"
    assert summary["overall_status"] == "completed"


def test_run_synthesis_picks_up_new_packet_revision():
    """Changing EvidencePacket revision between calls is handled correctly."""
    mock_binding = MagicMock()
    mock_binding.evaluate_claims.return_value = 3

    service, mock_evidence, _, _ = _make_service()
    service._binding_service = mock_binding
    run_id = UUID(_VALID_PACKET["run_id"])

    # Create a second packet with more claims.
    packet_v2 = deepcopy(_VALID_PACKET)
    packet_v2["coverage_revision"] = 3
    packet_v2["claims"].append(
        {
            "claim_id": "00000000-0000-0000-0000-000000000103",
            "statement": "A second claim for revision 2.",
            "semantic_status": "supported",
            "uncertainty": "Independent replication is missing.",
        }
    )

    mock_evidence.export_packet.return_value = packet_v2

    # First call with revision 2 — should fail (model error) so we can test
    # that the second call with revision 3 picks up the new packet.
    mock_error = MagicMock()
    mock_error.error = "model timeout"
    mock_error.value = None
    mock_error.semantic_call_id = None
    mock_error.artifact_ids = []

    with patch(
        "firecrawl_skill.model_gateway.call_structured", return_value=mock_error
    ):
        summary = service.run_synthesis(
            run_id=run_id,
            packet_revision=2,
            model_name="test-model",
        )

    assert summary["stages"]["outline"]["status"] == "failed"
    assert summary["overall_status"] == "failed"

    # Second call with revision 3 — should succeed and use the new packet.
    def _make_stage_result(stage_value):
        r = MagicMock()
        r.error = None
        r.value = stage_value
        r.semantic_call_id = str(uuid4())
        r.artifact_ids = [str(uuid4())]
        return r

    outline_result = _make_stage_result(
        {
            "schema_version": "synthesis-outline-v1",
            "run_id": str(run_id),
            "evidence_packet_revision": 3,
            "outline_sections": [],
            "unsupported_claims": [],
        }
    )
    binding_result = _make_stage_result({"new_packet_revision": 3})
    draft_result = _make_stage_result(
        {
            "schema_version": "synthesis-draft-v1",
            "run_id": str(run_id),
            "evidence_packet_revision": 3,
            "report_sections": [],
            "unsupported_claims": [],
            "limitations": [],
        }
    )
    citation_result = _make_stage_result(
        {
            "schema_version": "synthesis-citation-pass-v1",
            "run_id": str(run_id),
            "evidence_packet_revision": 3,
            "draft_revision": 1,
            "pass_status": "passed",
            "validation_results": [],
            "invented_citations": [],
            "unsupported_claims": [],
            "entailment_mismatches": [],
        }
    )
    validation_result = _make_stage_result(
        {
            "validation_status": "valid",
            "is_complete": True,
            "stale_packet": False,
            "current_packet_revision": 3,
            "validation_errors_count": 0,
            "validation_warnings_count": 0,
            "claim_manifest": [],
            "report_hash": "d41d8cd98f00b204e9800998ecf8427e",
        }
    )

    captured_prompts = []

    def capture_call(*args, **kwargs):
        nonlocal captured_prompts
        captured_prompts.append(kwargs.get("user_prompt", ""))
        return (
            outline_result
            if len(captured_prompts) == 0
            else (
                binding_result
                if len(captured_prompts) == 1
                else (
                    draft_result
                    if len(captured_prompts) == 2
                    else (
                        citation_result
                        if len(captured_prompts) == 3
                        else validation_result
                    )
                )
            )
        )

    with patch(
        "firecrawl_skill.model_gateway.call_structured", side_effect=capture_call
    ):
        summary = service.run_synthesis(
            run_id=run_id,
            packet_revision=3,
            model_name="test-model",
        )

    # Revision 3 should be picked up — outline should complete.
    assert summary["stages"]["outline"]["status"] == "completed"
    assert summary["stages"]["outline"]["evidence_packet_revision"] == 3
    # The first call is the outline stage — it should contain 2 claims
    # from the new packet (revision 3).

    prompt_data = json.loads(captured_prompts[0])
    assert len(prompt_data["claims"]) == 2


# ---------------------------------------------------------------------------
# Validation failure propagates to pipeline
# ---------------------------------------------------------------------------


def test_run_synthesis_fails_when_validation_fails():
    """When the validation stage raises ReportServiceError, the pipeline
    must set overall_status = "failed" and mark remaining stages failed.
    """
    service, _mock_evidence, _mock_semantic, mock_uow = _make_service()
    run_id = UUID(_VALID_PACKET["run_id"])

    # Pre-populate outline, binding, draft, citation_pass as completed.
    for stage_name in ("outline", "binding", "draft", "citation_pass"):
        record = {
            "id": str(uuid4()),
            "run_id": str(run_id),
            "stage_name": stage_name,
            "stage_status": "completed",
            "semantic_call_id": None,
            "semantic_artifact_id": None,
            "evidence_packet_revision": 1,
            "model_name": "test-model",
            "prompt_version": "v1",
            "schema_version": 1,
            "artifact": {"status": "completed"},
            "error": None,
            "attempts": 1,
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        }
        mock_uow.synthesis_stages.update_synthesis_stage(record)

    # Pre-populate citation_pass artifact with invented citations so
    # the validator will fail.
    citation_pass_record = {
        "id": str(uuid4()),
        "run_id": str(run_id),
        "stage_name": "citation_pass",
        "stage_status": "completed",
        "semantic_call_id": None,
        "semantic_artifact_id": None,
        "evidence_packet_revision": 1,
        "model_name": "test-model",
        "prompt_version": "v1",
        "schema_version": 1,
        "artifact": {
            "schema_version": "synthesis-citation-pass-v1",
            "run_id": str(run_id),
            "evidence_packet_revision": 1,
            "draft_revision": 1,
            "pass_status": "failed",
            "validation_results": [],
            "invented_citations": [
                {
                    "section_id": "s1",
                    "claim_id": _VALID_PACKET["claims"][0]["claim_id"],
                    "passage_ids": [
                        "00000000-0000-0000-0000-000000009999"
                    ],  # unknown passage
                }
            ],
            "unsupported_claims": [],
            "entailment_mismatches": [],
        },
        "error": None,
        "attempts": 1,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
    }
    mock_uow.synthesis_stages.update_synthesis_stage(citation_pass_record)

    # Pre-populate the citation_pass artifact with invented citations so
    # the validator will fail.  The _packet_store is already pre-populated
    # by _make_service with the coverage_revision, so the validation stage
    # will find the current packet revision.

    summary = service.run_synthesis(
        run_id=run_id,
        packet_revision=1,
        model_name="test-model",
    )

    # All prior stages should be skipped.
    for stage_key in ("outline", "binding", "draft", "citation_pass"):
        assert summary["stages"][stage_key]["status"] == "skipped"

    # Validation must fail and the pipeline must be marked failed.
    assert summary["stages"]["validation"]["status"] == "failed"
    assert summary["overall_status"] == "failed"
    assert "report validation failed" in summary.get("error", "")


def test_run_synthesis_resumes_failed_validation_stage():
    """A failed validation stage should be retried on resume."""
    service, _mock_evidence, _mock_semantic, mock_uow = _make_service()
    run_id = UUID(_VALID_PACKET["run_id"])
    claim_id = _VALID_PACKET["claims"][0]["claim_id"]

    # Pre-populate outline, binding, draft, citation_pass on active packet 2.
    for sname in ("outline", "binding", "draft", "citation_pass"):
        mock_uow.synthesis_stages.update_synthesis_stage(
            {
                "id": str(uuid4()),
                "run_id": str(run_id),
                "stage_name": sname,
                "stage_status": "completed",
                "semantic_call_id": None,
                "semantic_artifact_id": None,
                "evidence_packet_revision": 2,
                "model_name": "test-model",
                "prompt_version": "v1",
                "schema_version": 1,
                "artifact": (
                    {
                        "schema_version": "synthesis-citation-pass-v1",
                        "run_id": str(run_id),
                        "evidence_packet_revision": 2,
                        "draft_revision": 1,
                        "pass_status": "passed",
                        "validation_results": [
                            {
                                "section_id": "s1",
                                "claim_id": claim_id,
                                "passage_ids": [
                                    _VALID_PACKET["passages"][0]["passage_id"]
                                ],
                                "status": "valid",
                                "issue": None,
                            }
                        ],
                        "invented_citations": [],
                        "unsupported_claims": [],
                        "entailment_mismatches": [],
                    }
                    if sname == "citation_pass"
                    else {}
                ),
                "error": None,
                "attempts": 1,
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
            }
        )

    # Pre-populate validation as failed on packet 2 so it gets retried.
    validation_record = {
        "id": str(uuid4()),
        "run_id": str(run_id),
        "stage_name": "validation",
        "stage_status": "failed",
        "semantic_call_id": None,
        "semantic_artifact_id": None,
        "evidence_packet_revision": 2,
        "model_name": "test-model",
        "prompt_version": "v1",
        "schema_version": 1,
        "artifact": None,
        "error": "report validation failed: report is invalid (1 errors)",
        "attempts": 1,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
    }
    mock_uow.synthesis_stages.update_synthesis_stage(validation_record)

    summary = service.run_synthesis(
        run_id=run_id,
        packet_revision=2,
        model_name="test-model",
    )

    # All prior stages should be skipped.
    for stage_key in ("outline", "binding", "draft", "citation_pass"):
        assert summary["stages"][stage_key]["status"] == "skipped"

    # Validation should have been retried and completed (valid report).
    assert summary["stages"]["validation"]["status"] == "completed"
    assert summary["overall_status"] == "completed"
