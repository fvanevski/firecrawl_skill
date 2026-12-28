"""Issue #332 centralized CI/test-authority regression contract."""

from __future__ import annotations

import importlib
import importlib.util
import json
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
CI = ROOT / "ci"
WORKFLOWS = ROOT / ".github" / "workflows"

sys.path.insert(0, str(SCRIPTS))
_ci_authority = importlib.import_module("ci_authority")
_run_ci_profile = importlib.import_module("run_ci_profile")
REQUIRED_PROFILES = _ci_authority.REQUIRED_PROFILES
build_baseline = _ci_authority.build_baseline
load_profiles = _ci_authority.load_profiles
plan_changed_paths = _ci_authority.plan_changed_paths
plan_validation = _ci_authority.plan_validation
validation_escalation_reasons = _ci_authority.validation_escalation_reasons
resolved_membership = _ci_authority.resolved_membership
AuthorityError = _ci_authority.AuthorityError
validate_ruff_debt = _run_ci_profile.validate_ruff_debt
parse_loopback_port = _run_ci_profile.parse_loopback_port
start_services = _run_ci_profile.start_services
isolated_runtime_env = _run_ci_profile.isolated_runtime_env
Profile = _ci_authority.Profile

FULL_VALIDATION_CONTROL_PATHS = (
    ".github/workflows/ci.yml",
    "ci/impact-map.toml",
    "ci/pre-refactor-baseline.toml",
    "ci/test-profiles.toml",
    "conftest.py",
    "pyproject.toml",
    "references/pytest-skip-allowlist.json",
    "requirements-ci.txt",
    "requirements-research-store.txt",
    "scripts/ci_authority.py",
    "scripts/ci_merge_gate.py",
    "scripts/ci_plan.py",
    "scripts/disposable-test-services",
    "scripts/run_ci_profile.py",
    "scripts/verify_pytest_skips.py",
)


def _load_merge_gate_module():
    path = SCRIPTS / "ci_merge_gate.py"
    spec = importlib.util.spec_from_file_location("ci_merge_gate", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _transition_state() -> str:
    transition = tomllib.loads(
        (CI / "merge-policy-transition.toml").read_text(encoding="utf-8")
    )
    return str(transition["transition_state"])


def test_python313_toolchain_is_single_central_authority() -> None:
    manifest = (ROOT / "requirements-ci.txt").read_text(encoding="utf-8").splitlines()
    assert "pytest==9.2.0" in manifest
    assert "ruff==0.17.8" in manifest
    assert "pyrefly==1.5.3" in manifest

    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["tool"]["ruff"]["target-version"] == "py313"
    assert project["tool"]["ruff"]["extend-exclude"] == ["*.md"]
    assert project["tool"]["ruff"]["lint"]["select"] == ["E4", "E7", "E9", "F"]

    runtime = (ROOT / "requirements-research-store.txt").read_text(encoding="utf-8")
    assert not any(line.strip().startswith("pytest") for line in runtime.splitlines())

    legacy = (
        ROOT / "requirements-typecheck.txt",
        ROOT / "requirements-local-agent-assessment.in",
        ROOT / "requirements-local-agent-assessment-py311.lock",
        ROOT / "requirements-local-agent-assessment-py312.lock",
    )
    if _transition_state() == "pending-exact-head-proof":
        # The old topology remains executable only during the required parallel
        # equivalence window. New CI/local authority must not consume these files.
        assert all(path.exists() for path in legacy)
    else:
        assert not any(path.exists() for path in legacy)

    runner = (SCRIPTS / "local_agent_assessment.py").read_text(encoding="utf-8")
    assert "requirements-local-agent-assessment-py" not in runner
    for workflow_name in (
        "ci.yml",
        "pyrefly-baseline.yml",
        "release-campaign.yml",
        "targeted-review.yml",
    ):
        workflow = (WORKFLOWS / workflow_name).read_text(encoding="utf-8")
        assert "requirements-typecheck.txt" not in workflow
        assert "requirements-local-agent-assessment" not in workflow


def test_pre_refactor_baseline_matches_exact_implementation_base() -> None:
    config = tomllib.loads(
        (CI / "pre-refactor-baseline.toml").read_text(encoding="utf-8")
    )
    assert (
        config["implementation_base_sha"] == "865976e399b9dd41637ca89d3b0b6547b0605dca"
    )
    baseline = build_baseline(ROOT)
    assert baseline["workflow_count"] == 23
    assert baseline["test_file_count"] == 147
    assert baseline["selector_count"] == 155
    assert set(config["workflow_paths"]) == {
        item["path"] for item in baseline["workflows"]
    }
    delegated = next(
        item
        for item in baseline["selectors"]
        if item["expression"] == "tests/contract/test_release_secret_scan.py"
    )
    assert set(delegated["workflows"]) == {
        ".github/workflows/audit-release-gates.yml",
        ".github/workflows/release-campaign.yml",
    }
    if config["canonical_sha256"]:
        assert config["canonical_sha256"] == baseline["sha256"]


def test_every_baseline_selector_has_exactly_one_profile_owner() -> None:
    membership, baseline = resolved_membership(
        ROOT,
        head_sha=_git_head(),
    )
    owners: dict[str, str] = {}
    for profile, selectors in membership.items():
        for selector in selectors:
            assert selector.expression not in owners
            owners[selector.expression] = profile
    for item in baseline["selectors"]:
        assert item["expression"] in owners
    assert set(REQUIRED_PROFILES) == set(membership)


def test_every_test_file_belongs_to_a_ci_profile() -> None:
    membership, _ = resolved_membership(ROOT)
    selected = {
        selector.base_path
        for selectors in membership.values()
        for selector in selectors
    }
    present = {
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "tests").rglob("test_*.py")
    }
    assert present - selected == set()


