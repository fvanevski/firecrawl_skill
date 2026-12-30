"""Tests for semantic claim binding service."""

from collections import defaultdict
import json
from collections.abc import Mapping
from copy import deepcopy
from typing import cast
from uuid import UUID

import pytest

from firecrawl_skill.research_store.assessment.binding import ClaimBindingService
from firecrawl_skill.research_store.assessment.evidence import EvidenceService
from firecrawl_skill.research_store.semantic_service import (
    HostArtifactResult,
    SemanticCallService,
)


class MockEvidenceService:
    def __init__(self, packet: dict):
        self.packet = packet
        self.persisted = []

    def export_packet(self, run_id, revision):
        return deepcopy(self.packet)

    def persist_packet(self, packet):
        self.persisted.append(packet)
        return packet.coverage_revision + 1


class MockSemanticCallService:
    host_artifact_supplier = None

    def __init__(self):
        pass

    def uow_factory(self):
        class MockUOW:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            class runs:
                @staticmethod
                def get_run_status(run_id):
                    return {
                        "lifecycle_revision": 1,
                        "execution_mode": "autonomous_local",
                    }

        return MockUOW()

    def start_model_call(self, *args, **kwargs):
        return "mock-call-id"

    def record_model_call(self, call_id, *args, **kwargs):
        pass

    def finish_model_call(self, call_id, *args, **kwargs):
        return []


@pytest.fixture
def mock_packet():
    with open("tests/fixtures/research_domain/valid.json") as f:
        data = json.load(f)
    return data["evidence-packet-v1"]


@pytest.fixture
def service(mock_packet):
    ev = MockEvidenceService(mock_packet)
    sem = MockSemanticCallService()
    return ClaimBindingService(
        cast(SemanticCallService, sem),
        cast(EvidenceService, ev),
    )


def test_evaluate_claims_success(service, mock_packet, monkeypatch):
    claim_id = mock_packet["claims"][0]["claim_id"]
    passage_id = mock_packet["passages"][0]["passage_id"]

    def mock_prompt(*args, **kwargs):
        return HostArtifactResult(
            value={
                "evaluations": [
                    {
                        "claim_id": claim_id,
                        "unstated": "",
                        "all_stated": True,
                        "outdated": False,
                        "answers_question": True,
                        "semantic_status": "supported",
                        "bindings": [
                            {
                                "passage_ids": [passage_id],
                                "relationship": "supports",
                                "confidence": 0.95,
                                "uncertainty": "none",
                            }
                        ],
                    }
                ]
            },
            provenance={},
            attempts=(),
        )

    monkeypatch.setattr(
        "firecrawl_skill.research_store.assessment.binding.call_structured",
        mock_prompt,
    )

    new_rev = service.evaluate_claims(
        questions=defaultdict(str),
        today="2026-12-30",
        run_id=UUID(mock_packet["run_id"]),
        packet_revision=mock_packet["coverage_revision"],
        prompt_version="v1",
        model_name="test-model",
    )

    assert new_rev == mock_packet["coverage_revision"] + 1

    persisted = service.evidence.persisted[0]
    assert len(persisted.claim_evidence_bindings) == 1
    binding = persisted.claim_evidence_bindings[0]
    assert str(binding.claim_id) == claim_id
    assert str(binding.passage_ids[0]) == passage_id
    assert binding.relationship == "supports"
    assert binding.confidence == 0.95
    assert binding.model == "test-model"
    assert binding.prompt_version == "v1"
    assert binding.schema_version == 2
    assert binding.input_packet_revision == mock_packet["coverage_revision"]

    assert persisted.claims[0].semantic_status == "supported"


def test_evaluate_claims_preserves_required_extraction_lineage(
    service, mock_packet, monkeypatch
):
    claim_id = mock_packet["claims"][0]["claim_id"]
    passage_ids = [p["passage_id"] for p in mock_packet["passages"][:2]]

    def mock_prompt(*args, **kwargs):
        return HostArtifactResult(
            value={
                "evaluations": [
                    {
                        "claim_id": claim_id,
                        "unstated": "",
                        "all_stated": True,
                        "outdated": False,
                        "answers_question": True,
                        "semantic_status": "supported",
                        "bindings": [
                            {
                                "passage_ids": [passage_ids[0]],
                                "relationship": "supports",
                                "confidence": 0.95,
                                "uncertainty": "none",
                            }
                        ],
                    }
                ]
            },
            provenance={},
            attempts=(),
        )

    monkeypatch.setattr(
        "firecrawl_skill.research_store.assessment.binding.call_structured",
        mock_prompt,
    )
    service.evaluate_claims(
        questions=defaultdict(str),
        today="2026-12-30",
        run_id=UUID(mock_packet["run_id"]),
        packet_revision=mock_packet["coverage_revision"],
        prompt_version="v1",
        model_name="test-model",
        required_passage_ids_by_claim={claim_id: passage_ids},
    )

    binding = service.evidence.persisted[0].claim_evidence_bindings[0]
    assert [str(passage_id) for passage_id in binding.passage_ids] == passage_ids


