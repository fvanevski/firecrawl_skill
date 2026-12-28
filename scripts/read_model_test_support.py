"""Shared typed read-model builders for repository tests."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from firecrawl_skill.research_store.read_models import CandidateRecord

_OBSERVED = datetime(2026, 8, 23, 12, tzinfo=timezone.utc)


def candidate_record(**overrides: Any) -> CandidateRecord:
    """Build a valid candidate, overriding only the fields a test exercises."""

    values: dict[str, Any] = {
        "candidate_id": uuid4(),
        "run_id": uuid4(),
        "canonical_url": "https://example.test/candidate",
        "canonical_url_sha256": "a" * 64,
        "original_url": "https://example.test/candidate",
        "title": None,
        "snippet": None,
        "domain": "example.test",
        "backend": "firecrawl",
        "published_at": None,
        "date_signals": {},
        "backend_metadata": {},
        "recurrence_count": 1,
        "duplicate_group_id": None,
        "first_seen_at": _OBSERVED,
        "last_seen_at": _OBSERVED,
        "created_at": _OBSERVED,
        "independence_assessment": None,
    }
    values.update(overrides)
    return CandidateRecord(**values)
