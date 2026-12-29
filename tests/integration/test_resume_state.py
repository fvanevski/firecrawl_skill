"""State read back when a run resumes."""

from __future__ import annotations

import ast
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

TEST_DSN = os.environ.get("RESEARCH_STORE_TEST_DATABASE_URL") or ""


def _source_and_imports(path: Path) -> tuple[str, set[str]]:
    """Return source text plus statically declared import module names."""
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    return source, modules


class TestProductionSmartComposition:
    """Canonical production builders must retain bounded semantics."""

    def test_production_builders_are_bounded(self, monkeypatch):
        import firecrawl_skill.research_store.composition as container
        from firecrawl_skill.research_store.bounded_orchestrator import (
            BoundedExtractionStage,
        )
        from firecrawl_skill.research_store.orchestrator import OrchestratorConfig
        from firecrawl_skill.research_store.planned_acquisition import (
            DeterministicPlannedAcquisitionStage,
        )

        run_service = MagicMock()
        run_service.uow_factory = MagicMock()

        acquisition_service = MagicMock()
        strategy_service = MagicMock()
        corpus_service = MagicMock()
        extraction_service = MagicMock()
        evidence_service = MagicMock()

        monkeypatch.setattr(container, "build_run_service", lambda _config: run_service)
        monkeypatch.setattr(
            container, "build_acquisition_service", lambda _config: acquisition_service
        )
        monkeypatch.setattr(
            container, "build_strategy_service", lambda _config: strategy_service
        )
        monkeypatch.setattr(container, "build_service", lambda _config: corpus_service)
        monkeypatch.setattr(
            container, "build_extraction_service", lambda _config: extraction_service
        )
        monkeypatch.setattr(
            container, "build_evidence_service", lambda _config: evidence_service
        )

        config = MagicMock()
        config.require_database.return_value = None

        orchestrator = container.build_production_resumable_orchestrator(
            config, orchestrator_config=OrchestratorConfig()
        )

        assert isinstance(
            orchestrator._acquisition, DeterministicPlannedAcquisitionStage
        )
        assert isinstance(orchestrator._extraction, BoundedExtractionStage)


class TestResumeDependencyDirection:
    """Canonical resume code must not import semantic helpers from its facade."""

    def test_resume_support_has_no_infrastructure_or_facade_dependency(self):
        source, modules = _source_and_imports(
            SCRIPTS_DIR.parent
            / "src"
            / "firecrawl_skill"
            / "research_store"
            / "orchestration"
            / "resume_support.py"
        )
        assert "smart_orchestrator" not in modules
        assert not any(module.startswith("psycopg") for module in modules)
        assert ".cursor(" not in source


@pytest.mark.skipif(
    not TEST_DSN, reason="requires explicit disposable PostgreSQL test DSN"
)
def test_resume_strategy_order_and_packet_revision():
    """Follow-up searches come back oldest first; rejected ones do not."""
    from firecrawl_skill.research_store import postgres as pg
    from firecrawl_skill.research_store.postgres import migrate
    from firecrawl_skill.research_store.resume_state_repository import (
        PostgresResumeStateReader,
    )

    migrate(TEST_DSN)

    run_id = uuid4()
    first_proposal = uuid4()
    rejected_proposal = uuid4()
    second_proposal = uuid4()

    with pg.PostgresUnitOfWork(TEST_DSN, "issue261-review") as uow:
        connection = uow.connection
        assert connection is not None
        with connection.cursor() as cur:
            cur.execute(
                """INSERT INTO research_runs (
                    id, objective, query_plan, skill_version, llm_model,
                    state, execution_mode
                ) VALUES (%s, 'issue-261-review', '{}', '1.0', 'm',
                          'acquiring', 'autonomous_local')""",
                (run_id,),
            )

        spec_id = uow.runs.record_research_spec(
            run_id,
            spec_revision=1,
            schema_name="research_spec",
            schema_version=1,
            payload={"schema_version": "research-spec-test"},
            idempotency_key=f"review:spec:{run_id}",
        )

        def proposal(proposal_id, query_text, key):
            return uow.strategy_revisions.record_proposal(
                run_id,
                proposal_id,
                0,
                1,
                "search",
                [],
                [{"query": query_text, "facet": "adaptive"}],
                [],
                [],
                "review regression",
                {},
                "review regression",
                1.0,
                key,
            )

        def decision(proposal_id, outcome, key):
            return uow.strategy_revisions.record_decision(
                run_id,
                uuid4(),
                proposal_id,
                0,
                1,
                outcome,
                [] if outcome == "accepted" else ["review-rejected"],
                "budget-policy-v1",
                None,
                None,
                None,
                "review-test",
                key,
            )

        proposal(first_proposal, "adaptive-oldest", f"review:p1:{run_id}")
        decision(first_proposal, "accepted", f"review:d1:{run_id}")
        proposal(rejected_proposal, "adaptive-rejected", f"review:p2:{run_id}")
        decision(rejected_proposal, "rejected", f"review:d2:{run_id}")
        proposal(second_proposal, "adaptive-newest", f"review:p3:{run_id}")
        decision(second_proposal, "accepted", f"review:d3:{run_id}")

        uow.evidence_packets.persist_evidence_packet(
            run_id,
            spec_id,
            coverage_revision=1,
            packet_revision=7,
            payload={"schema_version": "review-packet"},
        )
        uow.commit()

    reader = PostgresResumeStateReader(
        lambda: pg.PostgresUnitOfWork(TEST_DSN, "issue261-review")
    )
    authorized = reader.authorized_queries(run_id)
    assert [row["proposal_id"] for row in authorized] == [
        str(first_proposal),
        str(second_proposal),
    ]
    assert [row["proposed_queries"][0]["query"] for row in authorized] == [
        "adaptive-oldest",
        "adaptive-newest",
    ]
    assert reader.packet_revision(run_id) == 7


def test_resume_reader_uses_single_canonical_strategy_projection():
    """The adapter must not reconstruct accepted decisions with an N+1 read loop."""
    from firecrawl_skill.research_store.resume_state_repository import (
        PostgresResumeStateReader,
    )

    expected = [
        {
            "proposal_id": str(uuid4()),
            "decision_type": "search",
            "proposed_queries": [{"query": "q"}],
        }
    ]
    uow = MagicMock()
    uow.__enter__.return_value = uow
    uow.__exit__.return_value = False
    uow.strategy_revisions.list_accepted_search_proposals.return_value = expected

    reader = PostgresResumeStateReader(lambda: uow)
    assert reader.authorized_queries(uuid4()) == expected
    uow.strategy_revisions.list_accepted_search_proposals.assert_called_once()
    uow.strategy_revisions.list_proposals.assert_not_called()
    uow.strategy_revisions.list_decision_ids_for_proposal.assert_not_called()
    uow.strategy_revisions.get_decision.assert_not_called()