def test_evaluate_claims_rejects_invented_claim_id(service, mock_packet, monkeypatch):
    def mock_prompt(*args, **kwargs):
        return HostArtifactResult(
            value={
                "evaluations": [
                    {
                        "claim_id": "00000000-0000-0000-0000-000000009999",
                        "unstated": "",
                        "all_stated": True,
                        "outdated": False,
                        "answers_question": True,
                        "semantic_status": "supported",
                        "bindings": [],
                    }
                ]
            },
            provenance={},
            attempts=(),
        )

    monkeypatch.setattr(
        "firecrawl_skill.research_store.assessment.binding.call_structured",
        mock_prompt,
    )

    with pytest.raises(ValueError, match="unknown claim IDs"):
        service.evaluate_claims(
            questions=defaultdict(str),
            today="2026-12-30",
            run_id=UUID(mock_packet["run_id"]),
            packet_revision=mock_packet["coverage_revision"],
            prompt_version="v1",
            model_name="test-model",
        )


def test_evaluate_claims_rejects_invented_passage_id(service, mock_packet, monkeypatch):
    claim_id = mock_packet["claims"][0]["claim_id"]

    def mock_prompt(*args, **kwargs):
        return HostArtifactResult(
            value={
                "evaluations": [
                    {
                        "claim_id": claim_id,
                        "unstated": "",
                        "all_stated": True,
                        "outdated": False,
                        "answers_question": True,
                        "semantic_status": "supported",
                        "bindings": [
                            {
                                "passage_ids": ["00000000-0000-0000-0000-000000009999"],
                                "relationship": "supports",
                                "confidence": 0.95,
                                "uncertainty": "none",
                            }
                        ],
                    }
                ]
            },
            provenance={},
            attempts=(),
        )

    monkeypatch.setattr(
        "firecrawl_skill.research_store.assessment.binding.call_structured",
        mock_prompt,
    )

    with pytest.raises(ValueError, match="unknown passage IDs"):
        service.evaluate_claims(
            questions=defaultdict(str),
            today="2026-12-30",
            run_id=UUID(mock_packet["run_id"]),
            packet_revision=mock_packet["coverage_revision"],
            prompt_version="v1",
            model_name="test-model",
        )


def test_unsupported_claim_without_binding_fails_closed(
    service, mock_packet, monkeypatch
):
    claim_id = mock_packet["claims"][0]["claim_id"]

    def mock_prompt(*args, **kwargs):
        return HostArtifactResult(
            value={
                "evaluations": [
                    {
                        "claim_id": claim_id,
                        "unstated": "",
                        "all_stated": True,
                        "outdated": False,
                        "answers_question": True,
                        "semantic_status": "unsupported",
                        "bindings": [],
                    }
                ]
            },
            provenance={},
            attempts=(),
        )

    monkeypatch.setattr(
        "firecrawl_skill.research_store.assessment.binding.call_structured",
        mock_prompt,
    )

    with pytest.raises(ValueError, match="no authoritative passage binding"):
        service.evaluate_claims(
            questions=defaultdict(str),
            today="2026-12-30",
            run_id=UUID(mock_packet["run_id"]),
            packet_revision=mock_packet["coverage_revision"],
            prompt_version="v1",
            model_name="test-model",
        )


def test_no_claims_returns_same_revision(service, mock_packet, monkeypatch):
    """When the packet has no claims, evaluate_claims returns immediately."""
    mock_packet["claims"] = []

    new_rev = service.evaluate_claims(
        questions=defaultdict(str),
        today="2026-12-30",
        run_id=UUID(mock_packet["run_id"]),
        packet_revision=mock_packet["coverage_revision"],
        prompt_version="v1",
        model_name="test-model",
    )

    assert new_rev == mock_packet["coverage_revision"]