def test_service_backed_historical_selectors_do_not_fall_into_core() -> None:
    expected_owners = {
        "tests/acceptance/test_extraction_e2e.py": "acquisition",
        "tests/integration/test_audit_persistence.py": "storage",
        "tests/integration/test_authoritative_smart_validation.py": "acquisition",
        "tests/integration/test_curated_run_integration.py": "orchestration",
        "tests/integration/test_explicit_export_reproducibility.py": "release",
        "tests/integration/test_issue_214_search_relational_provenance.py": "acquisition",
        "tests/integration/test_issue_215_completion_budget.py": "acquisition",
        "tests/integration/test_issue_261_review_remediation.py": "orchestration",
    }
    profiles, _, _ = load_profiles(ROOT)
    membership, _ = resolved_membership(ROOT, head_sha=_git_head())
    for path, owner in expected_owners.items():
        assert profiles[owner].services
        assert any(selector.base_path == path for selector in membership[owner])
        assert not any(selector.base_path == path for selector in membership["core"])
        selected, unknown = plan_changed_paths(ROOT, [path])
        assert unknown == []
        assert owner in selected


def test_profile_and_impact_authority_is_single_runtime_and_fail_closed() -> None:
    profiles, _, _ = load_profiles(ROOT)
    config = tomllib.loads((CI / "test-profiles.toml").read_text(encoding="utf-8"))
    assert config["python_version"] == "3.13"
    assert config["toolchain_manifest"] == "requirements-ci.txt"
    assert set(profiles) == set(REQUIRED_PROFILES)

    selected, unknown = plan_changed_paths(ROOT, ["references/ci-authority.md"])
    assert unknown == []
    assert selected == ["static", "core", "tooling"]
    assert profiles["tooling"].services == ()

    selected, unknown = plan_changed_paths(ROOT, ["totally-unknown.bin"])
    assert selected == ["static", "core"]
    assert unknown == ["totally-unknown.bin"]


@pytest.mark.parametrize("path", FULL_VALIDATION_CONTROL_PATHS)
def test_ci_authority_changes_force_full_validation(path: str) -> None:
    selected, unknown, scope, reasons = plan_validation(
        ROOT,
        [path],
        event="pull_request",
    )
    assert unknown == []
    assert scope == "full"
    assert selected == list(REQUIRED_PROFILES)
    assert reasons == [f"ci-authority-change:{path}"]


