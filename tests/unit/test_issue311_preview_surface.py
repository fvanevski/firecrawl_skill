"""Issue #311 preview/skeleton surface contracts."""

from __future__ import annotations

import importlib.util
from importlib.machinery import SourceFileLoader
from pathlib import Path
from typing import Any

import pytest


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "fsearch_smart"


def _load_script() -> Any:
    loader = SourceFileLoader("issue311_fsearch_smart", str(SCRIPT))
    spec = importlib.util.spec_from_loader("issue311_fsearch_smart", loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_limited_preview_uses_explicit_spec_semantics_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = _load_script()
    observed: dict[str, Any] = {}

    def fake_execv(path: str, argv: list[str]) -> None:
        observed["path"] = path
        observed["argv"] = list(argv)
        raise RuntimeError("exec intercepted")

    monkeypatch.setattr(script.os, "execv", fake_execv)
    with pytest.raises(RuntimeError, match="exec intercepted"):
        script.main(["--retained-only", "bounded objective"])
    target = Path(observed["path"])
    assert target.name == "fresearch"
    assert observed["argv"] == [
        str(target),
        "run",
        "--retained-only",
        "bounded objective",
    ]


def test_cli_dry_run_raw_objective_is_explicitly_non_predictive(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from firecrawl_skill.research_store.research_controller_cli import build_parser

    parser = build_parser()
    for argv in (
        ["run", "--dry-run", "objective"],
        ["run", "--spec-skeleton", "objective"],
        ["run", "--research-run-id", "fr_" + "a" * 32, "objective"],
    ):
        with pytest.raises(SystemExit):
            parser.parse_args(argv)