def test_call_structured_error_raises_runtime_error(service, mock_packet, monkeypatch):
    """When the LLM call fails, a RuntimeError is raised."""

    def mock_prompt(*args, **kwargs):
        return HostArtifactResult(
            value=None,
            provenance={},
            attempts=(),
            error="model timeout",
        )

    monkeypatch.setattr(
        "firecrawl_skill.research_store.assessment.binding.call_structured",
        mock_prompt,
    )

    with pytest.raises(
        RuntimeError, match="Semantic claim binding failed: model timeout"
    ):
        service.evaluate_claims(
            questions=defaultdict(str),
            today="2026-12-30",
            run_id=UUID(mock_packet["run_id"]),
            packet_revision=mock_packet["coverage_revision"],
            prompt_version="v1",
            model_name="test-model",
        )


def test_missing_evaluations_key_fails_closed(service, mock_packet, monkeypatch):
    """Every packet claim must receive an authoritative evaluation."""

    def mock_prompt(*args, **kwargs):
        return HostArtifactResult(
            value={},
            provenance={},
            attempts=(),
        )

    monkeypatch.setattr(
        "firecrawl_skill.research_store.assessment.binding.call_structured",
        mock_prompt,
    )

    with pytest.raises(ValueError, match="must evaluate every packet claim"):
        service.evaluate_claims(
            questions=defaultdict(str),
            today="2026-12-30",
            run_id=UUID(mock_packet["run_id"]),
            packet_revision=mock_packet["coverage_revision"],
            prompt_version="v1",
            model_name="test-model",
        )


def test_multiple_bindings_per_claim(service, mock_packet, monkeypatch):
    """A single claim can have multiple bindings with different relationships."""
    claim_id = mock_packet["claims"][0]["claim_id"]
    passage_id = mock_packet["passages"][0]["passage_id"]

    def mock_prompt(*args, **kwargs):
        return HostArtifactResult(
            value={
                "evaluations": [
                    {
                        "claim_id": claim_id,
                        "unstated": "",
                        "all_stated": True,
                        "outdated": False,
                        "answers_question": True,
                        "semantic_status": "qualified",
                        "bindings": [
                            {
                                "passage_ids": [passage_id],
                                "relationship": "supports",
                                "confidence": 0.9,
                                "uncertainty": "partial support",
                            },
                            {
                                "passage_ids": [passage_id],
                                "relationship": "qualifies",
                                "confidence": 0.6,
                                "uncertainty": "context limits applicability",
                            },
                        ],
                    }
                ]
            },
            provenance={},
            attempts=(),
        )

    monkeypatch.setattr(
        "firecrawl_skill.research_store.assessment.binding.call_structured",
        mock_prompt,
    )

    service.evaluate_claims(
        questions=defaultdict(str),
        today="2026-12-30",
        run_id=UUID(mock_packet["run_id"]),
        packet_revision=mock_packet["coverage_revision"],
        prompt_version="v1",
        model_name="test-model",
    )

    persisted = service.evidence.persisted[0]
    assert len(persisted.claim_evidence_bindings) == 2
    relationships = {b.relationship for b in persisted.claim_evidence_bindings}
    assert "supports" in relationships
    assert "qualifies" in relationships
    assert persisted.claims[0].semantic_status == "qualified"


def test_missing_packet_raises_value_error(mock_packet, monkeypatch):
    """When export_packet returns None, a ValueError is raised."""

    class NoneEvidenceService:
        def export_packet(self, run_id, revision):
            return None

        def persist_packet(self, packet):
            return 1

    class MockSemanticCallService:
        host_artifact_supplier = None

        def uow_factory(self):
            class MockUOW:
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    pass

                class runs:
                    @staticmethod
                    def get_run_status(run_id):
                        return {"lifecycle_revision": 1, "execution_mode": "agent_led"}

            return MockUOW()

        def start_model_call(self, *args, **kwargs):
            return "mock-call-id"

        def record_model_call(self, call_id, *args, **kwargs):
            pass

        def finish_model_call(self, call_id, *args, **kwargs):
            return []

    svc = ClaimBindingService(
        cast(SemanticCallService, MockSemanticCallService()),
        cast(EvidenceService, NoneEvidenceService()),
    )

    with pytest.raises(ValueError, match="not found"):
        svc.evaluate_claims(
            questions=defaultdict(str),
            today="2026-12-30",
            run_id=UUID(mock_packet["run_id"]),
            packet_revision=mock_packet["coverage_revision"],
            prompt_version="v1",
            model_name="test-model",
        )


