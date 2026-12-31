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
                    "source_url": "https://redis.io/docs/eviction",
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
