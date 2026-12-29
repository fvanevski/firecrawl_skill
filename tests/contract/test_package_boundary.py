"""Installed packages import in isolation."""

from __future__ import annotations
import os
import shutil
import subprocess
import sys
import textwrap
import zipfile
from pathlib import Path
from alembic.config import Config
from alembic.script import ScriptDirectory
import ast


ROOT = Path(__file__).resolve().parents[2]


SRC = ROOT / "src"


SCRIPTS = ROOT / "scripts"


def _run_python(source: str, *, cwd: Path = ROOT) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH")
    paths = [str(SRC)]
    if existing:
        paths.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(paths)
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(source)],
        cwd=cwd,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )


def _build_wheel(wheel_dir: Path) -> subprocess.CompletedProcess[str]:
    uv = shutil.which("uv")
    if uv is not None:
        command = [
            uv,
            "build",
            "--wheel",
            "--out-dir",
            str(wheel_dir),
            "--python",
            sys.executable,
            str(ROOT),
        ]
    else:
        command = [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            "--wheel-dir",
            str(wheel_dir),
            str(ROOT),
        ]
    return subprocess.run(
        command,
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )


def test_source_imports_do_not_require_scripts_on_pythonpath() -> None:
    _run = _run_python(
        """
        import firecrawl_skill.research_domain
        import firecrawl_skill.research_store
        import firecrawl_skill.research_store.budget_policy
        import firecrawl_skill.research_store.retrieval
        import firecrawl_skill.research_store.retrieval.projection.indexing
        """
    )
    assert _run.returncode == 0, _run.stderr


