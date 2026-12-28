from __future__ import annotations

from pathlib import Path

from firecrawl_skill.research_store.fsearch_service import build_parser
from tests.integration.test_acquisition_authority import (
    _LEGACY_SURFACE_ALLOWLIST,
    _legacy_surface_inventory,
)

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
REPO_ROOT = SCRIPTS.parent


def test_runtime_legacy_surface_allowlist_is_empty():
    assert _LEGACY_SURFACE_ALLOWLIST == {}
    assert _legacy_surface_inventory(REPO_ROOT) == {}


def test_fsearch_parser_does_not_register_removed_replay_flags():
    option_strings = {
        option for action in build_parser()._actions for option in action.option_strings
    }
    assert "--reuse-search" not in option_strings
    assert "--scrape-ranks" not in option_strings


def test_removed_flag_documentation_matches_parser_contract():
    documentation = (REPO_ROOT / "docs" / "authoritative-fsearch.md").read_text(
        encoding="utf-8"
    )
    option_strings = {
        option for action in build_parser()._actions for option in action.option_strings
    }

    assert "--dir" in option_strings
    assert "--reuse-search" not in option_strings
    assert "--scrape-ranks" not in option_strings
    assert "`--dir` remains a hidden compatibility tombstone" in documentation
    assert "`--reuse-search` and `--scrape-ranks` are not registered" in documentation
    assert "standard `unrecognized arguments` diagnostic" in documentation
