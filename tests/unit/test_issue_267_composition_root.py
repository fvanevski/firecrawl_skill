"""Final composition-root regressions after Phase-5 gate remediation."""

from __future__ import annotations

import ast
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import cast

from firecrawl_skill.research_store import composition, index_admin, store_runtime
from firecrawl_skill.research_store.config import StoreConfig
from firecrawl_skill.research_store.postgres import PostgresUnitOfWork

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
