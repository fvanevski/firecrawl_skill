from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent
SCRIPTS = _ROOT / "scripts"
SRC = _ROOT / "src"
TESTS_SUPPORT = _ROOT / "tests" / "support"
# The canonical firecrawl_skill package lives under src/; scripts holds CLI
# shims, and tests/support holds test-only helpers.
for _p in (SRC, SCRIPTS, TESTS_SUPPORT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

pytest_plugins = ("qdrant_test_support",)

_spec = importlib.util.spec_from_file_location(
    "_research_store_conftest", TESTS_SUPPORT / "db_conftest.py"
)
if _spec is None or _spec.loader is None:
    raise RuntimeError("unable to load tests/support/db_conftest.py")
_conftest = importlib.util.module_from_spec(_spec)
sys.modules["_research_store_conftest"] = _conftest
_spec.loader.exec_module(_conftest)

_conftest_globals = vars(_conftest)
for _name in (
    "TEST_DSN",
    "ensure_run_exists",
    "ensure_passage_and_snapshot_exist",
    "prepared_database_for_claims",
    "prepared_database_for_evidence_packets",
    "pytest_runtest_setup",
    "_apply_db_schema",
):
    globals()[_name] = _conftest_globals[_name]