def test_binding_ids_are_unique(service, mock_packet, monkeypatch):
    """Each binding gets a unique ID via uuid4()."""
    claim_id = mock_packet["claims"][0]["claim_id"]
    passage_id = mock_packet["passages"][0]["passage_id"]

    def mock_prompt(*args, **kwargs):
        return HostArtifactResult(
            value={
                "evaluations": [
                    {
                        "claim_id": claim_id,
                        "unstated": "",
                        "all_stated": True,
                        "outdated": False,
                        "answers_question": True,
                        "semantic_status": "supported",
                        "bindings": [
                            {
                                "passage_ids": [passage_id],
                                "relationship": "supports",
                                "confidence": 0.95,
                                "uncertainty": "none",
                            }
                        ],
                    }
                ]
            },
            provenance={},
            attempts=(),
        )

    monkeypatch.setattr(
        "firecrawl_skill.research_store.assessment.binding.call_structured",
        mock_prompt,
    )

    service.evaluate_claims(
        questions=defaultdict(str),
        today="2026-12-30",
        run_id=UUID(mock_packet["run_id"]),
        packet_revision=mock_packet["coverage_revision"],
        prompt_version="v1",
        model_name="test-model",
    )

    persisted = service.evidence.persisted[0]
    binding_ids = [str(b.binding_id) for b in persisted.claim_evidence_bindings]
    assert len(binding_ids) == len(set(binding_ids))


import os


CI_CLOSED_LLM_BASE_URL = "http://127.0.0.1:1/v1"


def _credentialed_llm_integration_available(
    environment: Mapping[str, str] | None = None,
) -> bool:
    env = os.environ if environment is None else environment
    if env.get("FIRECRAWL_RELEASE_DETERMINISTIC_FIXTURES") == "1":
        return False
    base_url = None
    for key in (
        "FIRECRAWL_LLM_LOCAL_BASE_URL",
        "GENERATIVE_URL",
        "FIRECRAWL_AUDIT_LOCAL_BASE_URL",
    ):
        if key in env:
            base_url = env[key]
            break
    return bool(base_url and base_url.rstrip("/") != CI_CLOSED_LLM_BASE_URL)


INTEGRATION_MARK = pytest.mark.skipif(
    not _credentialed_llm_integration_available(),
    reason="requires LLM endpoint",
)


def test_credentialed_llm_integration_rejects_deterministic_fixture_runtime():
    assert not _credentialed_llm_integration_available(
        {
            "FIRECRAWL_RELEASE_DETERMINISTIC_FIXTURES": "1",
            "FIRECRAWL_LLM_LOCAL_BASE_URL": CI_CLOSED_LLM_BASE_URL,
        }
    )
    assert not _credentialed_llm_integration_available(
        {
            "FIRECRAWL_RELEASE_DETERMINISTIC_FIXTURES": "1",
            "FIRECRAWL_LLM_LOCAL_BASE_URL": "http://127.0.0.1:8002/v1",
        }
    )


def test_credentialed_llm_integration_rejects_closed_sentinel_by_precedence():
    assert not _credentialed_llm_integration_available(
        {"FIRECRAWL_LLM_LOCAL_BASE_URL": CI_CLOSED_LLM_BASE_URL}
    )
    assert not _credentialed_llm_integration_available(
        {
            "FIRECRAWL_LLM_LOCAL_BASE_URL": CI_CLOSED_LLM_BASE_URL,
            "GENERATIVE_URL": "http://127.0.0.1:8003/v1",
        }
    )
    assert not _credentialed_llm_integration_available(
        {
            "GENERATIVE_URL": CI_CLOSED_LLM_BASE_URL,
            "FIRECRAWL_AUDIT_LOCAL_BASE_URL": "http://127.0.0.1:8004/v1",
        }
    )


def test_credentialed_llm_integration_preserves_empty_endpoint_precedence():
    assert not _credentialed_llm_integration_available(
        {
            "FIRECRAWL_LLM_LOCAL_BASE_URL": "",
            "GENERATIVE_URL": "http://127.0.0.1:8003/v1",
        }
    )
    assert not _credentialed_llm_integration_available(
        {
            "GENERATIVE_URL": "",
            "FIRECRAWL_AUDIT_LOCAL_BASE_URL": "http://127.0.0.1:8004/v1",
        }
    )


def test_credentialed_llm_integration_accepts_explicit_local_provider_endpoint():
    assert _credentialed_llm_integration_available(
        {"FIRECRAWL_LLM_LOCAL_BASE_URL": "http://127.0.0.1:8002/v1"}
    )
    assert _credentialed_llm_integration_available(
        {"GENERATIVE_URL": "http://127.0.0.1:8003/v1"}
    )
    assert _credentialed_llm_integration_available(
        {"FIRECRAWL_AUDIT_LOCAL_BASE_URL": "http://127.0.0.1:8004/v1"}
    )
    assert not _credentialed_llm_integration_available({"OPENAI_API_KEY": "test-key"})


