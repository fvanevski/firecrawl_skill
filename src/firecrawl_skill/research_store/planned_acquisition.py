"""Canonical #311 planned-acquisition authority boundary.

Semantic query fields never select provider operations. Planned acquisition uses
the persisted PostgreSQL budget snapshot plus durable extraction/search state to
compute the remaining deterministic candidate-selection allowance. Low-level
search services remain available for specialist use, but production controller
composition routes through the classes in this module.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any
from uuid import UUID, uuid4

from .acquisition.candidate_ranking import (
    CandidateBudget,
    UrlType,
    classify_url,
    is_generic_url_type,
    limit_generic_pages,
)
from .acquisition.models import AcquisitionResult
from .acquisition.temporal_acquisition import TemporalAcquisitionService
from .bounded_orchestrator import (
    BoundedAcquisitionStage,
    _apply_preflight_metadata,
    _audit_message,
    _safe_int,
)
from .budget_policy import ResourceCaps
from .candidate_budget_outcomes import (
    CandidateBudgetAdmissionContext,
    CandidateBudgetHardRejected,
    CandidateBudgetOverrideRequired,
)
from .candidate_policy_service import (
    CandidatePolicyError,
    CandidatePolicyService,
    pre_extraction_scope,
)
from .domain import IngestRequest, SearchAdapterResult
from .exact_source_authority import candidate_identity_map, requirement_candidate_groups
from .orchestrator import _minimum_authoritative_source_target
from .provider_preflight import CandidatePreflightResult, validate_candidate_url
from .read_models import CandidateOccurrenceRecord
from .recency import normalize_recency_window
from .run_budget_authority import (
    load_persisted_candidate_budget,
    load_planned_extraction_attempt_limit,
)
from .resume_state_repository import PostgresResumeStateReader
from .run_service import RunStateError, StaleRunRevisionError
from .stages import ContextKeys, StageResult

logger = logging.getLogger(__name__)

_MAX_PERSISTED_EXTRACTION_ATTEMPTS = 1000
# Share of a run's pages the planned searches leave for follow-up searches.
_FOLLOW_UP_PAGE_PERCENT = 30


@dataclass(frozen=True)
class PlannedAcquisitionAuthority:
    """One immutable read of the persisted resource/progress authority."""

    caps: ResourceCaps
    candidate_budget: CandidateBudget
    effective_max_extraction_attempts: int
    attempted: int
    succeeded: int
    executed_query_texts: frozenset[str]


def _persisted_resource_caps(context: Mapping[str, Any]) -> ResourceCaps:
    budget = context.get("authoritative_budget")
    if not isinstance(budget, Mapping):
        # Persisted controller context validation uses the established ValueError contract.
        raise ValueError(  # noqa: TRY004
            "planned acquisition requires persisted authoritative_budget"
        )
    raw_caps = budget.get("effective_caps")
    if not isinstance(raw_caps, Mapping):
        raise ValueError(  # noqa: TRY004
            "persisted authoritative_budget has no effective_caps"
        )
    return ResourceCaps.from_mapping(dict(raw_caps))


def load_planned_acquisition_authority(
    run_service: Any,
    run_id: UUID,
    context: Mapping[str, Any],
) -> PlannedAcquisitionAuthority:
    """Load budget and restart counters only from persisted run authority."""

    caps = _persisted_resource_caps(context)
    budget = context.get("authoritative_budget")
    if not isinstance(budget, Mapping):
        raise ValueError("planned acquisition requires persisted authoritative_budget")
    candidate_budget = load_persisted_candidate_budget(budget)
    effective_max_extraction_attempts = load_planned_extraction_attempt_limit(budget)
    with run_service.uow_factory() as uow:
        attempted = int(uow.extraction_attempts.count_for_run(run_id))
        if attempted > _MAX_PERSISTED_EXTRACTION_ATTEMPTS:
            raise ValueError(
                "run extraction-attempt census exceeds the supported bounded size"
            )
        attempts = uow.extraction_attempts.list_attempts_for_run(
            run_id,
            limit=_MAX_PERSISTED_EXTRACTION_ATTEMPTS,
            offset=0,
        )
        if len(attempts) != attempted:
            raise ValueError(
                "run extraction-attempt census changed during authoritative read"
            )
        succeeded = sum(
            1
            for attempt in attempts
            if str(attempt.get("exit_status") or "") == "succeeded"
        )
        responses = uow.search_responses.list_search_responses(run_id)
    if attempted > effective_max_extraction_attempts:
        raise ValueError(
            "persisted extraction attempts exceed reconciled planned acquisition budget"
        )
    if succeeded > caps.max_successful_extractions:
        raise ValueError(
            "persisted successful extractions exceed authoritative budget snapshot"
        )
    executed = frozenset(
        text for row in responses if (text := str(row.get("query_text") or "").strip())
    )
    return PlannedAcquisitionAuthority(
        caps=caps,
        candidate_budget=candidate_budget,
        effective_max_extraction_attempts=effective_max_extraction_attempts,
        attempted=attempted,
        succeeded=succeeded,
        executed_query_texts=executed,
    )


class DeterministicPlannedTemporalAcquisitionService(TemporalAcquisitionService):
    """Temporal acquisition with a selection cap distinct from provider volume."""

    def execute_search(
        self,
        run_id: UUID,
        query_text: str,
        *,
        backend: str = "firecrawl",
        plan_id: UUID | None = None,
        plan_query_id: UUID | None = None,
        parent_invocation_id: UUID | None = None,
        idempotency_key: str | None = None,
        limit: int = 20,
        selection_limit: int | None = None,
        sources: str = "web",
        tbs: str | None = None,
        metadata: dict[str, Any] | None = None,
        authority_context: Any | None = None,
        replay_existing: bool = True,
    ) -> AcquisitionResult:
        if selection_limit is None:
            effective_selection_limit = limit
        elif (
            isinstance(selection_limit, bool)
            or not isinstance(selection_limit, int)
            or selection_limit < 0
        ):
            raise ValueError("selection_limit must be a non-negative integer")
        else:
            effective_selection_limit = selection_limit

        run_uuid = UUID(str(run_id))
        if tbs is None:
            tbs = self._persisted_plan_recency(
                run_uuid,
                query_text,
                plan_query_id=plan_query_id,
            )
        window = normalize_recency_window(tbs)
        provider_tbs = window.provider_tbs if window is not None else None
        persisted_metadata = dict(metadata or {})
        if window is not None:
            persisted_metadata["recency"] = window.to_dict()
        persisted_metadata["candidate_selection_limit"] = effective_selection_limit
        key = idempotency_key or self._default_key(
            run_uuid,
            query_text,
            plan_query_id=(
                UUID(str(plan_query_id)) if plan_query_id is not None else None
            ),
            limit=limit,
            sources=sources,
            tbs=tbs,
        )
        self._assert_exact_replay_semantics(run_uuid, key, window)
        result = self.delegate.execute_search(
            run_uuid,
            query_text,
            backend=backend,
            plan_id=plan_id,
            plan_query_id=plan_query_id,
            parent_invocation_id=parent_invocation_id,
            idempotency_key=key,
            limit=limit,
            sources=sources,
            tbs=provider_tbs,
            metadata=persisted_metadata,
            authority_context=authority_context,
            replay_existing=replay_existing,
        )
        candidates, admission = self._temporally_admitted_occurrences(
            run_uuid,
            result.search_response_id,
            result.candidates,
            now=self._persisted_response_reference(result),
        )
        candidates, selection = self._deterministically_selected_occurrences(
            run_uuid,
            result.search_response_id,
            candidates,
            max_selected=effective_selection_limit,
        )
        response = dict(result.search_response)
        if window is not None:
            response["recency"] = window.to_dict()
        if admission is not None:
            response["temporal_admission"] = admission
        if selection is not None:
            response["candidate_selection"] = selection
        return replace(
            result,
            candidates=candidates,
            candidate_count=len(candidates),
            search_response=response,
        )


@dataclass(frozen=True)
class _PlannedSearch:
    """What one search found, before the run's pages are shared out."""

    response_id: str
    candidates: tuple[CandidateOccurrenceRecord, ...]
    coverage_item_ids: list[str]
    exact_requirements: dict[str, set[str]]


