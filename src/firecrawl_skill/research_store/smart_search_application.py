"""Application-owned smart-search planning and provenance operations."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from firecrawl_skill.research_domain import load_model, serialize_model
from firecrawl_skill.research_domain.models import ResearchSpec, TimeWindow

from .acquisition.candidate_ranking import CandidateBudget
from .budget_policy import DEFAULT_POLICY, needs_comparative_source_follow_up
from .query_policy import materialize_query_plan, semantic_query_proposals
from .run_budget_authority import bind_planned_acquisition_budget_authority
from .semantic_service import SemanticCallService
from .smart_objective_intent import unbounded_discovery_window
from .smart_orchestrator import PlanningBundle, persist_planning_bundle


def evaluate_budget(
    spec: ResearchSpec,
    run_revision: int,
    candidate_budget: CandidateBudget | None = None,
) -> dict[str, Any]:
    planning_snapshot = DEFAULT_POLICY.evaluate(
        spec,
        spec_revision=1,
        run_revision=run_revision,
        user_limits={},
    ).to_dict()
    return bind_planned_acquisition_budget_authority(
        planning_snapshot,
        candidate_budget or CandidateBudget.from_env(),
    )


def deterministic_queries(topic: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Deterministic-debug query fixture; never autonomous planner authority."""

    return (
        [
            {
                "query": topic,
                "facet": "exact_objective",
                "intended_source_class": "unspecified",
                "expected_organizations": [],
                "expected_contribution": "direct evidence for the stated objective",
            }
        ],
        {"status": "debug_fixture", "authority": "deterministic_debug_only"},
    )


def local_semantic_query_planner(
    topic: str,
    max_queries: int,
    semantic_service: SemanticCallService,
    semantic_context: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Use the configured local semantic model as the sole planner authority."""

    spec_payload = semantic_context.get("research_spec")
    if not isinstance(spec_payload, dict):
        raise ValueError(
            "local semantic query planning requires persisted ResearchSpec"
        )
    spec = load_model(spec_payload)
    if not isinstance(spec, ResearchSpec):
        raise ValueError("local semantic query planning ResearchSpec is malformed")
    return semantic_query_proposals(
        topic=topic,
        max_queries=max_queries,
        semantic_service=semantic_service,
        semantic_context=semantic_context,
        spec=spec,
    )


def canonical_plan(
    spec: ResearchSpec,
    queries: list[dict[str, Any]],
    *,
    run_id: UUID | None = None,
    discovery_window: TimeWindow | None = None,
    max_queries: int | None = None,
) -> dict[str, Any]:
    """Deterministically materialize semantic proposals into SearchPlan authority."""

    cap = max_queries if max_queries is not None else max(1, len(queries))
    return materialize_query_plan(
        spec,
        queries,
        run_id=run_id,
        discovery_window=discovery_window or unbounded_discovery_window(),
        max_queries=cap,
    )


def planned_search_limit(
    max_search_branches: int,
    *,
    spec: ResearchSpec | None = None,
    max_adaptive_cycles: int = 0,
) -> int:
    """Set the first plan's allowance after holding back follow-up searches."""
    reserve = 1
    if (
        spec is not None
        and max_adaptive_cycles >= 3
        and max_search_branches >= len(spec.questions) + 2
        and needs_comparative_source_follow_up(spec)
    ):
        reserve = 2
    return max(1, max_search_branches - reserve)


def plan_queries(
    topic: str,
    max_queries: int,
    semantic_service: SemanticCallService,
    semantic_context: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    queries, provenance = local_semantic_query_planner(
        topic,
        max_queries,
        semantic_service,
        semantic_context,
    )
    if not queries:
        detail = str(provenance.get("error") or provenance.get("status") or "unknown")
        raise ValueError(
            "local semantic query planner produced no authorized queries: " + detail
        )
    return queries, provenance


def persist_planner_provenance(
    run_service: Any,
    run_id: UUID,
    planner_provenance: dict[str, Any],
    invocation_id: str,
    *,
    objective_intent_provenance: dict[str, Any] | None = None,
) -> None:
    with run_service.uow_factory() as uow:
        uow.runs.append_event(
            run_id,
            "planning.provenance_recorded",
            "orchestrator",
            f"smart:planning-provenance:{run_id}:r1",
            actor_identifier="fsearch_smart",
            payload={
                "planner": planner_provenance,
                "objective_intent": objective_intent_provenance or {},
                "external_invocation_id": invocation_id,
            },
        )
        uow.commit()


def initialize_planning_bundle(
    run_service: Any,
    status: Any,
    *,
    topic: str,
    spec: ResearchSpec,
    invocation_id: str,
    candidate_budget: CandidateBudget | None = None,
    discovery_window: TimeWindow | None = None,
    objective_intent_provenance: dict[str, Any] | None = None,
) -> PlanningBundle:
    """Persist semantic proposal, deterministic plan, budget, and provenance."""

    budget = evaluate_budget(
        spec,
        status.lifecycle_revision,
        candidate_budget,
    )
    semantic = SemanticCallService(
        run_service.uow_factory,
        host_artifact_supplier=getattr(run_service, "host_artifact_supplier", None),
    )
    caps = budget["effective_caps"]
    max_queries = planned_search_limit(
        int(caps["max_search_branches"]),
        spec=spec,
        max_adaptive_cycles=int(caps["max_adaptive_cycles"]),
    )
    queries, planner_provenance = plan_queries(
        topic,
        max_queries,
        semantic,
        {
            "run_id": str(status.id),
            "run_revision": status.lifecycle_revision,
            "stage": "planning",
            "schema_name": "search-query-proposal-v1",
            "schema_version": 1,
            "artifact_type": "search_query_proposal",
            "idempotency_key": f"smart:planner:{status.id}:r1",
            "policy_version": budget["policy_version"],
            "research_spec": serialize_model(spec),
        },
    )
    bundle = persist_planning_bundle(
        run_service,
        status.id,
        spec=spec,
        budget=budget,
        plan=canonical_plan(
            spec,
            queries,
            run_id=status.id,
            discovery_window=discovery_window,
            max_queries=max_queries,
        ),
        run_revision=status.lifecycle_revision,
    )
    persist_planner_provenance(
        run_service,
        status.id,
        planner_provenance,
        invocation_id,
        objective_intent_provenance=objective_intent_provenance,
    )
    return bundle


__all__ = [
    "canonical_plan",
    "deterministic_queries",
    "evaluate_budget",
    "initialize_planning_bundle",
    "local_semantic_query_planner",
    "persist_planner_provenance",
    "plan_queries",
    "planned_search_limit",
]
