"""Unit tests for official primary-domain follow-up query synthesis (#438)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

from firecrawl_skill.research_domain.codec import to_dict
from firecrawl_skill.research_domain.models import (
    CompletionCriterion,
    CoverageItemType,
    ResearchQuestion,
    ResearchSpec,
    SourceRequirement,
    TimeWindow,
)
from firecrawl_skill.research_store.assessment.binding import _extract_primary_hint
from firecrawl_skill.research_store.orchestrator import (
    CoverageReviewStage,
    _official_domain_follow_up_queries,
)


def _spec_with_questions(*texts: str) -> ResearchSpec:
    questions = tuple(ResearchQuestion(question_id=uuid4(), text=t) for t in texts)
    return ResearchSpec(
        schema_version="research-spec-v1",
        research_spec_id=uuid4(),
        objective=" ".join(texts),
        research_archetype="general",
        risk_level="medium",
        execution_mode="autonomous_local",
        time_window=TimeWindow(
            start=None, end=None, description="current", uncertainty="none"
        ),
        questions=questions,
        claims_to_validate=(),
        entities=(),
        jurisdictions=(),
        freshness_requirements=(),
        required_source_classes=(
            SourceRequirement(
                requirement_id=uuid4(),
                source_class="primary or controlling source",
                minimum_count=1,
            ),
        ),
        exact_source_requirements=(),
        corroboration_requirements=(),
        contradiction_requirements=(),
        structured_data_requirements=(),
        completion_criteria=(
            CompletionCriterion(
                criterion_id=uuid4(),
                description="Answer the question",
                mandatory=True,
            ),
        ),
        user_constraints=(),
        assumptions=(),
        ambiguities=(),
        excluded_interpretations=(),
    )


def test_extract_primary_hint_cleans_sites_and_skips_non_owner_hosts() -> None:
    hint = _extract_primary_hint(
        {
            "owner": "PostgreSQL Global Development Group",
            "publications": [
                "https://www.postgresql.org/docs/current/runtime-config-connection.html",
                "https://en.wikipedia.org/wiki/PostgreSQL",
                "https://www.postgresql.org/docs/current/limits.html",
                "stackoverflow.com/questions/123",
            ],
        }
    )
    assert hint == {
        "owner": "PostgreSQL Global Development Group",
        "sites": ("postgresql.org",),
    }

    assert _extract_primary_hint({"owner": "none", "publications": []}) is None


def test_official_domain_follow_up_queries_dedupes_and_adds_owner_fallback() -> None:
    spec = _spec_with_questions("What is the default max_connections in PostgreSQL?")
    qid = str(spec.questions[0].question_id)
    hints = [
        {
            "question_id": qid,
            "question": spec.questions[0].text,
            "owner": "PostgreSQL Global Development Group",
            "sites": ["postgresql.org"],
        }
    ]
    queries = _official_domain_follow_up_queries(
        spec_model=spec,
        missing_primary_hints=hints,
        already_run=set(),
        max_queries=3,
    )
    assert len(queries) == 2
    assert queries[0]["query"].startswith("site:postgresql.org ")
    assert "max_connections" in queries[0]["query"]
    assert queries[0]["target_question_ids"] == [qid]
    assert "PostgreSQL Global Development Group" in queries[1]["query"]

    # Already-run site: query is skipped cleanly.
    deduped = _official_domain_follow_up_queries(
        spec_model=spec,
        missing_primary_hints=hints,
        already_run={queries[0]["query"].casefold()},
        max_queries=3,
    )
    assert len(deduped) == 1
    assert not deduped[0]["query"].startswith("site:postgresql.org ")


def test_coverage_review_skips_llm_planner_when_only_source_requirement_open() -> None:
    spec = _spec_with_questions("What is the default port of Redis?")
    qid = str(spec.questions[0].question_id)
    req_id = str(spec.required_source_classes[0].requirement_id)
    stage = CoverageReviewStage(
        run_service=MagicMock(),
        coverage_service=MagicMock(),
        strategy_service=MagicMock(),
        config=MagicMock(),
    )
    stage.semantic_service = MagicMock()
    unresolved = [
        SimpleNamespace(
            item_type=CoverageItemType.SOURCE_REQUIREMENT,
            subject_id=req_id,
        )
    ]
    queries = stage._generate_adaptive_queries(
        run_id=uuid4(),
        run_revision=2,
        coverage_revision=2,
        spec=to_dict(spec),
        unresolved_items=unresolved,
        executed_queries={"redis default port"},
        max_search_branches=5,
        missing_primary_hints=[
            {
                "question_id": qid,
                "question": "What is the default port of Redis?",
                "owner": "Redis (redis.io)",
                "sites": ["redis.io"],
            }
        ],
    )
    assert queries
    assert queries[0]["query"].startswith("site:redis.io ")
    # LLM planner must NOT have been invoked when deterministic official-domain queries suffice.
    stage.semantic_service.call.assert_not_called()
