"""Unit tests for official primary-domain follow-up query synthesis (#438)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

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
    _concise_query_terms,
    _official_domain_follow_up_queries,
)
from firecrawl_skill.research_store.query_policy import parse_query_structure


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


def test_repository_scope_survives_binding_and_strategy_query_generation() -> None:
    spec = _spec_with_questions("Who was GitHub CEO in January 2020?")
    question = spec.questions[0]
    hint = _extract_primary_hint(
        {
            "owner": "GitHub",
            "publications": [
                "https://GitHub.com/GitHub/Docs",
                "https://raw.githubusercontent.com/github/docs/main/README.md",
                "https://github.com",
                "https://github.com/topics/summit",
            ],
        }
    )
    assert hint == {"owner": "GitHub", "sites": ("github.com/github/docs",)}
    queries = _official_domain_follow_up_queries(
        spec_model=spec,
        missing_primary_hints=[{**hint, "question": question.text}],
        already_run=set(),
        max_queries=1,
    )
    assert len(queries) == 1
    assert queries[0]["query"].split()[0] == "site:github.com/github/docs"
    assert parse_query_structure(queries[0]["query"])["domain_restrictions"] == [
        "github.com/github/docs"
    ]
    with pytest.raises(ValueError):
        parse_query_structure(queries[0]["query"], allow_repository_sites=False)


def test_followup_uses_owner_query_for_an_unscoped_code_host() -> None:
    spec = _spec_with_questions("Who was GitHub CEO in January 2020?")
    queries = _official_domain_follow_up_queries(
        spec_model=spec,
        missing_primary_hints=[{"owner": "GitHub", "sites": ["GitHub.com"]}],
        already_run=set(),
        max_queries=1,
    )
    assert len(queries) == 1
    assert "site:" not in queries[0]["query"]
    assert {"github", "ceo", "2020"} <= set(queries[0]["query"].casefold().split())


def test_repository_query_does_not_prefer_unrelated_code_host_results() -> None:
    from firecrawl_skill.research_store.acquisition.temporal_acquisition import (
        _site_hosts_from_query,
    )
    from firecrawl_skill.research_store.candidate_selection_policy import (
        _matches_preferred_host,
    )

    preferred = frozenset(
        _site_hosts_from_query("site:github.com/redis/redis redis.conf")
    )
    assert preferred == frozenset({"github.com/redis/redis"})
    assert _matches_preferred_host(
        "https://github.com/redis/redis/blob/unstable/redis.conf", preferred
    )
    assert not _matches_preferred_host(
        "https://github.com/other/repo/blob/main/redis.conf", preferred
    )
    assert _site_hosts_from_query("site:github.com redis.conf") == ()
    assert _site_hosts_from_query("site:reddit.com redis.conf") == ()
    assert _site_hosts_from_query("site:redis.io redis.conf") == ("redis.io",)


def test_gitlab_nested_repository_is_the_same_scope_in_search_and_binding() -> None:
    from firecrawl_skill.research_store.assessment.binding import _published_at

    root = "https://gitlab.com/Example/Tools/Zeddb"
    page = root + "/-/blob/main/README.md"
    hint = _extract_primary_hint({"owner": "Zeddb", "publications": [root, page]})
    assert hint == {"owner": "Zeddb", "sites": ("gitlab.com/example/tools/zeddb",)}
    assert _published_at(page, root)
    assert not _published_at(page.replace("/Zeddb/", "/Other/"), root)


def test_adaptive_planner_cannot_replace_repository_scope_with_a_bare_site(
    monkeypatch: Any,
) -> None:
    from firecrawl_skill.research_store import orchestrator

    spec = _spec_with_questions("Who was GitHub CEO in January 2020?")
    question = spec.questions[0]
    stage = CoverageReviewStage(
        run_service=MagicMock(),
        coverage_service=MagicMock(),
        strategy_service=MagicMock(),
        config=MagicMock(),
    )
    monkeypatch.setattr(
        orchestrator,
        "semantic_query_proposals",
        lambda **_: (
            [
                {"query": "site:github.com CEO 2020"},
                {"query": "GitHub leadership history"},
            ],
            {},
        ),
    )
    queries = stage._generate_adaptive_queries(
        run_id=uuid4(),
        run_revision=2,
        coverage_revision=2,
        spec=to_dict(spec),
        unresolved_items=[
            SimpleNamespace(
                item_type=CoverageItemType.QUESTION, subject_id=question.question_id
            )
        ],
        max_search_branches=3,
        missing_primary_hints=[
            {"owner": "GitHub", "sites": ["github.com/github/docs"]}
        ],
    )
    assert queries[0]["query"].startswith("site:github.com/github/docs ")
    assert [item["query"] for item in queries[1:]] == ["GitHub leadership history"]


def test_followup_keeps_year_name_and_subject_under_term_limit() -> None:
    spec = _spec_with_questions(
        "How many total gold medals did the United States win at the 2024 Paris Olympics?"
    )
    queries = _official_domain_follow_up_queries(
        spec_model=spec,
        missing_primary_hints=[{"owner": "IOC", "sites": ["olympics.com"]}],
        already_run=set(),
        max_queries=1,
    )
    query = queries[0]["query"]
    assert {"many", "total", "did"}.isdisjoint(query.casefold().split())
    assert all(
        term in query
        for term in ("United States", "2024", "Paris Olympics", "gold medals")
    )


def test_merged_followup_gives_each_question_terms_within_the_budget() -> None:
    spec = _spec_with_questions(
        "Which defaults affect synchronous replication timeout configuration cluster migration failover performance monitoring?",
        "How does maxmemory-policy interact with InnoDB?",
        "What changed in node.js 2024?",
    )
    queries = _official_domain_follow_up_queries(
        spec_model=spec,
        missing_primary_hints=[
            {
                "question": q.text,
                "question_id": str(q.question_id),
                "sites": [site],
            }
            for q, site in zip(
                spec.questions,
                ["Docs.example.org", "docs.example.org", "DOCS.EXAMPLE.ORG"],
            )
        ],
        already_run=set(),
        max_queries=1,
    )
    assert len(queries) == 1
    assert set(queries[0]["target_question_ids"]) == {
        str(q.question_id) for q in spec.questions
    }
    assert len(queries[0]["query"].split()) <= 9
    assert all(
        term in queries[0]["query"]
        for term in ("maxmemory-policy", "InnoDB", "node.js", "2024")
    )


def test_long_names_leave_room_for_later_hints() -> None:
    terms = _concise_query_terms(
        "What did North American Power Company report?",
        "What did Central European Research Institute publish?",
        "What changed in 2024 for maxmemory-policy?",
    )
    assert "North American Power Company" in terms
    assert "publish" in terms
    assert "2024" in terms or "maxmemory-policy" in terms
    assert len(terms.split()) <= 8


def test_followup_terms_preserve_symbolic_language_names() -> None:
    assert {"C++", "C#", "2024"} <= set(
        _concise_query_terms("What changed in C++ and C# in 2024?").split()
    )


def test_merged_query_reserves_the_minimum_group_for_each_question() -> None:
    questions = (
        "What did North American Power Company report?",
        "Who was United States President?",
        "Who was European Union Commissioner?",
    )
    terms = _concise_query_terms(*questions)
    assert all(
        part in terms
        for part in ("report", "United States President", "European Union Commissioner")
    )
    assert len(terms.split()) <= 8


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


def test_official_domain_follow_up_merges_same_domain_hints_when_budget_tight() -> None:
    spec = _spec_with_questions(
        "What is the default port for Redis?",
        "What is the default maxmemory-policy in Redis?",
        "How many numbered databases does Redis have by default?",
    )
    hints = [
        {
            "question_id": str(q.question_id),
            "question": q.text,
            "owner": "Redis (redis.io)",
            "sites": ["redis.io"],
        }
        for q in spec.questions
    ]
    queries = _official_domain_follow_up_queries(
        spec_model=spec,
        missing_primary_hints=hints,
        already_run=set(),
        max_queries=1,
    )
    assert len(queries) == 1
    q = queries[0]
    assert q["query"].startswith("site:redis.io ")
    assert "port" in q["query"].casefold()
    assert "maxmemory-policy" in q["query"].casefold()
    assert "databases" in q["query"].casefold()
    assert set(q["target_question_ids"]) == {
        str(item.question_id) for item in spec.questions
    }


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


def test_select_candidates_prioritizes_preferred_official_hosts() -> None:
    from firecrawl_skill.research_store.candidate_selection_policy import (
        select_candidates,
        selection_fingerprint,
    )
    from firecrawl_skill.research_store.read_models import CandidateOccurrenceRecord

    def _cand(url: str, rank: int) -> CandidateOccurrenceRecord:
        cid = uuid4()
        return CandidateOccurrenceRecord(
            occurrence_id=uuid4(),
            candidate_id=cid,
            run_id=uuid4(),
            search_response_id=uuid4(),
            plan_id=None,
            plan_query_id=None,
            query_text="site:postgresql.org max_connections",
            canonical_url=url,
            original_url=url,
            source_url=url,
            final_url=url,
            title=url,
            snippet="docs",
            rank=rank,
            raw_item={},
            branches=("b1",),
        )

    blog1 = _cand("https://blog1.example/pg", 1)
    blog2 = _cand("https://blog2.example/pg", 2)
    doc1 = _cand(
        "https://www.postgresql.org/docs/current/runtime-config-connection.html", 5
    )
    doc2 = _cand("https://www.postgresql.org/docs/current/limits.html", 6)
    candidates = [blog1, blog2, doc1, doc2]
    labels = [
        {
            "candidate_id": str(c.candidate_id),
            "relevance": "high",
            "source_suitability": "independent_secondary",
            "evidence_role": "direct",
            "target_question_ids": [],
        }
        for c in candidates
    ]

    sel_default = select_candidates(candidates, labels, max_selected=2)
    assert [c.canonical_url for c in sel_default.selected_candidates] == [
        blog1.canonical_url,
        blog2.canonical_url,
    ]

    sel_official = select_candidates(
        candidates,
        labels,
        max_selected=2,
        preferred_official_hosts=["postgresql.org"],
    )
    assert [c.canonical_url for c in sel_official.selected_candidates] == [
        doc1.canonical_url,
        doc2.canonical_url,
    ]

    # Fingerprint stays identical when preferred_official_hosts is omitted/empty.
    fp1 = selection_fingerprint(candidates, labels, sel_default, max_selected=2)
    fp2 = selection_fingerprint(
        candidates,
        labels,
        sel_default,
        max_selected=2,
        preferred_official_hosts=(),
    )
    assert fp1 == fp2


def test_store_evaluations_attaches_agreeing_uncited_primary_passage(
    monkeypatch: Any,
) -> None:
    from firecrawl_skill.research_store.assessment import binding as binding_mod
    from firecrawl_skill.research_store.assessment.binding import ClaimBindingService

    claim_id = str(uuid4())
    blog_pid = str(uuid4())
    doc_pid = str(uuid4())
    evidence = MagicMock()
    evidence.persist_packet.return_value = 2
    monkeypatch.setattr(binding_mod, "load_model", lambda payload: payload)
    svc = ClaimBindingService(MagicMock(), evidence)

    packet_dict = {
        "run_id": str(uuid4()),
        "packet_revision": 1,
        "claims": [{"claim_id": claim_id, "statement": "Read Committed"}],
        "passages": [
            {"passage_id": blog_pid, "source_url": "https://blog.example/pg"},
            {
                "passage_id": doc_pid,
                "source_url": "https://www.postgresql.org/docs/current/transaction-iso.html",
            },
        ],
    }
    evaluations = {
        claim_id: {
            "semantic_status": "supported",
            "answers_question": True,
            "outdated": False,
            "all_stated": True,
            "unstated": "",
            "changes": False,
            "owner": "PostgreSQL Global Development Group",
            "publications": [
                "https://www.postgresql.org/docs/current/transaction-iso.html"
            ],
            "statements": {
                blog_pid: {
                    "says": "Read Committed",
                    "as_of": "",
                    "compared": "same",
                    "issued": False,
                },
                doc_pid: {
                    "says": "Read Committed is the default",
                    "as_of": "",
                    "compared": "same",
                    "issued": True,
                },
            },
            "bindings": [
                {
                    "passage_ids": [blog_pid],
                    "relationship": "supports",
                    "confidence": 0.95,
                    "uncertainty": "",
                }
            ],
        }
    }
    svc._store_evaluations(
        packet_dict=packet_dict,
        evaluations=evaluations,
        cited={claim_id: [blog_pid]},
        today="2027-01-01",
        notes={},
        preferred={claim_id: {doc_pid}},
        model_name="test-model",
        prompt_version="claim-binding-v4",
        packet_revision=1,
    )
    persisted = evidence.persist_packet.call_args.args[0]
    bound_pids = [
        pid for b in persisted["claim_evidence_bindings"] for pid in b["passage_ids"]
    ]
    assert blog_pid in bound_pids
    assert doc_pid in bound_pids


def test_official_domain_followup_sanitizes_colon_owner_and_malformed_queries() -> None:
    spec = _spec_with_questions("What does HTTP 421 mean in RFC 9110?")
    qid = str(spec.questions[0].question_id)
    queries = _official_domain_follow_up_queries(
        spec_model=spec,
        missing_primary_hints=[
            {
                "question_id": qid,
                "question": spec.questions[0].text,
                "owner": "IETF: HTTPWG (RFC:9110)",
                "sites": ["rfc-editor.org"],
            }
        ],
        already_run=set(),
        max_queries=3,
    )
    assert len(queries) == 2
    assert queries[0]["query"].startswith("site:rfc-editor.org ")
    assert ":" not in queries[1]["query"]


def test_selection_from_snapshot_validates_preferred_official_hosts() -> None:
    import pytest

    from firecrawl_skill.research_store.acquisition.service import (
        AcquisitionIdempotencyConflictError,
    )
    from firecrawl_skill.research_store.acquisition.temporal_acquisition import (
        TemporalAcquisitionService,
    )
    from firecrawl_skill.research_store.candidate_selection_policy import (
        CANDIDATE_SELECTION_SCHEMA_VERSION,
        select_candidates,
        selection_fingerprint,
    )
    from firecrawl_skill.research_store.read_models import CandidateOccurrenceRecord

    cid = uuid4()
    cand = CandidateOccurrenceRecord(
        occurrence_id=uuid4(),
        candidate_id=cid,
        run_id=uuid4(),
        search_response_id=uuid4(),
        plan_id=None,
        plan_query_id=None,
        query_text="site:postgresql.org max_connections",
        canonical_url="https://www.postgresql.org/docs/current/runtime-config-connection.html",
        original_url="https://www.postgresql.org/docs/current/runtime-config-connection.html",
        source_url="https://www.postgresql.org/docs/current/runtime-config-connection.html",
        final_url="https://www.postgresql.org/docs/current/runtime-config-connection.html",
        title="PostgreSQL Docs",
        snippet="max_connections",
        rank=1,
        raw_item={},
        branches=("b1",),
    )
    labels = [
        {
            "candidate_id": str(cid),
            "relevance": "high",
            "source_suitability": "primary",
            "evidence_role": "direct",
            "target_question_ids": [],
        }
    ]
    sel = select_candidates(
        [cand], labels, max_selected=1, preferred_official_hosts=["postgresql.org"]
    )
    fp = selection_fingerprint(
        [cand], labels, sel, max_selected=1, preferred_official_hosts=["postgresql.org"]
    )
    svc = TemporalAcquisitionService(MagicMock())
    snapshot = {
        "schema_version": CANDIDATE_SELECTION_SCHEMA_VERSION,
        "max_selected": 1,
        "coverage_gap_question_ids": [],
        "preferred_official_hosts": ["postgresql.org"],
        "fingerprint": fp,
        "semantic_labels": labels,
        "decision": sel.to_dict(),
    }
    selected, _meta = svc._selection_from_snapshot([cand], snapshot, max_selected=1)
    assert len(selected) == 1

    bad_snapshot = {**snapshot, "preferred_official_hosts": "postgresql.org"}
    with pytest.raises(AcquisitionIdempotencyConflictError):
        svc._selection_from_snapshot([cand], bad_snapshot, max_selected=1)
