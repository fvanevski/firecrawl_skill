"""Tests for SearXNG sources/categories routing and search metadata preservation."""

from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from uuid import uuid4

from firecrawl_skill.research_store.acquisition.adapters.bounded_firecrawl import (
    BoundedFirecrawlSearchAdapter,
)
from firecrawl_skill.research_store.acquisition.adapters.firecrawl_search import (
    MetadataOnlyFirecrawlSearchAdapter,
)
from firecrawl_skill.research_store.acquisition.temporal_acquisition import (
    TemporalAcquisitionService,
)
from firecrawl_skill.research_store.candidate_temporal_policy import (
    assess_candidate_temporal,
)
from firecrawl_skill.research_store.parsing_legacy import extract_search_response_items
from firecrawl_skill.research_store.read_models import CandidateRecord
from firecrawl_skill.research_store.temporal_candidate import (
    canonical_candidate_temporal,
)


def test_metadata_only_adapter_forwards_categories_and_sources() -> None:
    captured: list[list[str]] = []

    def fake_runner(cmd: list[str], **_kwargs):
        captured.append(list(cmd))
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout=b'{"success":true,"data":{"web":[]}}',
            stderr=b"",
        )

    adapter = MetadataOnlyFirecrawlSearchAdapter(runner=fake_runner)
    adapter.search("transformer attention", limit=10, sources="web")
    adapter.search(
        "transformer attention",
        limit=10,
        sources="web",
        categories="research",
    )
    adapter.search(
        "fed rate decision",
        limit=5,
        sources="news",
        tbs="qdr:w",
    )

    assert "--categories" not in captured[0]
    assert captured[1][captured[1].index("--categories") + 1] == "research"
    assert captured[2][captured[2].index("--sources") + 1] == "news"
    assert captured[2][captured[2].index("--tbs") + 1] == "qdr:w"


def test_bounded_adapter_forwards_categories_only_when_set() -> None:
    captured: list[list[str]] = []

    def fake_runner(cmd: list[str], *, timeout: float):
        del timeout
        captured.append(list(cmd))
        return (0, b'{"success":true,"data":{"web":[]}}', "")

    adapter = BoundedFirecrawlSearchAdapter(runner=fake_runner)
    adapter.search("postgres vacuum", limit=10, sources="web")
    adapter.search(
        "postgres vacuum",
        limit=10,
        sources="web",
        categories="research",
    )

    assert "--categories" not in captured[0]
    assert captured[1][captured[1].index("--categories") + 1] == "research"


def test_temporal_acquisition_default_key_distinguishes_categories() -> None:
    run_id = uuid4()
    key_default = TemporalAcquisitionService._default_key(
        run_id,
        "attention mechanism",
        plan_query_id=None,
        limit=10,
        sources="web",
        tbs=None,
    )
    key_none = TemporalAcquisitionService._default_key(
        run_id,
        "attention mechanism",
        plan_query_id=None,
        limit=10,
        sources="web",
        tbs=None,
        categories=None,
    )
    key_research = TemporalAcquisitionService._default_key(
        run_id,
        "attention mechanism",
        plan_query_id=None,
        limit=10,
        sources="web",
        tbs=None,
        categories="research",
    )
    assert key_default == key_none
    assert key_research != key_default


def test_extract_items_and_temporal_policy_use_searxng_published_date() -> None:
    payload = {
        "success": True,
        "data": {
            "web": [
                {
                    "url": "https://arxiv.org/abs/2612.00001",
                    "title": "Recent Paper",
                    "description": "Abstract",
                    "publishedDate": "2026-12-20T00:00:00",
                    "engines": ["arxiv", "semantic scholar"],
                    "score": 2.5,
                    "category": "research",
                }
            ],
            "news": [
                {
                    "url": "https://money.usnews.com/investing/news/articles/2026-12-31/fed",
                    "title": "Fed News",
                    "snippet": "Rate decision",
                    "date": "2026-12-31T18:23:00",
                    "publishedDate": "2026-12-31T18:23:00",
                    "engines": ["qwant news"],
                    "score": 1.0,
                }
            ],
        },
    }

    items = extract_search_response_items(payload)
    assert len(items) == 2
    assert items[0]["engines"] == ["arxiv", "semantic scholar"]
    assert items[0]["score"] == 2.5
    assert items[1]["engines"] == ["qwant news"]

    now = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
    spec = {
        "temporal_scope": {
            "kind": "recent",
            "anchor_date": "2027-01-01",
            "start_date": "2026-12-01",
            "end_date": "2027-01-01",
        }
    }

    for item in items:
        published_at, signals = canonical_candidate_temporal(item)
        assert published_at is not None
        assert signals["publication_status"] == "explicit_provider_valid"
        candidate = CandidateRecord(
            candidate_id=uuid4(),
            run_id=uuid4(),
            canonical_url=item["url"],
            canonical_url_sha256="0" * 64,
            original_url=item["url"],
            title=item["title"],
            snippet=item.get("description") or item.get("snippet") or "",
            domain="example.org",
            backend="firecrawl",
            published_at=published_at,
            date_signals=signals,
            backend_metadata={
                "engines": item["engines"],
                "score": item["score"],
            },
            recurrence_count=1,
            duplicate_group_id=None,
            first_seen_at=now,
            last_seen_at=now,
            created_at=now,
            independence_assessment=None,
        )
        assessment = assess_candidate_temporal(candidate, spec, now=now)
        assert assessment.status == "eligible"
        assert assessment.publication_status == "explicit_provider_valid"