@pytest.mark.parametrize("path", FULL_VALIDATION_CONTROL_PATHS)
def test_merge_gate_independently_forces_full_validation(
    path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_merge_gate_module()
    monkeypatch.setattr(_ci_authority, "FULL_VALIDATION_AUTHORITY_PATHS", frozenset())

    def candidate_impact_mapping_must_not_run(*_args, **_kwargs):
        raise AssertionError("full-scope gate consulted candidate impact mapping")

    monkeypatch.setattr(
        module,
        "plan_changed_paths",
        candidate_impact_mapping_must_not_run,
    )
    selected, unknown, scope, reasons = module.required_validation(
        ROOT,
        [path],
        event="pull_request",
    )
    assert unknown == []
    assert scope == "full"
    assert selected == list(REQUIRED_PROFILES)
    assert reasons == [f"ci-authority-change:{path}"]


def test_full_validation_control_paths_bypass_candidate_impact_mapping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def candidate_impact_mapping_must_not_run(*_args, **_kwargs):
        raise AssertionError("full-scope planner consulted candidate impact mapping")

    monkeypatch.setattr(
        _ci_authority,
        "plan_changed_paths",
        candidate_impact_mapping_must_not_run,
    )
    selected, unknown, scope, reasons = plan_validation(
        ROOT,
        ["references/pytest-skip-allowlist.json"],
        event="pull_request",
    )
    assert selected == list(REQUIRED_PROFILES)
    assert unknown == []
    assert scope == "full"
    assert reasons == ["ci-authority-change:references/pytest-skip-allowlist.json"]


def test_skip_allowlist_is_global_validation_authority() -> None:
    profiles, _, skip_allowlist = load_profiles(ROOT)
    assert skip_allowlist == "references/pytest-skip-allowlist.json"
    assert all(
        profile.kind != "pytest" or skip_allowlist for profile in profiles.values()
    )

    selected, unknown, scope, reasons = plan_validation(
        ROOT,
        [skip_allowlist],
        event="pull_request",
    )
    assert selected == list(REQUIRED_PROFILES)
    assert unknown == []
    assert scope == "full"
    assert reasons == [f"ci-authority-change:{skip_allowlist}"]


def test_merge_gate_discovers_changed_paths_without_ci_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_merge_gate_module()
    monkeypatch.setattr(_ci_authority, "changed_paths", lambda *_args: [])
    observed: list[list[str]] = []

    def fake_run(argv, *, check, text, capture_output):
        command = list(argv)
        observed.append(command)
        return subprocess.CompletedProcess(
            command,
            0,
            stdout="scripts/ci_authority.py\n",
            stderr="",
        )

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    changed = module.gate_changed_paths(ROOT, "a" * 40, "b" * 40)

    assert changed == ["scripts/ci_authority.py"]
    assert observed == [
        [
            "git",
            "-C",
            str(ROOT),
            "diff",
            "--name-only",
            "--diff-filter=ACMRD",
            "a" * 40,
            "b" * 40,
        ]
    ]


def test_ordinary_documentation_change_remains_selective() -> None:
    selected, unknown, scope, reasons = plan_validation(
        ROOT,
        ["references/ci-authority.md"],
        event="pull_request",
    )
    assert unknown == []
    assert scope == "selective"
    assert reasons == []
    assert selected == ["static", "core", "tooling"]


def test_main_validation_is_explicitly_full() -> None:
    selected, unknown, scope, reasons = plan_validation(
        ROOT,
        ["references/ci-authority.md"],
        event="main",
    )
    assert unknown == []
    assert scope == "full"
    assert reasons == ["event:main"]
    assert selected == list(REQUIRED_PROFILES)


def test_unknown_pr_impact_remains_fail_closed_under_scope_planning() -> None:
    selected, unknown, scope, reasons = plan_validation(
        ROOT,
        ["totally-unknown.bin"],
        event="pull_request",
    )
    assert selected == ["static", "core"]
    assert unknown == ["totally-unknown.bin"]
    assert scope == "selective"
    assert reasons == []


@pytest.mark.parametrize(
    "path",
    [
        "src/firecrawl_skill/persisted_types.py",
        "src/firecrawl_skill/research_store/alembic/versions/9999_example.py",
    ],
)
def test_migration_authority_changes_select_every_postgres_backed_profile(
    path: str,
) -> None:
    profiles, _, _ = load_profiles(ROOT)
    selected, unknown, scope, reasons = plan_validation(
        ROOT,
        [path],
        event="pull_request",
    )
    postgres_profiles = {
        name for name, profile in profiles.items() if "postgres" in profile.services
    }
    assert unknown == []
    assert scope == "selective"
    assert reasons == []
    assert postgres_profiles <= set(selected)
    assert postgres_profiles == {
        "storage",
        "acquisition",
        "orchestration",
        "controller",
        "retrieval",
        "assessment",
        "migration",
        "release",
    }


def test_issue375_exact_changed_path_set_cannot_omit_acquisition_or_release() -> None:
    issue375_paths = [
        ".gitignore",
        "ci/impact-map.toml",
        "ci/test-profiles.toml",
        "schemas/research-workflow/coverage-ledger-v1.json",
        "schemas/research-workflow/research-handoff-v1.json",
        "schemas/research-workflow/research-result-v3.json",
        "schemas/research-workflow/research-spec-v1.json",
        "schemas/research-workflow/smart-objective-intent-v2.json",
        "schemas/research-workflow/workflow-directive-v2.json",
        "src/firecrawl_skill/model_gateway.py",
        "src/firecrawl_skill/research_domain/codec.py",
        "src/firecrawl_skill/research_domain/research.py",
        "src/firecrawl_skill/research_domain/validation.py",
        "src/firecrawl_skill/research_store/alembic/versions/0046_exact_source_coverage_item.py",
        "src/firecrawl_skill/research_store/assessment/binding.py",
        "src/firecrawl_skill/research_store/assessment/coverage.py",
        "src/firecrawl_skill/research_store/assessment/evidence.py",
        "src/firecrawl_skill/research_store/authorized_semantic.py",
        "src/firecrawl_skill/research_store/coverage_gap_authority.py",
        "src/firecrawl_skill/research_store/coverage_seed_service.py",
        "src/firecrawl_skill/research_store/coverage_target_authority.py",
        "src/firecrawl_skill/research_store/evidence_preparation_service.py",
        "src/firecrawl_skill/research_store/exact_source_authority.py",
        "src/firecrawl_skill/research_store/operator_action_service.py",
        "src/firecrawl_skill/research_store/orchestration/ports.py",
        "src/firecrawl_skill/research_store/orchestration/resume.py",
        "src/firecrawl_skill/research_store/orchestrator.py",
        "src/firecrawl_skill/research_store/planned_acquisition.py",
        "src/firecrawl_skill/research_store/postgres_corpus.py",
        "src/firecrawl_skill/research_store/query_policy.py",
        "src/firecrawl_skill/research_store/research_controller.py",
        "src/firecrawl_skill/research_store/research_controller_contract.py",
        "src/firecrawl_skill/research_store/resume_state_repository.py",
        "src/firecrawl_skill/research_store/run_service.py",
        "src/firecrawl_skill/research_store/semantic_service.py",
        "src/firecrawl_skill/research_store/smart_objective_intent.py",
        "src/firecrawl_skill/research_store/smart_result.py",
        "src/firecrawl_skill/research_store/smart_search_application.py",
        "tests/contract/test_package_boundary.py",
        "tests/integration/test_asset_promotion_migration_compat.py",
        "tests/integration/test_issue313_operator_actions.py",
        "tests/integration/test_issue_215_migration_contract.py",
        "tests/integration/test_research_store_integration.py",
        "tests/unit/test_issue307_smart_objective_intent.py",
        "tests/unit/test_issue307_typed_resume_dispatch.py",
        "tests/unit/test_issue310_research_controller.py",
        "tests/unit/test_issue311_acquisition_review_remediation.py",
        "tests/unit/test_issue313_operator_action_authority.py",
        "tests/unit/test_issue339_planned_budget_authority.py",
        "tests/unit/test_issue340_deterministic_policy_prompt.py",
        "tests/unit/test_issue375_exact_source_authority.py",
        "tests/unit/test_orchestrator.py",
        "tests/unit/test_research_store.py",
    ]
    assert len(issue375_paths) == 53
    selected, unknown, scope, reasons = plan_validation(
        ROOT,
        issue375_paths,
        event="pull_request",
    )
    assert unknown == []
    assert scope == "full"
    assert selected == list(REQUIRED_PROFILES)
    assert "acquisition" in selected
    assert "release" in selected
    assert validation_escalation_reasons(issue375_paths) == reasons


def test_disposable_valkey_uses_an_isolated_ephemeral_loopback_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[list[str]] = []

    def fake_run(argv, *, cwd, env=None, check=True):
        command = list(argv)
        commands.append(command)
        stdout = ""
        if command[:2] == ["docker", "port"]:
            stdout = "127.0.0.1:49152\n"
        elif command[:2] == ["docker", "exec"]:
            stdout = "PONG\n"
        return subprocess.CompletedProcess(command, 0, stdout=stdout)

    monkeypatch.setattr(_run_ci_profile, "run", fake_run)
    profile = Profile("storage", "pytest", ("valkey",), (), ())

    env, cleanup = start_services(ROOT, "isolated-profile", profile)

    docker_run = next(
        command for command in commands if command[:2] == ["docker", "run"]
    )
    assert "--rm" in docker_run
    assert "127.0.0.1::6379" in docker_run
    assert "127.0.0.1:56379:6379" not in docker_run
    assert env["VALKEY_URL"] == "redis://127.0.0.1:49152/0"
    assert cleanup == [["docker", "rm", "-f", "isolated-profile_valkey"]]


def test_disposable_valkey_rejects_non_loopback_port_authority() -> None:
    assert parse_loopback_port("127.0.0.1:49152\n") == 49152
    with pytest.raises(AuthorityError, match="published-port output is malformed"):
        parse_loopback_port("0.0.0.0:49152\n")


def test_profile_runtime_does_not_inherit_live_services_or_credentials() -> None:
    runtime = isolated_runtime_env(
        {
            "PATH": "/canonical/toolchain",
            "DATABASE_URL": "postgresql://production.invalid/research",
            "QDRANT_URL": "https://production-qdrant.invalid",
            "VALKEY_URL": "redis://production-valkey.invalid/0",
            "OPENAI_API_KEY": "secret",
            "GOOGLE_API_KEY": "secret",
            "GENERATIVE_URL": "https://production-generative.invalid/v1",
            "GENERATIVE_MODEL": "production-generative-model",
            "FIRECRAWL_GENERATIVE_URL": "https://legacy-generative.invalid/v1",
            "FIRECRAWL_LLM_LOCAL_BASE_URL": "https://local-llm.invalid/v1",
            "FIRECRAWL_LLM_LOCAL_MODEL": "host-model",
            "EMBEDDING_URL": "https://production-embedding.invalid/v1/embeddings",
            "EMBEDDING_MODEL": "production-model",
            "EMBEDDING_REVISION": "production-revision",
            "EMBEDDING_DIMENSION": "1024",
        }
    )

    assert runtime["PATH"] == "/canonical/toolchain"
    assert runtime["EMBEDDING_MODEL"] == "ci-deterministic"
    assert runtime["EMBEDDING_REVISION"] == "test"
    assert runtime["EMBEDDING_DIMENSION"] == "4"
    assert runtime["GENERATIVE_MODEL"] == "ci-deterministic"
    assert runtime["FIRECRAWL_LLM_LOCAL_BASE_URL"] == "http://127.0.0.1:1/v1"
    assert runtime["FIRECRAWL_LLM_LOCAL_MODEL"] == "ci-deterministic"
    assert runtime["FIRECRAWL_RELEASE_DETERMINISTIC_FIXTURES"] == "1"
    for key in _run_ci_profile.NONCREDENTIALED_ENV_KEYS:
        if key in {"FIRECRAWL_LLM_LOCAL_BASE_URL", "FIRECRAWL_LLM_LOCAL_MODEL"}:
            continue
        assert key not in runtime


def test_deterministic_profile_preserves_credentialed_llm_skip_authority() -> None:
    runtime = isolated_runtime_env(
        {
            "OPENAI_API_KEY": "secret",
            "FIRECRAWL_LLM_LOCAL_BASE_URL": "https://local-llm.invalid/v1",
        }
    )
    assert runtime["FIRECRAWL_RELEASE_DETERMINISTIC_FIXTURES"] == "1"
    assert runtime["FIRECRAWL_LLM_LOCAL_BASE_URL"] == "http://127.0.0.1:1/v1"

    allowlist = json.loads(
        (ROOT / "references" / "pytest-skip-allowlist.json").read_text(encoding="utf-8")
    )
    rule = next(
        entry
        for entry in allowlist["entries"]
        if entry["node_id"]
        == "tests/unit/test_claim_binding_service.py::test_evaluate_claims_integration"
    )
    assert rule == {
        "node_id": "tests/unit/test_claim_binding_service.py::test_evaluate_claims_integration",
        "reason_contains": "requires LLM endpoint",
        "classification": "credentialed-llm-integration",
        "replacement_gate": "Real release campaign",
    }

    claim_binding_tests = (
        ROOT / "tests" / "unit" / "test_claim_binding_service.py"
    ).read_text(encoding="utf-8")
    assert "_credentialed_llm_integration_available" in claim_binding_tests
    assert "FIRECRAWL_RELEASE_DETERMINISTIC_FIXTURES" in claim_binding_tests
    assert 'reason="requires LLM endpoint"' in claim_binding_tests


def test_representative_impact_plans_preserve_architecture_dependencies() -> None:
    cases = {
        "src/firecrawl_skill/research_store/acquisition/service.py": [
            "static",
            "core",
            "storage",
            "acquisition",
            "orchestration",
            "controller",
        ],
        "src/firecrawl_skill/research_store/orchestration/executor.py": [
            "static",
            "core",
            "storage",
            "orchestration",
            "controller",
        ],
        "src/firecrawl_skill/research_store/orchestrator.py": [
            "static",
            "core",
            "storage",
            "orchestration",
            "controller",
            "release",
        ],
        "src/firecrawl_skill/research_store/research_controller.py": [
            "static",
            "core",
            "storage",
            "orchestration",
            "controller",
        ],
        "src/firecrawl_skill/research_store/retrieval/service.py": [
            "static",
            "core",
            "storage",
            "orchestration",
            "retrieval",
        ],
        "src/firecrawl_skill/research_store/alembic/versions/0045_operator_actions.py": [
            "static",
            "core",
            "storage",
            "acquisition",
            "orchestration",
            "controller",
            "retrieval",
            "assessment",
            "migration",
            "release",
        ],
        "scripts/fresearch": ["static", "core", "tooling", "controller"],
        "fingerprint-config.json": ["static", "core", "release"],
        "tests/fixtures/research_domain/valid.json": [
            "static",
            "core",
            "storage",
            "assessment",
        ],
    }
    for path, expected in cases.items():
        selected, unknown = plan_changed_paths(ROOT, [path])
        assert unknown == [], path
        assert selected == expected, path


def test_ci_profiles_validate_the_installed_canonical_package() -> None:
    workflow = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
    targeted = (WORKFLOWS / "targeted-review.yml").read_text(encoding="utf-8")
    install = "python -m pip install --no-deps -e ."
    assert workflow.count(install) == 3
    assert targeted.count(install) == 1
    assert workflow.index("Install canonical CI toolchain") < workflow.index(
        "Install canonical package"
    )
    assert targeted.index("Install canonical CI toolchain") < targeted.index(
        "Install canonical package"
    )


def test_static_scope_is_full_repository_plus_extensionless_entrypoint() -> None:
    runner = (SCRIPTS / "run_ci_profile.py").read_text(encoding="utf-8")
    assert '"E402,E731"' in runner
    assert 'verify_ruff_debt(repo, E402_DEBT_PATH, "E402")' in runner
    assert 'verify_ruff_debt(repo, E731_DEBT_PATH, "E731")' in runner
    assert 'run(["ruff", "format", "--check", "--diff", "."], cwd=repo)' in runner
    assert 'EXTENSIONLESS_STATIC_TARGETS = ("scripts/fsearch_smart",)' in runner
    assert 'run(["pyrefly", "check", "--output-format=full-text"], cwd=repo)' in runner
    assert '"--diff-filter=ACMR"' not in runner
    assert 'raise AuthorityError("static profile requires --base-sha")' in runner

    ci_workflow = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
    targeted = (WORKFLOWS / "targeted-review.yml").read_text(encoding="utf-8")
    assert '--base-sha "$BASE_SHA"' in ci_workflow
    assert '--base-sha "$BASE_SHA"' in targeted


@pytest.mark.parametrize("diagnostic_code", ["E402", "E731"])
def test_ruff_debt_contract_fails_closed_on_any_inventory_drift(
    diagnostic_code: str,
) -> None:
    stable = {"tests/example.py": 2, "scripts/example.py": 1}
    validate_ruff_debt(diagnostic_code, stable, stable)
    with pytest.raises(AuthorityError, match=rf"Ruff {diagnostic_code} debt drift"):
        validate_ruff_debt(diagnostic_code, stable, {**stable, "tests/new.py": 1})
    with pytest.raises(AuthorityError, match=rf"Ruff {diagnostic_code} debt drift"):
        validate_ruff_debt(diagnostic_code, stable, {"tests/example.py": 2})
    with pytest.raises(AuthorityError, match=rf"Ruff {diagnostic_code} debt drift"):
        validate_ruff_debt(diagnostic_code, stable, {**stable, "tests/example.py": 3})


@pytest.mark.parametrize(
    ("filename", "diagnostic_code"),
    [("ruff-e402-debt.toml", "E402"), ("ruff-e731-debt.toml", "E731")],
)
def test_ruff_debt_contracts_are_exact_not_glob_based(
    filename: str, diagnostic_code: str
) -> None:
    debt = tomllib.loads((CI / filename).read_text(encoding="utf-8"))
    assert debt["schema_version"] == 1
    assert debt["diagnostic_code"] == diagnostic_code
    assert isinstance(debt["counts"], dict)
    assert all(
        path.endswith(".py") and "*" not in path and "?" not in path
        for path in debt["counts"]
    )


def test_e731_debt_is_only_the_main_owned_host_regression_exception() -> None:
    debt = tomllib.loads((CI / "ruff-e731-debt.toml").read_text(encoding="utf-8"))
    assert debt["counts"] == {"tests/integration/test_acquisition_authority.py": 1}


def test_active_workflow_inventory_is_consolidated_and_python313_only() -> None:
    retained = {
        "ci.yml",
        "pyrefly-baseline.yml",
        "release-campaign.yml",
        "targeted-review.yml",
    }
    active = {path.name for path in WORKFLOWS.glob("*.yml")}
    state = _transition_state()
    if state == "pending-exact-head-proof":
        baseline = tomllib.loads(
            (CI / "pre-refactor-baseline.toml").read_text(encoding="utf-8")
        )
        historical = {Path(path).name for path in baseline["workflow_paths"]}
        assert active == historical | {"targeted-review.yml"}
    else:
        assert active == retained

    for workflow_name in retained:
        text = (WORKFLOWS / workflow_name).read_text(encoding="utf-8")
        assert "3.11" not in text
        assert "3.12" not in text
        assert "mypy" not in text.lower()


def test_operations_runbook_release_evidence_is_python313_only() -> None:
    runbook = (ROOT / "references" / "operations-runbook.md").read_text(
        encoding="utf-8"
    )
    release_section = runbook.split("## 13. Release evidence", 1)[1].split(
        "## 14. Destructive commands", 1
    )[0]
    assert "Python 3.13" in release_section
    assert "3.11" not in release_section
    assert "3.12" not in release_section


def test_ci_emits_static_and_merge_gate_after_policy_cutover() -> None:
    workflow = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
    assert "\n  pyrefly:\n    name: Pyrefly\n" in workflow
    assert "\n  merge-gate:\n    name: Merge gate\n" in workflow
    assert "scripts/ci_plan.py" in workflow
    assert "scripts/run_ci_profile.py" in workflow
    assert "requirements-ci.txt" in workflow
    assert "actions: read" in workflow
    assert "Capture profile job execution evidence" in workflow
    assert "/attempts/$GITHUB_RUN_ATTEMPT/jobs?per_page=100" in workflow
    assert "--profile-jobs-json ci-profile-jobs.json" in workflow
    transition = tomllib.loads(
        (CI / "merge-policy-transition.toml").read_text(encoding="utf-8")
    )
    assert transition["old_required_check"] == "Pyrefly"
    assert transition["new_required_check"] == "Merge gate"
    assert transition["transition_state"] == "complete"


def test_merge_gate_distinguishes_unselected_from_failed_profiles() -> None:
    module = _load_merge_gate_module()
    unselected = module.evaluate_gate(
        plan="success",
        static="success",
        core="success",
        profiles="success",
        selected_count=0,
        matrix_profiles=["__none__"],
        execution_outcomes={"__none__": "unselected"},
    )
    assert unselected["result"] == "PASS"
    assert unselected["profile_state"] == "unselected"

    failed = module.evaluate_gate(
        plan="success",
        static="success",
        core="success",
        profiles="failure",
        selected_count=1,
    )
    assert failed["result"] == "FAIL"
    assert "profiles" in failed["failures"]

    incomplete_full = module.evaluate_gate(
        plan="success",
        static="success",
        core="success",
        profiles="success",
        selected_count=len(REQUIRED_PROFILES) - 3,
        validation_scope="full",
        selected_profiles=list(REQUIRED_PROFILES[:-1]),
        matrix_profiles=list(REQUIRED_PROFILES[2:-1]),
        execution_outcomes={name: "success" for name in REQUIRED_PROFILES[2:-1]},
        required_validation_scope="full",
        required_profiles=list(REQUIRED_PROFILES),
    )
    assert incomplete_full["result"] == "FAIL"
    assert "full_profile_completeness" in incomplete_full["failures"]
    assert "profile_membership" in incomplete_full["failures"]
    assert "matrix_profile_membership" in incomplete_full["failures"]
    assert "execution_profile_membership" in incomplete_full["failures"]

    complete_execution = {name: "success" for name in REQUIRED_PROFILES[2:]}
    complete_full = module.evaluate_gate(
        plan="success",
        static="success",
        core="success",
        profiles="success",
        selected_count=len(REQUIRED_PROFILES) - 2,
        validation_scope="full",
        selected_profiles=list(REQUIRED_PROFILES),
        matrix_profiles=list(REQUIRED_PROFILES[2:]),
        execution_outcomes=complete_execution,
        required_validation_scope="full",
        required_profiles=list(REQUIRED_PROFILES),
    )
    assert complete_full["result"] == "PASS"

    missing_execution = module.evaluate_gate(
        plan="success",
        static="success",
        core="success",
        profiles="success",
        selected_count=len(REQUIRED_PROFILES) - 2,
        validation_scope="full",
        selected_profiles=list(REQUIRED_PROFILES),
        matrix_profiles=list(REQUIRED_PROFILES[2:]),
        execution_outcomes={
            name: "success" for name in REQUIRED_PROFILES[2:] if name != "release"
        },
        required_validation_scope="full",
        required_profiles=list(REQUIRED_PROFILES),
    )
    assert missing_execution["result"] == "FAIL"
    assert "execution_profile_membership" in missing_execution["failures"]


def test_profile_job_evidence_binds_exact_head_run_and_step(tmp_path: Path) -> None:
    module = _load_merge_gate_module()
    head_sha = "a" * 40
    job = {
        "name": "Profile — release",
        "head_sha": head_sha,
        "run_id": 123,
        "run_attempt": 2,
        "conclusion": "success",
        "steps": [{"name": "Run selected profile", "conclusion": "success"}],
    }
    evidence = {"total_count": 1, "jobs": [job]}
    path = tmp_path / "ci-profile-jobs.json"
    path.write_text(json.dumps(evidence), encoding="utf-8")

    assert module.load_execution_jobs(
        path,
        head_sha=head_sha,
        run_id=123,
        run_attempt=2,
    ) == {"release": "success"}

    job["head_sha"] = "b" * 40
    path.write_text(json.dumps(evidence), encoding="utf-8")
    with pytest.raises(AuthorityError, match="head mismatch"):
        module.load_execution_jobs(
            path,
            head_sha=head_sha,
            run_id=123,
            run_attempt=2,
        )

    job["head_sha"] = head_sha
    job["run_id"] = 124
    path.write_text(json.dumps(evidence), encoding="utf-8")
    with pytest.raises(AuthorityError, match="run identity mismatch"):
        module.load_execution_jobs(
            path,
            head_sha=head_sha,
            run_id=123,
            run_attempt=2,
        )

    job["run_id"] = 123
    evidence["total_count"] = 2
    path.write_text(json.dumps(evidence), encoding="utf-8")
    with pytest.raises(AuthorityError, match="incomplete"):
        module.load_execution_jobs(
            path,
            head_sha=head_sha,
            run_id=123,
            run_attempt=2,
        )


def test_control_plane_transition_docs_require_base_trusted_full_verify() -> None:
    contract = (ROOT / "references/local-agent-validation.md").read_text(
        encoding="utf-8"
    )
    section = contract.split("## CI control-plane transition Verify", 1)[1].split(
        "## Static authority", 1
    )[0]
    assert "fresh, clean" in section
    assert "`origin/main` control checkout" in section
    assert "candidate `ci_plan.py`, `ci_merge_gate.py`, or `ci.yml`" in section
    assert "all twelve profiles" in section
    assert "BLOCKED" in section
    assert "post-merge non-self-bootstrap" in section


def test_targeted_review_is_generic_manual_exact_head_only() -> None:
    workflow = (WORKFLOWS / "targeted-review.yml").read_text(encoding="utf-8")
    assert "workflow_dispatch:" in workflow
    assert "pull_request:" not in workflow
    assert "candidate-sha:" in workflow
    assert "base-sha:" in workflow
    assert "profile:" in workflow
    assert '[[ "$CANDIDATE_SHA" =~ ^[0-9a-f]{40}$ ]]' in workflow
    assert 'test "$(git rev-parse HEAD)" = "$CANDIDATE_SHA"' in workflow
    assert '--output "$RUNNER_TEMP/targeted-plan.json"' in workflow
    assert "--output targeted-plan.json" not in workflow
    assert "${{ runner.temp }}/targeted-plan.json" in workflow


def test_release_campaign_remains_manual_exact_main_and_credentialed() -> None:
    workflow = (WORKFLOWS / "release-campaign.yml").read_text(encoding="utf-8")
    assert "workflow_dispatch:" in workflow
    assert "pull_request:" not in workflow
    assert 'test "$DISPATCH_REF" = "refs/heads/main"' in workflow
    assert 'test "$WORKFLOW_SHA" = "$CANDIDATE_SHA"' in workflow
    assert "secrets.DATABASE_URL" in workflow
    assert "audit-gates:" not in workflow
    assert "requirements-ci.txt" not in workflow


def test_local_assessment_control_uses_python313_and_central_tool_manifest() -> None:
    runner = (SCRIPTS / "local_agent_assessment.py").read_text(encoding="utf-8")
    profile = (ROOT / "references/local-agent-assessment-profiles.toml").read_text(
        encoding="utf-8"
    )
    assert 'ALLOWED_PYTHONS = {"3.13"}' in runner
    assert '"toolchain_manifest": self.control_root / "requirements-ci.txt"' in runner
    assert (
        '"pytest_skip_allowlist": self.control_root / PYTEST_SKIP_ALLOWLIST_PATH'
        in runner
    )
    assert (
        '"pytest_skip_verifier": self.control_root / PYTEST_SKIP_VERIFIER_PATH'
        in runner
    )
    assert "requirements-local-agent-assessment-py" not in runner
    assert 'python_versions = ["3.13"]' in profile
    assert 'python_versions = ["3.12", "3.13"]' not in profile


def _git_head() -> str:
    import subprocess

    return subprocess.check_output(
        ["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True
    ).strip()
