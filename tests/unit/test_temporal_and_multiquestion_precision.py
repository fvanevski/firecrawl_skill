"""Unit tests for #440: disjunctive OR intent, historical-date disputes, and multi-question balance."""

from __future__ import annotations

from datetime import date
from uuid import uuid4

from firecrawl_skill.research_store.assessment.binding import (
    _disagreement,
    _historical_target_end,
)
from firecrawl_skill.research_store.candidate_selection_policy import select_candidates
from firecrawl_skill.research_store.read_models import CandidateOccurrenceRecord
from firecrawl_skill.research_store.smart_objective_intent import (
    _preserve_disjunctive_single_question,
)


def test_disjunctive_or_single_question_is_preserved_without_affecting_comparisons() -> (
    None
):
    # 1. Single disjunctive "X or Y" question collapsed back to 1 question.
    payload = {
        "research_questions": [
            "What major Python release was published in the last 30 days?",
            "What Python security fix was published in the last 30 days?",
        ]
    }
    _preserve_disjunctive_single_question(
        payload,
        "What major Python release or security fix was published in the last 30 days?",
    )
    assert payload["research_questions"] == [
        "What major Python release or security fix was published in the last 30 days?"
    ]

    # 2. "Which ... MySQL or PostgreSQL?" is NOT collapsed.
    which_payload = {
        "research_questions": [
            "What is MySQL's default connection limit?",
            "What is PostgreSQL's default connection limit?",
        ]
    }
    _preserve_disjunctive_single_question(
        which_payload,
        "Which has the higher default connection limit, MySQL or PostgreSQL?",
    )
    assert len(which_payload["research_questions"]) == 2

    # 3. Conjunctive "A and B" is NOT collapsed.
    and_payload = {
        "research_questions": [
            "What is Redis default port?",
            "What is Redis default databases?",
        ]
    }
    _preserve_disjunctive_single_question(
        and_payload,
        "What is Redis default port and default databases?",
    )
    assert len(and_payload["research_questions"]) == 2

    # 4. Multi-sentence objectives & trailing source constraints are NOT collapsed.
    trailing_payload = {
        "research_questions": [
            "What major Python release was published in the last 30 days?",
            "What Python security fix was published in the last 30 days?",
        ]
    }
    _preserve_disjunctive_single_question(
        trailing_payload,
        "What major Python release or security fix was published in the last 30 days? Use only python.org.",
    )
    assert len(trailing_payload["research_questions"]) == 2

    # 5. Legitimate 2-question split that keeps "or" in sub-questions is NOT collapsed.
    keep_or_payload = {
        "research_questions": [
            "What is the default port for Redis or Valkey?",
            "What is the default timeout for Redis or Valkey?",
        ]
    }
    _preserve_disjunctive_single_question(
        keep_or_payload,
        "What is the default port, timeout for Redis or Valkey?",
    )
    assert len(keep_or_payload["research_questions"]) == 2


def test_historical_as_of_past_ignores_later_date_opposing_passage_but_keeps_same_period_dispute() -> (
    None
):
    today = date(2027, 1, 1)
    assert _historical_target_end(
        "Who was the CEO of GitHub as of January 2020?", today
    ) == date(2020, 1, 31)
    assert (
        _historical_target_end(
            "What were the medal standings of the 2028 Olympics?", today
        )
        is None
    )
    # Non-year numbers, comparisons, and current-state questions must return None.
    assert _historical_target_end("How many bytes fit in 1024 KB?", today) is None
    assert _historical_target_end("What service runs on 1433?", today) is None
    assert _historical_target_end("What happened in 2022 vs 2026?", today) is None
    assert (
        _historical_target_end(
            "What is the current limit of the API introduced in 2020?", today
        )
        is None
    )

    cited_pid = "p1"
    later_pid = "p2"
    same_period_pid = "p3"
    evaluation = {
        "changes": False,
        "statements": {
            cited_pid: {"says": "Nat Friedman", "as_of": "2020-01", "compared": "same"},
            later_pid: {
                "says": "Thomas Dohmke",
                "as_of": "2025",
                "compared": "different",
            },
        },
    }
    newer, others = _disagreement(
        evaluation,
        [cited_pid],
        "2027-01-01",
        question="Who was the CEO of GitHub as of January 2020?",
    )
    assert not newer
    assert others == []

    # A retrospective dispute explicitly dated to January 2020 IS still caught.
    evaluation["statements"][same_period_pid] = {
        "says": "Chris Wanstrath",
        "as_of": "2020-01",
        "compared": "different",
    }
    newer2, others2 = _disagreement(
        evaluation,
        [cited_pid],
        "2027-01-01",
        question="Who was the CEO of GitHub as of January 2020?",
    )
    assert not newer2
    assert others2 == [same_period_pid]


def test_select_candidates_round_robin_covers_multi_question_gaps() -> None:
    q1, q2, q3 = str(uuid4()), str(uuid4()), str(uuid4())

    def _cand(url: str, rank: int) -> CandidateOccurrenceRecord:
        return CandidateOccurrenceRecord(
            occurrence_id=uuid4(),
            candidate_id=uuid4(),
            run_id=uuid4(),
            search_response_id=uuid4(),
            plan_id=None,
            plan_query_id=None,
            query_text="compare db",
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

    c_q1_a = _cand("https://a.example/1", 1)
    c_q1_b = _cand("https://b.example/1", 2)
    c_q1_c = _cand("https://c.example/1", 3)
    c_q2 = _cand("https://d.example/2", 8)
    c_q3 = _cand("https://e.example/3", 9)
    candidates = [c_q1_a, c_q1_b, c_q1_c, c_q2, c_q3]
    labels = [
        {
            "candidate_id": str(c.candidate_id),
            "relevance": "high",
            "source_suitability": "primary" if idx < 3 else "independent_secondary",
            "evidence_role": "direct",
            "target_question_ids": [qid],
        }
        for idx, (c, qid) in enumerate(
            [(c_q1_a, q1), (c_q1_b, q1), (c_q1_c, q1), (c_q2, q2), (c_q3, q3)]
        )
    ]

    sel = select_candidates(
        candidates,
        labels,
        max_selected=3,
        coverage_gap_question_ids=[q1, q2, q3],
    )
    selected_urls = {c.canonical_url for c in sel.selected_candidates}
    # All 3 open questions get a dedicated candidate instead of q1 taking all 3 slots.
    assert c_q1_a.canonical_url in selected_urls
    assert c_q2.canonical_url in selected_urls
    assert c_q3.canonical_url in selected_urls


def test_passage_pool_scales_above_24_for_large_multi_question_runs() -> None:
    from unittest.mock import MagicMock

    from firecrawl_skill.research_store.evidence_preparation_service import (
        EvidencePreparationService,
    )

    svc = EvidencePreparationService(
        corpus_service=MagicMock(),
        evidence_service=MagicMock(),
        coverage_service=MagicMock(),
        semantic_service=MagicMock(),
        config=MagicMock(),
    )
    ranked = [(uuid4(), uuid4()) for _ in range(40)]
    answering = {cid for cid, _ in ranked[:12]}
    pool_small = svc._passage_pool(ranked, answering, questions=2)
    pool_large = svc._passage_pool(ranked, answering, questions=9)
    assert len(pool_small) == 24
    assert len(pool_large) == 27
    # Large multi-question runs preserve more than ANSWERING_FIRST=8 kept passages.
    assert len([cid for cid in pool_large if cid in answering]) >= 9
