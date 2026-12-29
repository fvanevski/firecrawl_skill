"""How production services are wired together."""

from __future__ import annotations
import ast
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from firecrawl_skill.research_store import composition, index_admin, store_runtime
from firecrawl_skill.research_store.config import StoreConfig
from firecrawl_skill.research_store.postgres import PostgresUnitOfWork
from dataclasses import replace
from firecrawl_skill.research_store.composition import build_fsearch_service
from firecrawl_skill.research_store.fsearch_policy_service import PolicyFSearchService
from unittest import mock
from uuid import uuid4
from firecrawl_skill import research_store
from firecrawl_skill.research_store import production_topology
from firecrawl_skill.research_store.acquisition.models import SearchAdapterResult
from firecrawl_skill.research_store.bounded_orchestrator import BoundedExtractionStage
from firecrawl_skill.research_store.ingestion_batch_semantics import (
    _bounded_extraction_execute,
)


ROOT = Path(__file__).resolve().parents[2]


STORE = ROOT / "src" / "firecrawl_skill" / "research_store"


_UOW_FIELDS = (
    "database_url",
    "physical_collection",
    "embedding_model",
    "embedding_revision",
    "embedding_dimension",
    "parser_version",
    "normalization_version",
    "chunker_version",
)


_APPLICATION_MODULES_WITHOUT_ROOT = (
    "orchestrator.py",
    "checkpoint_orchestrator.py",
    "search_provenance.py",
    "run_service.py",
    "fscrape_service.py",
    "fsearch_service.py",
    "fsearch_policy_service.py",
    "inspection_service.py",
    "smart_search_application.py",
    "acquisition/direct_scrape_application.py",
)


def _config_stub() -> StoreConfig:
    return cast(
        StoreConfig,
        SimpleNamespace(
            database_url="postgresql://example.invalid/research",
            physical_collection="research_chunks_test",
            embedding_model="embedding-model",
            embedding_revision="revision-1",
            embedding_dimension=1024,
            parser_version="markdown-v1",
            normalization_version="cleanup-v1",
            chunker_version="structural-v1",
        ),
    )


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _imports_name(path: Path, name: str) -> bool:
    for node in ast.walk(_tree(path)):
        if isinstance(node, ast.Import) and any(
            alias.name == name or alias.name.endswith(f".{name}")
            for alias in node.names
        ):
            return True
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module == name or module.endswith(f".{name}"):
                return True
            if any(alias.name == name for alias in node.names):
                return True
    return False


def test_build_uow_factory_preserves_exact_constructor_contract() -> None:
    config = _config_stub()
    factory = composition.build_uow_factory(config)
    assert isinstance(factory, partial)
    assert factory.func is PostgresUnitOfWork
    assert factory.args == tuple(getattr(config, name) for name in _UOW_FIELDS)
    assert factory.keywords == {}


def test_retained_operator_helpers_reuse_canonical_uow_factory() -> None:
    assert store_runtime.uow_factory is composition.build_uow_factory
    assert index_admin.uow_factory is composition.build_uow_factory


def test_application_modules_do_not_depend_back_on_composition_root() -> None:
    violations = [
        relative
        for relative in _APPLICATION_MODULES_WITHOUT_ROOT
        if _imports_name(STORE / relative, "composition")
    ]
    assert violations == []


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def test_canonical_builder_returns_policy_complete_service(tmp_path, monkeypatch):
    config = replace(
        StoreConfig.from_env(),
        database_url="postgresql://example.invalid/research",
        blob_root=tmp_path / "blobs",
    )
    monkeypatch.delenv("DATABASE_URL", raising=False)
    service = build_fsearch_service(config)
    assert isinstance(service, PolicyFSearchService)


