"""Carry explicit temporal provenance into corpus ingestion.

The facade enriches only requests that carry search-candidate provenance
(either the direct-scrape ``direct_scrape.candidate_id`` nesting or the
orchestrator's top-level ``candidate_id``); every other request is
forwarded to the delegate untouched. Enrichment is the single canonical
implementation shared by the single- and batch-entry points, so the
orchestrator's bounded extraction path and direct scrape share it without
a second temporal normalization.
"""

from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import datetime
from typing import Any
from uuid import UUID

from .domain import IngestRequest
from .read_models import CandidateRecord
from .temporal_candidate import (
    canonical_temporal_signal_precision,
    extract_document_temporal_signals,
    only_page_labels,
    only_url_path_dates,
    parse_provider_datetime,
    resolve_consistent_temporal_values,
)

_BLOCKING_SIGNAL_STATUSES = {
    "explicit_provider_conflict",
    "explicit_provider_invalid",
    "explicit_conflict",
    "explicit_invalid",
}


class TemporalCorpusService:
    """Narrow CorpusService facade for candidate temporal propagation."""

    def __init__(self, delegate: Any, uow_factory: Any) -> None:
        self.delegate = delegate
        self.uow_factory = uow_factory

    def __getattr__(self, name: str) -> Any:
        return getattr(self.delegate, name)

    @staticmethod
    def _candidate_value(metadata: Any) -> str | UUID | None:
        if not isinstance(metadata, dict):
            return None
        direct = metadata.get("direct_scrape")
        value = direct.get("candidate_id") if isinstance(direct, dict) else None
        if not isinstance(value, (str, UUID)):
            value = metadata.get("candidate_id")
        return value if isinstance(value, (str, UUID)) else None

    def _load_candidate(self, candidate_id: UUID) -> CandidateRecord:
        with self.uow_factory() as uow:
            return uow.candidates.get_candidate(candidate_id)

    @staticmethod
    def _document_observation_source(signals: list[dict[str, Any]]) -> str:
        if only_url_path_dates(signals):
            return "url_path_date"
        if only_page_labels(signals):
            return "page_label"
        return "document"

    @staticmethod
    def _resolve_authority(
        observations: list[tuple[str, Any, str, str | None]],
        *,
        exclude_dates: set[str] | None = None,
    ) -> tuple[datetime | None, str, str]:
        """Resolve explicit observations without precedence-based guessing."""

        if exclude_dates:
            observations = [
                item
                for item in observations
                if (stamp := parse_provider_datetime(item[1])) is None
                or stamp.date().isoformat() not in exclude_dates
            ]
        for fallback_source in ("url_path_date", "page_label"):
            others = [item for item in observations if item[0] != fallback_source]
            if any(
                v or status in _BLOCKING_SIGNAL_STATUSES for _, v, status, _ in others
            ):
                observations = others
        parsed: list[tuple[str, Any, str | None]] = []
        invalid = False
        conflict = False
        for source, value, status, precision in observations:
            if status in _BLOCKING_SIGNAL_STATUSES:
                if "conflict" in status:
                    conflict = True
                else:
                    invalid = True
                continue
            if value in (None, ""):
                continue
            if parse_provider_datetime(value) is None:
                invalid = True
                continue
            parsed.append((source, value, precision))

        if invalid:
            return None, "explicit_invalid", "none"
        resolved = resolve_consistent_temporal_values(
            [(value, precision) for _, value, precision in parsed]
        )
        if conflict or (parsed and resolved is None):
            return None, "explicit_conflict", "none"
        if not parsed:
            return None, "unknown", "none"
        sources = {source for source, _, _ in parsed}
        if sources == {"candidate"}:
            authority = "explicit_provider_only"
        elif sources in ({"document"}, {"page_label"}):
            authority = "explicit_signal_only"
        elif sources == {"request"}:
            authority = "explicit_request_only"
        else:
            authority = "multiple_consistent_explicit"
        return resolved, "explicit_valid", authority

    def _enrich_request(
        self, request: IngestRequest, candidate_value: Any
    ) -> IngestRequest:
        candidate_id = UUID(str(candidate_value))
        candidate = self._load_candidate(candidate_id)
        signals = candidate.date_signals
        direct = request.metadata.get("direct_scrape") if request.metadata else None
        transport = direct.get("transport") if isinstance(direct, dict) else None
        transport = transport if isinstance(transport, dict) else {}
        firecrawl = request.metadata.get("firecrawl") if request.metadata else None
        source_context = {
            "requested_url": request.requested_url,
            "final_url": request.final_url,
            "source_url": firecrawl.get("source_url")
            if isinstance(firecrawl, dict)
            else None,
        }
        metadata = dict(request.metadata)
        raw_sidecar = metadata.pop("_temporal_provenance_sidecar", None)
        sidecar_document: dict[str, Any] = {}
        sidecar_descriptor: dict[str, Any] = {}
        sidecar_bytes = b""
        sidecar_mime_type = ""
        if isinstance(raw_sidecar, dict):
            sidecar_content = raw_sidecar.get("content")
            sidecar_mime_type = str(raw_sidecar.get("mime_type") or "").strip()
            if isinstance(sidecar_content, str):
                sidecar_bytes = sidecar_content.encode("utf-8")
            elif isinstance(sidecar_content, bytes):
                sidecar_bytes = sidecar_content
            if sidecar_bytes and sidecar_mime_type:
                sidecar_document = extract_document_temporal_signals(
                    sidecar_bytes,
                    mime_type=sidecar_mime_type,
                    source_context=source_context,
                )
                sidecar_descriptor = {
                    "source": str(raw_sidecar.get("source") or "provider_sidecar"),
                    "mime_type": sidecar_mime_type,
                    "sha256": hashlib.sha256(sidecar_bytes).hexdigest(),
                    "byte_length": len(sidecar_bytes),
                }

        document = extract_document_temporal_signals(
            request.content,
            mime_type=request.mime_type,
            transport_metadata=transport,
            source_context=source_context,
            known_build_dates=sidecar_document.get("build_dates", ()),
        )
        build_dates = set(document.get("build_dates", ())) | set(
            sidecar_document.get("build_dates", ())
        )

        candidate_publication = candidate.published_at
        candidate_publication_status = str(
            signals.get("publication_status")
            or (
                "previous_explicit_provider"
                if candidate_publication is not None
                else "unknown"
            )
        )
        candidate_publication_precision = canonical_temporal_signal_precision(
            signals.get("publication_signals") or []
        )
        document_publication = document.get("published_at")
        publication, publication_status, publication_authority = (
            self._resolve_authority(
                [
                    ("request", request.published_at, "explicit_request", None),
                    (
                        "candidate",
                        candidate_publication,
                        candidate_publication_status,
                        candidate_publication_precision,
                    ),
                    (
                        self._document_observation_source(
                            document.get("publication_signals") or []
                        ),
                        document_publication,
                        str(document.get("publication_status") or "unknown"),
                        canonical_temporal_signal_precision(
                            document.get("publication_signals") or []
                        ),
                    ),
                    (
                        self._document_observation_source(
                            sidecar_document.get("publication_signals") or []
                        ),
                        sidecar_document.get("published_at"),
                        str(sidecar_document.get("publication_status") or "unknown"),
                        canonical_temporal_signal_precision(
                            sidecar_document.get("publication_signals") or []
                        ),
                    ),
                ],
                exclude_dates=build_dates,
            )
        )

        candidate_update_raw = signals.get("updated_date")
        candidate_update_status = str(
            signals.get("update_status")
            or (
                "previous_explicit_provider"
                if candidate_update_raw not in (None, "")
                else "unknown"
            )
        )
        candidate_update_precision = canonical_temporal_signal_precision(
            signals.get("update_signals") or []
        )
        update_observations = [
            ("request", request.last_modified, "explicit_request", None),
            (
                "candidate",
                candidate_update_raw,
                candidate_update_status,
                candidate_update_precision,
            ),
            (
                "page_label"
                if only_page_labels(document.get("update_signals") or [])
                else "document",
                document.get("updated_at"),
                str(document.get("update_status") or "unknown"),
                canonical_temporal_signal_precision(
                    document.get("update_signals") or []
                ),
            ),
            (
                "document",
                sidecar_document.get("updated_at"),
                str(sidecar_document.get("update_status") or "unknown"),
                canonical_temporal_signal_precision(
                    sidecar_document.get("update_signals") or []
                ),
            ),
        ]
        update, update_status, update_authority = self._resolve_authority(
            update_observations, exclude_dates=build_dates
        )

        metadata["temporal_provenance"] = {
            "candidate_id": str(candidate_id),
            "published_at": publication.isoformat()
            if publication is not None
            else None,
            "updated_at": update.isoformat() if update is not None else None,
            "retrieved_at": request.retrieved_at.isoformat(),
            "publication_status": publication_status,
            "update_status": update_status,
            "candidate_publication_status": candidate_publication_status,
            "candidate_update_status": candidate_update_status,
            "document_publication_status": document.get("publication_status")
            or "unknown",
            "document_update_status": document.get("update_status") or "unknown",
            "candidate_publication_signals": signals.get("publication_signals", []),
            "candidate_update_signals": signals.get("update_signals", []),
            "document_publication_signals": document.get("publication_signals", []),
            "document_update_signals": document.get("update_signals", []),
            "sidecar_publication_status": sidecar_document.get(
                "publication_status", "unknown"
            ),
            "sidecar_update_status": sidecar_document.get("update_status", "unknown"),
            "sidecar_publication_signals": sidecar_document.get(
                "publication_signals", []
            ),
            "sidecar_update_signals": sidecar_document.get("update_signals", []),
            "temporal_sidecar": sidecar_descriptor,
            "structured_temporal_segments": [
                *(document.get("structured_temporal_segments") or []),
                *(sidecar_document.get("structured_temporal_segments") or []),
            ],
            "publication_authority": publication_authority,
            "update_authority": update_authority,
            "build_dates": sorted(build_dates),
            "retrieval_is_publication": False,
            "retrieval_is_update": False,
        }
        return replace(
            request,
            published_at=publication,
            last_modified=update.isoformat() if update is not None else None,
            metadata=metadata,
        )

    def prepare_ingest(self, request: IngestRequest) -> Any:
        candidate_value = self._candidate_value(request.metadata)
        if not candidate_value:
            return self.delegate.prepare_ingest(request)
        return self.delegate.prepare_ingest(
            self._enrich_request(request, candidate_value)
        )

    def _enrich_batch_item(self, item: Any) -> Any:
        if isinstance(item, IngestRequest):
            request = item
            container: Any = None
        elif isinstance(item, dict):
            request = item.get("request")
            container = item
        else:
            return item
        if not isinstance(request, IngestRequest):
            return item
        candidate_value = self._candidate_value(request.metadata)
        if not candidate_value:
            return item
        enriched = self._enrich_request(request, candidate_value)
        if container is None:
            return enriched
        return {
            **container,
            "request": enriched,
            "metadata": dict(enriched.metadata),
        }

    def ingest_batch(
        self,
        invocation_id: str,
        operation: str,
        requests: list,
        *,
        research_run_external_id: str | None = None,
        metadata: dict | None = None,
    ) -> dict:
        return self.delegate.ingest_batch(
            invocation_id,
            operation,
            [self._enrich_batch_item(item) for item in requests],
            research_run_external_id=research_run_external_id,
            metadata=metadata,
        )

    def bounded_ingest_batch(
        self,
        invocation_id: str,
        operation: str,
        requests: list,
        *,
        research_run_external_id: str | None = None,
        metadata: dict | None = None,
    ) -> dict:
        return self.delegate.bounded_ingest_batch(
            invocation_id,
            operation,
            [self._enrich_batch_item(item) for item in requests],
            research_run_external_id=research_run_external_id,
            metadata=metadata,
        )


__all__ = ["TemporalCorpusService"]
