"""The evidence of a curated run."""

from __future__ import annotations

from contextlib import nullcontext

from types import SimpleNamespace
from typing import cast
from uuid import uuid4

import pytest

from firecrawl_skill.research_store.coverage_seed_service import CompleteCoverageService
from firecrawl_skill.research_store.curated_evidence_service import (
    CuratedEvidence,
    CuratedEvidenceError,
    CuratedEvidenceNotNow,
    CuratedEvidenceService,
)
from firecrawl_skill.research_store.read_models import ExtractedAssetRecord


@pytest.fixture(autouse=True)
def _held(monkeypatch: pytest.MonkeyPatch) -> None:
    """These services have no database, so there is nothing to hold."""
    monkeypatch.setattr(
        "firecrawl_skill.research_store.curated_evidence_service.hold_run",
        lambda *_args: nullcontext(object()),
    )


class _EvidencePreparation:
    def __init__(self, packet_revision: int = 8):
        self.packet_revision = packet_revision
        self.calls = 0
        self.semantic = SimpleNamespace(host_artifact_supplier=None)

    def prepare(self, **_kwargs):
        self.calls += 1
        return SimpleNamespace(packet_revision=self.packet_revision)


def _service(*, execution_mode: str = "autonomous_local", state="coverage_review"):
    status = SimpleNamespace(
        id=uuid4(),
        external_id="fr_curated",
        state=state,
        execution_mode=execution_mode,
        lifecycle_revision=12,
    )
    seal = SimpleNamespace(
        members=(object(),), chunk_ids=(uuid4(),), membership_sha256="a" * 64
    )
    evidence = _EvidencePreparation()
    service = CuratedEvidenceService(
        config=SimpleNamespace(
            generative_url="http://127.0.0.1:8002/v1",
            generative_model="chat",
            generative_api_key="",
            database_url="",
        ),
        run_service=SimpleNamespace(
            uow_factory=lambda: None, status=lambda *, run_id: status
        ),
        promotion_service=SimpleNamespace(get_active_seal=lambda _run_id: seal),
        evidence_preparation_service=evidence,
        coverage_service=cast(
            CompleteCoverageService,
            SimpleNamespace(get_current_revision=lambda _run_id: 1),
        ),
    )
    return service, status, evidence


def _with_packet(monkeypatch, service, revision: int | None) -> list[int]:
    """Replace the stored records; return the packets the service records."""
    spec = {"id": str(uuid4()), "payload": {"research_spec_id": str(uuid4())}}
    recorded: list[int] = []
    for name, value in {
        "_research_spec": lambda _run_id: spec,
        "_coverage_items": lambda *_args: [],
        "_sealed_assets": lambda *_args: [],
        "_current_packet": lambda *_args, **_kwargs: revision,
        "_packet_coverage": lambda *_args: ("sufficient", 1),
        "_record_prepared_packet": lambda *_args, packet_revision, **_kwargs: (
            recorded.append(packet_revision)
        ),
    }.items():
        monkeypatch.setattr(service, name, value)
    return recorded


def _model(monkeypatch, **probe) -> None:
    monkeypatch.setattr(
        "firecrawl_skill.research_store.curated_evidence_service.model_gateway.probe_local",
        lambda *_args, **_kwargs: probe,
    )


def test_the_current_packet_is_reused_without_the_model(monkeypatch) -> None:
    service, status, evidence = _service()
    recorded = _with_packet(monkeypatch, service, 7)
    _model(monkeypatch, status="unavailable")

    assert service.prepare(status.id) == CuratedEvidence(7, "sufficient", 1)
    assert evidence.calls == 0
    assert recorded == []


def test_a_missing_packet_is_prepared_and_recorded(monkeypatch) -> None:
    service, status, evidence = _service()
    recorded = _with_packet(monkeypatch, service, None)
    _model(monkeypatch, status="available", models=["chat"])

    assert service.prepare(status.id) == CuratedEvidence(8, "sufficient", 1)
    assert evidence.calls == 1
    assert recorded == [8]


