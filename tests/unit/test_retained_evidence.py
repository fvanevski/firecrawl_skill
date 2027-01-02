"""Which retained passages join the pages a run has just fetched."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest

from firecrawl_skill.research_store.read_models import ExtractedAssetRecord
from firecrawl_skill.research_store.retained_review_service import with_retained_assets


class _Store:
    def __init__(self, selection: list[dict[str, str]], rejected: set[str]) -> None:
        events = [
            {
                "payload": {
                    "schema_version": "retained-selection-v1",
                    "selection": selection,
                }
            }
        ]
        self.runs = SimpleNamespace(list_events=lambda *_args, **_kwargs: events)
        self.snapshots = SimpleNamespace(rejected_snapshot_ids=lambda _run: rejected)

    def __call__(self) -> Any:
        return self

    def __enter__(self) -> Any:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False


def _retained(url: str) -> dict[str, str]:
    return {"chunk_id": str(uuid4()), "snapshot_id": str(uuid4()), "url": url}


def _acquired(url: str, snapshot_id: UUID | None = None) -> ExtractedAssetRecord:
    return ExtractedAssetRecord(
        extraction_attempt_id=uuid4(),
        candidate_id=uuid4(),
        snapshot_id=snapshot_id or uuid4(),
        requested_url=url,
        chunk_ids=(uuid4(),),
        final_url=None,
        canonical_url=url,
        ordinal=4,
    )


def test_retained_passages_follow_the_fetched_pages() -> None:
    kept = _retained("https://kept.example/page")
    fetched = _acquired("https://new.example/page")

    assets = with_retained_assets(_Store([kept], set()), uuid4(), [fetched])

    assert assets[0] is fetched
    assert [str(asset.snapshot_id) for asset in assets[1:]] == [kept["snapshot_id"]]
    assert assets[1].ordinal == 5


@pytest.mark.parametrize("reason", ["rejected", "same_snapshot", "same_page"])
def test_replaced_or_rejected_passages_are_left_out(reason: str) -> None:
    dropped = _retained("https://dropped.example/page")
    fetched = {
        "rejected": _acquired("https://new.example/page"),
        "same_snapshot": _acquired(
            "https://new.example/page", UUID(dropped["snapshot_id"])
        ),
        "same_page": _acquired("https://dropped.example/page/?utm_source=x"),
    }[reason]
    rejected = {dropped["snapshot_id"]} if reason == "rejected" else set()

    store = _Store([dropped], rejected)

    assert with_retained_assets(store, uuid4(), [fetched]) == [fetched]


def test_qdrant_filter_applies_retrieved_since_bound() -> None:
    from firecrawl_skill.research_store.retrieval.service import _qdrant_filter

    cfg = SimpleNamespace(
        parser_version="canonical-v1",
        normalization_version="normalization-v1",
        chunker_version="hierarchical-v1",
    )
    filt = _qdrant_filter({"retrieved_since": "2026-12-01T00:00:00+00:00"}, cfg)
    assert {
        "key": "retrieved_at",
        "range": {"gte": "2026-12-01T00:00:00+00:00"},
    } in filt["must"]

    both = _qdrant_filter(
        {
            "date_from": "2026-11-01T00:00:00+00:00",
            "retrieved_since": "2026-12-15T00:00:00+00:00",
        },
        cfg,
    )
    assert {
        "key": "retrieved_at",
        "range": {"gte": "2026-12-15T00:00:00+00:00"},
    } in both["must"]


def test_hybrid_search_recalls_semantic_hit_drops_ghosts_and_degrades_cleanly() -> None:
    from firecrawl_skill.research_domain.models import MechanicalStatus
    from firecrawl_skill.research_store.retrieval.service import RetrievalService

    real_chunk = uuid4()
    ghost_chunk = uuid4()
    snap_id = uuid4()

    class _Docs:
        def search_lexical(self, *_args: Any) -> list[dict[str, Any]]:
            return []

        def fetch_passages(self, ids: list[UUID], *_args: Any) -> list[dict[str, Any]]:
            if real_chunk not in ids:
                return []
            return [
                {
                    "chunk_id": real_chunk,
                    "snapshot_id": snap_id,
                    "url": "https://redis.io/docs/eviction",
                    "text": "maxmemory-policy defaults to noeviction.",
                }
            ]

    class _Uow:
        documents = _Docs()

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_args: object) -> bool:
            return False

    class _Index:
        def list_aliases(self) -> dict[str, str]:
            return {"active": "phys_col"}

        def search(self, *_args: Any) -> list[dict[str, Any]]:
            return [
                {
                    "id": str(real_chunk),
                    "score": 0.91,
                    "payload": {
                        "chunk_id": str(real_chunk),
                        "snapshot_id": str(snap_id),
                        "url": "https://redis.io/docs/eviction",
                    },
                },
                {
                    "id": str(ghost_chunk),
                    "score": 0.99,
                    "payload": {"chunk_id": str(ghost_chunk)},
                },
            ]

    cfg = SimpleNamespace(
        qdrant_alias="active",
        physical_collection="phys_col",
        parser_version="canonical-v1",
        normalization_version="normalization-v1",
        chunker_version="hierarchical-v1",
        reranker_candidate_limit=20,
        embedding_fingerprint="a" * 64,
    )
    service = RetrievalService(
        cfg, lambda: _Uow(), index=_Index(), embedder=lambda _q: [0.1, 0.2]
    )
    execution, results = service.search_assets(
        "memory eviction when full",
        filters={"retrieved_since": "2026-12-01T00:00:00+00:00"},
        requested_mode="hybrid",
    )
    assert execution.executed_mode == "hybrid"
    assert execution.mechanical_status is MechanicalStatus.SUCCEEDED
    assert [item["candidate_id"] for item in results] == [str(real_chunk)]

    class _BrokenIndex:
        def list_aliases(self) -> dict[str, str]:
            raise RuntimeError("qdrant down")

    degraded_service = RetrievalService(
        cfg, lambda: _Uow(), index=_BrokenIndex(), embedder=lambda _q: [0.1, 0.2]
    )
    degraded_exec, degraded_results = degraded_service.search_assets(
        "memory eviction when full", requested_mode="hybrid"
    )
    assert degraded_exec.executed_mode == "lexical"
    assert degraded_exec.mechanical_status is MechanicalStatus.DEGRADED
    assert degraded_results == []


def test_retained_filter_drops_low_reranker_scores_and_unreranked_tail() -> None:
    from firecrawl_skill.research_store.retained_review_service import (
        MIN_RETAINED_RERANKER_SCORE,
        _filter_retained_candidates,
    )

    good = {
        "candidate_id": str(uuid4()),
        "snapshot_id": str(uuid4()),
        "url": "https://redis.io/docs/latest/develop/reference/eviction",
        "reranker_score": MIN_RETAINED_RERANKER_SCORE + 0.15,
    }
    weak = {
        "candidate_id": str(uuid4()),
        "snapshot_id": str(uuid4()),
        "url": "https://blog.example/unrelated",
        "reranker_score": MIN_RETAINED_RERANKER_SCORE - 0.10,
    }
    tail = {
        "candidate_id": str(uuid4()),
        "snapshot_id": str(uuid4()),
        "url": "https://planet.postgresql.org/",
        "reranker_score": None,
    }

    assert _filter_retained_candidates([good, weak, tail]) == [good]
    # When reranking did not run (e.g. lexical fallback), keep non-mirror items.
    lex = {
        "candidate_id": str(uuid4()),
        "snapshot_id": str(uuid4()),
        "url": "https://redis.io/docs/latest/develop/reference/eviction",
    }
    assert _filter_retained_candidates([lex]) == [lex]


def test_retained_filter_drops_low_authority_mirrors_and_archives_but_keeps_official() -> (
    None
):
    from firecrawl_skill.research_store.retained_review_service import (
        _is_low_authority_retained_url,
    )

    assert _is_low_authority_retained_url(
        "https://github.com/nexcess/whitepaper-v1-configs/blob/master/redis/redis.conf"
    )
    assert _is_low_authority_retained_url(
        "https://github.com/lijuqiang/redis-for-windows-64/blob/2.4/redis.conf"
    )
    assert _is_low_authority_retained_url(
        "https://master--redis-doc.netlify.app/docs/reference/eviction"
    )
    assert _is_low_authority_retained_url(
        "https://www.postgresql.org/message-id/20040101.abc@example.org"
    )
    assert _is_low_authority_retained_url(
        "https://lists.postgresql.org/pgsql-general/2004-01/msg00001.html"
    )

    assert not _is_low_authority_retained_url(
        "https://redis.io/docs/latest/develop/reference/eviction"
    )
    assert not _is_low_authority_retained_url(
        "https://github.com/redis/redis/blob/unstable/redis.conf"
    )
    assert not _is_low_authority_retained_url(
        "https://github.com/redis/redis-doc/blob/master/docs/reference/eviction/index.md"
    )
    assert not _is_low_authority_retained_url("https://github.com/BurntSushi/ripgrep")
    assert not _is_low_authority_retained_url(
        "https://redis.io/docs/latest/develop/data-types/lists/"
    )
    assert not _is_low_authority_retained_url("https://valkey.io/topics/lists/")
    assert not _is_low_authority_retained_url(
        "https://github.com/python/cpython/blob/main/pyproject.toml"
    )
    assert not _is_low_authority_retained_url(
        "https://github.com/BurntSushi/ripgrep/blob/master/Cargo.toml"
    )


def test_superseded_doc_url_respects_date_paths_and_repo_prefixes() -> None:
    from firecrawl_skill.research_store.exact_source_authority import (
        is_superseded_doc_url,
    )

    # Date paths must not be misread as doc versions.
    assert not is_superseded_doc_url(
        "https://example.com/blog/2024/03/post",
        ["https://example.com/blog/2023/11/post"],
    )
    # Unrelated repos on the same code host must not supersede each other.
    assert not is_superseded_doc_url(
        "https://github.com/orgB/repoB/blob/1.0/doc.md",
        ["https://github.com/orgA/repoA/blob/main/doc.md"],
    )
    # Same repo older version IS superseded by main.
    assert is_superseded_doc_url(
        "https://github.com/orgA/repoA/blob/1.0/doc.md",
        ["https://github.com/orgA/repoA/blob/main/doc.md"],
    )
    # Official Redis /lists/ doc must not be silenced by a blog.
    assert not is_superseded_doc_url(
        "https://redis.io/docs/latest/develop/data-types/lists/",
        ["https://random-blog.example/redis"],
    )


def test_retained_pre_gate_skips_doomed_llm_rounds_and_respects_retained_only() -> None:
    from firecrawl_skill.research_domain.models import (
        ExactSourceRequirement,
        ResearchQuestion,
    )
    from firecrawl_skill.research_store.budget_policy import conservative_research_spec
    from firecrawl_skill.research_store.retained_review_service import (
        MIN_RETAINED_SETTLEMENT_SCORE,
        _retained_pre_gate_reason,
    )
    from dataclasses import replace

    base = conservative_research_spec("Test question", "general")
    q1 = ResearchQuestion(uuid4(), "Question one")
    q2 = ResearchQuestion(uuid4(), "Question two")

    # 1. Missing exact_source_requirement skips pre-search LLM round.
    exact_spec = replace(
        base,
        exact_source_requirements=(
            ExactSourceRequirement(uuid4(), "https://example.com/missing.html"),
        ),
    )
    sel_other = [
        {
            "chunk_id": str(uuid4()),
            "snapshot_id": str(uuid4()),
            "url": "https://example.com/other.html",
            "query_index": "0",
            "rank": "1",
            "reranker_score": "0.90",
        }
    ]
    assert _retained_pre_gate_reason(sel_other, exact_spec) is not None
    assert _retained_pre_gate_reason(sel_other, exact_spec, retained_only=True) is None

    # 2. All reranker scores below settlement threshold skips LLM round.
    sel_weak = [
        {
            "chunk_id": str(uuid4()),
            "snapshot_id": str(uuid4()),
            "url": "https://example.com/a",
            "query_index": "0",
            "rank": "1",
            "reranker_score": f"{MIN_RETAINED_SETTLEMENT_SCORE - 0.05:.2f}",
        }
    ]
    assert _retained_pre_gate_reason(sel_weak, base) is not None

    # 3. Multi-question spec with a missing query_index skips LLM round.
    multi_spec = replace(base, questions=(q1, q2))
    sel_partial = [
        {
            "chunk_id": str(uuid4()),
            "snapshot_id": str(uuid4()),
            "url": "https://example.com/a",
            "query_index": "0",
            "rank": "1",
            "reranker_score": "0.85",
        }
    ]
    assert _retained_pre_gate_reason(sel_partial, multi_spec) is not None
    assert (
        _retained_pre_gate_reason(sel_partial, multi_spec, retained_only=True) is None
    )

    # 4. Strong full-coverage selection proceeds to _prepare_evidence.
    sel_full = [
        *sel_partial,
        {
            "chunk_id": str(uuid4()),
            "snapshot_id": str(uuid4()),
            "url": "https://example.com/b",
            "query_index": "1",
            "rank": "1",
            "reranker_score": "0.75",
        },
    ]
    assert _retained_pre_gate_reason(sel_full, multi_spec) is None


def test_retrieval_event_logging_and_document_block_preview_are_bounded() -> None:
    from firecrawl_skill.research_store.derivation_admin import (
        _reconstruct_block_text,
    )
    from firecrawl_skill.research_store.postgres_corpus import (
        _DOCUMENT_BLOCK_PREVIEW_CHARS,
        _document_block_stored_text,
    )
    from firecrawl_skill.research_store.retrieval.service import (
        MAX_LOGGED_FINAL_STAGE_EVENTS,
        MAX_LOGGED_STAGE_EVENTS,
        RetrievalService,
    )

    long_block = "x" * 2000
    doc_text = f"prefix\n\n{long_block}\n\nsuffix"
    start = doc_text.index(long_block)
    end = start + len(long_block)

    # Lossless preview truncation when [char_start:char_end] matches normalized_text.
    stored = _document_block_stored_text(
        long_block,
        normalized_text=doc_text,
        char_start=start,
        char_end=end,
    )
    assert len(stored) == _DOCUMENT_BLOCK_PREVIEW_CHARS
    assert _reconstruct_block_text(stored, doc_text, start, end) == long_block

    # Without matching offsets (e.g., HTML parser), full block text is preserved.
    assert (
        _document_block_stored_text(
            long_block,
            normalized_text=doc_text,
            char_start=None,
            char_end=None,
        )
        == long_block
    )
    assert (
        _document_block_stored_text(
            "short preview",
            normalized_text="short preview",
            char_start=0,
            char_end=13,
        )
        == "short preview"
    )

    lex_rows = [
        {
            "candidate_id": str(uuid4()),
            "snapshot_id": str(uuid4()),
            "url": f"https://example.com/{i}",
            "text": f"passage {i}",
            "lexical_score": 1.0 / (i + 1),
        }
        for i in range(100)
    ]
    logged_batches: list[list[dict[str, Any]]] = []

    class _Docs:
        def search_lexical(self, *_args: Any) -> list[dict[str, Any]]:
            return lex_rows

        def fetch_passages(self, *_args: Any) -> list[dict[str, Any]]:
            return [
                {
                    "chunk_id": UUID(row["candidate_id"]),
                    "snapshot_id": UUID(row["snapshot_id"]),
                    "url": row["url"],
                    "text": row["text"],
                }
                for row in lex_rows
            ]

        def existing_chunk_ids(self, ids: list[UUID]) -> set[UUID]:
            return set(ids)

    class _Events:
        def record_retrieval_execution(self, *_args: Any) -> None:
            return None

        def log_retrieval_batch(
            self, _exec_id: Any, _run_id: Any, events: list[dict[str, Any]]
        ) -> None:
            logged_batches.append(list(events))

    class _Uow:
        documents = _Docs()
        retrieval_events = _Events()

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_args: object) -> bool:
            return False

    cfg = SimpleNamespace(
        qdrant_alias="active",
        physical_collection="phys_col",
        parser_version="canonical-v1",
        normalization_version="normalization-v1",
        chunker_version="hierarchical-v1",
        reranker_candidate_limit=40,
        embedding_fingerprint="a" * 64,
    )
    service = RetrievalService(cfg, lambda: _Uow())
    execution, _results = service.search_assets(
        "test query",
        candidate_limit=12,
        run_id=uuid4(),
        requested_mode="lexical",
    )
    assert execution.stage_counts["lexical"] == 100
    assert len(logged_batches) == 1
    by_stage: dict[str, int] = {}
    for ev in logged_batches[0]:
        by_stage[ev["stage"]] = by_stage.get(ev["stage"], 0) + 1
    assert by_stage["lexical"] == MAX_LOGGED_STAGE_EVENTS
    assert by_stage["fused"] == MAX_LOGGED_FINAL_STAGE_EVENTS

    # When candidate_limit > MAX_LOGGED_FINAL_STAGE_EVENTS, all selected rows are still logged.
    logged_batches.clear()
    service.search_assets(
        "test query",
        candidate_limit=60,
        run_id=uuid4(),
        requested_mode="lexical",
    )
    fused_events = [ev for ev in logged_batches[0] if ev["stage"] == "fused"]
    assert len(fused_events) == 60
    assert all(ev["selected"] for ev in fused_events)


def test_with_retained_assets_caps_carried_over_passages_and_drops_mirrors() -> None:
    from firecrawl_skill.research_store.research_controller_contract import (
        ControllerConfig,
    )
    from firecrawl_skill.research_store.retained_review_service import (
        MAX_CARRIED_RETAINED_ASSETS,
    )

    assert ControllerConfig().max_retained_candidates == 12

    fetched = _acquired("https://redis.io/docs/latest/develop/reference/eviction")
    mirror = _retained(
        "https://github.com/nexcess/whitepaper-v1-configs/blob/master/redis/redis.conf"
    )
    q0 = [
        {
            **_retained(f"https://q0-{i}.example/page"),
            "query_index": "0",
            "rank": str(i),
        }
        for i in range(1, 7)
    ]
    q1 = [
        {
            **_retained(f"https://q1-{i}.example/page"),
            "query_index": "1",
            "rank": str(i),
        }
        for i in range(1, 7)
    ]

    assets = with_retained_assets(_Store([mirror, *q0, *q1], set()), uuid4(), [fetched])

    urls = [asset.requested_url for asset in assets]
    assert mirror["url"] not in urls
    assert len(assets) == 1 + MAX_CARRIED_RETAINED_ASSETS
    # Both queries share the carried-over cap fairly via (rank, query_index) order.
    assert "https://q0-1.example/page" in urls
    assert "https://q1-1.example/page" in urls


def test_document_block_preview_handles_markdown_trailing_newlines_losslessly() -> None:
    from firecrawl_skill.research_store.derivation_admin import (
        _reconstruct_block_text,
    )
    from firecrawl_skill.research_store.parsing.markdown_parser import MarkdownParser
    from firecrawl_skill.research_store.postgres_corpus import (
        _DOCUMENT_BLOCK_PREVIEW_CHARS,
        _document_block_stored_text,
    )

    long_para = "word " * 120 + "end."
    short_para = "Short paragraph."
    long_list_body = "item " * 120 + "tail."
    markdown = (
        f"# Title\n\n{short_para}\n\n{long_para}\n\n- {long_list_body}\n\n"
        f"{long_para}\r\n"
    )

    parsed = MarkdownParser().parse(markdown.encode("utf-8"))
    paragraphs = [b for b in parsed.blocks if b.block_type == "paragraph"]
    list_items = [b for b in parsed.blocks if b.block_type == "list_item"]
    assert len(paragraphs) == 3
    assert len(list_items) == 1

    # Short paragraph with trailing newline stays exact and does not gain "\n" on reconstruct.
    short_block = paragraphs[0]
    assert short_block.char_start is not None and short_block.char_end is not None
    assert short_block.char_end - short_block.char_start == len(short_block.text) + 1
    short_stored = _document_block_stored_text(
        short_block.text,
        normalized_text=markdown,
        char_start=short_block.char_start,
        char_end=short_block.char_end,
    )
    assert short_stored == short_para
    assert (
        _reconstruct_block_text(
            short_stored, markdown, short_block.char_start, short_block.char_end
        )
        == short_para
    )

    # Long LF paragraph is truncated to 240 chars and reconstructed losslessly.
    lf_block = paragraphs[1]
    lf_stored = _document_block_stored_text(
        lf_block.text,
        normalized_text=markdown,
        char_start=lf_block.char_start,
        char_end=lf_block.char_end,
    )
    assert len(lf_stored) == _DOCUMENT_BLOCK_PREVIEW_CHARS
    assert (
        _reconstruct_block_text(
            lf_stored, markdown, lf_block.char_start, lf_block.char_end
        )
        == long_para
    )

    # Direct CRLF slice where block.text has no trailing \r also truncates and
    # reconstructs losslessly, while a block whose text ends with \r is kept intact.
    crlf_doc = f"{long_para}\r\n"
    crlf_stored = _document_block_stored_text(
        long_para,
        normalized_text=crlf_doc,
        char_start=0,
        char_end=len(crlf_doc),
    )
    assert len(crlf_stored) == _DOCUMENT_BLOCK_PREVIEW_CHARS
    assert _reconstruct_block_text(crlf_stored, crlf_doc, 0, len(crlf_doc)) == long_para
    cr_block = paragraphs[2]
    assert cr_block.text.endswith("\r")
    assert (
        _document_block_stored_text(
            cr_block.text,
            normalized_text=markdown,
            char_start=cr_block.char_start,
            char_end=cr_block.char_end,
        )
        == cr_block.text
    )

    # List item whose raw slice starts with "- " does NOT match rstrip("\r\n")
    # so its full text is preserved untouched.
    list_block = list_items[0]
    assert (
        _document_block_stored_text(
            list_block.text,
            normalized_text=markdown,
            char_start=list_block.char_start,
            char_end=list_block.char_end,
        )
        == list_block.text
    )