def _query_coverage_items(
    query: Mapping[str, Any],
    context: Mapping[str, Any],
    coverage_by_subject: Mapping[str, str],
) -> list[str]:
    """Return the coverage items one search query is meant to help with."""

    targets = [
        coverage_by_subject[target]
        for target in (
            list(query.get("target_question_ids", []))
            + list(query.get("target_claim_ids", []))
        )
        if target in coverage_by_subject
    ]
    for field, item_type in (
        ("intended_source_classes", "source_requirement"),
        ("freshness_requirement", "freshness_requirement"),
    ):
        if query.get(field):
            targets.extend(
                str(item["coverage_item_id"])
                for item in context.get("coverage_items", [])
                if isinstance(item, Mapping) and item.get("item_type") == item_type
            )
    return list(dict.fromkeys(targets))


def _share_pages(
    searches: list[_PlannedSearch],
    *,
    already_scheduled: set[str],
    outstanding_requirement_ids: set[str],
    page_room: int,
    held_back: int,
) -> list[tuple[_PlannedSearch, CandidateOccurrenceRecord]]:
    """Choose which pages to read, taking turns between the searches.

    Pages the objective names come first and may use the places held back for
    follow-ups. Places also stay free for named pages no search has found yet.
    """

    taken = set(already_scheduled)
    outstanding = set(outstanding_requirement_ids)
    chosen: list[tuple[_PlannedSearch, CandidateOccurrenceRecord]] = []
    for search in searches:
        for cand in search.candidates:
            cid = str(cand.candidate_id)
            matched = search.exact_requirements.get(cid, set())
            if len(chosen) < page_room and matched and cid not in taken:
                chosen.append((search, cand))
                taken.add(cid)
                outstanding -= matched
    limit = page_room - max(held_back, len(outstanding))
    waiting = [(search, iter(search.candidates)) for search in searches]
    while waiting and len(chosen) < limit:
        still_waiting = []
        for search, candidates in waiting:
            if len(chosen) >= limit:
                break
            cand = next(
                (item for item in candidates if str(item.candidate_id) not in taken),
                None,
            )
            if cand is None:
                continue
            chosen.append((search, cand))
            taken.add(str(cand.candidate_id))
            still_waiting.append((search, candidates))
        waiting = still_waiting
    return chosen


