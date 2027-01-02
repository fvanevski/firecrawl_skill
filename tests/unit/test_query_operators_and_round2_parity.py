"""Tests for Issue #460: query operator grammar, repo-scoped site:, priority, and Round-2 parity."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from firecrawl_skill.research_domain.models import (
    FreshnessRequirement,
    ResearchQuestion,
    TimeWindow,
)
from firecrawl_skill.research_store.budget_policy import conservative_research_spec
from firecrawl_skill.research_store.planned_acquisition import _query_coverage_items
from firecrawl_skill.research_store.query_policy import (
    _canonicalize_planner_site_paths,
    _drop_code_host_sweep_queries,
    _strip_search_operators,
    materialize_followup_queries,
    materialize_query_plan,
    parse_query_structure,
)
from firecrawl_skill.research_store.smart_objective_intent import (
    unbounded_discovery_window,
)


def test_parse_query_allows_colon_identifiers_and_safe_operators() -> None:
    for query in (
        "arXiv:2401.12345 transformer attention",
        "doi:10.1038/nature12373 genomics",
        "RFC:9113 SETTINGS_MAX_FRAME_SIZE",
        "CVE:2024-3094 xz utils",
        "PostgreSQL 18 documentation filetype:pdf",
        "intitle:RFC 9113 HTTP/2",
        "redis.conf site:github.com/redis/redis",
        "gitlab ci site:gitlab.com/gitlab-org/gitlab",
    ):
        parsed = parse_query_structure(query)
        assert parsed["query"] == query

    assert parse_query_structure("redis.conf site:github.com/redis/redis")[
        "domain_restrictions"
    ] == ["github.com/redis/redis"]

    for forbidden in (
        "evidence after:2026-01-01",
        "evidence tbs:qdr:m",
        "evidence cache:example.com",
        "evidence inurl:admin",
    ):
        with pytest.raises(ValueError):
            parse_query_structure(forbidden)


def test_canonicalize_and_drop_preserve_repo_scoped_site_and_drop_bare_sweep() -> None:
    assert (
        _canonicalize_planner_site_paths(
            "fastapi lifespan site:github.com/fastapi/fastapi"
        )
        == "fastapi lifespan site:github.com/fastapi/fastapi"
    )
    assert (
        _canonicalize_planner_site_paths("download site:dialpad.com/download")
        == "download site:dialpad.com"
    )

    kept = _drop_code_host_sweep_queries(
        [
            {"query": "redis.conf site:github.com"},
            {"query": "redis.conf site:github.com/redis/redis"},
            {"query": "redis.conf site:redis.io"},
        ]
    )
    assert [q["query"] for q in kept] == [
        "redis.conf site:github.com/redis/redis",
        "redis.conf site:redis.io",
    ]


def test_strip_search_operators_preserves_english_and_or_and_colon_ids() -> None:
    assert (
        _strip_search_operators("Compare Rust and Go site:rust-lang.org")
        == "Compare Rust and Go"
    )
    assert (
        _strip_search_operators("python or ruby performance -site:medium.com")
        == "python or ruby performance"
    )
    assert (
        _strip_search_operators("arXiv:2401.12345 site:arxiv.org OR site:nature.com")
        == "arXiv:2401.12345"
    )


def test_unscoped_fallback_replaces_lowest_priority_duplicate_question_query() -> None:
    q1 = ResearchQuestion(question_id=uuid4(), text="What is Q1?")
    q2 = ResearchQuestion(question_id=uuid4(), text="What is Q2?")
    spec = replace(
        conservative_research_spec("Compare Q1 and Q2", "technical_docs"),
        questions=(q1, q2),
    )
    proposals = [
        {
            "query": "q1 primary site:docs.example.org",
            "facet": "q1_a",
            "target_question_ids": [str(q1.question_id)],
            "target_claim_ids": [],
            "intended_source_class": "official documentation",
            "expected_organizations": ["Example"],
            "expected_contribution": "answer q1",
        },
        {
            "query": "q1 duplicate site:specs.example.org",
            "facet": "q1_b",
            "target_question_ids": [str(q1.question_id)],
            "target_claim_ids": [],
            "intended_source_class": "official documentation",
            "expected_organizations": ["Example"],
            "expected_contribution": "corroborate q1",
        },
        {
            "query": "q2 unique site:other.example.org",
            "facet": "q2_a",
            "target_question_ids": [str(q2.question_id)],
            "target_claim_ids": [],
            "intended_source_class": "official documentation",
            "expected_organizations": ["Other"],
            "expected_contribution": "answer q2",
        },
    ]

    plan = materialize_query_plan(
        spec,
        proposals,
        run_id=uuid4(),
        discovery_window=unbounded_discovery_window(),
        max_queries=3,
    )
    facets = [q["facet"] for q in plan["queries"]]
    # Duplicate q1_b (index 1) is displaced instead of unique q2_a (index 2).
    assert facets == ["q1_a", "unscoped_objective_fallback", "q2_a"]


def test_materialize_followup_queries_restores_tbs_and_coverage_linkage() -> None:
    window = TimeWindow(
        start="2026-12-01",
        end="2027-01-01",
        description="last 30 days",
        uncertainty="none",
    )
    spec = replace(
        conservative_research_spec("Latest PostgreSQL security release", "news"),
        time_window=window,
    )
    followup = materialize_followup_queries(
        spec,
        [
            {
                "query": "PostgreSQL security release site:postgresql.org",
                "facet": "official_primary_source_followup",
                "target_question_ids": [str(spec.questions[0].question_id)],
                "target_claim_ids": [],
                "intended_source_class": "primary or controlling source",
                "expected_organizations": ["PostgreSQL"],
                "expected_contribution": "official release note",
            }
        ],
    )
    assert len(followup) == 1
    item = followup[0]
    assert item["intended_source_classes"] == ["primary or controlling source"]
    assert item["freshness_requirement"]["start"].startswith("2026-12-01")
    assert item["tbs"] is not None

    coverage_ids = _query_coverage_items(
        item,
        {
            "coverage_items": [
                {"coverage_item_id": "cov-src", "item_type": "source_requirement"},
                {"coverage_item_id": "cov-fresh", "item_type": "freshness_requirement"},
            ]
        },
        {str(spec.questions[0].question_id): "cov-q1"},
    )
    assert set(coverage_ids) == {"cov-q1", "cov-src", "cov-fresh"}


def test_materialize_followup_queries_uses_freshness_requirements_when_time_window_empty() -> (
    None
):
    spec = replace(
        conservative_research_spec("Latest kernel security advisories", "news"),
        freshness_requirements=(
            FreshnessRequirement(
                requirement_id=uuid4(),
                description="Published or updated within last 30 days",
                max_age_days=30,
            ),
        ),
    )
    evaluated_at = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
    followup = materialize_followup_queries(
        spec,
        [
            {
                "query": "Linux kernel security advisory site:kernel.org",
                "facet": "official_primary_source_followup",
                "target_question_ids": [str(spec.questions[0].question_id)],
                "target_claim_ids": [],
                "intended_source_class": "primary or controlling source",
                "expected_organizations": ["Linux"],
                "expected_contribution": "official advisory",
            }
        ],
        evaluated_at=evaluated_at,
    )
    assert len(followup) == 1
    assert followup[0]["freshness_requirement"]["start"] is not None
    assert followup[0]["tbs"] is not None
