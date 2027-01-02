from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "disposable-test-services"


def run_helper(
    *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(SCRIPT), *args],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )


def test_env_emits_exact_reset_contract() -> None:
    result = run_helper("--namespace", "fc263", "env")

    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert result.stdout.splitlines() == [
        "export RESEARCH_STORE_TEST_DATABASE_URL='postgresql://postgres:postgres@127.0.0.1:55436/fc263_test'",
        "export RESEARCH_STORE_TEST_ALLOW_RESET='fc263_test'",
        "export QDRANT_URL='http://127.0.0.1:55437'",
        "export RESEARCH_STORE_TEST_QDRANT_URL='http://127.0.0.1:55437'",
        "export RESEARCH_STORE_TEST_QDRANT_ALLOW_RESET='http://127.0.0.1:55437'",
    ]


def test_env_json_is_machine_readable_and_matches_shell_contract() -> None:
    result = run_helper("--format", "json", "--namespace", "fc263", "env")

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["schema_version"] == "firecrawl-disposable-services-v1"
    assert payload["namespace"] == "fc263"
    assert payload["host"] == "127.0.0.1"
    assert payload["images"] == {
        "postgres": "postgres:16-alpine@sha256:cf78e76683b9ca8c5733cbbdce6c9262b45b6767934dd0a95e671f9a0fc20685",
        "qdrant": "qdrant/qdrant:v1.18.3-unprivileged@sha256:affb67e1d6f2f93d7d20b90d238a7d4b974d36351c162e73bda794e4b2e03483",
    }
    assert payload["postgres"] == {
        "container": "fc263_pg",
        "port": 55436,
        "database": "fc263_test",
    }
    assert payload["qdrant"] == {
        "container": "fc263_qdrant",
        "port": 55437,
        "ready_url": "http://127.0.0.1:55437/readyz",
    }
    assert set(payload["environment"]) == {
        "RESEARCH_STORE_TEST_DATABASE_URL",
        "RESEARCH_STORE_TEST_ALLOW_RESET",
        "QDRANT_URL",
        "RESEARCH_STORE_TEST_QDRANT_URL",
        "RESEARCH_STORE_TEST_QDRANT_ALLOW_RESET",
    }


def test_unknown_environment_format_fails_closed() -> None:
    result = run_helper("--format", "yaml", "env")

    assert result.returncode != 0
    assert "format must be shell or json" in result.stderr


def test_namespace_normalization_preserves_standalone_test_segment() -> None:
    result = run_helper("--namespace", "issue-263", "env")

    assert result.returncode == 0, result.stderr
    assert "/issue_263_test'" in result.stdout
    assert "RESEARCH_STORE_TEST_ALLOW_RESET='issue_263_test'" in result.stdout


@pytest.mark.parametrize(
    "namespace", ["", "../oops", "UpperCase", "has.dot", "with space"]
)
def test_invalid_namespace_fails_closed(namespace: str) -> None:
    result = run_helper("--namespace", namespace, "env")

    assert result.returncode != 0
    assert "namespace must match" in result.stderr


@pytest.mark.parametrize(
    ("option", "port"),
    [
        ("--pg-port", "55432"),
        ("--pg-port", "6333"),
        ("--qdrant-port", "55432"),
        ("--qdrant-port", "6333"),
    ],
)
def test_known_persistent_ports_are_rejected(option: str, port: str) -> None:
    result = run_helper(option, port, "env")

    assert result.returncode != 0
    assert "reserved for a persistent local service" in result.stderr


def test_services_cannot_share_a_host_port() -> None:
    result = run_helper("--pg-port", "55446", "--qdrant-port", "55446", "env")

    assert result.returncode != 0
    assert "host ports must differ" in result.stderr


