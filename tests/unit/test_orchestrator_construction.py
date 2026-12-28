"""Construction of the production orchestrator and its resumable failures."""

from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

from firecrawl_skill.research_store.composition import build_orchestrator
from firecrawl_skill.research_store.config import StoreConfig
from firecrawl_skill.research_store.orchestration.checkpoint import (
    INDEX_CHECKPOINT_PENDING_PREFIX,
    checkpoint_failed_result,
)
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


def test_pending_index_checkpoint_is_resumable_not_failed() -> None:
    run_id = uuid4()
    status = SimpleNamespace(state="indexing", current_coverage_revision=4)
    orchestrator = SimpleNamespace(
        run_service=SimpleNamespace(status=lambda *, run_id: status)
    )

    result = checkpoint_failed_result(
        orchestrator, run_id, f"{INDEX_CHECKPOINT_PENDING_PREFIX} two jobs left"
    )

    assert result.outcome == "resumable"
    assert result.final_state == "indexing"
    assert result.coverage_revision == 4
    assert result.error is None
