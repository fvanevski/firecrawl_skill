from __future__ import annotations

import importlib.util
import os
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
TEST_DSN = os.environ.get("RESEARCH_STORE_TEST_DATABASE_URL") or ""


def load_script(name: str, path: Path):
    loader = SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def smart_module():
    return load_script("rc7_fsearch_smart", SCRIPTS / "fsearch_smart")


def _smart_is_delegate() -> bool:
    return 'with_name("fresearch")' in (SCRIPTS / "fsearch_smart").read_text(
        encoding="utf-8"
    )


def test_smart_dry_run_is_retired_and_has_no_external_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monitored = tmp_path / "tmp"
    monitored.mkdir()
    from firecrawl_skill.research_store.research_controller_cli import build_parser

    source = (SCRIPTS / "fsearch_smart").read_text(encoding="utf-8")
    assert 'with_name("fresearch")' in source
    assert "--dry-run" not in source
    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(["run", "--dry-run", "bounded dry-run"])
    assert exc.value.code == 2
    assert list(monitored.rglob("*")) == []


def test_canonical_plan_is_domain_valid_and_targets_the_spec_question():
    from firecrawl_skill.research_domain import load_model
    from firecrawl_skill.research_domain.models import SearchPlan
    from firecrawl_skill.research_store.budget_policy import conservative_research_spec
    from firecrawl_skill.research_store.smart_search_application import canonical_plan

    spec = conservative_research_spec("canonical planning", "general")
    payload = canonical_plan(
        spec,
        [
            {
                "query": "canonical planning primary sources",
                "facet": "primary",
                "intended_source_class": "primary",
                "expected_organizations": ["Example Standards Body"],
                "expected_contribution": "primary evidence",
            }
        ],
    )
    plan = load_model(payload)
    assert isinstance(plan, SearchPlan)
    assert plan.research_spec_id == spec.research_spec_id
    assert plan.queries[0].target_question_ids == (spec.questions[0].question_id,)


@pytest.mark.skipif(not TEST_DSN, reason="requires disposable PostgreSQL DSN")
def test_smart_dry_run_does_not_mutate_disposable_postgresql(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    import psycopg

    monitored = tmp_path / "tmp"
    monitored.mkdir()
    monkeypatch.setenv("TMPDIR", str(monitored))

    def counts():
        with psycopg.connect(TEST_DSN) as connection, connection.cursor() as cursor:
            cursor.execute(
                """SELECT
                     (SELECT count(*) FROM research_runs),
                     (SELECT count(*) FROM research_specs),
                     (SELECT count(*) FROM research_budget_snapshots),
                     (SELECT count(*) FROM search_plans),
                     (SELECT count(*) FROM semantic_calls)"""
            )
            return cursor.fetchone()

    before = counts()
    if _smart_is_delegate():
        from firecrawl_skill.research_store.research_controller_cli import build_parser

        with pytest.raises(SystemExit):
            build_parser().parse_args(["run", "--dry-run", "database purity"])
    else:
        assert smart_module().main(["database purity", "--dry-run"]) == 0
    assert counts() == before
    assert list(monitored.rglob("*")) == []