class DeterministicPlannedAcquisitionStage(BoundedAcquisitionStage):
    """Production acquisition stage for a persisted deterministic SearchPlan."""

    def __init__(
        self,
        *args: Any,
        candidate_policy_service: CandidatePolicyService | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.candidate_policy_service = (
            candidate_policy_service
            or CandidatePolicyService(self.run_service.uow_factory)
        )

    def execute(
        self,
        run_id: UUID,
        run_revision: int,
        coverage_revision: int | None,
        run_state: str,
        context: dict[str, Any],
    ) -> StageResult:
        if run_state not in ("acquiring", "coverage_review"):
            return StageResult.failed(
                "acquisition",
                f"acquisition stage requires acquiring/coverage_review state, got {run_state}",
            )
        search_plan = context.get("search_plan")
        if not isinstance(search_plan, Mapping):
            return StageResult.failed(
                "acquisition", "Search plan not available for acquisition"
            )
        raw_queries = search_plan.get("queries")
        if not isinstance(raw_queries, list) or not raw_queries:
            return StageResult.failed(
                "acquisition", "Search plan has no queries to execute"
            )
        if not isinstance(
            self.acquisition_service, DeterministicPlannedTemporalAcquisitionService
        ):
            return StageResult.failed(
                "acquisition",
                "planned acquisition requires deterministic temporal acquisition service",
            )

        try:
            authority = load_planned_acquisition_authority(
                self.run_service,
                run_id,
                context,
            )
        except Exception as exc:  # noqa: BLE001
            return StageResult.failed(
                "acquisition",
                f"could not load persisted acquisition authority: {exc}",
            )
        caps = authority.caps
        context["effective_resource_caps"] = caps.to_dict()
        context["effective_planned_extraction_attempt_cap"] = (
            authority.effective_max_extraction_attempts
        )

        queries = [dict(query) for query in raw_queries if isinstance(query, Mapping)]
        plan_query_ids = {
            str(query.get("query_id"))
            for query in queries
            if query.get("query_id") is not None
        }
        authorized_proposals = context.get(ContextKeys.AUTHORIZED_QUERIES, [])
        if isinstance(authorized_proposals, list):
            existing_texts = {str(query.get("query") or "") for query in queries}
            for proposal in authorized_proposals:
                if not isinstance(proposal, Mapping):
                    continue
                proposed_queries = proposal.get("proposed_queries", [])
                if not isinstance(proposed_queries, list):
                    continue
                for query in proposed_queries:
                    if not isinstance(query, Mapping):
                        continue
                    query_text = str(query.get("query") or "").strip()
                    if query_text and query_text not in existing_texts:
                        queries.append(dict(query))
                        existing_texts.add(query_text)

        def query_order(query: Mapping[str, Any]) -> tuple[Any, ...]:
            query_id = str(query.get("query_id") or "")
            if query_id in plan_query_ids:
                raw_priority = query.get("priority")
                priority = (
                    int(raw_priority)
                    if isinstance(raw_priority, int)
                    and not isinstance(raw_priority, bool)
                    else 2_147_483_647
                )
                return (0, priority, query_id)
            return (
                1,
                str(query.get("query") or "").casefold(),
                str(query.get("facet") or "").casefold(),
            )

        queries.sort(key=query_order)

        response_ids: list[str] = []
        candidate_count = 0
        successful_urls = 0
        candidate_ids: list[str] = []
        raw_ingest_requests: list[dict[str, Any]] = []
        scheduled_occurrences: list[tuple[CandidateOccurrenceRecord, str]] = []
        policy_rankings_by_candidate: dict[str, dict[str, Any]] = {}
        planned_selected_candidate_ids: list[UUID] = []
        exact_source_candidate_ids: set[UUID] = set()
        candidate_targets: dict[str, list[str]] = context.setdefault(
            "candidate_coverage_items", {}
        )
        scheduled_candidates: set[str] = context.setdefault(
            "scheduled_candidate_ids", set()
        )
        executed_queries: set[str] = context.setdefault("executed_query_texts", set())
        executed_queries.update(authority.executed_query_texts)
        extraction_attempt_count = max(
            int(context.get("extraction_attempt_count", 0)),
            authority.attempted,
        )
        successful_extraction_count = max(
            int(context.get("successful_extraction_count", 0)),
            authority.succeeded,
        )
        source_target = min(
            caps.max_successful_extractions,
            _minimum_authoritative_source_target(context["spec"]),
        )
        coverage_by_subject = {
            str(item["subject_id"]): str(item["coverage_item_id"])
            for item in context.get("coverage_items", [])
            if isinstance(item, Mapping) and item.get("subject_id") is not None
        }
        exact_requirements = [
            dict(value)
            for value in context["spec"].get("exact_source_requirements", ())
            if isinstance(value, Mapping)
        ]
        persisted_assets = PostgresResumeStateReader(
            self.run_service.uow_factory
        ).assets(run_id)
        persisted_exact_groups = requirement_candidate_groups(
            exact_requirements,
            candidate_identity_map(persisted_assets),
        )
        outstanding_exact_requirement_ids = {
            str(requirement["requirement_id"])
            for requirement in exact_requirements
            if not persisted_exact_groups[str(requirement["requirement_id"])]
        }
        persisted_plan_id = context.get("search_plan_id")
        plan_id = (
            UUID(str(persisted_plan_id)) if persisted_plan_id is not None else None
        )

        try:
            replay = self.candidate_policy_service.accepted_pre_extraction_replay(
                run_id,
                run_revision,
            )
        except CandidatePolicyError as exc:
            return StageResult.failed(
                "acquisition",
                f"candidate pre-extraction replay authority failed: {exc}",
            )
        if replay is not None:
            try:
                scope = replay["scope"]
                raw_rankings = scope.get("ranked_candidates")
                raw_selected = scope.get("selected_candidate_ids")
                if not isinstance(raw_rankings, list) or not isinstance(
                    raw_selected, list
                ):
                    raise ValueError("authorized replay scope is incomplete")
                selected_ids = [UUID(str(value)) for value in raw_selected]
                if len(selected_ids) != len(set(selected_ids)):
                    raise ValueError("authorized replay scope has duplicate candidates")
                selected_rows: dict[UUID, dict[str, Any]] = {}
                for raw_row in raw_rankings:
                    if not isinstance(raw_row, Mapping):
                        raise ValueError("authorized replay ranking is malformed")
                    row = dict(raw_row)
                    candidate_id = UUID(str(row.get("candidate_id")))
                    decision = str(row.get("decision") or "")
                    ordinal = row.get("selected_ordinal")
                    if decision == "selected":
                        if (
                            isinstance(ordinal, bool)
                            or not isinstance(ordinal, int)
                            or ordinal < 0
                        ):
                            raise ValueError(
                                "authorized replay selected ordinal is malformed"
                            )
                        if candidate_id in selected_rows:
                            raise ValueError(
                                "authorized replay scope has duplicate selected rankings"
                            )
                        selected_rows[candidate_id] = row
                    elif ordinal is not None:
                        raise ValueError(
                            "authorized replay rejected ranking has selected ordinal"
                        )
                ordered_rows = [selected_rows[item] for item in selected_ids]
                if set(selected_rows) != set(selected_ids) or [
                    int(row["selected_ordinal"]) for row in ordered_rows
                ] != list(range(len(selected_ids))):
                    raise ValueError(
                        "authorized replay selected-candidate order is contradictory"
                    )
                policy_rankings_by_candidate = {
                    str(UUID(str(row["candidate_id"]))): dict(row)
                    for row in raw_rankings
                }
                if len(policy_rankings_by_candidate) != len(raw_rankings):
                    raise ValueError(
                        "authorized replay scope has duplicate candidate rankings"
                    )
                planned_selected_candidate_ids = selected_ids
                extraction_attempt_count += len(selected_ids)
                if (
                    extraction_attempt_count
                    > authority.effective_max_extraction_attempts
                ):
                    raise ValueError(
                        "authorized replay exceeds reconciled extraction-attempt cap"
                    )
                for candidate_id, row in zip(selected_ids, ordered_rows, strict=True):
                    response_id = UUID(str(row.get("search_response_id")))
                    occurrence_id = UUID(str(row.get("candidate_occurrence_id")))
                    occurrences = self.run_service.list_candidate_occurrence_records(
                        candidate_id,
                        run_id=run_id,
                    )
                    matches = [
                        occurrence
                        for occurrence in occurrences
                        if occurrence.occurrence_id == occurrence_id
                        and occurrence.search_response_id == response_id
                    ]
                    if len(matches) != 1:
                        raise ValueError(
                            "authorized replay candidate occurrence is missing or ambiguous"
                        )
                    candidate = self.run_service.get_candidate_record(
                        candidate_id,
                        run_id=run_id,
                    )
                    occurrence = replace(
                        matches[0], canonical_url=candidate.canonical_url
                    )
                    scheduled_occurrences.append((occurrence, str(response_id)))
                    scheduled_candidates.add(str(candidate_id))
                    candidate_ids.append(str(candidate_id))
                    response_value = str(response_id)
                    if response_value not in response_ids:
                        response_ids.append(response_value)
                    coverage_items = row.get("coverage_item_ids", [])
                    if not isinstance(coverage_items, list):
                        raise ValueError(
                            "authorized replay coverage-item scope is malformed"
                        )
                    candidate_targets[str(candidate_id)] = [
                        str(UUID(str(value))) for value in coverage_items
                    ]
                candidate_count = len(policy_rankings_by_candidate)
            except (KeyError, TypeError, ValueError) as exc:
                return StageResult.failed(
                    "acquisition",
                    f"could not restore authorized pre-extraction scope: {exc}",
                )

        follow_up_pending = any(
            str(query.get("query_id") or "") not in plan_query_ids
            and str(query.get("query") or "").strip() not in executed_queries
            for query in queries
        )
        page_room = max(
            0,
            min(
                authority.effective_max_extraction_attempts - extraction_attempt_count,
                caps.max_successful_extractions - successful_extraction_count,
            ),
        )
        searches: list[_PlannedSearch] = []
        for query in queries if replay is None else ():
            query_text = str(query.get("query") or "").strip()
            if not query_text or query_text in executed_queries:
                continue
            if len(executed_queries) >= caps.max_search_branches or page_room == 0:
                break
            query_id = str(query.get("query_id") or "")
            # Enough pages were read for the plan. A follow-up was authorized
            # because those pages left a gap, so it still searches.
            if (
                query_id in plan_query_ids
                and successful_extraction_count >= source_target
                and not outstanding_exact_requirement_ids
            ):
                continue
            found_requirement_ids = {
                requirement_id
                for search in searches
                for matched in search.exact_requirements.values()
                for requirement_id in matched
            }
            # Pages already chosen in an earlier round may fill the top results.
            selection_limit = (
                caps.results_per_branch
                if outstanding_exact_requirement_ids - found_requirement_ids
                else min(caps.results_per_branch, page_room + len(scheduled_candidates))
            )
            if policy_rankings_by_candidate:
                selection_limit = min(
                    selection_limit,
                    authority.candidate_budget.max_candidates
                    - len(policy_rankings_by_candidate),
                )
                if selection_limit <= 0:
                    break
            plan_query_id = (
                UUID(query_id)
                if plan_id is not None and query_id in plan_query_ids
                else None
            )
            try:
                # Search is discovery-only. Semantic facet/purpose is metadata and
                # can never select a provider scrape operation.
                result = self.acquisition_service.execute_search(
                    run_id,
                    query_text,
                    backend="firecrawl",
                    plan_id=plan_id if plan_query_id is not None else None,
                    plan_query_id=plan_query_id,
                    idempotency_key=(
                        f"acquire:{run_id}:{query_id or query_text}:"
                        f"selection:{selection_limit}"
                    ),
                    limit=caps.results_per_branch,
                    selection_limit=selection_limit,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("acquisition query failed: %s — %s", query_text, exc)
                continue
            executed_queries.add(query_text)
            response_ids.append(str(result.search_response_id))
            candidate_count += result.candidate_count
            exact_requirement_ids_by_candidate: dict[str, set[str]] = {}
            for requirement_id, exact_candidate_ids in requirement_candidate_groups(
                exact_requirements,
                candidate_identity_map(result.candidates),
            ).items():
                if requirement_id not in outstanding_exact_requirement_ids:
                    continue
                for exact_candidate_id in exact_candidate_ids:
                    exact_requirement_ids_by_candidate.setdefault(
                        str(exact_candidate_id), set()
                    ).add(requirement_id)
            for policy_candidate in result.candidates:
                policy_candidate_id_str = str(policy_candidate.candidate_id)
                policy_url = (
                    policy_candidate.canonical_url
                    or policy_candidate.original_url
                    or policy_candidate.source_url
                    or policy_candidate.final_url
                )
                policy_rankings_by_candidate.setdefault(
                    policy_candidate_id_str,
                    {
                        "candidate_id": policy_candidate_id_str,
                        "url_type": classify_url(
                            str(policy_url or ""),
                            str(policy_candidate.title or ""),
                            str(policy_candidate.snippet or ""),
                        ).value,
                        "decision": "rejected",
                        "selected_ordinal": None,
                    },
                )
            searches.append(
                _PlannedSearch(
                    response_id=str(result.search_response_id),
                    candidates=tuple(result.candidates),
                    coverage_item_ids=_query_coverage_items(
                        query, context, coverage_by_subject
                    ),
                    exact_requirements=exact_requirement_ids_by_candidate,
                )
            )

        follow_up_possible = (
            not follow_up_pending and len(executed_queries) < caps.max_search_branches
        )
        chosen = _share_pages(
            searches,
            already_scheduled=scheduled_candidates,
            outstanding_requirement_ids=outstanding_exact_requirement_ids,
            page_room=page_room,
            held_back=(
                min(
                    authority.effective_max_extraction_attempts
                    * _FOLLOW_UP_PAGE_PERCENT
                    // 100,
                    max(0, page_room - source_target),
                )
                if follow_up_possible
                else 0
            ),
        )
        for search, cand in chosen:
            cid_str = str(cand.candidate_id)
            scheduled_candidates.add(cid_str)
            planned_selected_candidate_ids.append(cand.candidate_id)
            matched_requirements = search.exact_requirements.get(cid_str, set())
            if matched_requirements:
                exact_source_candidate_ids.add(cand.candidate_id)
                outstanding_exact_requirement_ids.difference_update(
                    matched_requirements
                )
            policy_rankings_by_candidate[cid_str].update(
                {
                    "decision": "selected",
                    "selected_ordinal": len(planned_selected_candidate_ids) - 1,
                    "search_response_id": search.response_id,
                    "candidate_occurrence_id": str(cand.occurrence_id),
                }
            )
            scheduled_occurrences.append((cand, search.response_id))
            extraction_attempt_count += 1
        # A page found by several searches counts towards all of their questions.
        for search in searches:
            for cand in search.candidates:
                cid_str = str(cand.candidate_id)
                if cid_str not in scheduled_candidates:
                    continue
                if cid_str not in candidate_ids:
                    candidate_ids.append(cid_str)
                targets = candidate_targets.setdefault(cid_str, [])
                exact_targets = [
                    coverage_by_subject[requirement_id]
                    for requirement_id in sorted(
                        search.exact_requirements.get(cid_str, ())
                    )
                    if requirement_id in coverage_by_subject
                ]
                for target in (*search.coverage_item_ids, *exact_targets):
                    if target not in targets:
                        targets.append(target)
        for selected_id in planned_selected_candidate_ids if searches else ():
            policy_rankings_by_candidate[str(selected_id)]["coverage_item_ids"] = list(
                candidate_targets[str(selected_id)]
            )

        if replay is None and planned_selected_candidate_ids:
            kept = limit_generic_pages(
                [
                    is_generic_url_type(
                        UrlType(policy_rankings_by_candidate[str(item)]["url_type"])
                    )
                    for item in planned_selected_candidate_ids
                ],
                len(planned_selected_candidate_ids),
                authority.candidate_budget.max_generic_page_share,
                protected={
                    index
                    for index, item in enumerate(planned_selected_candidate_ids)
                    if item in exact_source_candidate_ids
                },
            )
            dropped = {
                str(item)
                for index, item in enumerate(planned_selected_candidate_ids)
                if index not in kept
            }
            if dropped:
                logger.info("dropped %d extra generic pages", len(dropped))
                for cid_str in dropped:
                    row = policy_rankings_by_candidate[cid_str]
                    row["decision"] = "rejected"
                    row["selected_ordinal"] = None
                    row["decision_reason"] = "extra generic page"
                    candidate_targets.pop(cid_str, None)
                planned_selected_candidate_ids = [
                    planned_selected_candidate_ids[index] for index in kept
                ]
                for ordinal, kept_id in enumerate(planned_selected_candidate_ids):
                    policy_rankings_by_candidate[str(kept_id)]["selected_ordinal"] = (
                        ordinal
                    )
                scheduled_occurrences = [
                    pair
                    for pair in scheduled_occurrences
                    if str(pair[0].candidate_id) not in dropped
                ]
                candidate_ids = [item for item in candidate_ids if item not in dropped]
                extraction_attempt_count -= len(dropped)

        if policy_rankings_by_candidate:
            policy_rankings = list(policy_rankings_by_candidate.values())
            policy_scope = pre_extraction_scope(
                policy_rankings,
                planned_selected_candidate_ids,
            )
            try:
                pre_extraction = self.candidate_policy_service.evaluate_pre_extraction(
                    run_id,
                    None,
                    policy_rankings,
                    planned_selected_candidate_ids,
                    authority.candidate_budget,
                    lifecycle_revision=run_revision,
                )
            except CandidatePolicyError as exc:
                return StageResult.failed(
                    "acquisition",
                    f"candidate pre-extraction policy failed: {exc}",
                )
            hard_limits = tuple(
                sorted(
                    item.limit_name for item in pre_extraction.result.hard_violations
                )
            )
            if hard_limits:
                raise CandidateBudgetHardRejected(
                    CandidateBudgetAdmissionContext(
                        run_id=run_id,
                        lifecycle_revision=run_revision,
                        check_id=pre_extraction.check_id,
                        scope=policy_scope,
                        scope_fingerprint=pre_extraction.content_sha256,
                        violated_limits=hard_limits,
                    )
                )
            unresolved_soft_limits = tuple(
                sorted(
                    item.limit_name
                    for item in pre_extraction.result.soft_violations
                    if item.limit_name not in pre_extraction.overridden_limits
                )
            )
            if unresolved_soft_limits:
                raise CandidateBudgetOverrideRequired(
                    CandidateBudgetAdmissionContext(
                        run_id=run_id,
                        lifecycle_revision=run_revision,
                        check_id=pre_extraction.check_id,
                        scope=policy_scope,
                        scope_fingerprint=pre_extraction.content_sha256,
                        violated_limits=unresolved_soft_limits,
                    )
                )

        for cand, search_response_id in scheduled_occurrences:
            cid_str = str(cand.candidate_id)
            raw_item = cand.raw_item
            provider_metadata = (
                raw_item.get("metadata") if isinstance(raw_item, Mapping) else {}
            ) or {}
            url = (
                cand.canonical_url
                or cand.original_url
                or cand.source_url
                or cand.final_url
            )
            request_metadata: dict[str, Any] = {
                "candidate_id": cid_str,
                "candidate_occurrence_id": str(cand.occurrence_id),
                "search_response_id": search_response_id,
                "firecrawl": {
                    "result_index": len(raw_ingest_requests),
                    "scrape_id": provider_metadata.get("scrapeId"),
                    "source_url": provider_metadata.get("sourceURL") or url,
                    "status_code": provider_metadata.get("statusCode"),
                },
            }

            preflight: CandidatePreflightResult | None = None
            raw_preflight = provider_metadata.get("_preflight")
            if isinstance(raw_preflight, Mapping):
                preflight = CandidatePreflightResult.from_metadata(raw_preflight)
            else:
                preflight = validate_candidate_url(str(url or ""))

            markdown = (
                raw_item.get("markdown") if isinstance(raw_item, Mapping) else None
            )
            if preflight is None and isinstance(markdown, str):
                synthetic = SearchAdapterResult(
                    raw_payload=(
                        b'{"markdown": ""}'
                        if not markdown
                        else b'{"markdown": ' + json.dumps(markdown).encode() + b"}"
                    ),
                    http_status=_safe_int(provider_metadata.get("statusCode")),
                    transport_metadata={
                        "content_type": provider_metadata.get("contentType")
                        or provider_metadata.get("content_type")
                    },
                )
                preflight = self.preflight_checker.check(synthetic)

            if preflight is not None:
                _apply_preflight_metadata(request_metadata, preflight)

            item: dict[str, Any] = {
                "requested_url": str(url or "unknown:"),
                "title": cand.title,
                "metadata": request_metadata,
            }
            if (
                isinstance(markdown, str)
                and markdown.strip()
                and preflight is not None
                and not preflight.terminal
            ):
                item["request"] = IngestRequest(
                    requested_url=str(url),
                    final_url=provider_metadata.get("url")
                    or provider_metadata.get("sourceURL")
                    or str(url),
                    content=markdown.encode("utf-8"),
                    normalized_content=markdown.encode("utf-8"),
                    mime_type="text/markdown",
                    title=cand.title,
                    http_status=_safe_int(provider_metadata.get("statusCode")),
                    firecrawl_version="cli-1.19.27",
                    crawl_options={
                        "operation": "bounded candidate scrape",
                        "formats": ["markdown"],
                    },
                    metadata=request_metadata,
                )
                successful_urls += 1
            elif preflight is not None and preflight.terminal:
                item["error"] = _audit_message(preflight)

            raw_ingest_requests.append(item)

        if coverage_revision is not None:
            try:
                wave_count = context.get(ContextKeys.WAVE_COUNT, 0)
                for index, cand_id in enumerate(candidate_ids):
                    for item_id in candidate_targets.get(cand_id, []):
                        self.coverage_service.apply_candidate_identified(
                            run_id,
                            UUID(item_id),
                            candidate_id=UUID(cand_id),
                            idempotency_key=(
                                f"acquire:cand:{run_id}:w{wave_count}:{index}:{item_id}"
                            ),
                        )
            except Exception as exc:  # noqa: BLE001
                logger.warning("coverage update after acquisition failed: %s", exc)

        context[ContextKeys.SEARCH_RESPONSE_IDS] = response_ids
        context[ContextKeys.CANDIDATE_COUNT] = candidate_count
        context[ContextKeys.SUCCESSFUL_URLS] = successful_urls
        context["raw_ingest_requests"] = raw_ingest_requests
        context["extraction_attempt_count"] = extraction_attempt_count
        context["successful_extraction_count"] = successful_extraction_count

        if raw_ingest_requests:
            try:
                self.run_service.transition(
                    run_id,
                    "extracting",
                    expected_revision=run_revision,
                    idempotency_key=f"stage:acquisition_done:{run_id}:{uuid4()}",
                    actor_type="orchestrator",
                    actor_identifier="DeterministicPlannedAcquisitionStage",
                    triggering_event="run.extracting",
                    reason=(
                        f"acquired {candidate_count} candidates for bounded extraction"
                    ),
                )
            except (RunStateError, StaleRunRevisionError) as exc:
                return StageResult.failed("acquisition", str(exc))
            return StageResult.ok(
                "acquisition",
                f"executed {len(response_ids)} new queries, {candidate_count} candidates",
                details={
                    ContextKeys.SEARCH_RESPONSE_IDS: response_ids,
                    ContextKeys.CANDIDATE_COUNT: candidate_count,
                    ContextKeys.SUCCESSFUL_URLS: successful_urls,
                },
            )

        try:
            self.run_service.transition(
                run_id,
                "coverage_review",
                expected_revision=run_revision,
                idempotency_key=f"stage:acquisition_empty:{run_id}:{uuid4()}",
                actor_type="orchestrator",
                actor_identifier="DeterministicPlannedAcquisitionStage",
                triggering_event="run.coverage_review",
                reason="no candidates admitted within persisted acquisition budget",
            )
        except (RunStateError, StaleRunRevisionError) as exc:
            return StageResult.failed("acquisition", str(exc))
        return StageResult.ok(
            "acquisition",
            f"executed {len(response_ids)} new queries, 0 candidates (empty)",
            details={
                ContextKeys.SEARCH_RESPONSE_IDS: response_ids,
                ContextKeys.CANDIDATE_COUNT: 0,
                ContextKeys.SUCCESSFUL_URLS: 0,
            },
        )


__all__ = [
    "DeterministicPlannedAcquisitionStage",
    "DeterministicPlannedTemporalAcquisitionService",
    "PlannedAcquisitionAuthority",
    "load_planned_acquisition_authority",
]