@pytest.mark.parametrize(
    "probe",
    [
        {"status": "unavailable", "error": "offline"},
        {"status": "available", "models": ["another"]},
    ],
)
def test_an_unavailable_model_can_be_tried_again_later(monkeypatch, probe) -> None:
    service, status, evidence = _service()
    recorded = _with_packet(monkeypatch, service, None)
    _model(monkeypatch, **probe)

    with pytest.raises(CuratedEvidenceNotNow):
        service.prepare(status.id)
    assert evidence.calls == 0
    assert recorded == []


def test_a_run_another_process_works_on_can_be_tried_again_later(monkeypatch) -> None:
    service, status, evidence = _service()
    monkeypatch.setattr(
        "firecrawl_skill.research_store.curated_evidence_service.hold_run",
        lambda *_args: nullcontext(None),
    )
    with pytest.raises(CuratedEvidenceNotNow, match="another process"):
        service.prepare(status.id)
    assert evidence.calls == 0


def test_an_agent_led_run_needs_its_supplier(monkeypatch) -> None:
    service, status, evidence = _service(execution_mode="agent_led")
    _with_packet(monkeypatch, service, None)
    with pytest.raises(CuratedEvidenceError, match="HostArtifactSupplier"):
        service.prepare(status.id)
    assert evidence.calls == 0


def test_database_research_spec_identity_is_used_not_domain_id() -> None:
    database_id = uuid4()
    record = {"id": str(database_id), "payload": {"research_spec_id": str(uuid4())}}
    assert CuratedEvidenceService._database_research_spec_id(record) == database_id


def test_validating_state_refuses_stale_evidence_rebuild(monkeypatch) -> None:
    service, status, evidence = _service(state="validating")
    _with_packet(monkeypatch, service, None)
    with pytest.raises(CuratedEvidenceError, match="reopen"):
        service.prepare(status.id)
    assert evidence.calls == 0


def _sealed_asset_case(*, acquired: bool):
    service, status, _evidence = _service()
    candidate_id, snapshot_id, sealed_chunk = uuid4(), uuid4(), uuid4()
    member = SimpleNamespace(
        subject_id=uuid4(), snapshot_id=snapshot_id, chunk_ids=(sealed_chunk,)
    )
    record = ExtractedAssetRecord(
        extraction_attempt_id=uuid4(),
        candidate_id=candidate_id,
        snapshot_id=snapshot_id,
        requested_url="https://example.test/requested",
        chunk_ids=(sealed_chunk, uuid4()),
        final_url="https://example.test/final",
        canonical_url="https://example.test/canonical",
    )
    service.promotion = SimpleNamespace(
        list_assets=lambda _run_id: [
            {
                "id": str(member.subject_id),
                "candidate_id": str(candidate_id),
                "snapshot_id": str(snapshot_id),
            }
        ]
    )
    uow = SimpleNamespace(
        snapshots=SimpleNamespace(
            resume_assets_for_run=lambda _run_id: [record] if acquired else []
        )
    )
    service.uow_factory = lambda: nullcontext(uow)
    return service, status, SimpleNamespace(members=(member,)), record


def test_sealed_assets_keep_acquired_urls_and_only_sealed_chunks() -> None:
    service, status, seal, record = _sealed_asset_case(acquired=True)

    (asset,) = service._sealed_assets(status.id, seal)

    assert isinstance(asset, ExtractedAssetRecord)
    assert asset.candidate_id == record.candidate_id
    assert asset.identity_urls == record.identity_urls
    assert asset.chunk_ids == seal.members[0].chunk_ids


def test_sealed_asset_without_acquisition_record_fails_closed() -> None:
    service, status, seal, _record = _sealed_asset_case(acquired=False)

    with pytest.raises(CuratedEvidenceError, match="lacks acquisition provenance"):
        service._sealed_assets(status.id, seal)
