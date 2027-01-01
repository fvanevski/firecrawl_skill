"""Query hygiene (splitting site:A OR site:B) and dictionary noise exclusion."""

from __future__ import annotations

from uuid import uuid4

from firecrawl_skill.research_domain.models import (
    CompletionCriterion,
    ExactSourceRequirement,
    ResearchQuestion,
    ResearchSpec,
    TimeWindow,
)
from firecrawl_skill.research_store.candidate_selection_policy import (
    _is_dictionary_noise,
    select_candidates,
)
from firecrawl_skill.research_store.query_policy import (
    QUERY_PLANNER_SYSTEM_PROMPT,
    _split_or_site_proposals,
)
from firecrawl_skill.research_store.read_models import CandidateOccurrenceRecord


def _spec(
    objective: str,
    question: str | None = None,
    *,
    exact_urls: tuple[str, ...] = (),
) -> ResearchSpec:
    return ResearchSpec(
        schema_version="research-spec-v1",
        research_spec_id=uuid4(),
        objective=objective,
        research_archetype="general",
        risk_level="medium",
        execution_mode="autonomous_local",
        time_window=TimeWindow(
            start=None, end=None, description="current", uncertainty="none"
        ),
        questions=(
            ResearchQuestion(
                question_id=uuid4(),
                text=question or objective,
            ),
        ),
        claims_to_validate=(),
        entities=(),
        jurisdictions=(),
        freshness_requirements=(),
        required_source_classes=(),
        exact_source_requirements=tuple(
            ExactSourceRequirement(requirement_id=uuid4(), canonical_url=url)
            for url in exact_urls
        ),
        corroboration_requirements=(),
        contradiction_requirements=(),
        excluded_interpretations=(),
        structured_data_requirements=(),
        completion_criteria=(
            CompletionCriterion(
                criterion_id=uuid4(), description="Answer the question.", mandatory=True
            ),
        ),
        user_constraints=(),
        ambiguities=(),
        assumptions=(),
    )


def test_planner_prompt_forbids_or_site_chaining() -> None:
    assert "OR" in QUERY_PLANNER_SYSTEM_PROMPT
    assert "one positive site:" in QUERY_PLANNER_SYSTEM_PROMPT.lower()


def test_or_site_proposal_is_split_into_separate_single_site_queries() -> None:
    qid = str(uuid4())
    proposals = [
        {
            "query": "Rust release notes changelog site:github.com OR site:blog.rust-lang.org",
            "facet": "official_releases",
            "target_question_ids": [qid],
            "target_claim_ids": [],
            "intended_source_class": "primary or controlling source",
            "expected_organizations": ["Rust Project"],
            "expected_contribution": "official release notes",
        }
    ]

    cleaned = _split_or_site_proposals(proposals, max_queries=3)

    assert [item["query"] for item in cleaned] == [
        "Rust release notes changelog site:github.com",
        "Rust release notes changelog site:blog.rust-lang.org",
    ]


def test_or_site_proposal_at_max_queries_keeps_single_site_without_exceeding_cap() -> (
    None
):
    qid = str(uuid4())
    base = {
        "facet": "official",
        "target_question_ids": [qid],
        "target_claim_ids": [],
        "intended_source_class": "primary",
        "expected_organizations": ["Rust"],
        "expected_contribution": "notes",
    }
    proposals = [
        {**base, "query": "Rust 1.101 site:blog.rust-lang.org OR site:github.com"},
        {**base, "query": "Rust release highlights December 2026"},
    ]

    cleaned = _split_or_site_proposals(proposals, max_queries=2)

    assert len(cleaned) == 2
    assert cleaned[0]["query"] == "Rust 1.101 site:blog.rust-lang.org"
    assert cleaned[1]["query"] == "Rust release highlights December 2026"


def test_duplicate_or_site_proposal_is_cleaned_to_single_site() -> None:
    qid = str(uuid4())
    proposals = [
        {
            "query": "Rust release site:github.com OR site:github.com",
            "facet": "official",
            "target_question_ids": [qid],
            "target_claim_ids": [],
            "intended_source_class": "primary",
            "expected_organizations": ["Rust"],
            "expected_contribution": "notes",
        }
    ]
    cleaned = _split_or_site_proposals(proposals, max_queries=2)
    assert [item["query"] for item in cleaned] == ["Rust release site:github.com"]


def test_dictionary_noise_excluded_for_factual_queries_but_kept_for_definitions() -> (
    None
):
    factual = _spec("How many confirmed moons does Saturn have?")
    assert _is_dictionary_noise(
        "https://www.merriam-webster.com/dictionary/many", factual
    )
    assert _is_dictionary_noise(
        "https://dictionary.cambridge.org/dictionary/english/many", factual
    )
    assert not _is_dictionary_noise("https://science.nasa.gov/saturn/moons", factual)

    lexical = _spec("What is the definition of the word ephemeral?")
    assert not _is_dictionary_noise(
        "https://www.merriam-webster.com/dictionary/ephemeral", lexical
    )

    exact = _spec(
        "Check this page",
        exact_urls=("https://www.merriam-webster.com/dictionary/many",),
    )
    assert not _is_dictionary_noise(
        "https://www.merriam-webster.com/dictionary/many", exact
    )


