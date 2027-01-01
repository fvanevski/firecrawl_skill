"""Deterministic PostgreSQL-authoritative retained-corpus review for issue #310."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from firecrawl_skill.research_domain import serialize_model
from firecrawl_skill.research_domain.models import MechanicalStatus, ResearchSpec

from .assessment.coverage import CoverageService
from .passage_ranking import share_between_pages
from .postgres_corpus_queries import RANKED_PASSAGES
from .evidence_preparation_service import (
    EvidencePreparationError,
    EvidencePreparationService,
)
from .exact_source_authority import (
    ExactSourceCoverageUnsatisfied,
    canonical_source_identity,
    is_low_authority_mirror_or_archive,
)
from .read_models import ExtractedAssetRecord
from .research_controller_contract import (
    ControllerBlockedError,
    ControllerConfig,
    bounded_text,
)
from .run_pauses import UNUSABLE_ANSWER, may_pause
from .run_service import ResearchRunService, RunStatus
from .semantic_service import SemanticCallService, UnusableModelAnswer
from .smart_orchestrator import PlanningBundle
from .temporal_coverage import TemporalCoverageUnsatisfied
from .url import canonicalize_url

_RETAINED_SELECTION_EVENT = "controller.retained_selection_recorded"
_RETAINED_EVALUATION_EVENT = "controller.retained_evaluation_recorded"
_MAX_EVENT_READ = 2
# A saved page read longer ago may be out of date, so the run reads it again.
SAVED_PAGE_MAX_AGE = timedelta(days=7)
# Minimum cross-encoder reranker score for a hybrid retained candidate to enter
# retained review; drops off-topic dense neighbors and un-reranked tail items.
MIN_RETAINED_RERANKER_SCORE = 0.25
# Minimum top reranker score needed to attempt pre-search LLM settlement in
# retained review; selections below this still carry over via with_retained_assets.
MIN_RETAINED_SETTLEMENT_SCORE = 0.35
# Maximum retained passages carried alongside freshly acquired pages when
# retained review was insufficient and the run proceeded to web acquisition.
MAX_CARRIED_RETAINED_ASSETS = 8

_is_low_authority_retained_url = is_low_authority_mirror_or_archive


def _filter_retained_candidates(
    candidates: Sequence[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    """Drop low-authority mirrors/archives and low-scoring hybrid/un-reranked tail items."""
    has_reranker = any(item.get("reranker_score") is not None for item in candidates)
    kept: list[Mapping[str, Any]] = []
    for item in candidates:
        if _is_low_authority_retained_url(str(item.get("url") or "")):
            continue
        if has_reranker:
            raw_score = item.get("reranker_score")
            if raw_score is None:
                continue
            try:
                score = float(raw_score)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(score) or score < MIN_RETAINED_RERANKER_SCORE:
                continue
        kept.append(item)
    return kept


def _retained_pre_gate_reason(
    selection: Sequence[Mapping[str, str]],
    spec: ResearchSpec,
    *,
    retained_only: bool = False,
) -> str | None:
    """Return a skip reason when retained evidence cannot plausibly settle the run.

    Skipped runs still persist ``selection`` so top retained passages carry over
    via ``with_retained_assets()`` after fresh acquisition, while avoiding ~20s
    of doomed pre-search ``claim_extraction`` + ``claim_binding`` LLM calls.
    """
    if retained_only or not selection:
        return None
    if spec.exact_source_requirements:
        present_urls = {
            identity
            for item in selection
            if (identity := canonical_source_identity(item.get("url"))) is not None
        }
        missing = [
            req.canonical_url
            for req in spec.exact_source_requirements
            if req.canonical_url not in present_urls
        ]
        if missing:
            return (
                "retained selection is missing a required exact source; "
                "proceeding directly to acquisition"
            )
    scores: list[float] = []
    for item in selection:
        raw_score = item.get("reranker_score")
        if raw_score is None or raw_score == "":
            continue
        try:
            score = float(raw_score)
        except (TypeError, ValueError):
            continue
        if math.isfinite(score):
            scores.append(score)
    if scores:
        if max(scores) < MIN_RETAINED_SETTLEMENT_SCORE:
            return (
                "retained selection scored below settlement threshold; "
                "proceeding directly to acquisition"
            )
        query_count = len(_retained_query_texts(spec))
        if query_count > 1:
            covered_queries = {item.get("query_index") or "0" for item in selection}
            if any(str(idx) not in covered_queries for idx in range(query_count)):
                return (
                    "retained selection does not cover every question; "
                    "proceeding directly to acquisition"
                )
    return None


@dataclass(frozen=True)
class RetainedEvaluation:
    outcome: str
    reason: str
    retained_candidate_count: int
    coverage_revision: int | None = None
    evidence_packet_revision: int | None = None
    temporal_authority: str | None = None

    def __post_init__(self) -> None:
        if self.outcome not in {"sufficient", "insufficient", "blocked"}:
            raise ValueError(f"unsupported retained evaluation outcome: {self.outcome}")
        if self.retained_candidate_count < 0:
            raise ValueError("retained_candidate_count must be non-negative")

    def to_payload(self) -> dict[str, Any]:
        return {
            "schema_version": "retained-evaluation-v1",
            "outcome": self.outcome,
            "reason": self.reason,
            "retained_candidate_count": self.retained_candidate_count,
            "coverage_revision": self.coverage_revision,
            "evidence_packet_revision": self.evidence_packet_revision,
            "temporal_authority": self.temporal_authority,
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> RetainedEvaluation:
        if payload.get("schema_version") != "retained-evaluation-v1":
            raise ControllerBlockedError("persisted retained evaluation is malformed")
        try:
            count = int(payload.get("retained_candidate_count", 0))
        except (TypeError, ValueError) as exc:
            raise ControllerBlockedError(
                "persisted retained evaluation candidate count is malformed"
            ) from exc
        return cls(
            outcome=str(payload.get("outcome") or ""),
            reason=bounded_text(payload.get("reason")),
            retained_candidate_count=count,
            coverage_revision=_optional_int(payload.get("coverage_revision")),
            evidence_packet_revision=_optional_int(
                payload.get("evidence_packet_revision")
            ),
            temporal_authority=(
                str(payload["temporal_authority"])
                if payload.get("temporal_authority")
                else None
            ),
        )


class RetainedReviewService:
    """Select, bind, and evaluate retained evidence before acquisition admission."""

    def __init__(
        self,
        *,
        config: Any,
        run_service: ResearchRunService,
        corpus_service: Any,
        coverage_service: CoverageService,
        evidence_service: Any,
        semantic_service: SemanticCallService,
        controller_config: ControllerConfig,
    ) -> None:
        self.config = config
        self.run_service = run_service
        self.corpus_service = corpus_service
        self.coverage_service = coverage_service
        self.evidence_service = evidence_service
        self.semantic_service = semantic_service
        self.controller_config = controller_config

    def evaluate(
        self,
        status: RunStatus,
        bundle: PlanningBundle,
        *,
        retained_only: bool = False,
    ) -> RetainedEvaluation:
        existing = self.load_evaluation(status.id)
        if existing is not None:
            return existing

        selection = self.load_selection(status.id)
        if selection is None:
            try:
                selection = self._select(status, bundle)
            except (ControllerBlockedError, KeyError, TypeError, ValueError) as exc:
                evaluation = RetainedEvaluation(
                    "blocked",
                    bounded_text(exc),
                    0,
                )
                self._record_evaluation(status, evaluation)
                return evaluation

        if not selection:
            evaluation = RetainedEvaluation(
                "insufficient",
                "authoritative retained corpus returned no bounded candidates",
                0,
            )
            self._record_evaluation(status, evaluation)
            return evaluation

        skip_reason = _retained_pre_gate_reason(
            selection, bundle.spec, retained_only=retained_only
        )
        if skip_reason is not None:
            evaluation = RetainedEvaluation(
                "insufficient",
                skip_reason,
                len(selection),
            )
            self._record_evaluation(status, evaluation)
            return evaluation

        try:
            evaluation = self._prepare_evidence(status, bundle, selection)
        except UnusableModelAnswer as exc:
            evaluation = self._without_usable_answer(status, exc, len(selection))
        except (ExactSourceCoverageUnsatisfied, TemporalCoverageUnsatisfied) as exc:
            evaluation = RetainedEvaluation(
                "insufficient", bounded_text(exc), len(selection)
            )
        except (EvidencePreparationError, KeyError, TypeError, ValueError) as exc:
            evaluation = RetainedEvaluation(
                "blocked",
                bounded_text(exc),
                len(selection),
            )

        self._record_evaluation(status, evaluation)
        return evaluation

    def ensure_selection(
        self,
        status: RunStatus,
        bundle: PlanningBundle,
    ) -> list[dict[str, str]]:
        """Persist retained candidates without preparing evidence yet."""
        selection = self.load_selection(status.id)
        return selection if selection is not None else self._select(status, bundle)

    def evaluate_curated(
        self,
        status: RunStatus,
        bundle: PlanningBundle,
    ) -> RetainedEvaluation:
        """Evaluate only the retained subset surviving a completed curation action."""
        existing = self.load_evaluation(status.id)
        if existing is not None:
            return existing
        selection = self.ensure_selection(status, bundle)
        retained_snapshots = self._curated_retained_snapshot_ids(status.id)
        curated = [
            item for item in selection if item["snapshot_id"] in retained_snapshots
        ]
        if not curated:
            evaluation = RetainedEvaluation(
                "insufficient",
                "curated retained selection contains no retained evidence",
                0,
            )
            self._record_evaluation(status, evaluation)
            return evaluation
        try:
            evaluation = self._prepare_evidence(status, bundle, curated)
        except UnusableModelAnswer as exc:
            evaluation = self._without_usable_answer(status, exc, len(curated))
        except (ExactSourceCoverageUnsatisfied, TemporalCoverageUnsatisfied) as exc:
            evaluation = RetainedEvaluation(
                "insufficient", bounded_text(exc), len(curated)
            )
        except (EvidencePreparationError, KeyError, TypeError, ValueError) as exc:
            evaluation = RetainedEvaluation(
                "blocked",
                bounded_text(exc),
                len(curated),
            )
        self._record_evaluation(status, evaluation)
        return evaluation

    def _curated_retained_snapshot_ids(self, run_id: UUID) -> set[str]:
        with self.run_service.uow_factory() as uow, uow.connection.cursor() as cursor:
            cursor.execute(
                """SELECT snapshot_id FROM run_asset_promotion_subjects
                   WHERE run_id=%s AND current_stage='retained'""",
                (run_id,),
            )
            return {str(row[0]) for row in cursor.fetchall()}

    def load_evaluation(self, run_id: UUID) -> RetainedEvaluation | None:
        event = self._single_event(run_id, _RETAINED_EVALUATION_EVENT)
        if event is None:
            return None
        payload = event.get("payload") or {}
        if not isinstance(payload, Mapping):
            raise ControllerBlockedError("persisted retained evaluation is malformed")
        try:
            return RetainedEvaluation.from_payload(payload)
        except ValueError as exc:
            raise ControllerBlockedError(
                "persisted retained evaluation is malformed"
            ) from exc

    def load_selection(self, run_id: UUID) -> list[dict[str, str]] | None:
        return load_retained_selection(self.run_service.uow_factory, run_id)

    def _select(
        self,
        status: RunStatus,
        bundle: PlanningBundle,
    ) -> list[dict[str, str]]:
        effective_caps = bundle.budget.get("effective_caps") or {}
        policy_limit = int(effective_caps.get("max_retrieval_candidates") or 0)
        if policy_limit < 1:
            raise ControllerBlockedError(
                "authoritative budget has no retained-retrieval allowance"
            )
        limit = min(policy_limit, self.controller_config.max_retained_candidates)
        query_texts = _retained_query_texts(bundle.spec)
        if len(query_texts) > limit:
            raise ControllerBlockedError(
                "retained query scope exceeds the authorized candidate budget"
            )
        base_quota, extra = divmod(limit, len(query_texts))
        selected: list[dict[str, str]] = []
        seen_chunks: set[str] = set()

        retrieved_since = datetime.now(UTC) - SAVED_PAGE_MAX_AGE

        executed_modes: list[str] = []
        for query_index, query in enumerate(query_texts):
            query_limit = base_quota + (1 if query_index < extra else 0)
            execution, candidates = self.corpus_service.search_assets(
                query,
                filters={"retrieved_since": retrieved_since.isoformat()},
                candidate_limit=RANKED_PASSAGES,
                run_id=status.id,
                requested_mode="hybrid",
            )
            if execution.mechanical_status is MechanicalStatus.FAILED:
                raise ControllerBlockedError(
                    "PostgreSQL retained-corpus retrieval failed mechanically"
                )
            executed_modes.append(
                str(getattr(execution, "executed_mode", "postgres_fts"))
            )
            filtered = _filter_retained_candidates(candidates)
            found = {str(item["candidate_id"]): item for item in filtered}
            shared = share_between_pages(
                [(key, str(item["snapshot_id"])) for key, item in found.items()]
            )
            for rank, key in enumerate(shared[:query_limit], 1):
                candidate = found[key]
                item = _selection_item(candidate, query_index=query_index, rank=rank)
                if item["chunk_id"] in seen_chunks:
                    continue
                seen_chunks.add(item["chunk_id"])
                selected.append(item)

        key = f"controller:retained-selection:{status.id}:spec{bundle.spec_revision}"
        payload = {
            "schema_version": "retained-selection-v1",
            "selection": selected,
            "candidate_limit": limit,
            "retriever": ("hybrid" if "hybrid" in executed_modes else "postgres_fts"),
            "qdrant_authoritative": False,
        }
        external_id = status.external_id
        if external_id is None:
            raise ControllerBlockedError("run is missing public external identity")

        with self.run_service.uow_factory() as uow:
            for item in selected:
                uow.snapshots.link_run_asset(
                    external_id,
                    UUID(item["snapshot_id"]),
                    role="retained",
                    metadata={
                        "controller": "research-controller-v1",
                        "selection_key": key,
                    },
                )
            uow.runs.append_event(
                status.id,
                _RETAINED_SELECTION_EVENT,
                "controller",
                key,
                actor_identifier="ResearchWorkflowController",
                payload=payload,
            )
            uow.commit()
        return selected

    def _without_usable_answer(
        self, status: RunStatus, exc: UnusableModelAnswer, count: int
    ) -> RetainedEvaluation:
        """Pause to ask the model again later, or go on without the stored pages."""
        uow_factory = self.run_service.uow_factory
        if may_pause(uow_factory, status.id, UNUSABLE_ANSWER, str(exc)):
            raise ControllerBlockedError(str(exc)) from exc
        return RetainedEvaluation("insufficient", bounded_text(exc), count)

    def _prepare_evidence(
        self,
        status: RunStatus,
        bundle: PlanningBundle,
        selection: list[dict[str, str]],
    ) -> RetainedEvaluation:
        ledger = self.coverage_service.rebuild_projection(status.id)
        coverage_revision = int(ledger.revision)
        self.coverage_service.create_snapshot(
            status.id,
            serialize_model(ledger),
            coverage_revision=coverage_revision,
            idempotency_key=(
                f"controller:retained-packet-coverage:{status.id}:r{coverage_revision}"
            ),
        )
        coverage_items = _coverage_items(bundle.spec, ledger)
        preparation = EvidencePreparationService(
            corpus_service=self.corpus_service,
            evidence_service=self.evidence_service,
            coverage_service=self.coverage_service,
            semantic_service=self.semantic_service,
            config=self.config,
        )
        prepared = preparation.prepare(
            run_id=status.id,
            run_revision=status.lifecycle_revision,
            spec=serialize_model(bundle.spec),
            research_spec_id=bundle.spec_row_id,
            coverage_revision=coverage_revision,
            extracted_assets=_retained_assets(selection),
            coverage_items=coverage_items,
        )
        sufficient = prepared.coverage_status == "sufficient"
        return RetainedEvaluation(
            "sufficient" if sufficient else "insufficient",
            (
                "retained evidence satisfied authoritative coverage"
                if sufficient
                else (
                    "retained evidence remained insufficient after "
                    "authoritative evaluation"
                )
            ),
            len(selection),
            coverage_revision=prepared.coverage_revision,
            evidence_packet_revision=prepared.packet_revision,
            temporal_authority="publication_or_explicit_update",
        )

    def _record_evaluation(
        self,
        status: RunStatus,
        evaluation: RetainedEvaluation,
    ) -> None:
        payload = evaluation.to_payload()
        canonical = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        digest = hashlib.sha256(canonical.encode()).hexdigest()[:16]
        with self.run_service.uow_factory() as uow:
            uow.runs.append_event(
                status.id,
                _RETAINED_EVALUATION_EVENT,
                "controller",
                f"controller:retained-evaluation:{status.id}:{digest}",
                actor_identifier="ResearchWorkflowController",
                payload=payload,
            )
            uow.commit()

    def _single_event(self, run_id: UUID, event_type: str) -> dict[str, Any] | None:
        return _single_event(self.run_service.uow_factory, run_id, event_type)


def load_retained_selection(
    uow_factory: Any, run_id: UUID
) -> list[dict[str, str]] | None:
    event = _single_event(uow_factory, run_id, _RETAINED_SELECTION_EVENT)
    if event is None:
        return None
    payload = event.get("payload") or {}
    if not isinstance(payload, Mapping):
        raise ControllerBlockedError("persisted retained selection is malformed")
    if payload.get("schema_version") != "retained-selection-v1":
        raise ControllerBlockedError("persisted retained selection is malformed")
    selection = payload.get("selection")
    if not isinstance(selection, list):
        raise ControllerBlockedError("persisted retained selection is malformed")

    normalized: list[dict[str, str]] = []
    for raw_item in selection:
        if not isinstance(raw_item, Mapping):
            raise ControllerBlockedError(
                "persisted retained selection contains a malformed item"
            )
        chunk_id = str(raw_item.get("chunk_id") or "")
        snapshot_id = str(raw_item.get("snapshot_id") or "")
        url = str(raw_item.get("url") or "")
        try:
            UUID(chunk_id)
            UUID(snapshot_id)
        except ValueError as exc:
            raise ControllerBlockedError(
                "persisted retained selection contains invalid identities"
            ) from exc
        if not url:
            raise ControllerBlockedError(
                "persisted retained selection contains an empty source URL"
            )
        entry = {
            "chunk_id": chunk_id,
            "snapshot_id": snapshot_id,
            "url": url,
            "query_index": str(raw_item.get("query_index") or "0"),
            "rank": str(raw_item.get("rank") or "0"),
        }
        if raw_item.get("reranker_score") is not None:
            entry["reranker_score"] = str(raw_item["reranker_score"])
        normalized.append(entry)
    return normalized


def with_retained_assets(
    uow_factory: Any, run_id: UUID, acquired: Sequence[ExtractedAssetRecord]
) -> list[ExtractedAssetRecord]:
    """Add the run's retained passages to the pages it has just fetched.

    Without them, an answer found in the retained corpus would be lost as soon as
    the run searched for anything else. A retained copy is left out when the run
    fetched the same page again, or when a person rejected it.
    """

    selection = load_retained_selection(uow_factory, run_id) or []
    if not selection:
        return list(acquired)
    with uow_factory() as uow:
        rejected = uow.snapshots.rejected_snapshot_ids(run_id)
    fetched_snapshots = {str(asset.snapshot_id) for asset in acquired}
    fetched_pages = {
        canonicalize_url(url) for asset in acquired for url in asset.identity_urls
    }
    kept = [
        item
        for item in selection
        if item["snapshot_id"] not in fetched_snapshots | rejected
        and canonicalize_url(item["url"]) not in fetched_pages
        and not _is_low_authority_retained_url(item["url"])
    ]
    if acquired:
        kept.sort(
            key=lambda item: (
                int(item.get("rank") or 0),
                int(item.get("query_index") or 0),
            )
        )
        kept = kept[:MAX_CARRIED_RETAINED_ASSETS]
    first = max((asset.ordinal for asset in acquired), default=-1) + 1
    return [*acquired, *_retained_assets(kept, first_ordinal=first)]


def _retained_assets(
    selection: Sequence[Mapping[str, str]], *, first_ordinal: int = 0
) -> list[ExtractedAssetRecord]:
    return [
        ExtractedAssetRecord.retained(
            # Retained chunks do not have Firecrawl search-candidate rows.
            # The immutable chunk UUID is the deterministic packet identity.
            candidate_id=UUID(item["chunk_id"]),
            snapshot_id=UUID(item["snapshot_id"]),
            requested_url=item["url"],
            chunk_ids=(UUID(item["chunk_id"]),),
            ordinal=index,
        )
        for index, item in enumerate(selection, first_ordinal)
    ]


def _single_event(
    uow_factory: Any, run_id: UUID, event_type: str
) -> dict[str, Any] | None:
    with uow_factory() as uow:
        events = uow.runs.list_events(
            run_id,
            event_type=event_type,
            limit=_MAX_EVENT_READ,
            offset=0,
        )
    if not events:
        return None
    if len(events) > 1:
        raise ControllerBlockedError(
            f"multiple authoritative {event_type} events exist for one run"
        )
    return events[0]


def _retained_query_texts(spec: ResearchSpec) -> tuple[str, ...]:
    texts = [question.text for question in spec.questions]
    texts.extend(claim.statement for claim in spec.claims_to_validate)
    normalized: list[str] = []
    seen: set[str] = set()
    for value in texts:
        text = " ".join(str(value).split())
        marker = text.casefold()
        if text and marker not in seen:
            seen.add(marker)
            normalized.append(text)
    if not normalized:
        normalized.append(spec.objective)
    return tuple(normalized)


def _selection_item(
    candidate: Mapping[str, Any],
    *,
    query_index: int,
    rank: int,
) -> dict[str, str]:
    chunk_id = str(candidate.get("candidate_id") or "")
    snapshot_id = str(candidate.get("snapshot_id") or "")
    url = str(candidate.get("url") or "")
    UUID(chunk_id)
    UUID(snapshot_id)
    if not url:
        raise ValueError("retained candidate is missing its authoritative source URL")
    item = {
        "chunk_id": chunk_id,
        "snapshot_id": snapshot_id,
        "url": url,
        "query_index": str(query_index),
        "rank": str(rank),
    }
    raw_score = candidate.get("reranker_score")
    if raw_score is not None:
        item["reranker_score"] = str(raw_score)
    return item


def _coverage_items(spec: ResearchSpec, ledger: Any) -> list[dict[str, Any]]:
    text_by_subject: dict[str, str] = {
        str(item.question_id): item.text for item in spec.questions
    }
    text_by_subject.update(
        {str(item.claim_id): item.statement for item in spec.claims_to_validate}
    )
    text_by_subject.update(
        {
            str(item.requirement_id): item.description
            for item in spec.freshness_requirements
        }
    )
    text_by_subject.update(
        {
            str(item.requirement_id): item.source_class
            for item in spec.required_source_classes
        }
    )
    text_by_subject.update(
        {
            str(item.requirement_id): item.description
            for item in spec.corroboration_requirements
        }
    )
    text_by_subject.update(
        {
            str(item.requirement_id): item.description
            for item in spec.contradiction_requirements
        }
    )
    return [
        {
            "coverage_item_id": str(item.coverage_item_id),
            "item_type": getattr(item.item_type, "value", str(item.item_type)),
            "subject_id": str(item.subject_id),
            "text": text_by_subject.get(
                str(item.subject_id),
                str(item.remaining_gap or ""),
            ),
            "remaining_gap": str(item.remaining_gap or ""),
        }
        for item in ledger.items
    ]


def _optional_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ControllerBlockedError("persisted retained integer is malformed") from exc


__all__ = ["RetainedEvaluation", "RetainedReviewService"]
