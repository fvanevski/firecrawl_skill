"""The public run service is the one that records terminal decisions."""

from __future__ import annotations


def test_public_run_service_import_is_guarded():
    from firecrawl_skill.research_store import ResearchRunService
    from firecrawl_skill.research_store.lifecycle_guard import GuardedResearchRunService

    assert ResearchRunService is GuardedResearchRunService