class _RecordingCandidateScrapeAdapter:
    def __init__(self) -> None:
        self.urls: list[str] = []
        self.temporal_sidecar_requests: list[bool] = []

    def scrape_url(
        self,
        url: str,
        *,
        transient_retries: int | None = None,
        include_temporal_sidecar: bool = False,
    ) -> SearchAdapterResult:
        self.urls.append(url)
        self.temporal_sidecar_requests.append(include_temporal_sidecar)
        return SearchAdapterResult(
            raw_payload=b"{}",
            http_status=404,
            transport_metadata={
                "preflight": {
                    "classification": "http_error",
                    "reason_code": "review_terminal_http_error",
                    "reason": "review fixture terminal provider response",
                    "failure_stage": "response_status",
                    "http_status": 404,
                    "cancelled": True,
                    "retryable": False,
                    "terminal": True,
                }
            },
        )


def test_runtime_execute_uses_production_candidate_scrape_port(
    monkeypatch,
) -> None:
    """Production composition must survive the #217 runtime method install.

    This closes the independent-review gap left by source-only structural tests:
    after the ordinary ``research_store`` import has replaced
    ``BoundedExtractionStage.execute`` with the issue #217 compatibility method,
    a production stage constructed through the canonical composition surface
    without an explicit scrape adapter must still receive the bounded candidate
    transport from the leaf production-topology owner and use that injected port
    for a provider-needed candidate.
    """

    assert research_store.ResearchOrchestrator is not None
    assert BoundedExtractionStage.execute is _bounded_extraction_execute
    assert (
        composition.ProductionBoundedExtractionStage
        is production_topology.ProductionBoundedExtractionStage
    )

    adapter = _RecordingCandidateScrapeAdapter()
    monkeypatch.setattr(
        production_topology,
        "BoundedFirecrawlSearchAdapter",
        lambda: adapter,
    )

    run_id = uuid4()
    candidate_id = uuid4()
    attempt_id = uuid4()
    batch_id = uuid4()
    requested_url = "https://example.com/review-runtime-port"

    run_service = mock.Mock()
    run_service.status.return_value = SimpleNamespace(external_id="fr_review_runtime")
    coverage_service = mock.Mock()
    extraction_service = mock.Mock()
    extraction_service.create_attempt.return_value = attempt_id
    corpus_service = mock.Mock()
    corpus_service.bounded_ingest_batch.return_value = {
        "batch_id": batch_id,
        "assets": [
            {
                "ordinal": 0,
                "status": "failed",
                "requested_url": requested_url,
            }
        ],
        "failure_count": 1,
    }
    corpus_service.finalize_ingestion_batch.return_value = {
        "batch_id": batch_id,
        "status": "failed",
        "assets": [
            {
                "ordinal": 0,
                "status": "failed",
                "requested_url": requested_url,
            }
        ],
        "outcome_summary": {"failed": 1, "cancelled": 0},
    }

    stage = composition.ProductionBoundedExtractionStage(
        run_service,
        coverage_service,
        SimpleNamespace(parser_version="review-parser"),
        corpus_service=corpus_service,
        extraction_service=extraction_service,
    )

    assert stage.scrape_adapter is adapter

    result = stage.execute(
        run_id,
        run_revision=3,
        coverage_revision=None,
        run_state="extracting",
        context={
            "raw_ingest_requests": [
                {
                    "requested_url": requested_url,
                    "metadata": {
                        "candidate_id": str(candidate_id),
                        "firecrawl": {"result_index": 0},
                    },
                }
            ],
            "candidate_coverage_items": {},
        },
    )

    assert adapter.urls == [requested_url]
    assert adapter.temporal_sidecar_requests == [True]
    extraction_service.create_attempt.assert_called_once()
    extraction_service.complete_attempt.assert_called_once()
    batch_call = corpus_service.bounded_ingest_batch.call_args
    assert batch_call is not None
    batch_item = batch_call.kwargs["requests"][0]
    assert batch_item["extraction_attempt_id"] == attempt_id
    assert batch_item["requested_url"] == requested_url
    corpus_service.finalize_ingestion_batch.assert_called_once_with(batch_id, "failed")
    run_service.transition.assert_called_once()
    assert result.error is None
    assert result.details is not None
    assert result.details["preflight_terminal_count"] == 1
    assert result.details["batch_id"] == batch_id
