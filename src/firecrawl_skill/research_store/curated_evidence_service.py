"""Turn the sealed sources of a curated run into checked claims."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any
from uuid import UUID

from firecrawl_skill import model_gateway

from .coverage_seed_service import CompleteCoverageService
from .evidence_preparation_service import EvidencePreparationError
from .exact_source_authority import ExactSourceCoverageUnsatisfied
from .read_models import ExtractedAssetRecord
from .run_hold import hold_run
from .temporal_coverage import TemporalCoverageUnsatisfied


class CuratedEvidenceError(RuntimeError):
    """The evidence of a curated run could not be prepared."""


class CuratedEvidenceNotNow(CuratedEvidenceError):
    """The evidence cannot be prepared now, but may be later."""


@dataclass(frozen=True)
class CuratedEvidence:
    """What the sealed sources of a curated run establish."""

    packet_revision: int
    coverage_status: str
    claim_count: int


class CuratedEvidenceService:
    """Prepare the evidence packet of a curated run, or reuse the current one."""

    POLICY_VERSION = "curated-synthesis-v1"

    def __init__(
        self,
        *,
        config: Any,
        run_service: Any,
        promotion_service: Any,
        evidence_preparation_service: Any,
        coverage_service: CompleteCoverageService,
    ) -> None:
        self.config = config
        self.run_service = run_service
        self.promotion = promotion_service
        self.evidence_preparation = evidence_preparation_service
        self.coverage = coverage_service
        self.uow_factory = run_service.uow_factory

    def prepare(self, run_id: UUID) -> CuratedEvidence:
        """Return what the sealed sources establish."""
        with hold_run(self.config.database_url, run_id) as hold:
            if hold is None:
                raise CuratedEvidenceNotNow(
                    "another process is already working on this run"
                )
            return self._prepare(self.run_service.status(run_id=run_id))

    def _prepare(self, status: Any) -> CuratedEvidence:
        external_run_id = status.external_id
        seal = self.promotion.get_active_seal(status.id)
        if seal is None or not seal.members:
            raise CuratedEvidenceError(
                f"run {external_run_id} has no locked evidence; run 'frun "
                f"seal-acquisition {external_run_id}' first"
            )

        spec_record = self._research_spec(status.id)
        spec = dict(spec_record["payload"])
        research_spec_id = self._database_research_spec_id(spec_record)
        packet_revision = self._current_packet(
            status.id,
            research_spec_id=research_spec_id,
            seal=seal,
        )
        if packet_revision is None:
            if status.state == "validating":
                raise CuratedEvidenceError(
                    "the evidence of this run no longer matches its sources; reopen "
                    "the run before finishing it"
                )
            self._require_model(status)
            coverage_items = self._coverage_items(
                status.id, spec, status.execution_mode
            )
            try:
                prepared = self.evidence_preparation.prepare(
                    run_id=status.id,
                    run_revision=status.lifecycle_revision,
                    spec=spec,
                    research_spec_id=research_spec_id,
                    coverage_revision=self.coverage.get_current_revision(status.id),
                    extracted_assets=self._sealed_assets(status.id, seal),
                    coverage_items=coverage_items,
                )
            except (
                EvidencePreparationError,
                ExactSourceCoverageUnsatisfied,
                TemporalCoverageUnsatisfied,
            ) as exc:
                raise CuratedEvidenceError(
                    f"the evidence could not be prepared: {exc}"
                ) from exc
            packet_revision = prepared.packet_revision
            self._record_prepared_packet(
                status.id,
                packet_revision=packet_revision,
                research_spec_id=research_spec_id,
                membership_sha256=seal.membership_sha256,
            )

        coverage_status, claim_count = self._packet_coverage(status.id, packet_revision)
        return CuratedEvidence(packet_revision, coverage_status, claim_count)

    def _require_model(self, status: Any) -> None:
        mode = status.execution_mode
        if mode == "agent_led":
            if self.evidence_preparation.semantic.host_artifact_supplier is None:
                raise CuratedEvidenceError(
                    "an agent_led run needs an explicit HostArtifactSupplier"
                )
            return
        if mode != "autonomous_local":
            raise CuratedEvidenceError(
                f"evidence cannot be prepared in execution mode {mode}"
            )
        base_url = str(self.config.generative_url or "").rstrip("/")
        model = str(self.config.generative_model or "").strip()
        if not base_url or not model:
            raise CuratedEvidenceNotNow(
                "GENERATIVE_URL and GENERATIVE_MODEL must be set to check the evidence"
            )
        probe = model_gateway.probe_local(base_url, self.config.generative_api_key)
        if probe.get("status") != "available":
            raise CuratedEvidenceNotNow(
                "the local model cannot be reached: "
                f"{probe.get('error') or 'readiness probe failed'}"
            )
        models = [str(value) for value in probe.get("models", ()) if value]
        if models and model not in models:
            raise CuratedEvidenceNotNow(
                f"the local endpoint does not serve the configured model {model!r}"
            )

    def _research_spec(self, run_id: UUID) -> dict[str, Any]:
        with self.uow_factory() as uow:
            record = uow.runs.get_research_spec(run_id)
        if record is None or not isinstance(record.get("payload"), dict):
            raise CuratedEvidenceError("current ResearchSpec is unavailable")
        return record

    @staticmethod
    def _database_research_spec_id(spec_record: dict[str, Any]) -> UUID:
        try:
            return UUID(str(spec_record["id"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise CuratedEvidenceError(
                "ResearchSpec has no valid PostgreSQL row identity"
            ) from exc

    def _coverage_items(
        self, run_id: UUID, spec: dict[str, Any], execution_mode: str
    ) -> list[dict[str, Any]]:
        self.coverage.create_items_from_spec(
            run_id,
            spec,
            execution_mode=execution_mode,
            idempotency_key=f"curated-synthesis:coverage:{run_id}",
        )
        ledger = self.coverage.rebuild_projection(
            run_id,
            idempotency_key=f"curated-synthesis:projection:{run_id}",
        )
        return [
            {
                "coverage_item_id": str(item.coverage_item_id),
                "item_type": item.item_type.value,
                "subject_id": item.subject_id,
                "status": item.status.value,
                "candidate_ids": [str(value) for value in item.candidate_ids],
                "snapshot_ids": [str(value) for value in item.snapshot_ids],
                "passage_ids": [str(value) for value in item.passage_ids],
                "freshness_status": item.freshness_status.value,
                "text": item.remaining_gap,
            }
            for item in ledger.items
        ]

    def _sealed_assets(self, run_id: UUID, seal: Any) -> list[ExtractedAssetRecord]:
        """Bind sealed membership to the persisted acquisition records.

        The seal owns candidate, snapshot, and chunk membership. URLs come only
        from the acquisition record because exact-source authority relies on them.
        """
        by_subject = {
            str(item["id"]): item
            for item in self.promotion.list_assets(run_id)
            if item.get("id") is not None
        }
        with self.uow_factory() as uow:
            acquired = {
                record.snapshot_id: record
                for record in uow.snapshots.resume_assets_for_run(run_id)
            }
        result: list[ExtractedAssetRecord] = []
        for ordinal, member in enumerate(seal.members):
            subject = by_subject.get(str(member.subject_id))
            if subject is None or not subject.get("candidate_id"):
                raise CuratedEvidenceError(
                    f"sealed subject {member.subject_id} lacks candidate provenance"
                )
            if str(subject.get("snapshot_id")) != str(member.snapshot_id):
                raise CuratedEvidenceError(
                    f"sealed subject {member.subject_id} snapshot provenance changed"
                )
            record = acquired.get(UUID(str(member.snapshot_id)))
            if record is None:
                raise CuratedEvidenceError(
                    f"sealed subject {member.subject_id} lacks acquisition provenance"
                )
            result.append(
                replace(
                    record,
                    candidate_id=UUID(str(subject["candidate_id"])),
                    chunk_ids=tuple(UUID(str(value)) for value in member.chunk_ids),
                    ordinal=ordinal,
                )
            )
        return result

    def _current_packet(
        self,
        run_id: UUID,
        *,
        research_spec_id: UUID,
        seal: Any,
    ) -> int | None:
        with self.uow_factory() as uow:
            packet = uow.evidence_packets.get_evidence_packet(run_id)
            if packet is None:
                return None
            if UUID(str(packet.research_spec_id)) != research_spec_id:
                return None
            packet_items = [
                *packet.payload.get("passages", ()),
                *packet.payload.get("omitted_passages", ()),
            ]
            packet_passages = {
                UUID(str(item["passage_id"]))
                for item in packet_items
                if item.get("passage_id")
            }
            if not packet_passages or not packet_passages.issubset(set(seal.chunk_ids)):
                return None
            with uow.connection.cursor() as cursor:
                cursor.execute(
                    """SELECT payload FROM research_events
                         WHERE run_id=%s AND event_type='curated_evidence_prepared'
                           AND payload->>'packet_revision'=%s
                         ORDER BY sequence_number DESC,id DESC LIMIT 1""",
                    (run_id, str(packet.packet_revision)),
                )
                marker_row = cursor.fetchone()
        marker = marker_row[0] if marker_row is not None else None
        if not isinstance(marker, dict):
            return None
        if (
            marker.get("membership_sha256") != seal.membership_sha256
            or marker.get("policy_version") != self.POLICY_VERSION
            or marker.get("research_spec_id") != str(research_spec_id)
        ):
            return None
        return int(packet.packet_revision)

    def _packet_coverage(self, run_id: UUID, packet_revision: int) -> tuple[str, int]:
        """Return the packet's sealed coverage status and its number of claims."""

        with self.uow_factory() as uow:
            packet = uow.evidence_packets.get_evidence_packet(run_id, packet_revision)
            if packet is None:
                raise CuratedEvidenceError(
                    f"evidence packet revision {packet_revision} is unavailable"
                )
            snapshot = uow.coverage.get_snapshot(run_id, packet.coverage_revision)
        ledger = (snapshot or {}).get("ledger") or {}
        return (
            str(ledger.get("overall_status") or "unassessed"),
            len(packet.payload.get("claims", ())),
        )

    def _record_prepared_packet(
        self,
        run_id: UUID,
        *,
        packet_revision: int,
        research_spec_id: UUID,
        membership_sha256: str,
    ) -> None:
        with self.uow_factory() as uow:
            uow.runs.append_event(
                run_id,
                "curated_evidence_prepared",
                "system",
                f"curated-evidence:{run_id}:{packet_revision}:{self.POLICY_VERSION}",
                actor_identifier="CuratedEvidenceService",
                payload={
                    "packet_revision": packet_revision,
                    "research_spec_id": str(research_spec_id),
                    "membership_sha256": membership_sha256,
                    "policy_version": self.POLICY_VERSION,
                },
            )


__all__ = [
    "CuratedEvidence",
    "CuratedEvidenceError",
    "CuratedEvidenceService",
    "CuratedEvidenceNotNow",
]
