"""Static contracts complementing issue #210 production-seam integration tests."""

from __future__ import annotations


def test_public_run_service_import_remains_checkpoint_guarded():
    from firecrawl_skill.research_store import ResearchRunService
    from firecrawl_skill.research_store.lifecycle_guard import GuardedResearchRunService

    assert ResearchRunService is GuardedResearchRunService