def make_fake_tools(
    tmp_path: Path, *, existing: bool = False, owned: bool = True
) -> tuple[dict[str, str], Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "docker.log"
    curl_log_path = tmp_path / "curl.log"

    docker = bin_dir / "docker"
    docker.write_text(
        "#!/usr/bin/env bash\n"
        'printf \'%s\\n\' "$*" >> "$FAKE_DOCKER_LOG"\n'
        "if [[ ${1:-} == inspect ]]; then\n"
        "  if [[ -z ${FAKE_DOCKER_EXISTS:-} ]]; then exit 1; fi\n"
        '  if [[ "$*" == *disposable-test* ]]; then\n'
        "    [[ ${FAKE_DOCKER_OWNED:-0} == 1 ]] && printf 'true\\n' || printf 'false\\n'\n"
        '  elif [[ "$*" == *test-namespace* ]]; then\n'
        "    printf '%s\\n' \"${FAKE_DOCKER_NAMESPACE:-}\"\n"
        "  fi\n"
        "  exit 0\n"
        "fi\n"
        "if [[ ${1:-} == start ]]; then\n"
        "  target=${2:-}\n"
        "  if [[ ${FAKE_DOCKER_START_FAIL:-} == postgres && $target == *_pg ]]; then exit 1; fi\n"
        "  if [[ ${FAKE_DOCKER_START_FAIL:-} == qdrant && $target == *_qdrant ]]; then exit 1; fi\n"
        "fi\n"
        "exit 0\n"
    )
    docker.chmod(0o755)

    curl = bin_dir / "curl"
    curl.write_text(
        "#!/usr/bin/env bash\n"
        'printf \'%s\\n\' "$*" >> "$FAKE_CURL_LOG"\n'
        "if [[ ${FAKE_CURL_FAIL:-0} == 1 ]]; then exit 1; fi\n"
        "exit 0\n"
    )
    curl.chmod(0o755)

    sleep = bin_dir / "sleep"
    sleep.write_text("#!/usr/bin/env bash\nexit 0\n")
    sleep.chmod(0o755)

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["FAKE_DOCKER_LOG"] = str(log_path)
    env["FAKE_CURL_LOG"] = str(curl_log_path)
    if existing:
        env["FAKE_DOCKER_EXISTS"] = "1"
        env["FAKE_DOCKER_OWNED"] = "1" if owned else "0"
        env["FAKE_DOCKER_NAMESPACE"] = "fc263"
    return env, log_path


def test_up_uses_loopback_pinned_images_and_ownership_labels(tmp_path: Path) -> None:
    env, log_path = make_fake_tools(tmp_path)

    result = run_helper("--namespace", "fc263", "up", env=env)

    assert result.returncode == 0, result.stderr
    log = log_path.read_text()
    assert "postgres:16-alpine" in log
    assert "qdrant/qdrant:v1.18.3-unprivileged" in log
    assert "127.0.0.1:55436:5432" in log
    assert "127.0.0.1:55437:6333" in log
    assert "io.firecrawl-skill.disposable-test=true" in log
    assert "io.firecrawl-skill.test-namespace=fc263" in log
    assert 'CREATE DATABASE "fc263_test";' in log
    assert "create --name fc263_pg" in log
    assert "-c fsync=off -c synchronous_commit=off -c full_page_writes=off" in log
    assert "start fc263_pg" in log
    assert "create --name fc263_qdrant" in log
    assert "start fc263_qdrant" in log


def test_qdrant_waits_for_readiness_endpoint(tmp_path: Path) -> None:
    env, _ = make_fake_tools(tmp_path)

    result = run_helper("--namespace", "fc263", "up", env=env)

    assert result.returncode == 0, result.stderr
    curl_log = (tmp_path / "curl.log").read_text().splitlines()
    assert curl_log == [
        "--fail --silent --show-error --max-time 2 http://127.0.0.1:55437/readyz"
    ]


def test_down_refuses_same_named_non_owned_container(tmp_path: Path) -> None:
    env, log_path = make_fake_tools(tmp_path, existing=True, owned=False)

    result = run_helper("--namespace", "fc263", "down", env=env)

    assert result.returncode != 0
    assert "refusing to modify existing non-owned container" in result.stderr
    assert "rm -f" not in log_path.read_text()


def test_reset_qdrant_removes_owned_container_before_recreate(tmp_path: Path) -> None:
    env, log_path = make_fake_tools(tmp_path, existing=True, owned=True)

    result = run_helper("--namespace", "fc263", "reset-qdrant", env=env)

    assert result.returncode == 0, result.stderr
    log = log_path.read_text().splitlines()
    rm_index = next(i for i, line in enumerate(log) if line == "rm -f -v fc263_qdrant")
    create_index = next(
        i for i, line in enumerate(log) if line.startswith("create --name fc263_qdrant")
    )
    assert rm_index < create_index


@pytest.mark.parametrize(
    ("service", "container"),
    [("postgres", "fc263_pg"), ("qdrant", "fc263_qdrant")],
)
def test_up_cleans_created_container_when_docker_start_fails(
    tmp_path: Path, service: str, container: str
) -> None:
    env, log_path = make_fake_tools(tmp_path)
    env["FAKE_DOCKER_START_FAIL"] = service

    result = run_helper("--namespace", "fc263", "up", env=env)

    assert result.returncode != 0
    log = log_path.read_text().splitlines()
    assert any(line.startswith(f"create --name {container}") for line in log)
    assert f"start {container}" in log
    assert f"rm -f -v {container}" in log
    if service == "qdrant":
        assert "rm -f -v fc263_pg" in log


def test_reset_qdrant_cleans_replacement_when_docker_start_fails(
    tmp_path: Path,
) -> None:
    env, log_path = make_fake_tools(tmp_path, existing=True, owned=True)
    env["FAKE_DOCKER_START_FAIL"] = "qdrant"

    result = run_helper("--namespace", "fc263", "reset-qdrant", env=env)

    assert result.returncode != 0
    log = log_path.read_text().splitlines()
    assert log.count("rm -f -v fc263_qdrant") == 2
    assert any(line.startswith("create --name fc263_qdrant") for line in log)
    assert "start fc263_qdrant" in log


def test_up_cleans_partial_pair_when_qdrant_readiness_fails(tmp_path: Path) -> None:
    env, log_path = make_fake_tools(tmp_path)
    env["FAKE_CURL_FAIL"] = "1"

    result = run_helper("--namespace", "fc263", "up", env=env)

    assert result.returncode != 0
    log = log_path.read_text()
    assert "rm -f -v fc263_qdrant" in log
    assert "rm -f -v fc263_pg" in log


def test_down_removes_owned_containers_with_anonymous_volumes(tmp_path: Path) -> None:
    env, log_path = make_fake_tools(tmp_path, existing=True, owned=True)

    result = run_helper("--namespace", "fc263", "down", env=env)

    assert result.returncode == 0, result.stderr
    removals = [
        line for line in log_path.read_text().splitlines() if line.startswith("rm ")
    ]
    assert removals == ["rm -f -v fc263_qdrant", "rm -f -v fc263_pg"]


def test_down_refuses_namespace_mismatch_without_removing_volumes(
    tmp_path: Path,
) -> None:
    env, log_path = make_fake_tools(tmp_path, existing=True, owned=True)
    env["FAKE_DOCKER_NAMESPACE"] = "another_namespace"

    result = run_helper("--namespace", "fc263", "down", env=env)

    assert result.returncode != 0
    assert not any(line.startswith("rm ") for line in log_path.read_text().splitlines())
