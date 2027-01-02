"""Canonical #311 planned-acquisition authority boundary.

Semantic query fields never select provider operations. Planned acquisition uses
the persisted PostgreSQL budget snapshot plus durable extraction/search state to
compute the remaining deterministic candidate-selection allowance. Low-level
search services remain available for specialist use, but production controller
composition routes through the classes in this module.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any
from uuid import UUID, uuid4

from firecrawl_skill.research_domain import load_model
from firecrawl_skill.research_domain.models import ResearchSpec

from .acquisition.candidate_ranking import (
    CandidateBudget,
    classify_url,
)
from ..outage import report_outage
from .acquisition.adapters.bounded_firecrawl import search_got_no_reply
from .acquisition.models import AcquisitionResult
from .acquisition.ports import AcquisitionExecutor
from .assessment.coverage import CoverageService
from .config import StoreConfig
from .run_pauses import SEARCHES_REJECTED, may_pause
from .run_service import ResearchRunService
from .strategy_service import StrategyRevisionService
from .acquisition.temporal_acquisition import TemporalAcquisitionService
from .budget_policy import ResourceCaps, needs_comparative_source_follow_up
from .candidate_budget_outcomes import (
    CandidateBudgetAdmissionContext,
    CandidateBudgetHardRejected,
)
from .archetype_profiles import resolve_query_routing
from .query_policy import relax_empty_query
from .candidate_policy_service import (
    CandidatePolicyError,
    CandidatePolicyService,
    pre_extraction_scope,
)
from .exact_source_authority import candidate_identity_map, requirement_candidate_groups
from .orchestrator import _minimum_authoritative_source_target
from .read_models import CandidateOccurrenceRecord
from .plan_recency import plan_query_recency_tbs
from .recency import normalize_recency_window
from .run_budget_authority import (
    load_persisted_candidate_budget,
    load_planned_extraction_attempt_limit,
)
from .resume_state_repository import PostgresResumeStateReader
from .selected_pages import DIRECT_EXACT_SOURCE_REASON, restore_selection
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
    # Searches of earlier rounds. This round's own are replayed from storage, so
    # a run killed between searching and choosing still chooses from all of them.
    executed_query_texts: frozenset[str]
    attempted_candidate_ids: frozenset[str]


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
        earlier = uow.search_responses.queries_before_this_round(run_id)
    if attempted > effective_max_extraction_attempts:
        raise ValueError(
            "persisted extraction attempts exceed reconciled planned acquisition budget"
        )
    if succeeded > caps.max_successful_extractions:
        raise ValueError(
            "persisted successful extractions exceed authoritative budget snapshot"
        )
    return PlannedAcquisitionAuthority(
        caps=caps,
        candidate_budget=candidate_budget,
        effective_max_extraction_attempts=effective_max_extraction_attempts,
        attempted=attempted,
        succeeded=succeeded,
        executed_query_texts=frozenset(
            stripped for text in earlier if (stripped := str(text or "").strip())
        ),
        attempted_candidate_ids=frozenset(
            str(attempt["candidate_id"]) for attempt in attempts
        ),
    )


def _maybe_retry_relaxed_empty_search(
    *,
    acquisition_service: Any,
    run_id: UUID,
    query_text: str,
    initial_result: AcquisitionResult,
    idempotency_key: str,
    limit: int,
    selection_limit: int,
    batch_selection: bool,
    extra_search_kwargs: Mapping[str, Any],
    executed_queries: set[str],
) -> AcquisitionResult:
    """Run at most one broadened retry after a zero-result search."""
    relaxed = relax_empty_query(query_text)
    if not relaxed or relaxed in executed_queries:
        return initial_result
    relaxed_kwargs = dict(extra_search_kwargs)
    if batch_selection:
        relaxed_kwargs["defer_selection"] = True
    try:
        relaxed_result = acquisition_service.execute_search(
            run_id,
            relaxed,
            backend="firecrawl",
            plan_id=None,
            plan_query_id=None,
            idempotency_key=f"{idempotency_key}:relaxed",
            limit=limit,
            selection_limit=selection_limit,
            **relaxed_kwargs,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("relaxed acquisition query failed: %s — %s", relaxed, exc)
        return initial_result
    if relaxed_result.status in {"succeeded", "empty"}:
        executed_queries.add(relaxed)
    if relaxed_result.status == "succeeded" and relaxed_result.candidate_count > 0:
        return relaxed_result
    return initial_result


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
        categories: str | None = None,
        tbs: str | None = None,
        metadata: dict[str, Any] | None = None,
        authority_context: Any | None = None,
        replay_existing: bool = True,
        defer_selection: bool = False,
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
        normalized_categories = (categories or "").strip() or None
        key = idempotency_key or self._default_key(
            run_uuid,
            query_text,
            plan_query_id=(
                UUID(str(plan_query_id)) if plan_query_id is not None else None
            ),
            limit=limit,
            sources=sources,
            tbs=tbs,
            categories=normalized_categories,
        )
        self._assert_exact_replay_semantics(run_uuid, key, window)
        delegate_kwargs: dict[str, Any] = {
            "backend": backend,
            "plan_id": plan_id,
            "plan_query_id": plan_query_id,
            "parent_invocation_id": parent_invocation_id,
            "idempotency_key": key,
            "limit": limit,
            "sources": sources,
            "tbs": provider_tbs,
            "metadata": persisted_metadata,
            "authority_context": authority_context,
            "replay_existing": replay_existing,
        }
        if normalized_categories:
            delegate_kwargs["categories"] = normalized_categories
        result = self.delegate.execute_search(
            run_uuid,
            query_text,
            **delegate_kwargs,
        )
        candidates, admission = self._temporally_admitted_occurrences(
            run_uuid,
            result.search_response_id,
            result.candidates,
            now=self._persisted_response_reference(result),
        )
        selection: dict[str, Any] | None = None
        if not defer_selection:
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
    for fields, item_type in (
        (("intended_source_classes", "intended_source_class"), "source_requirement"),
        (("freshness_requirement",), "freshness_requirement"),
    ):
        if any(query.get(field) for field in fields):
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


class DeterministicPlannedAcquisitionStage:
    """Production acquisition stage for a persisted deterministic SearchPlan."""

    def __init__(
        self,
        run_service: ResearchRunService,
        acquisition_service: AcquisitionExecutor,
        coverage_service: CoverageService,
        strategy_service: StrategyRevisionService,
        config: StoreConfig,
        candidate_policy_service: CandidatePolicyService | None = None,
    ) -> None:
        self.run_service = run_service
        self.acquisition_service = acquisition_service
        self.coverage_service = coverage_service
        self.strategy_service = strategy_service
        self.config = config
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
        candidate_ids: list[str] = []
        policy_rankings_by_candidate: dict[str, dict[str, Any]] = {}
        planned_selected_candidate_ids: list[UUID] = []
        exact_source_candidate_ids: set[UUID] = set()
        candidate_targets: dict[str, list[str]] = context.setdefault(
            "candidate_coverage_items", {}
        )
        scheduled_candidates = set(authority.attempted_candidate_ids)
        executed_queries = set(authority.executed_query_texts)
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
            replay = self.candidate_policy_service.settled_selection(
                run_id, run_revision
            )
            if replay is not None:
                restored = restore_selection(self.run_service, run_id, replay["scope"])
                policy_rankings_by_candidate = restored.rankings
                candidate_targets.update(restored.coverage_items)
                candidate_ids = list(restored.coverage_items)
                planned_selected_candidate_ids = [
                    page.candidate_id for page in restored.occurrences
                ]
                extraction_attempt_count += len(restored.occurrences)
                if (
                    extraction_attempt_count
                    > authority.effective_max_extraction_attempts
                ):
                    raise ValueError("it exceeds the run's extraction-attempt limit")
                response_ids = sorted(
                    {
                        str(page.search_response_id)
                        for page in restored.occurrences
                        if isinstance(page, CandidateOccurrenceRecord)
                    }
                )
                candidate_count = len(restored.rankings)
        except (CandidatePolicyError, KeyError, TypeError, ValueError) as exc:
            return StageResult.failed(
                "acquisition", f"could not restore the page selection: {exc}"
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
        # Fetch explicitly named URLs directly before running any web search.
        direct_exact_scheduled = False
        if replay is None and outstanding_exact_requirement_ids and page_room > 0:
            direct_exact_scheduled = self._schedule_direct_exact_sources(
                run_id=run_id,
                context=context,
                exact_requirements=exact_requirements,
                outstanding_exact_requirement_ids=outstanding_exact_requirement_ids,
                coverage_by_subject=coverage_by_subject,
                scheduled_candidates=scheduled_candidates,
                candidate_ids=candidate_ids,
                candidate_targets=candidate_targets,
                planned_selected_candidate_ids=planned_selected_candidate_ids,
                exact_source_candidate_ids=exact_source_candidate_ids,
                policy_rankings_by_candidate=policy_rankings_by_candidate,
                page_room=page_room,
            )
            if direct_exact_scheduled:
                candidate_count += len(planned_selected_candidate_ids)
                extraction_attempt_count += len(planned_selected_candidate_ids)

        searches: list[_PlannedSearch] = []
        pending_round: list[tuple[Mapping[str, Any], AcquisitionResult, int]] = []
        batch_selection = (
            type(self.acquisition_service).execute_search
            is DeterministicPlannedTemporalAcquisitionService.execute_search
        )
        planned_candidate_slots: int = 0
        archetype = context["spec"].get("research_archetype")
        research_category_assigned = False
        failure: str = ""
        failed_service: str = ""
        with self.run_service.uow_factory() as uow:
            earlier_failures = {
                item.query_text: item.failures
                for item in uow.search_responses.failed_searches(run_id)
            }
        for query in queries if replay is None and not direct_exact_scheduled else ():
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
            if planned_candidate_slots:
                selection_limit = min(
                    selection_limit,
                    authority.candidate_budget.max_candidates - planned_candidate_slots,
                )
                if selection_limit <= 0:
                    break
            plan_query_id = (
                UUID(query_id)
                if plan_id is not None and query_id in plan_query_ids
                else None
            )
            key = (
                f"acquire:{run_id}:{query_id or query_text}:selection:{selection_limit}"
            )
            if tries := earlier_failures.get(query_text):
                key += f":retry:{tries}"
            try:
                # Search is discovery-only. Semantic facet/purpose is metadata and
                # can never select a provider scrape operation.
                query_tbs = query.get("tbs")
                if (
                    not query_tbs
                    and plan_query_id is None
                    and query.get("freshness_requirement")
                ):
                    query_tbs = plan_query_recency_tbs(query)
                query_sources, query_categories, research_category_assigned = (
                    resolve_query_routing(
                        archetype,
                        query,
                        category_already_assigned=research_category_assigned,
                    )
                )
                extra_search_kwargs: dict[str, Any] = {}
                if query_sources != "web":
                    extra_search_kwargs["sources"] = query_sources
                if query_categories:
                    extra_search_kwargs["categories"] = query_categories
                if query_tbs:
                    extra_search_kwargs["tbs"] = str(query_tbs)
                if batch_selection:
                    result = self.acquisition_service.execute_search(
                        run_id,
                        query_text,
                        backend="firecrawl",
                        plan_id=plan_id if plan_query_id is not None else None,
                        plan_query_id=plan_query_id,
                        idempotency_key=key,
                        limit=caps.results_per_branch,
                        selection_limit=selection_limit,
                        defer_selection=True,
                        **extra_search_kwargs,
                    )
                else:
                    result = self.acquisition_service.execute_search(
                        run_id,
                        query_text,
                        backend="firecrawl",
                        plan_id=plan_id if plan_query_id is not None else None,
                        plan_query_id=plan_query_id,
                        idempotency_key=key,
                        limit=caps.results_per_branch,
                        selection_limit=selection_limit,
                        **extra_search_kwargs,
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning("acquisition query failed: %s — %s", query_text, exc)
                self.run_service.status(run_id=run_id)  # Stops if PostgreSQL is gone.
                failure, failed_service = str(exc), "search"
                continue
            if result.status not in {"succeeded", "empty"}:
                failure = str(result.search_response.get("error_message") or "no reply")
                failed_service = "Firecrawl"
                continue
            executed_queries.add(query_text)
            if (
                result.status == "empty"
                and len(executed_queries) < caps.max_search_branches
            ):
                result = _maybe_retry_relaxed_empty_search(
                    acquisition_service=self.acquisition_service,
                    run_id=run_id,
                    query_text=query_text,
                    initial_result=result,
                    idempotency_key=key,
                    limit=caps.results_per_branch,
                    selection_limit=selection_limit,
                    batch_selection=batch_selection,
                    extra_search_kwargs=extra_search_kwargs,
                    executed_queries=executed_queries,
                )
            planned_candidate_slots += min(result.candidate_count, selection_limit)
            pending_round.append((query, result, selection_limit))

        if batch_selection and pending_round:
            selected_results = self.acquisition_service.select_round_occurrences(
                run_id,
                [(res, sel_limit) for _, res, sel_limit in pending_round],
            )
            completed_round = [
                (query, selected_res)
                for (query, _, _), selected_res in zip(
                    pending_round, selected_results, strict=True
                )
            ]
        else:
            completed_round = [(query, res) for query, res, _ in pending_round]

        for query, result in completed_round:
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

        # Once other searches have worked, one that Firecrawl keeps rejecting is a
        # limitation of the answer and not a reason to stop.
        if failure and not searches:
            reason = f"no search could run: {failure}"
            if search_got_no_reply(failure) or (
                not authority.executed_query_texts
                and may_pause(
                    self.run_service.uow_factory, run_id, SEARCHES_REJECTED, reason
                )
            ):
                report_outage(failed_service, reason)

        held_back = 0
        searches_left = caps.max_search_branches - len(executed_queries)
        if searches_left > 0:
            if not follow_up_pending:
                held_back = min(
                    authority.effective_max_extraction_attempts
                    * _FOLLOW_UP_PAGE_PERCENT
                    // 100,
                    max(0, page_room - source_target),
                )
            later_waves = (
                int(context.get("_max_adaptive_cycles") or 0)
                - int(context.get(ContextKeys.WAVE_COUNT) or 0)
                - 1
            )
            comparison_reserve = min(searches_left, later_waves, page_room - 1, 2)
            if comparison_reserve > held_back:
                spec = load_model(dict(context["spec"]))
                if isinstance(
                    spec, ResearchSpec
                ) and needs_comparative_source_follow_up(spec):
                    held_back = comparison_reserve
        chosen = _share_pages(
            searches,
            already_scheduled=scheduled_candidates,
            outstanding_requirement_ids=outstanding_exact_requirement_ids,
            page_room=page_room,
            held_back=held_back,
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

        # A restored selection was accepted before, perhaps by an older version.
        if policy_rankings_by_candidate and replay is None:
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
                sorted(item.limit_name for item in pre_extraction.result.violations)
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

        if coverage_revision is not None:
            try:
                for cand_id in candidate_ids:
                    for item_id in candidate_targets.get(cand_id, []):
                        self.coverage_service.apply_candidate_identified(
                            run_id,
                            UUID(item_id),
                            candidate_id=UUID(cand_id),
                            idempotency_key=f"acquire:cand:{run_id}:{cand_id}:{item_id}",
                        )
            except Exception as exc:  # noqa: BLE001
                logger.warning("coverage update after acquisition failed: %s", exc)

        context[ContextKeys.SEARCH_RESPONSE_IDS] = response_ids
        context[ContextKeys.CANDIDATE_COUNT] = candidate_count
        context["extraction_attempt_count"] = extraction_attempt_count
        context["successful_extraction_count"] = successful_extraction_count

        if planned_selected_candidate_ids:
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
            return StageResult.ok(
                "acquisition",
                f"executed {len(response_ids)} new queries, {candidate_count} candidates",
                details={
                    ContextKeys.SEARCH_RESPONSE_IDS: response_ids,
                    ContextKeys.CANDIDATE_COUNT: candidate_count,
                },
            )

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
        return StageResult.ok(
            "acquisition",
            f"executed {len(response_ids)} new queries, 0 candidates (empty)",
            details={
                ContextKeys.SEARCH_RESPONSE_IDS: response_ids,
                ContextKeys.CANDIDATE_COUNT: 0,
            },
        )

    def _schedule_direct_exact_sources(
        self,
        *,
        run_id: UUID,
        context: Mapping[str, Any],
        exact_requirements: list[dict[str, Any]],
        outstanding_exact_requirement_ids: set[str],
        coverage_by_subject: Mapping[str, str],
        scheduled_candidates: set[str],
        candidate_ids: list[str],
        candidate_targets: dict[str, list[str]],
        planned_selected_candidate_ids: list[UUID],
        exact_source_candidate_ids: set[UUID],
        policy_rankings_by_candidate: dict[str, dict[str, Any]],
        page_room: int,
    ) -> bool:
        """Register and select unattempted exact-source URLs without searching."""
        question_targets = [
            str(item["coverage_item_id"])
            for item in context.get("coverage_items", [])
            if isinstance(item, Mapping)
            and item.get("item_type") in {"question", "claim"}
            and item.get("coverage_item_id") is not None
        ]
        scheduled_any = False
        with self.run_service.uow_factory() as uow:
            candidates_repo = getattr(uow, "candidates", None)
            if candidates_repo is None or not hasattr(
                candidates_repo, "register_direct_candidate"
            ):
                return False
            existing_candidates = list(candidates_repo.list_candidates(run_id))
            attempted_candidates = [
                cand
                for cand in existing_candidates
                if str(cand.candidate_id) in scheduled_candidates
            ]
            attempted_groups = requirement_candidate_groups(
                exact_requirements,
                candidate_identity_map(attempted_candidates),
            )
            for requirement in exact_requirements:
                if len(planned_selected_candidate_ids) >= page_room:
                    break
                requirement_id = str(requirement["requirement_id"])
                if requirement_id not in outstanding_exact_requirement_ids:
                    continue
                if attempted_groups.get(requirement_id):
                    continue
                canonical_url = str(requirement.get("canonical_url") or "").strip()
                if not canonical_url:
                    continue
                candidate = candidates_repo.register_direct_candidate(
                    run_id,
                    canonical_url,
                    backend_metadata={"exact_source_requirement_id": requirement_id},
                )
                cid_str = str(candidate.candidate_id)
                if cid_str in scheduled_candidates:
                    continue
                scheduled_candidates.add(cid_str)
                if cid_str not in candidate_ids:
                    candidate_ids.append(cid_str)
                planned_selected_candidate_ids.append(candidate.candidate_id)
                exact_source_candidate_ids.add(candidate.candidate_id)
                outstanding_exact_requirement_ids.discard(requirement_id)
                targets = candidate_targets.setdefault(cid_str, [])
                req_target = coverage_by_subject.get(requirement_id)
                for target in (
                    *([req_target] if req_target else ()),
                    *question_targets,
                ):
                    if target not in targets:
                        targets.append(target)
                policy_rankings_by_candidate[cid_str] = {
                    "candidate_id": cid_str,
                    "url_type": classify_url(canonical_url, "", "").value,
                    "decision": "selected",
                    "selected_ordinal": len(planned_selected_candidate_ids) - 1,
                    "decision_reason": DIRECT_EXACT_SOURCE_REASON,
                    "coverage_item_ids": list(targets),
                }
                scheduled_any = True
            if scheduled_any:
                uow.commit()
        return scheduled_any


__all__ = [
    "DeterministicPlannedAcquisitionStage",
    "DeterministicPlannedTemporalAcquisitionService",
    "PlannedAcquisitionAuthority",
    "load_planned_acquisition_authority",
]
