"""Relevance order used to choose which passages a run's questions see."""

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import cast
from uuid import uuid4

from firecrawl_skill.research_store.corpus_service import CorpusService
from firecrawl_skill.research_store.evidence_preparation_service import (
    EvidencePreparationService,
)
from firecrawl_skill.research_store.passage_ranking import BEST_FIRST, rank_passages
from firecrawl_skill.research_store.read_models import ExtractedAssetRecord

PAGE = [
    "Welcome to the service. This guide introduces the service console.",
    "The service console lists each project and its members.",
    "Deleted backups are retained for 37 days, then the service purges them.",
    "Service requests are limited to 600 per minute for each key.",
]


def test_passage_answering_the_question_ranks_before_the_page_opening() -> None:
    assert rank_passages(["How long is a deleted backup retained?"], PAGE)[0] == 2


def test_questions_take_turns_at_the_top() -> None:
    order = rank_passages(
        ["How long are backups retained?", "How many requests per minute?"], PAGE
    )
    assert order[:2] == [2, 3]


def test_every_passage_is_kept_and_unmatched_ones_stay_in_page_order() -> None:
    assert rank_passages(["Zebra migration?"], PAGE) == [0, 1, 2, 3]
    assert rank_passages([], PAGE) == [0, 1, 2, 3]
    assert rank_passages(["anything"], []) == []


def test_pool_keeps_a_place_for_every_page_behind_one_dominant_page() -> None:
    service = object.__new__(EvidencePreparationService)
    dominant = uuid4()
    others = [uuid4() for _ in range(5)]
    ranked = [(uuid4(), dominant) for _ in range(200)]
    ranked += [(uuid4(), page) for page in others]

    for questions, first in ((1, BEST_FIRST), (2, BEST_FIRST), (5, 10)):
        pool = service._passage_pool(ranked, set(), questions)

        assert len(pool) == service.MAX_POOL_PASSAGES
        assert pool[:first] == [chunk for chunk, _ in ranked[:first]]
        assert set(pool[first : first + 5]) == {chunk for chunk, _ in ranked[-5:]}


def test_chunks_listed_out_of_page_order_are_put_back_in_order() -> None:
    chunks = [uuid4() for _ in range(3)]
    page = SimpleNamespace(
        candidate_id=uuid4(), chunk_ids=(chunks[2], chunks[0], chunks[1])
    )
    service = object.__new__(EvidencePreparationService)
    service.corpus = cast(
        CorpusService,
        SimpleNamespace(
            load_run_passages=lambda _run_id, chunk_ids: [
                {"chunk_id": c, "ordinal": chunks.index(c), "text": "same"}
                for c in chunk_ids
            ]
        ),
    )

    ranked = service._rank_run_chunks(
        run_id=uuid4(),
        ordered_assets=cast(list[ExtractedAssetRecord], [page]),
        questions=["same"],
        spec={
            "time_window": {"start": None, "end": None},
            "freshness_requirements": [],
        },
        now=datetime.now(timezone.utc),
    )

    assert [chunk_id for chunk_id, _ in ranked] == chunks