def test_wheel_contains_only_canonical_runtime_modules(tmp_path: Path) -> None:
    result = _build_wheel(tmp_path)
    assert result.returncode == 0, result.stderr

    wheels = list(tmp_path.glob("firecrawl_skill-1.0.0-*.whl"))
    assert len(wheels) == 1
    wheel = wheels[0]
    installed = tmp_path / "installed"
    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
        archive.extractall(installed)

    required = {
        "firecrawl_skill/__init__.py",
        "firecrawl_skill/persisted_types.py",
        "firecrawl_skill/_data/budget-policy-v1.json",
        "firecrawl_skill/research_domain/__init__.py",
        "firecrawl_skill/research_domain/models.py",
        "firecrawl_skill/research_store/__init__.py",
        "firecrawl_skill/research_store/budget_policy.py",
        "firecrawl_skill/research_store/postgres.py",
        "firecrawl_skill/research_store/production_topology.py",
        "firecrawl_skill/research_store/acquisition/__init__.py",
        "firecrawl_skill/research_store/reporting/__init__.py",
        "firecrawl_skill/research_store/retrieval/__init__.py",
        "firecrawl_skill/research_store/retrieval/projection/indexing.py",
        "firecrawl_skill/research_store/alembic/versions/0044_terminal_provenance_guard.py",
        "firecrawl_skill/research_store/alembic/versions/0045_operator_actions.py",
        "firecrawl_skill/research_store/alembic/versions/0046_exact_source_coverage_item.py",
        "firecrawl_skill/research_store/alembic/versions/0047_coverage_item_type_registry.py",
        "firecrawl_skill/research_store/alembic/versions/0048_semantic_resolution_action.py",
        "firecrawl_skill/research_store/migrations/001_initial.sql",
    }
    assert required <= names

    forbidden = {
        "firecrawl_skill.research_store.budget_policy.py",
        "firecrawl_skill.research_store.acquisition.candidate_ranking.py",
        "firecrawl_skill.research_store.acquisition.classifier.py",
        "drain_index_jobs.py",
        "firecrawl_skill.model_gateway.py",
        "research_store/__init__.py",
        "research_domain/__init__.py",
        "firecrawl_skill/_compat.py",
    }
    assert forbidden.isdisjoint(names)

    env = os.environ.copy()
    env["PYTHONPATH"] = str(installed)
    isolated = subprocess.run(
        [
            sys.executable,
            "-c",
            textwrap.dedent(
                """
                from pathlib import Path

                from firecrawl_skill.research_store import budget_policy
                from firecrawl_skill.research_store.retrieval.projection.indexing import IndexWorker

                assert budget_policy.DEFAULT_POLICY
                assert Path(budget_policy.POLICY_PATH).is_file()
                assert IndexWorker.__module__ == (
                    "firecrawl_skill.research_store.retrieval.projection.indexing"
                )
                """
            ),
        ],
        cwd=tmp_path,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert isolated.returncode == 0, isolated.stderr


def test_research_db_help_preserves_operator_cli_behavior() -> None:
    env = os.environ.copy()
    env["FIRECRAWL_RESEARCH_AUTO_ENV"] = "0"
    result = subprocess.run(
        [str(SCRIPTS / "research-db"), "--help"],
        cwd=ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "usage: research-db" in result.stdout
    assert "Authoritative research asset store" in result.stdout


def test_alembic_path_and_current_head_remain_authoritative() -> None:
    config = Config(str(ROOT / "alembic.ini"))
    script = ScriptDirectory.from_config(config)
    assert (
        Path(script.dir).resolve()
        == (SRC / "firecrawl_skill" / "research_store" / "alembic").resolve()
    )
    assert script.get_heads() == ["0048_semantic_resolution_action"]


_REQUIRED_RETRIEVAL_FILES = {
    "firecrawl_skill/research_store/retrieval/__init__.py",
    "firecrawl_skill/research_store/retrieval/ranking.py",
    "firecrawl_skill/research_store/retrieval/service.py",
    "firecrawl_skill/research_store/retrieval/postgres.py",
    "firecrawl_skill/research_store/retrieval/projection/__init__.py",
    "firecrawl_skill/research_store/retrieval/projection/authority.py",
    "firecrawl_skill/research_store/retrieval/projection/qdrant.py",
    "firecrawl_skill/research_store/retrieval/projection/reconciliation.py",
    "firecrawl_skill/research_store/retrieval/projection/postgres_jobs.py",
    "firecrawl_skill/research_store/retrieval/projection/indexing.py",
    "firecrawl_skill/research_store/retrieval/projection/checkpoint_indexing_stage.py",
    "firecrawl_skill/research_store/retrieval/projection/index_checkpoint_asset_membership.py",
    "firecrawl_skill/research_store/retrieval/projection/index_checkpoint_core.py",
    "firecrawl_skill/research_store/retrieval/projection/index_checkpoint_finalize.py",
    "firecrawl_skill/research_store/retrieval/projection/index_checkpoint_models.py",
    "firecrawl_skill/research_store/retrieval/projection/index_checkpoint_replay.py",
    "firecrawl_skill/research_store/retrieval/projection/index_checkpoint_service.py",
    "firecrawl_skill/research_store/retrieval/projection/index_checkpoint_store.py",
}


def test_retrieval_projection_packages_build_and_import_in_isolation(
    tmp_path: Path,
) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            "--wheel-dir",
            str(tmp_path),
            str(ROOT),
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr

    wheels = list(tmp_path.glob("firecrawl_skill-1.0.0-*.whl"))
    assert len(wheels) == 1
    installed = tmp_path / "installed"
    with zipfile.ZipFile(wheels[0]) as archive:
        names = set(archive.namelist())
        assert _REQUIRED_RETRIEVAL_FILES <= names
        archive.extractall(installed)

    env = os.environ.copy()
    env["PYTHONPATH"] = str(installed)
    isolated = subprocess.run(
        [
            sys.executable,
            "-c",
            textwrap.dedent(
                """
                import importlib

                retrieval = importlib.import_module(
                    "firecrawl_skill.research_store.retrieval"
                )
                ranking = importlib.import_module(
                    "firecrawl_skill.research_store.retrieval.ranking"
                )
                service = importlib.import_module(
                    "firecrawl_skill.research_store.retrieval.service"
                )
                postgres = importlib.import_module(
                    "firecrawl_skill.research_store.retrieval.postgres"
                )
                projection = importlib.import_module(
                    "firecrawl_skill.research_store.retrieval.projection"
                )
                qdrant = importlib.import_module(
                    "firecrawl_skill.research_store.retrieval.projection.qdrant"
                )
                authority = importlib.import_module(
                    "firecrawl_skill.research_store.retrieval.projection.authority"
                )
                projection_indexing = importlib.import_module(
                    "firecrawl_skill.research_store.retrieval.projection.indexing"
                )
                checkpoint_stage = importlib.import_module(
                    "firecrawl_skill.research_store.retrieval.projection."
                    "checkpoint_indexing_stage"
                )
                checkpoint_asset_membership = importlib.import_module(
                    "firecrawl_skill.research_store.retrieval.projection."
                    "index_checkpoint_asset_membership"
                )
                checkpoint_core = importlib.import_module(
                    "firecrawl_skill.research_store.retrieval.projection."
                    "index_checkpoint_core"
                )
                checkpoint_finalize = importlib.import_module(
                    "firecrawl_skill.research_store.retrieval.projection."
                    "index_checkpoint_finalize"
                )
                checkpoint_models = importlib.import_module(
                    "firecrawl_skill.research_store.retrieval.projection."
                    "index_checkpoint_models"
                )
                checkpoint_replay = importlib.import_module(
                    "firecrawl_skill.research_store.retrieval.projection."
                    "index_checkpoint_replay"
                )
                checkpoint_service = importlib.import_module(
                    "firecrawl_skill.research_store.retrieval.projection."
                    "index_checkpoint_service"
                )
                checkpoint_store = importlib.import_module(
                    "firecrawl_skill.research_store.retrieval.projection."
                    "index_checkpoint_store"
                )

                legacy_retrieval = importlib.import_module("firecrawl_skill.research_store.retrieval")
                legacy_service = importlib.import_module("firecrawl_skill.research_store.retrieval.service")
                legacy_qdrant = importlib.import_module("firecrawl_skill.research_store.retrieval.projection.qdrant")
                legacy_authority = importlib.import_module("firecrawl_skill.research_store.retrieval.projection.authority")

                root_indexing = importlib.import_module(
                    "firecrawl_skill.research_store.retrieval.projection.indexing"
                )
                root_checkpoint_stage = importlib.import_module(
                    "firecrawl_skill.research_store.retrieval.projection.checkpoint_indexing_stage"
                )
                root_checkpoint_asset_membership = importlib.import_module(
                    "firecrawl_skill.research_store.retrieval.projection.index_checkpoint_asset_membership"
                )
                root_checkpoint_core = importlib.import_module(
                    "firecrawl_skill.research_store.retrieval.projection.index_checkpoint_core"
                )
                root_checkpoint_finalize = importlib.import_module(
                    "firecrawl_skill.research_store.retrieval.projection.index_checkpoint_finalize"
                )
                root_checkpoint_models = importlib.import_module(
                    "firecrawl_skill.research_store.retrieval.projection.index_checkpoint_models"
                )
                root_checkpoint_replay = importlib.import_module(
                    "firecrawl_skill.research_store.retrieval.projection.index_checkpoint_replay"
                )
                root_checkpoint_service = importlib.import_module(
                    "firecrawl_skill.research_store.retrieval.projection.index_checkpoint_service"
                )
                root_checkpoint_store = importlib.import_module(
                    "firecrawl_skill.research_store.retrieval.projection.index_checkpoint_store"
                )

                assert hasattr(retrieval, "__path__")
                assert retrieval is legacy_retrieval
                assert service is legacy_service
                assert qdrant is legacy_qdrant
                assert authority is legacy_authority

                assert retrieval.__name__ == "firecrawl_skill.research_store.retrieval"
                assert ranking.CohereCompatibleReranker.__module__ == (
                    "firecrawl_skill.research_store.retrieval.ranking"
                )
                assert service.RetrievalService.__module__ == (
                    "firecrawl_skill.research_store.retrieval.service"
                )
                assert postgres.PostgresRetrievalRepository.__module__ == (
                    "firecrawl_skill.research_store.retrieval.postgres"
                )
                assert qdrant.QdrantIndex.__module__ == (
                    "firecrawl_skill.research_store.retrieval.projection.qdrant"
                )
                assert projection.__doc__ and "non-authoritative" in projection.__doc__

                assert projection_indexing.IndexWorker is root_indexing.IndexWorker
                assert (
                    projection_indexing.OpenAICompatibleEmbedder
                    is root_indexing.OpenAICompatibleEmbedder
                )
                assert (
                    checkpoint_stage.CheckpointIndexingStage
                    is root_checkpoint_stage.CheckpointIndexingStage
                )
                assert (
                    checkpoint_asset_membership._IndexCheckpointAssetMembershipMixin
                    is root_checkpoint_asset_membership._IndexCheckpointAssetMembershipMixin
                )
                assert (
                    checkpoint_core._IndexCheckpointCoreMixin
                    is root_checkpoint_core._IndexCheckpointCoreMixin
                )
                assert (
                    checkpoint_finalize._IndexCheckpointFinalizeMixin
                    is root_checkpoint_finalize._IndexCheckpointFinalizeMixin
                )
                assert (
                    checkpoint_models.IndexCheckpoint
                    is root_checkpoint_models.IndexCheckpoint
                )
                assert (
                    checkpoint_replay.replay_completed_checkpoint
                    is root_checkpoint_replay.replay_completed_checkpoint
                )
                assert (
                    checkpoint_service.IndexCheckpointService
                    is root_checkpoint_service.IndexCheckpointService
                )
                assert (
                    checkpoint_store.IndexCheckpointStoreMixin
                    is root_checkpoint_store.IndexCheckpointStoreMixin
                )
                """
            ),
        ],
        cwd=tmp_path,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert isolated.returncode == 0, isolated.stderr


_REQUIRED_FILES = {
    "firecrawl_skill/research_store/assessment/__init__.py",
    "firecrawl_skill/research_store/assessment/audit.py",
    "firecrawl_skill/research_store/assessment/audit_packet.py",
    "firecrawl_skill/research_store/assessment/binding.py",
    "firecrawl_skill/research_store/assessment/claims.py",
    "firecrawl_skill/research_store/assessment/coverage.py",
    "firecrawl_skill/research_store/assessment/duplicates.py",
    "firecrawl_skill/research_store/assessment/evidence.py",
    "firecrawl_skill/research_store/assessment/grouping.py",
    "firecrawl_skill/research_store/assessment/quality.py",
    "firecrawl_skill/research_store/assessment/validation.py",
    "firecrawl_skill/research_store/reporting/__init__.py",
    "firecrawl_skill/research_store/reporting/artifacts.py",
    "firecrawl_skill/research_store/reporting/construction.py",
    "firecrawl_skill/research_store/reporting/validation.py",
}


def test_assessment_reporting_packages_build_and_import_in_isolation(
    tmp_path: Path,
) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            "--wheel-dir",
            str(tmp_path),
            str(ROOT),
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr

    wheels = list(tmp_path.glob("firecrawl_skill-1.0.0-*.whl"))
    assert len(wheels) == 1
    installed = tmp_path / "installed"
    with zipfile.ZipFile(wheels[0]) as archive:
        names = set(archive.namelist())
        assert _REQUIRED_FILES <= names
        archive.extractall(installed)

    env = os.environ.copy()
    env["PYTHONPATH"] = str(installed)
    isolated = subprocess.run(
        [
            sys.executable,
            "-c",
            textwrap.dedent(
                """
                import importlib

                claims = importlib.import_module(
                    "firecrawl_skill.research_store.assessment.claims"
                )
                audit = importlib.import_module(
                    "firecrawl_skill.research_store.assessment.audit"
                )
                audit_packet = importlib.import_module(
                    "firecrawl_skill.research_store.assessment.audit_packet"
                )
                coverage = importlib.import_module(
                    "firecrawl_skill.research_store.assessment.coverage"
                )
                quality = importlib.import_module(
                    "firecrawl_skill.research_store.assessment.quality"
                )
                duplicates = importlib.import_module(
                    "firecrawl_skill.research_store.assessment.duplicates"
                )
                grouping = importlib.import_module(
                    "firecrawl_skill.research_store.assessment.grouping"
                )
                evidence = importlib.import_module(
                    "firecrawl_skill.research_store.assessment.evidence"
                )
                binding = importlib.import_module(
                    "firecrawl_skill.research_store.assessment.binding"
                )
                packet_validation = importlib.import_module(
                    "firecrawl_skill.research_store.assessment.validation"
                )
                construction = importlib.import_module(
                    "firecrawl_skill.research_store.reporting.construction"
                )
                report_validation = importlib.import_module(
                    "firecrawl_skill.research_store.reporting.validation"
                )
                artifacts = importlib.import_module(
                    "firecrawl_skill.research_store.reporting.artifacts"
                )

                assert claims.ClaimManifestService.__module__ == (
                    "firecrawl_skill.research_store.assessment.claims"
                )
                assert audit.AuditService.__module__ == (
                    "firecrawl_skill.research_store.assessment.audit"
                )
                assert coverage.CoverageService.__module__ == (
                    "firecrawl_skill.research_store.assessment.coverage"
                )
                assert quality.QualityService.__module__ == (
                    "firecrawl_skill.research_store.assessment.quality"
                )
                assert duplicates.DuplicateGroupService.__module__ == (
                    "firecrawl_skill.research_store.assessment.duplicates"
                )
                assert grouping.EvidenceGroupingService.__module__ == (
                    "firecrawl_skill.research_store.assessment.grouping"
                )
                assert audit_packet.compute_audit_packet_hash_from_db.__module__ == (
                    "firecrawl_skill.research_store.assessment.audit_packet"
                )
                assert artifacts.ReportArtifactService.__module__ == (
                    "firecrawl_skill.research_store.reporting.artifacts"
                )
                assert evidence.EvidenceService.__module__ == (
                    "firecrawl_skill.research_store.assessment.evidence"
                )
                assert binding.ClaimBindingService.__module__ == (
                    "firecrawl_skill.research_store.assessment.binding"
                )
                assert packet_validation.EvidencePacketValidator.__module__ == (
                    "firecrawl_skill.research_store.assessment.validation"
                )
                assert construction.LocalSynthesisService.__module__ == (
                    "firecrawl_skill.research_store.reporting.construction"
                )
                assert report_validation.ReportValidator.__module__ == (
                    "firecrawl_skill.research_store.reporting.validation"
                )

                for obsolete in (
                    "firecrawl_skill.research_store.service",
                    "firecrawl_skill.research_store.coverage_service",
                    "firecrawl_skill.research_store.quality_service",
                    "firecrawl_skill.research_store.duplicate_service",
                    "firecrawl_skill.research_store.evidence_grouping",
                    "firecrawl_skill.research_store.audit_packet",
                    "firecrawl_skill.research_store.evidence",
                    "firecrawl_skill.research_store.claim_binding_service",
                    "firecrawl_skill.research_store.packet_validator",
                    "firecrawl_skill.research_store.report_service",
                    "firecrawl_skill.research_store.report_validator",
                    "firecrawl_skill.research_store.report_artifact_service",
                ):
                    try:
                        importlib.import_module(obsolete)
                    except ModuleNotFoundError as exc:
                        assert exc.name == obsolete
                    else:
                        raise AssertionError(f"obsolete facade remains importable: {obsolete}")
                """
            ),
        ],
        cwd=tmp_path,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert isolated.returncode == 0, isolated.stderr


def _module_context(path: Path) -> tuple[str, str] | None:
    try:
        relative = path.relative_to(SRC)
    except ValueError:
        return None
    parts = list(relative.with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
        module = ".".join(parts)
        package = module
    else:
        module = ".".join(parts)
        package = ".".join(parts[:-1])
    return module, package


def _resolve_import_from(path: Path, node: ast.ImportFrom) -> str | None:
    if node.level == 0:
        return node.module
    context = _module_context(path)
    if context is None:
        return None
    _module, package = context
    parts = package.split(".") if package else []
    ascend = node.level - 1
    if ascend > len(parts):
        return None
    base = parts[: len(parts) - ascend]
    if node.module:
        base.extend(node.module.split("."))
    return ".".join(base)


def _resolved_imported_modules(path: Path, tree: ast.AST) -> list[str]:
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = _resolve_import_from(path, node)
            if not module:
                continue
            modules.append(module)
            modules.extend(f"{module}.{alias.name}" for alias in node.names)
    return modules


def test_installed_package_never_imports_top_level_script_modules() -> None:
    script_modules = {
        path.stem
        for path in SCRIPTS.glob("*.py")
        if path.is_file() and not path.name.startswith(".")
    }
    violations: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for module in _resolved_imported_modules(path, tree):
            top_level = module.split(".", 1)[0]
            if top_level in script_modules:
                violations.append(
                    f"{path.relative_to(ROOT)} imports scripts/{top_level}.py"
                )
    assert violations == [], "installed package depends on scripts/:\n" + "\n".join(
        violations
    )
