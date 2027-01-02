"""The stage that reads the pages a search round chose.

Each candidate provider call is independently bounded and audited before any
blob/corpus ingestion occurs.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4


from ..outage import report_outage
from .acquisition.adapters.bounded_firecrawl import (
    firecrawl_gave_no_reply,
    firecrawl_is_unreachable,
)
from .acquisition.ports import CandidateScrapeAdapter
from .assessment.coverage import CoverageService
from .config import StoreConfig
from .run_pauses import NO_PAGE_REPLY, may_pause
from .run_service import ResearchRunService
from .domain import IngestRequest, SearchAdapterResult, utcnow
from .orchestrator import (
    _extraction_failure_class,
)
from .postgres import one_transaction
from .read_models import ExtractedAssetRecord, extracted_asset_to_dict
from .provider_preflight import (
    CandidatePreflightChecker,
    CandidatePreflightResult,
    extract_html,
    extract_markdown,
    extract_response_metadata,
    redact_error_text,
)
from .stages import ContextKeys, StageResult

logger = logging.getLogger(__name__)

# As many as the local Firecrawl opens in its browser at once. With one at a time, a
# single slow page would hold up all the others.
PAGES_AT_ONCE = 4
_TERMINAL_PREFLIGHT_CLASSES = frozenset(
    {
        "unsuitable_url",
        "empty_content",
        "anti_bot",
        "unsupported_content_type",
        "http_error",
        "timeout",
        "provider_error",
        "malformed",
        "transient",
    }
)


def _metadata_preflight(metadata: Mapping[str, Any]) -> CandidatePreflightResult | None:
    raw = metadata.get("preflight") or metadata.get("_preflight")
    if isinstance(raw, Mapping) and raw.get("classification"):
        return CandidatePreflightResult.from_metadata(raw)

    classification = metadata.get("preflight_classification")
    if not classification:
        return None
    classification = str(classification)
    terminal = metadata.get("preflight_terminal")
    if terminal is None:
        terminal = (
            classification in _TERMINAL_PREFLIGHT_CLASSES
            and classification != "suitable"
        )
    return CandidatePreflightResult(
        classification=classification,
        reason_code=str(metadata.get("preflight_reason_code") or classification),
        reason=redact_error_text(
            metadata.get("preflight_reason") or f"preflight {classification}"
        ),
        failure_stage=str(
            metadata.get("preflight_failure_stage") or "candidate_preflight"
        ),
        http_status=_safe_int(
            metadata.get("preflight_http_status")
            or (metadata.get("firecrawl") or {}).get("status_code")
        ),
        content_type=_safe_str(metadata.get("preflight_content_type")),
        elapsed_seconds=_safe_float(metadata.get("preflight_elapsed_seconds")),
        provider_operation_seconds=_safe_float(
            metadata.get("preflight_provider_operation_seconds")
        ),
        cancelled=bool(metadata.get("preflight_cancelled", False)),
        retryable=bool(metadata.get("preflight_retryable", False)),
        terminal=bool(terminal),
    )


def _apply_preflight_metadata(
    metadata: dict[str, Any], outcome: CandidatePreflightResult
) -> None:
    metadata.update(
        {
            "preflight_classification": outcome.classification,
            "preflight_terminal": outcome.terminal,
            "preflight_cancelled": outcome.cancelled,
            "preflight_retryable": outcome.retryable,
            "preflight_reason_code": outcome.reason_code,
            "preflight_reason": redact_error_text(outcome.reason),
            "preflight_failure_stage": outcome.failure_stage,
            "preflight_http_status": outcome.http_status,
            "preflight_content_type": outcome.content_type,
            "preflight_elapsed_seconds": outcome.elapsed_seconds,
            "preflight_provider_operation_seconds": (
                outcome.provider_operation_seconds
            ),
        }
    )


def _failure_class(classification: str) -> str:
    return {
        "unsuitable_url": "malformed",
        "empty_content": "empty_content",
        "anti_bot": "anti_bot",
        "unsupported_content_type": "unsupported_format",
        "http_error": "http_error",
        "timeout": "timeout",
        "transient": "network",
        "provider_error": "internal",
        "malformed": "malformed",
    }.get(classification, "internal")


def _audit_message(outcome: CandidatePreflightResult) -> str:
    elapsed = (
        f"{outcome.elapsed_seconds:.6f}"
        if outcome.elapsed_seconds is not None
        else "unknown"
    )
    return redact_error_text(
        "preflight failure; "
        f"class={outcome.classification}; reason_code={outcome.reason_code}; "
        f"stage={outcome.failure_stage}; elapsed_seconds={elapsed}; "
        f"cancelled={str(outcome.cancelled).lower()}; reason={outcome.reason}",
        max_chars=1000,
    )


def _safe_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _safe_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _safe_str(value: Any) -> str | None:
    return str(value) if value is not None else None


def _not_saved(exc: Exception) -> str:
    return f"authoritative corpus ingestion failed: {redact_error_text(exc)}"


@dataclass
class _ReadPage:
    """One page after reading: either ``item["request"]`` or a ``failure``."""

    item: dict[str, Any]
    candidate_id: UUID
    requested_url: str
    requested_format: str
    started_at: datetime
    ended_at: datetime | None = None
    raw: bytes | None = None
    failure: CandidatePreflightResult | None = None
    no_reply: str | None = None
    read_by: str | None = None


class BoundedExtractionStage:
    """Read the chosen pages one at a time and save each as soon as it is read."""

    def __init__(
        self,
        run_service: ResearchRunService,
        coverage_service: CoverageService,
        config: StoreConfig,
        corpus_service: Any | None = None,
        extraction_service: Any | None = None,
        *,
        scrape_adapter: CandidateScrapeAdapter | None = None,
    ) -> None:
        self.run_service = run_service
        self.coverage_service = coverage_service
        self.config = config
        self.corpus_service = corpus_service
        self.extraction_service = extraction_service
        self.preflight_checker = CandidatePreflightChecker()
        self.scrape_adapter = scrape_adapter

    def execute(
        self,
        run_id: UUID,
        run_revision: int,
        coverage_revision: int | None,
        run_state: str,
        context: dict[str, Any],
    ) -> StageResult:
        if run_state not in ("extracting", "coverage_review"):
            return StageResult.failed(
                "extraction",
                f"extraction stage requires extracting/coverage_review state, got {run_state}",
            )
        requests = list(context.get("raw_ingest_requests") or [])
        already_stored = int(context.get("pages_already_stored") or 0)
        if not self.corpus_service or not self.extraction_service:
            return StageResult.failed(
                "extraction", "authoritative corpus/extraction services unavailable"
            )
        if not requests and "pages_already_stored" not in context:
            return StageResult.failed(
                "extraction", "candidates contain no authoritative acquisition records"
            )
        if any(not item.get("metadata", {}).get("candidate_id") for item in requests):
            return StageResult.failed(
                "extraction", "extraction request is missing candidate provenance"
            )
        external_id = self.run_service.status(run_id=run_id).external_id
        if not external_id:
            return StageResult.failed(
                "extraction", "research run has no external ID for asset linkage"
            )

        adapter = context.get("_candidate_scrape_adapter") or self.scrape_adapter
        targets = context.get("candidate_coverage_items", {})
        exact_targets = {
            str(item["coverage_item_id"])
            for item in context.get("coverage_items", ())
            if item.get("item_type") == "exact_source_requirement"
        }
        pages: list[_ReadPage] = []
        stored: list[ExtractedAssetRecord] = []

        def save(page: _ReadPage) -> None:
            # Everything about one page is saved together. A run killed here has
            # either the whole page or no trace of it, and reads it again.
            with one_transaction(self.run_service.uow_factory):
                asset = self._save_page(run_id, external_id, page, targets)
            if asset is not None:
                stored.append(replace(asset, ordinal=len(stored)))

        # Each page is saved as soon as it has been read, so a run that is killed
        # loses only the pages it was working on.
        with ThreadPoolExecutor(PAGES_AT_ONCE) as pool:
            reads = [
                pool.submit(
                    copy_context().run,
                    self._read_page,
                    item,
                    adapter,
                    exact_source=item.get("exact_source") is True
                    or not exact_targets.isdisjoint(
                        targets.get(str(item["metadata"]["candidate_id"]), ())
                    ),
                )
                for item in requests
            ]
            try:
                for read in as_completed(reads):
                    page = read.result()
                    pages.append(page)
                    if page.no_reply:
                        continue
                    try:
                        save(page)
                    except Exception as exc:  # noqa: BLE001
                        return StageResult.failed("extraction", _not_saved(exc))
            finally:
                pool.shutdown(wait=False, cancel_futures=True)
        # One page without a reply may be a slow site. If no page of the round got
        # one, Firecrawl is the likely cause, and the pages are worth another try.
        silent = [page for page in pages if page.no_reply]
        if silent and len(silent) == len(pages) and not already_stored:
            reason = f"none of {len(pages)} pages got a reply: {silent[-1].no_reply}"
            if may_pause(self.run_service.uow_factory, run_id, NO_PAGE_REPLY, reason):
                report_outage("Firecrawl", reason)
        for page in silent:
            try:
                save(page)
            except Exception as exc:  # noqa: BLE001
                return StageResult.failed("extraction", _not_saved(exc))

        cancelled = sum(bool(page.failure and page.failure.cancelled) for page in pages)
        terminal = sum(page.failure is not None for page in pages)
        context.setdefault("extracted_assets", []).extend(stored)
        context[ContextKeys.EXTRACTION_SUCCESS_COUNT] = len(stored)
        context[ContextKeys.EXTRACTION_ATTEMPTS] = len(requests)
        context["cancelled_extraction_count"] = cancelled
        context["preflight_terminal_count"] = terminal
        context["successful_extraction_count"] = int(
            context.get("successful_extraction_count", 0)
        ) + len(stored)

        found_any = bool(stored or already_stored)
        next_state = "indexing" if found_any else "coverage_review"
        self.run_service.transition(
            run_id,
            next_state,
            expected_revision=run_revision,
            idempotency_key=f"stage:extraction:{run_id}:{uuid4()}",
            actor_type="orchestrator",
            actor_identifier="BoundedExtractionStage",
            triggering_event=f"run.{next_state}",
            reason=(
                f"extraction succeeded for {len(stored) + already_stored} sources"
                if found_any
                else "no successful bounded extractions, reviewing coverage"
            ),
        )
        return StageResult.ok(
            "extraction",
            f"{len(stored)} successful extractions",
            details={
                ContextKeys.EXTRACTION_SUCCESS_COUNT: len(stored),
                ContextKeys.EXTRACTION_ATTEMPTS: len(requests),
                "cancelled_extraction_count": cancelled,
                "preflight_terminal_count": terminal,
                "extracted_assets": [
                    extracted_asset_to_dict(asset) for asset in stored
                ],
            },
        )

    def _read_page(
        self,
        original: Mapping[str, Any],
        adapter: CandidateScrapeAdapter | None,
        *,
        exact_source: bool,
    ) -> _ReadPage:
        """Fetch one page and judge it, without touching the database."""
        item = dict(original)
        metadata = dict(item.get("metadata", {}))
        item["metadata"] = metadata
        request: IngestRequest | None = item.get("request")
        requested_url = str(
            request.requested_url
            if request is not None
            else item.get("requested_url") or "unknown:"
        )
        page = _ReadPage(
            item=item,
            candidate_id=UUID(str(metadata["candidate_id"])),
            requested_url=requested_url,
            requested_format="markdown,rawHtml" if request is None else "markdown",
            started_at=utcnow(),
        )
        outcome = _metadata_preflight(metadata)
        if request is None and (outcome is None or not outcome.terminal):
            if adapter is None:
                raise ValueError(
                    "bounded candidate extraction requires an explicit "
                    "CandidateScrapeAdapter"
                )
            result = adapter.scrape_url(
                requested_url, include_temporal_sidecar=True, exact_source=exact_source
            )
            if firecrawl_is_unreachable(result.transport_error):
                report_outage("Firecrawl", result.transport_error)
            if firecrawl_gave_no_reply(result.transport_error) or (
                result.transport_metadata.get("timeout_reason")
            ):
                page.no_reply = redact_error_text(result.transport_error)
            page.ended_at = result.responded_at
            page.raw = result.raw_payload
            page.read_by = result.transport_metadata.get("read_by")
            raw_preflight = result.transport_metadata.get("preflight")
            outcome = (
                CandidatePreflightResult.from_metadata(raw_preflight)
                if isinstance(raw_preflight, Mapping)
                else self.preflight_checker.check(result)
            )
            if not outcome.terminal:
                provider_data = json.loads(result.raw_payload)
                markdown = extract_markdown(provider_data)
                html = extract_html(provider_data)
                if not isinstance(markdown, str) or not markdown.strip():
                    outcome = CandidatePreflightResult(
                        classification="empty_content",
                        reason_code="missing_usable_content",
                        reason="bounded provider result had no usable markdown",
                        failure_stage="content_suitability",
                        http_status=result.http_status,
                        elapsed_seconds=_safe_float(
                            result.transport_metadata.get("elapsed_seconds")
                        ),
                        cancelled=True,
                        terminal=True,
                    )
                else:
                    provider_metadata = extract_response_metadata(provider_data)
                    if isinstance(html, str) and html.strip():
                        metadata["_temporal_provenance_sidecar"] = {
                            "content": html,
                            "mime_type": "text/html",
                            "source": "firecrawl_raw_html",
                        }
                    request = IngestRequest(
                        requested_url=requested_url,
                        final_url=provider_metadata.get("url")
                        or provider_metadata.get("sourceURL")
                        or requested_url,
                        content=markdown.encode("utf-8"),
                        normalized_content=markdown.encode("utf-8"),
                        mime_type="text/markdown",
                        title=item.get("title") or provider_metadata.get("title"),
                        http_status=result.http_status,
                        firecrawl_version="cli-1.19.27",
                        crawl_options={
                            "operation": "bounded candidate scrape",
                            "formats": ["markdown", "rawHtml"],
                            **({"read_by": page.read_by} if page.read_by else {}),
                        },
                        metadata=metadata,
                    )
        elif outcome is None and request is not None:
            text = request.content.decode("utf-8", errors="replace")
            outcome = self.preflight_checker.check(
                SearchAdapterResult(
                    raw_payload=json.dumps({"markdown": text}).encode(),
                    http_status=request.http_status,
                )
            )
        if outcome is not None:
            _apply_preflight_metadata(metadata, outcome)
            if outcome.terminal:
                page.failure = outcome
                item.pop("request", None)
                item["error"] = _audit_message(outcome)
                return page
        item["request"] = request
        return page

    def _save_page(
        self,
        run_id: UUID,
        external_id: str,
        page: _ReadPage,
        targets: Mapping[str, list[str]],
    ) -> ExtractedAssetRecord | None:
        """Record one page read and what it gave. Runs in one transaction."""
        attempts, corpus = self.extraction_service, self.corpus_service
        if attempts is None or corpus is None:
            raise RuntimeError("corpus and extraction services are required")
        failure = page.failure
        attempt_id = attempts.create_attempt(
            candidate_id=page.candidate_id,
            run_id=run_id,
            method="browser_capable" if page.read_by else "firecrawl_main_content",
            method_version=page.read_by or "cli-1.19.27",
            requested_format=page.requested_format,
            start_time=page.started_at,
        )
        item = page.item
        item["extraction_attempt_id"] = attempt_id
        item["requested_url"] = page.requested_url
        raw_blob = normalized_blob = None
        if failure is not None:
            attempts.complete_attempt(
                attempt_id=attempt_id,
                exit_status="cancelled" if failure.cancelled else "failed",
                failure_class=_failure_class(failure.classification),
                http_status=failure.http_status,
                backend_status=(
                    f"preflight:{failure.failure_stage}:{failure.reason_code}"
                )[:500],
                error_message=_audit_message(failure),
                end_time=page.ended_at,
            )
        else:
            request = item["request"]
            raw_blob = attempts.store_raw_blob(
                page.raw if page.raw is not None else request.content
            )
            normalized_blob = attempts.store_normalized_blob(
                request.normalized_content or request.content
            )
            item["_extraction_raw_blob"] = raw_blob
            item["_extraction_normalized_blob"] = normalized_blob
            item["request"] = replace(request, extraction_attempt_id=attempt_id)

        manifest = corpus.bounded_ingest_batch(
            invocation_id=f"extract:{run_id}:{attempt_id}",
            operation="orchestration_extract",
            requests=[item],
            research_run_external_id=external_id,
            metadata={
                "run_id": str(run_id),
                "authority": "firecrawl-cli-1.19.27",
                "bounded_preflight": True,
            },
        )
        (asset,) = manifest["assets"]
        succeeded = asset.get("status") == "complete"
        if succeeded and not (asset.get("snapshot_id") and asset.get("chunk_ids")):
            raise RuntimeError("complete corpus asset lacks snapshot/chunk identity")
        if failure is None:
            error = asset.get("error")
            attempts.complete_attempt(
                attempt_id=attempt_id,
                exit_status="succeeded" if succeeded else "failed",
                raw_blob=raw_blob,
                normalized_blob=normalized_blob,
                parser_used=self.config.parser_version if succeeded else None,
                failure_class=(
                    "none" if succeeded else _extraction_failure_class(error)
                ),
                http_status=item["metadata"].get("firecrawl", {}).get("status_code"),
                backend_status=asset.get("status"),
                error_message=redact_error_text(error) if error else None,
            )
        for item_id in targets.get(str(page.candidate_id), []):
            self.coverage_service.apply_extraction_attempted(
                run_id,
                UUID(item_id),
                source_url=page.requested_url,
                extraction_status="success" if succeeded else "failed",
                idempotency_key=f"extract:{run_id}:{page.candidate_id}:{item_id}",
            )
            if succeeded:
                self.coverage_service.apply_asset_acquired(
                    run_id,
                    UUID(item_id),
                    source_url=page.requested_url,
                    idempotency_key=f"acquired:{run_id}:{page.candidate_id}:{item_id}",
                )
        if succeeded:
            attempts.select_final_attempt(
                candidate_id=page.candidate_id,
                attempt_id=attempt_id,
                selection_reason="bounded authoritative Firecrawl markdown persisted",
            )
        corpus.finalize_ingestion_batch(
            manifest["batch_id"], "complete" if succeeded else "failed"
        )
        if not succeeded:
            return None
        return ExtractedAssetRecord.from_manifest_mapping(
            asset, candidate_id=page.candidate_id, extraction_attempt_id=attempt_id
        )


__all__ = ["BoundedExtractionStage"]
