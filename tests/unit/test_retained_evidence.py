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
