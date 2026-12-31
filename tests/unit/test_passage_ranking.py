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


def test_freshly_acquired_passages_rank_before_unrelated_retained_corpus() -> None:
    """Reproduces the Go and Saturn crowding bugs: retained pages from other runs
    must not push freshly scraped pages out of the evidence pool."""
    fresh_chunk = uuid4()
    retained_chunks = [uuid4() for _ in range(15)]

    fresh_asset = ExtractedAssetRecord(
        extraction_attempt_id=uuid4(),
        candidate_id=uuid4(),
        snapshot_id=uuid4(),
        requested_url="https://go.dev/dl",
        chunk_ids=(fresh_chunk,),
        final_url="https://go.dev/dl",
        canonical_url="https://go.dev/dl",
        ordinal=0,
    )
    retained_assets = [
        ExtractedAssetRecord.retained(
            candidate_id=cid,
            snapshot_id=uuid4(),
            requested_url=f"https://example.org/other-release-{index}",
            chunk_ids=(cid,),
            ordinal=index + 1,
        )
        for index, cid in enumerate(retained_chunks)
    ]
    texts = {
        fresh_chunk: "All releases. Download 1.26.9 binary distribution.",
        **{
            cid: (
                f"Go to the current stable release version page for Product {index}. "
                "The current stable release version of Product is 26.15.1."
            )
            for index, cid in enumerate(retained_chunks)
        },
    }

    service = object.__new__(EvidencePreparationService)
    service.corpus = cast(
        CorpusService,
        SimpleNamespace(
            load_run_passages=lambda _run_id, chunk_ids: [
                {"chunk_id": cid, "ordinal": 0, "text": texts[cid]} for cid in chunk_ids
            ]
        ),
    )

    ranked = service._rank_run_chunks(
        run_id=uuid4(),
        ordered_assets=[fresh_asset, *retained_assets],
        questions=["What is the current stable release version of Go?"],
        spec={
            "time_window": {"start": None, "end": None},
            "freshness_requirements": [],
        },
        now=datetime.now(timezone.utc),
    )

    assert ranked[0][0] == fresh_chunk


def test_pool_puts_fresh_pages_ahead_of_retained_while_keeping_prior_answers() -> None:
    service = object.__new__(EvidencePreparationService)
    prior_answer = uuid4()
    fresh_pages = [(uuid4(), uuid4()) for _ in range(3)]
    retained_pages = [(prior_answer, uuid4())] + [(uuid4(), uuid4()) for _ in range(20)]
    retained_ids = {chunk_id for chunk_id, _ in retained_pages}

    pool = service._passage_pool(
        [*fresh_pages, *retained_pages],
        {prior_answer},
        questions=1,
        retained=retained_ids,
    )

    assert pool[0] == prior_answer
    assert pool[1:4] == [chunk_id for chunk_id, _ in fresh_pages]
    # Retained passages still backfill after freshly acquired ones.
    assert len(pool) == 1 + len(fresh_pages) + len(retained_pages) - 1


def test_retained_only_run_still_uses_all_retained_passages() -> None:
    service = object.__new__(EvidencePreparationService)
    retained_pages = [(uuid4(), uuid4()) for _ in range(6)]
    retained_ids = {chunk_id for chunk_id, _ in retained_pages}

    pool = service._passage_pool(
        retained_pages,
        set(),
        questions=1,
        retained=retained_ids,
    )

    assert pool == [chunk_id for chunk_id, _ in retained_pages]


def test_pool_includes_opening_chunk_of_long_release_page_without_demoting_deep_match() -> (
    None
):
    """A reverse-chronological release page whose bottom chunk matches best lexically
    still gets its opening (current-release) chunk ahead of second-tier chunks,
    while deep reference matches keep slot 0."""
    service = object.__new__(EvidencePreparationService)
    release_page = uuid4()
    other_page = uuid4()
    opening_chunk = uuid4()
    old_bottom_chunk = uuid4()
    middle_chunks = [uuid4() for _ in range(40)]
    other_chunks = [uuid4() for _ in range(40)]

    ranked = [
        (old_bottom_chunk, release_page),
        (other_chunks[0], other_page),
        *[(cid, other_page) for cid in other_chunks[1:]],
        *[(cid, release_page) for cid in middle_chunks],
        (opening_chunk, release_page),
    ]

    pool = service._passage_pool(
        ranked,
        set(),
        questions=1,
        leads={release_page: opening_chunk, other_page: other_chunks[0]},
    )

    # Deep lexical match stays #1 (protects RFC / manual lookups).
    assert pool[0] == old_bottom_chunk
    # Opening chunk of release_page is promoted right after best + best-of-page,
    # well ahead of the remaining 40 middle chunks of other_page.
    assert opening_chunk in pool[: BEST_FIRST + 3]
