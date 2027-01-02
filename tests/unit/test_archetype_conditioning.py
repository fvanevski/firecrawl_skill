"""Tests for Issue #459: 5-value research_archetype and declarative ARCHETYPE_PROFILES."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from jsonschema import Draft202012Validator

from firecrawl_skill.research_domain import load_model
from firecrawl_skill.research_store.archetype_profiles import (
    ARCHETYPE_PROFILES,
    RESEARCH_ARCHETYPES,
    archetype_profile,
    normalize_archetype,
    resolve_query_routing,
)
from firecrawl_skill.research_store.budget_policy import conservative_research_spec
from firecrawl_skill.research_store.query_policy import (
    materialize_followup_queries,
    materialize_query_plan,
)
from firecrawl_skill.research_store.smart_objective_intent import (
    SMART_OBJECTIVE_INTENT_SCHEMA,
    SmartObjectiveIntentError,
    materialize_smart_objective_intent,
    unbounded_discovery_window,
)


def test_archetype_profiles_cover_all_five_archetypes_with_graceful_default() -> None:
    assert set(ARCHETYPE_PROFILES) == set(RESEARCH_ARCHETYPES)
    assert normalize_archetype("breaking_news") == "breaking_news"
    assert normalize_archetype("legislative_legal") == "legislative_gov"
    assert normalize_archetype("unknown_thing") == "general"
    assert normalize_archetype(None) == "general"
    assert archetype_profile("breaking_news").search_sources == "web,news"
    assert archetype_profile("academic_science").search_categories == "research"
    assert archetype_profile("general").search_sources == "web"
    assert archetype_profile("general").search_categories is None


def test_smart_objective_intent_validates_and_materializes_archetype() -> None:
    now = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
    base_payload = {
        "schema_version": "smart-objective-intent-v3",
        "objective": "How do mRNA lipid nanoparticles escape endosomes?",
        "research_archetype": "academic_science",
        "research_questions": ["How do mRNA lipid nanoparticles escape endosomes?"],
        "entities": ["mRNA", "lipid nanoparticles"],
        "jurisdictions": [],
        "user_constraints": [],
        "temporal": {
            "kind": "none",
            "start": None,
            "end": None,
            "last_quantity": None,
            "last_unit": None,
        },
        "assumptions": [],
        "ambiguities": [],
    }
    assert Draft202012Validator(SMART_OBJECTIVE_INTENT_SCHEMA).is_valid(base_payload)

    mat = materialize_smart_objective_intent(
        base_payload, execution_mode="autonomous_local", evaluated_at=now
    )
    assert mat.spec.research_archetype == "academic_science"

    # Strict LLM output schema requires research_archetype so structured decoders
    # always emit it, while materialize_smart_objective_intent still defaults
    # legacy stored payloads that omit the field to general.
    legacy = {k: v for k, v in base_payload.items() if k != "research_archetype"}
    assert not Draft202012Validator(SMART_OBJECTIVE_INTENT_SCHEMA).is_valid(legacy)
    mat_legacy = materialize_smart_objective_intent(
        legacy, execution_mode="autonomous_local", evaluated_at=now
    )
    assert mat_legacy.spec.research_archetype == "general"

    # BudgetPolicy shares the same canonical archetype registry (no stale enum drift).
    from firecrawl_skill.research_store.budget_policy import BudgetPolicy

    for arch, expected_floor in [
        ("legislative_gov", True),
        ("academic_science", True),
        ("breaking_news", True),
        ("technical_docs", False),
        ("general", False),
    ]:
        spec = conservative_research_spec("Test objective", arch)
        assert (
            BudgetPolicy._rule_matches(
                "tier.archetype_floor", BudgetPolicy.semantic_inputs(spec)
            )
            is expected_floor
        )

    # Breaking news without explicit dates does not invent an unstated freshness requirement.
    news_payload = {**base_payload, "research_archetype": "breaking_news"}
    mat_news = materialize_smart_objective_intent(
        news_payload, execution_mode="autonomous_local", evaluated_at=now
    )
    assert mat_news.spec.research_archetype == "breaking_news"
    assert mat_news.spec.freshness_requirements == ()

    # Unknown archetype fails validation closed.
    bad = {**base_payload, "research_archetype": "made_up"}
    with pytest.raises(SmartObjectiveIntentError, match="invalid research_archetype"):
        materialize_smart_objective_intent(
            bad, execution_mode="autonomous_local", evaluated_at=now
        )


def test_archetype_routing_is_additive_across_round1_and_round2() -> None:
    # breaking_news adds sources="web,news" (additive web + news) while keeping
    # search-plan-v1 strictly schema-valid.
    news_spec = replace(
        conservative_research_spec("Latest Fed interest rate decision", "general"),
        research_archetype="breaking_news",
    )
    plan = materialize_query_plan(
        news_spec,
        [{"query": "Federal Reserve rate decision", "facet": "primary"}],
        run_id=uuid4(),
        discovery_window=unbounded_discovery_window(),
        max_queries=2,
    )
    assert load_model(plan).schema_version == "search-plan-v1"
    sources, categories, assigned = resolve_query_routing(
        news_spec.research_archetype, plan["queries"][0]
    )
    assert sources == "web,news"
    assert categories is None
    assert not assigned

    followup_news = materialize_followup_queries(
        news_spec,
        [{"query": "Federal Reserve statement site:federalreserve.gov"}],
    )
    assert followup_news[0]["sources"] == "web,news"

    # academic_science attaches categories="research" to one unscoped query
    # while keeping other queries on general web (additive, never breaking site:).
    sci_spec = replace(
        conservative_research_spec("mRNA endosomal escape mechanism", "general"),
        research_archetype="academic_science",
    )
    sci_plan = materialize_query_plan(
        sci_spec,
        [
            {"query": "mRNA lipid nanoparticle endosomal escape", "facet": "primary"},
            {
                "query": "ionizable lipid pKa endosome escape review",
                "facet": "secondary",
            },
            {
                "query": "endosomal escape site:nature.com",
                "facet": "scoped",
            },
        ],
        run_id=uuid4(),
        discovery_window=unbounded_discovery_window(),
        max_queries=3,
    )
    assert load_model(sci_plan).schema_version == "search-plan-v1"
    assigned = False
    routed: list[tuple[str, str | None]] = []
    for q in sci_plan["queries"]:
        src, cat, assigned = resolve_query_routing(
            sci_spec.research_archetype, q, category_already_assigned=assigned
        )
        routed.append((src, cat))
    assert routed == [("web", "research"), ("web", None), ("web", None)]