def test_invalid_semantic_status_raises_value_error(service, mock_packet, monkeypatch):
    """Invalid semantic_status values are rejected before any bindings are created."""
    claim_id = mock_packet["claims"][0]["claim_id"]

    def mock_prompt(*args, **kwargs):
        return HostArtifactResult(
            value={
                "evaluations": [
                    {
                        "claim_id": claim_id,
                        "semantic_status": "supportive",  # invalid value
                        "bindings": [],
                    }
                ]
            },
            provenance={},
            attempts=(),
        )

    monkeypatch.setattr(
        "firecrawl_skill.research_store.assessment.binding.call_structured",
        mock_prompt,
    )

    with pytest.raises(ValueError, match="invalid semantic_status"):
        service.evaluate_claims(
            questions=defaultdict(str),
            today="2026-12-30",
            run_id=UUID(mock_packet["run_id"]),
            packet_revision=mock_packet["coverage_revision"],
            prompt_version="v1",
            model_name="test-model",
        )


def test_partial_evaluation_failure_no_partial_bindings(
    service, mock_packet, monkeypatch
):
    """When an invalid claim ID appears later, no bindings are created."""
    claim_id = mock_packet["claims"][0]["claim_id"]
    passage_id = mock_packet["passages"][0]["passage_id"]

    def mock_prompt(*args, **kwargs):
        return HostArtifactResult(
            value={
                "evaluations": [
                    {
                        "claim_id": claim_id,
                        "unstated": "",
                        "all_stated": True,
                        "outdated": False,
                        "answers_question": True,
                        "semantic_status": "supported",
                        "bindings": [
                            {
                                "passage_ids": [passage_id],
                                "relationship": "supports",
                                "confidence": 0.95,
                                "uncertainty": "none",
                            }
                        ],
                    },
                    {
                        "claim_id": "00000000-0000-0000-0000-000000009999",  # invalid
                        "semantic_status": "supported",
                        "bindings": [],
                    },
                ]
            },
            provenance={},
            attempts=(),
        )

    monkeypatch.setattr(
        "firecrawl_skill.research_store.assessment.binding.call_structured",
        mock_prompt,
    )

    with pytest.raises(ValueError, match="unknown claim IDs"):
        service.evaluate_claims(
            questions=defaultdict(str),
            today="2026-12-30",
            run_id=UUID(mock_packet["run_id"]),
            packet_revision=mock_packet["coverage_revision"],
            prompt_version="v1",
            model_name="test-model",
        )

    # No bindings should have been persisted
    assert len(service.evidence.persisted) == 0


def test_evaluate_claims_scopes_and_bounds_local_generation(
    service, mock_packet, monkeypatch
):
    claim_id = mock_packet["claims"][0]["claim_id"]
    required_passage_id = mock_packet["passages"][0]["passage_id"]
    captured = {}

    def mock_prompt(*args, **kwargs):
        captured.update(kwargs)
        return HostArtifactResult(
            value={
                "evaluations": [
                    {
                        "claim_id": claim_id,
                        "unstated": "",
                        "all_stated": True,
                        "outdated": False,
                        "answers_question": True,
                        "semantic_status": "supported",
                        "bindings": [
                            {
                                "passage_ids": [required_passage_id],
                                "relationship": "supports",
                                "confidence": 0.95,
                                "uncertainty": "none",
                            }
                        ],
                    }
                ]
            },
            provenance={},
            attempts=(),
        )

    monkeypatch.setattr(
        "firecrawl_skill.research_store.assessment.binding.call_structured",
        mock_prompt,
    )

    service.evaluate_claims(
        questions=defaultdict(str),
        today="2026-12-30",
        run_id=UUID(mock_packet["run_id"]),
        packet_revision=mock_packet["coverage_revision"],
        prompt_version="v1",
        model_name="test-model",
        required_passage_ids_by_claim={claim_id: [required_passage_id]},
    )

    prompt = json.loads(captured["user_prompt"])
    assert [item["passage_id"] for item in prompt["passages"]] == [required_passage_id]
    assert captured["max_output_tokens"] == 1024
    assert captured["expand_output_on_length"] is False

    bindings = captured["schema"]["properties"]["evaluations"]["items"]["properties"][
        "bindings"
    ]
    assert bindings["maxItems"] == 1
    assert bindings["items"]["properties"]["passage_ids"]["maxItems"] == 1
    assert bindings["items"]["properties"]["uncertainty"]["maxLength"] == 240
