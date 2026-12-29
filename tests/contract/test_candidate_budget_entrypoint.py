"""The candidate-budget script refuses to be run directly."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RAW = ROOT / "scripts" / "candidate_budget_cli.py"


def _run_raw(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(RAW), "config", "--json"],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def test_raw_candidate_budget_entrypoint_fails_with_wrapper_guidance() -> None:
    env = os.environ.copy()
    env.pop("FIRECRAWL_CANDIDATE_BUDGET_WRAPPER", None)
    result = _run_raw(env)
    assert result.returncode == 2
    assert "use scripts/candidate-budget" in result.stderr
    assert "research-env provenance" in result.stderr


def test_spoofed_legacy_wrapper_marker_cannot_authorize_raw_entrypoint() -> None:
    env = os.environ.copy()
    env["FIRECRAWL_CANDIDATE_BUDGET_WRAPPER"] = "1"
    result = _run_raw(env)
    assert result.returncode == 2
    assert "use scripts/candidate-budget" in result.stderr