def test_dictionary_noise_labels_exclude_candidates_from_selection() -> None:
    dict_id = uuid4()
    nasa_id = uuid4()
    run_id = uuid4()
    resp_id = uuid4()
    plan_id = uuid4()
    pq_id = uuid4()
    candidates = [
        CandidateOccurrenceRecord(
            occurrence_id=uuid4(),
            candidate_id=dict_id,
            run_id=run_id,
            search_response_id=resp_id,
            plan_id=plan_id,
            plan_query_id=pq_id,
            query_text="How many confirmed moons does Saturn have?",
            canonical_url="https://www.merriam-webster.com/dictionary/many",
            original_url="https://www.merriam-webster.com/dictionary/many",
            source_url="https://www.merriam-webster.com/dictionary/many",
            final_url="https://www.merriam-webster.com/dictionary/many",
            title="Many Definition & Meaning - Merriam-Webster",
            snippet="consisting of or amounting to a large number",
            rank=1,
            temporal_assessment={"status": "unknown"},
            raw_item={},
        ),
        CandidateOccurrenceRecord(
            occurrence_id=uuid4(),
            candidate_id=nasa_id,
            run_id=run_id,
            search_response_id=resp_id,
            plan_id=plan_id,
            plan_query_id=pq_id,
            query_text="How many confirmed moons does Saturn have?",
            canonical_url="https://science.nasa.gov/saturn/moons",
            original_url="https://science.nasa.gov/saturn/moons",
            source_url="https://science.nasa.gov/saturn/moons",
            final_url="https://science.nasa.gov/saturn/moons",
            title="Saturn Moons - NASA Science",
            snippet="Saturn has 293 confirmed moons.",
            rank=2,
            temporal_assessment={"status": "unknown"},
            raw_item={},
        ),
    ]
    labels = [
        {
            "candidate_id": str(dict_id),
            "relevance": "unrelated",
            "source_suitability": "unsuitable",
            "target_question_ids": [],
            "evidence_role": "context",
            "rationale": "dictionary noise excluded before semantic labeling",
        },
        {
            "candidate_id": str(nasa_id),
            "relevance": "high",
            "source_suitability": "primary",
            "target_question_ids": [],
            "evidence_role": "direct",
            "rationale": "official NASA moons page",
        },
    ]

    selection = select_candidates(candidates, labels, max_selected=5)

    assert [item.candidate_id for item in selection.selected_candidates] == [nasa_id]


def test_pre_exclusion_drops_hard_403_forums_and_mirrors_unless_exact_required() -> (
    None
):
    from firecrawl_skill.research_store.candidate_selection_policy import (
        _is_pre_excluded_candidate,
    )
    from firecrawl_skill.research_store.evidence_preparation_service import (
        EvidencePreparationService,
    )

    spec = _spec("What is the default eviction policy of Redis?")
    assert (
        _is_pre_excluded_candidate("https://stackoverflow.com/questions/123", spec)
        is not None
    )
    assert (
        _is_pre_excluded_candidate(
            "https://github.com/nexcess/whitepaper-v1-configs/blob/master/redis/redis.conf",
            spec,
        )
        is not None
    )
    assert (
        _is_pre_excluded_candidate(
            "https://redis.io/docs/latest/develop/reference/eviction", spec
        )
        is None
    )

    exact_spec = _spec(
        "Check https://stackoverflow.com/questions/123",
        exact_urls=("https://stackoverflow.com/questions/123",),
    )
    assert (
        _is_pre_excluded_candidate(
            "https://stackoverflow.com/questions/123", exact_spec
        )
        is None
    )
    assert EvidencePreparationService.MAX_POOL_PASSAGES == 24
    assert EvidencePreparationService.MAX_POOL_TOKENS == 10000


def test_candidate_cards_and_semantic_labeling_are_compact_and_capped(
    monkeypatch: object,
) -> None:
    from unittest.mock import MagicMock

    import pytest

    from firecrawl_skill.research_store import candidate_selection_policy as csp

    assert isinstance(monkeypatch, pytest.MonkeyPatch)

    cands = [
        CandidateOccurrenceRecord(
            occurrence_id=uuid4(),
            candidate_id=uuid4(),
            run_id=uuid4(),
            search_response_id=uuid4(),
            plan_id=None,
            plan_query_id=None,
            query_text="postgres limits",
            canonical_url=f"https://doc-{i}.example/page",
            original_url=f"https://doc-{i}.example/page",
            source_url=f"https://doc-{i}.example/page",
            final_url=f"https://doc-{i}.example/page",
            title=f"Doc {i}",
            snippet="s" * 600,
            rank=i + 1,
            raw_item={},
            branches=("b1",),
        )
        for i in range(25)
    ]
    cards = csp.candidate_cards(cands[:2])
    assert len(cards[0]["snippet"]) == csp.MAX_CARD_SNIPPET_CHARS
    assert "domain" not in cards[0]

    captured_count: list[int] = []
    captured_rationale_schema: list[object] = []

    def fake_call(**kwargs: object) -> object:
        fixture = kwargs["deterministic_fixture"]
        schema = kwargs["schema"]
        assert isinstance(fixture, dict)
        assert isinstance(schema, dict)
        captured_count.append(len(fixture["labels"]))
        captured_rationale_schema.append(
            schema["properties"]["labels"]["items"]["properties"]["rationale"]
        )
        return type(
            "R",
            (),
            {
                "value": fixture,
                "error": None,
                "provenance": {},
                "semantic_call_id": None,
                "artifact_ids": (),
            },
        )()

    monkeypatch.setattr(csp, "call_authorized_structured", fake_call)
    svc = MagicMock()
    svc.host_artifact_supplier = None
    labels, _prov = csp.semantic_candidate_labels(
        candidates=cands,
        spec=_spec("PostgreSQL limits"),
        semantic_service=svc,
        semantic_context={},
    )

    assert csp.MAX_LABELED_CANDIDATES == 12
    assert captured_count == [csp.MAX_LABELED_CANDIDATES]
    assert captured_rationale_schema == [{"const": ""}]
    assert len(labels) == 25
