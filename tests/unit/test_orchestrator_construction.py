"""Construction of the production orchestrator."""

from dataclasses import replace

from firecrawl_skill.research_store.composition import build_orchestrator
from firecrawl_skill.research_store.config import StoreConfig
from firecrawl_skill.research_store.orchestrator import OrchestratorConfig


def _config(tmp_path) -> StoreConfig:
    return replace(
        StoreConfig.from_env(),
        database_url="postgresql://unused.invalid/research",
        blob_root=tmp_path / "blobs",
        embedding_url="http://127.0.0.1:1/v1/embeddings",
        reranker_url="http://127.0.0.1:1/v1/rerank",
    )


def test_default_orchestrator_gets_a_resource_governor(tmp_path) -> None:
    orchestrator = build_orchestrator(_config(tmp_path))

    assert orchestrator.orchestrator_config.resource_governor is not None


def test_caller_settings_survive_adding_a_resource_governor(tmp_path) -> None:
    supplier = object()

    orchestrator = build_orchestrator(
        _config(tmp_path),
        orchestrator_config=OrchestratorConfig(
            execution_mode="agent_led",
            max_adaptive_cycles=3,
            resume_on_conflict=False,
            host_artifact_supplier=supplier,
        ),
    )

    built = orchestrator.orchestrator_config
    assert built.resource_governor is not None
    assert built.execution_mode == "agent_led"
    assert built.max_adaptive_cycles == 3
    assert built.resume_on_conflict is False
    assert built.host_artifact_supplier is supplier
