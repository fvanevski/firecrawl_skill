"""Concrete PostgreSQL implementation of the ResumeStatePort.

This module provides a read-only reader that coordinates canonical Phase-3
repositories via the unit of work to satisfy the narrow state queries needed
by the resume lifecycle. It contains no workflow policy and no raw SQL.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import UUID

from .coverage_gap_authority import EVIDENCE_OUTCOME_EVENTS, active_coverage_gap
from .orchestration.ports import ResumeCounts
from .read_models import ExtractedAssetRecord
from .smart_result import AcquisitionAttemptCensus

if TYPE_CHECKING:
    from .selected_pages import PagesToRead

_MAX_CENSUS_ATTEMPTS = 1000
_MAX_UNSUCCESSFUL_DETAILS = 50


class PostgresResumeStateReader:
    """Read-only PostgreSQL adapter implementing ``ResumeStatePort``."""

    def __init__(self, uow_factory: Any) -> None:
        self._uow_factory = uow_factory

    def counts(self, run_id: UUID) -> ResumeCounts:
        with self._uow_factory() as uow:
            waves = uow.runs.count_acquisition_waves(run_id)
            attempts = uow.extraction_attempts.count_for_run(run_id)
            assets = uow.snapshots.count_run_assets(run_id)
        return ResumeCounts(
            waves=waves,
            attempts=attempts,
            assets=assets,
        )

    def attempt_census(self, run_id: UUID) -> AcquisitionAttemptCensus:
        """Build one durable extraction-attempt census without replay side effects."""
        with self._uow_factory() as uow:
            attempted = int(uow.extraction_attempts.count_for_run(run_id))
            if attempted > _MAX_CENSUS_ATTEMPTS:
                raise ValueError(
                    "run extraction-attempt census exceeds the supported bounded size"
                )
            attempts = uow.extraction_attempts.list_attempts_for_run(
                run_id,
                limit=_MAX_CENSUS_ATTEMPTS,
                offset=0,
            )
            if len(attempts) != attempted:
                raise ValueError(
                    "run extraction-attempt census changed during authoritative read"
                )

            attempts.sort(
                key=lambda item: (
                    str(item.get("start_time") or ""),
                    str(item.get("id") or ""),
                )
            )
            succeeded = 0
            failure_counts: dict[str, int] = {}
            unsuccessful_details: list[dict[str, Any]] = []
            for attempt in attempts:
                if str(attempt.get("exit_status") or "") == "succeeded":
                    succeeded += 1
                    continue

                failure_class = str(
                    attempt.get("failure_class")
                    or attempt.get("exit_status")
                    or "unknown"
                )
                failure_counts[failure_class] = failure_counts.get(failure_class, 0) + 1
                if len(unsuccessful_details) >= _MAX_UNSUCCESSFUL_DETAILS:
                    continue
                candidate_id = attempt.get("candidate_id")
                target_url = None
                if candidate_id:
                    try:
                        candidate = uow.candidates.get_candidate(
                            candidate_id, run_id=run_id
                        )
                    except (KeyError, ValueError):
                        candidate = None
                    if candidate:
                        target_url = candidate.canonical_url or candidate.original_url
                unsuccessful_details.append(
                    {
                        "attempt_id": str(attempt.get("id") or ""),
                        "candidate_id": (
                            str(candidate_id) if candidate_id is not None else None
                        ),
                        "target_url": target_url,
                        "exit_status": str(attempt.get("exit_status") or "unknown"),
                        "failure_class": failure_class,
                    }
                )

        unsuccessful = attempted - succeeded
        return AcquisitionAttemptCensus(
            attempted=attempted,
            succeeded=succeeded,
            unsuccessful=unsuccessful,
            failure_counts=dict(sorted(failure_counts.items())),
            unsuccessful_attempts=tuple(unsuccessful_details),
        )

    def authorized_queries(self, run_id: UUID) -> list[dict[str, Any]]:
        """Return accepted search proposals in persisted ascending revision order."""
        with self._uow_factory() as uow:
            return uow.strategy_revisions.list_accepted_search_proposals(run_id)

    def pages_to_read(self, run_id: UUID) -> PagesToRead:
        from .run_service import ResearchRunService
        from .selected_pages import pages_to_read

        return pages_to_read(ResearchRunService(self._uow_factory), run_id)

    def evidence_is_due(self, run_id: UUID) -> bool:
        with self._uow_factory() as uow:
            return uow.runs.evidence_is_due(run_id, EVIDENCE_OUTCOME_EVENTS)

    def assets(self, run_id: UUID) -> list[ExtractedAssetRecord]:
        with self._uow_factory() as uow:
            records = uow.snapshots.resume_assets_for_run(run_id)
        return [record.for_resume(index) for index, record in enumerate(records)]

    def packet_revision(self, run_id: UUID) -> int:
        with self._uow_factory() as uow:
            packet = uow.evidence_packets.get_evidence_packet(run_id)
        if packet is None:
            from .orchestration.resume_support import SmartResumeError

            raise SmartResumeError("synthesizing run has no EvidencePacket")
        return packet.packet_revision

    def _active_gap(self, run_id: UUID, kind: str) -> dict[str, Any] | None:
        with self._uow_factory() as uow:
            return active_coverage_gap(uow, run_id, kind)

    def temporal_coverage_gap(self, run_id: UUID) -> dict[str, Any] | None:
        return self._active_gap(run_id, "temporal_coverage_gap")

    def exact_source_coverage_gap(self, run_id: UUID) -> dict[str, Any] | None:
        return self._active_gap(run_id, "exact_source_coverage_gap")
