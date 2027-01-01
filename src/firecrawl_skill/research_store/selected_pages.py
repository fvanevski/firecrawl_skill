"""Which pages a round chose, and which of them still have to be read.

The accepted page-selection check is the record of the choice. A new run and a
resumed one both read it here, so neither depends on what a process remembers.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any
from uuid import UUID

from .bounded_orchestrator import _apply_preflight_metadata, _audit_message, _safe_int
from .candidate_policy_service import CandidatePolicyService
from .domain import IngestRequest, SearchAdapterResult
from .provider_preflight import (
    CandidatePreflightChecker,
    CandidatePreflightResult,
    validate_candidate_url,
)
from .read_models import CandidateOccurrenceRecord, CandidateRecord

_MAX_ATTEMPTS = 1000
DIRECT_EXACT_SOURCE_REASON = "exact_source_requirement"


@dataclass(frozen=True)
class Selection:
    """One accepted choice of pages, in reading order."""

    rankings: dict[str, dict[str, Any]]
    occurrences: list[CandidateOccurrenceRecord | CandidateRecord]
    coverage_items: dict[str, list[str]]


@dataclass(frozen=True)
class PagesToRead:
    requests: list[dict[str, Any]]
    coverage_items: dict[str, list[str]]
    already_stored: int


def restore_selection(
    run_service: Any, run_id: UUID, scope: Mapping[str, Any]
) -> Selection:
    """Rebuild a selection from its saved check, or raise ``ValueError``."""
    raw_rankings = scope.get("ranked_candidates")
    raw_selected = scope.get("selected_candidate_ids")
    if not isinstance(raw_rankings, list) or not isinstance(raw_selected, list):
        raise ValueError("saved page selection is incomplete")  # noqa: TRY004
    rankings = {str(UUID(str(row["candidate_id"]))): dict(row) for row in raw_rankings}
    selected = [str(UUID(str(value))) for value in raw_selected]
    chosen = {
        key: row for key, row in rankings.items() if row.get("decision") == "selected"
    }
    if (
        len(rankings) != len(raw_rankings)
        or set(chosen) != set(selected)
        or [chosen[key].get("selected_ordinal") for key in selected]
        != list(range(len(selected)))
    ):
        raise ValueError("saved page selection contradicts itself")
    occurrences: list[CandidateOccurrenceRecord | CandidateRecord] = []
    coverage_items = {}
    for key in selected:
        row = chosen[key]
        candidate_id = UUID(key)
        raw_occurrence_id = row.get("candidate_occurrence_id")
        raw_response_id = row.get("search_response_id")
        candidate = run_service.get_candidate_record(candidate_id, run_id=run_id)
        if (
            raw_occurrence_id is None
            and raw_response_id is None
            and row.get("decision_reason") == DIRECT_EXACT_SOURCE_REASON
        ):
            occurrences.append(candidate)
        else:
            occurrence_id = UUID(str(raw_occurrence_id))
            response_id = UUID(str(raw_response_id))
            matches = [
                item
                for item in run_service.list_candidate_occurrence_records(
                    candidate_id, run_id=run_id
                )
                if item.occurrence_id == occurrence_id
                and item.search_response_id == response_id
            ]
            if len(matches) != 1:
                raise ValueError("a selected page is missing from the stored results")
            occurrences.append(
                replace(matches[0], canonical_url=candidate.canonical_url)
            )
        coverage_items[key] = [
            str(UUID(str(value))) for value in row.get("coverage_item_ids", ())
        ]
    return Selection(rankings, occurrences, coverage_items)


def page_request(
    page: CandidateOccurrenceRecord | CandidateRecord,
    checker: CandidatePreflightChecker,
) -> dict[str, Any]:
    """Describe one page to read, with its text if the search returned it."""
    if isinstance(page, CandidateRecord):
        url = page.canonical_url or page.original_url
        metadata: dict[str, Any] = {
            "candidate_id": str(page.candidate_id),
            "firecrawl": {
                "scrape_id": None,
                "source_url": url,
                "status_code": None,
            },
        }
        preflight = validate_candidate_url(str(url or ""))
        if preflight is not None:
            _apply_preflight_metadata(metadata, preflight)
        item: dict[str, Any] = {
            "requested_url": str(url or "unknown:"),
            "title": page.title,
            "metadata": metadata,
            "exact_source": True,
        }
        if preflight is not None and preflight.terminal:
            item["error"] = _audit_message(preflight)
        return item
    raw_item = page.raw_item if isinstance(page.raw_item, Mapping) else {}
    provider_metadata = raw_item.get("metadata") or {}
    url = page.canonical_url or page.original_url or page.source_url or page.final_url
    status = _safe_int(provider_metadata.get("statusCode"))
    metadata: dict[str, Any] = {
        "candidate_id": str(page.candidate_id),
        "candidate_occurrence_id": str(page.occurrence_id),
        "search_response_id": str(page.search_response_id),
        "firecrawl": {
            "scrape_id": provider_metadata.get("scrapeId"),
            "source_url": provider_metadata.get("sourceURL") or url,
            "status_code": provider_metadata.get("statusCode"),
        },
    }
    raw_preflight = provider_metadata.get("_preflight")
    preflight = (
        CandidatePreflightResult.from_metadata(raw_preflight)
        if isinstance(raw_preflight, Mapping)
        else validate_candidate_url(str(url or ""))
    )
    markdown = raw_item.get("markdown")
    if preflight is None and isinstance(markdown, str):
        preflight = checker.check(
            SearchAdapterResult(
                raw_payload=json.dumps({"markdown": markdown}).encode(),
                http_status=status,
                transport_metadata={
                    "content_type": provider_metadata.get("contentType")
                    or provider_metadata.get("content_type")
                },
            )
        )
    if preflight is not None:
        _apply_preflight_metadata(metadata, preflight)
    item: dict[str, Any] = {
        "requested_url": str(url or "unknown:"),
        "title": page.title,
        "metadata": metadata,
    }
    if preflight is None:
        return item
    if preflight.terminal:
        item["error"] = _audit_message(preflight)
    elif isinstance(markdown, str) and markdown.strip():
        item["request"] = IngestRequest(
            requested_url=str(url),
            final_url=provider_metadata.get("url")
            or provider_metadata.get("sourceURL")
            or str(url),
            content=markdown.encode("utf-8"),
            normalized_content=markdown.encode("utf-8"),
            mime_type="text/markdown",
            title=page.title,
            http_status=status,
            firecrawl_version="cli-1.19.27",
            crawl_options={
                "operation": "bounded candidate scrape",
                "formats": ["markdown"],
            },
            metadata=metadata,
        )
    return item


def pages_to_read(run_service: Any, run_id: UUID) -> PagesToRead:
    """Return this round's chosen pages that no finished attempt covers yet."""
    policy = CandidatePolicyService(run_service.uow_factory)
    settled = policy.settled_selection(run_id)
    if settled is None:
        raise ValueError("the run has no accepted page selection to read")
    selection = restore_selection(run_service, run_id, settled["scope"])
    with run_service.uow_factory() as uow:
        attempts = uow.extraction_attempts.list_attempts_for_run(
            run_id, limit=_MAX_ATTEMPTS
        )
        stored = {str(value) for value in uow.snapshots.completed_candidate_ids(run_id)}
    # An attempt without an end was cut off before its page was saved.
    finished = stored | {
        str(attempt["candidate_id"])
        for attempt in attempts
        if attempt.get("end_time") is not None
    }
    checker = CandidatePreflightChecker()
    return PagesToRead(
        requests=[
            page_request(page, checker)
            for page in selection.occurrences
            if str(page.candidate_id) not in finished
        ],
        coverage_items=selection.coverage_items,
        already_stored=len(stored & set(selection.coverage_items)),
    )


__all__ = [
    "DIRECT_EXACT_SOURCE_REASON",
    "PagesToRead",
    "Selection",
    "page_request",
    "pages_to_read",
    "restore_selection",
]
