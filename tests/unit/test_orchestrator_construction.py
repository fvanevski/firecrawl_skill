"""Construction of the production orchestrator."""

from dataclasses import replace

from firecrawl_skill.research_store.composition import (
    build_production_resumable_orchestrator,
)
from firecrawl_skill.research_store.config import StoreConfig
from firecrawl_skill.research_store.orchestrator import OrchestratorConfig


def test_the_callers_settings_reach_the_orchestrator(tmp_path) -> None:
    config = replace(
        StoreConfig.from_env(),
        database_url="postgresql://unused.invalid/research",
        blob_root=tmp_path / "blobs",
        embedding_url="http://127.0.0.1:1/v1/embeddings",
        reranker_url="http://127.0.0.1:1/v1/rerank",
    )
    settings = OrchestratorConfig(
        execution_mode="agent_led",
        max_adaptive_cycles=3,
        host_artifact_supplier=object(),
    )

    orchestrator = build_production_resumable_orchestrator(
        config, orchestrator_config=settings
    )

    assert orchestrator.orchestrator_config == settings
