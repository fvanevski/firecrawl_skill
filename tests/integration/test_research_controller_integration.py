"""The research controller on PostgreSQL."""

from __future__ import annotations
import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4
import pytest
from firecrawl_skill.research_store.acquisition.adapters.bounded_firecrawl import (
    BoundedFirecrawlSearchAdapter,
)
from firecrawl_skill.research_store.blob import ContentAddressedBlobStore
from firecrawl_skill.research_store.composition import (
    build_evidence_service,
    build_invocation_service,
    build_production_resumable_orchestrator,
    build_run_service,
    build_semantic_service,
    build_uow_factory,
)
from firecrawl_skill.research_store.config import StoreConfig
from firecrawl_skill.research_store.corpus_service import CorpusService
from firecrawl_skill.research_store.coverage_seed_service import CompleteCoverageService
from firecrawl_skill.research_store.domain import IngestRequest
from firecrawl_skill.research_store.invocation_service import (
    InvocationRecord,
)
from firecrawl_skill.research_store.parsing import get_registry
from firecrawl_skill.research_store.postgres import (
    connect,
    migrate,
    require_disposable_database_reset,
)
from firecrawl_skill.research_store.research_controller import (
    ControllerPolicy,
    ResearchWorkflowController,
)
from firecrawl_skill.research_store.research_controller_contract import (
    DISPOSITION_BLOCKED,
    DISPOSITION_COMPLETED,
    DISPOSITION_FAILED,
    DISPOSITION_PARTIAL,
    WorkflowDirective,
)
import firecrawl_skill.research_store.research_controller_contract as controller_contract
from firecrawl_skill.research_store.research_controller_contract import ControllerConfig


TEST_DSN = os.environ.get("RESEARCH_STORE_TEST_DATABASE_URL") or ""


pytestmark = pytest.mark.skipif(
    not TEST_DSN,
    reason="requires repository-sanctioned disposable PostgreSQL",
)


OBJECTIVE = "issue310 retained postgres controller authority"


@pytest.fixture(scope="module", autouse=True)
def prepared_database() -> None:
    require_disposable_database_reset(
        TEST_DSN,
        os.environ.get("RESEARCH_STORE_TEST_ALLOW_RESET", ""),
    )
    with connect(TEST_DSN) as connection, connection.cursor() as cursor:
        cursor.execute("DROP SCHEMA public CASCADE")
        cursor.execute("CREATE SCHEMA public")
    migrate(TEST_DSN)


@pytest.fixture
def controller(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[ResearchWorkflowController, CorpusService, list[str]]:
    monkeypatch.setenv("FIRECRAWL_RELEASE_DETERMINISTIC_FIXTURES", "1")
    config = replace(
        StoreConfig.from_env(),
        database_url=TEST_DSN,
        blob_root=tmp_path / "blobs",
        embedding_model=f"issue310-{uuid4().hex[:8]}",
        embedding_revision="test",
        embedding_dimension=4,
    )
    run_service = build_run_service(config)
    corpus = CorpusService(
        config,
        build_uow_factory(config),
        ContentAddressedBlobStore(config.blob_root),
        parser_registry=get_registry(),
    )
    coverage = CompleteCoverageService(run_service.uow_factory)
    provider_calls: list[str] = []

    def forbidden_provider_search(
        self: Any,
        query_text: str,
        **_kwargs: Any,
    ) -> Any:
        provider_calls.append(query_text)
        raise AssertionError("retained-first controller invoked Firecrawl provider")

    monkeypatch.setattr(
        BoundedFirecrawlSearchAdapter,
        "search",
        forbidden_provider_search,
    )

    workflow = ResearchWorkflowController(
        config=config,
        run_service=run_service,
        invocation_service=build_invocation_service(config),
        corpus_service=corpus,
        coverage_service=coverage,
        evidence_service=build_evidence_service(config),
        semantic_service=build_semantic_service(config),
        orchestrator_factory=lambda orchestrator_config: (
            build_production_resumable_orchestrator(
                config,
                orchestrator_config=orchestrator_config,
            )
        ),
        controller_config=None,
    )
    return workflow, corpus, provider_calls


def _seed_retained(corpus: CorpusService) -> None:
    corpus.ingest(
        IngestRequest(
            requested_url="https://issue310.example/retained",
            content=(
                b"Issue310 retained postgres controller authority is established "
                b"by this durable retained corpus evidence."
            ),
            title="Issue310 retained controller authority",
        )
    )


def _planning_invocations(
    workflow: ResearchWorkflowController,
    public_run_id: str,
) -> list[InvocationRecord]:
    status = workflow.run_service.status(external_id=public_run_id)
    return workflow.invocation_service.list_invocations(
        status.id,
        operation="fresearch_planning",
    )


def test_an_objective_that_cannot_be_read_fails_without_a_question(
    controller: tuple[ResearchWorkflowController, CorpusService, list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import firecrawl_skill.research_store.research_controller as controller_module

    workflow, _corpus, provider_calls = controller
    provider_calls.clear()
    monkeypatch.setattr(
        controller_module,
        "interpret_smart_objective",
        lambda **_kwargs: SimpleNamespace(
            value=None,
            error=("semantic intent has an unknown kind of date"),
            provenance={"authority": "issue386-postgres-regression"},
            semantic_call_id=uuid4(),
            artifact_ids=(uuid4(),),
        ),
    )

    result = workflow.run(
        f"issue386 unsupported semantic intent {uuid4().hex}",
        execution_mode="deterministic_debug",
    )

    assert result.disposition == DISPOSITION_FAILED
    assert result.action_id is None
    assert provider_calls == []
    status = workflow.run_service.status(external_id=result.run_id)
    assert status.state == "failed"
    with workflow.run_service.uow_factory() as uow:
        assert uow.operator_actions.pending_for_run(status.id) is None


def test_retained_sufficient_completes_with_zero_provider_calls(
    controller: tuple[ResearchWorkflowController, CorpusService, list[str]],
) -> None:
    workflow, corpus, provider_calls = controller
    _seed_retained(corpus)

    result = workflow.run(
        OBJECTIVE,
        execution_mode="deterministic_debug",
    )

    assert result.disposition == DISPOSITION_COMPLETED
    assert result.result_ready is True
    assert result.objective_satisfied is True
    assert result.handoff_ready is True
    assert provider_calls == []

    invocations = _planning_invocations(workflow, result.run_id)
    assert len(invocations) == 1
    assert invocations[0].status == "complete"
    assert (invocations[0].external_invocation_id or "").startswith("fc_")
    assert invocations[0].operation == "fresearch_planning"
    assert invocations[0].output is not None
    assert invocations[0].output.get("schema_version") == "fresearch-planning-result-v1"

    status = workflow.run_service.status(external_id=result.run_id)
    seal = workflow.retained_completion.get_active_seal(status.id)
    assert seal is not None
    assert seal.status == "sealed"
    assert seal.expected_asset_count >= 1
    assert seal.expected_chunk_count >= 1
    assert len(seal.members) == seal.expected_asset_count

    with workflow.run_service.uow_factory() as uow, uow.connection.cursor() as cur:
        cur.execute(
            """SELECT invocation_id,status FROM semantic_calls
               WHERE run_id=%s AND idempotency_key=%s""",
            (status.id, f"smart:objective-intent:{status.id}:r1"),
        )
        semantic_rows = cur.fetchall()
    assert semantic_rows == [(invocations[0].id, "complete")]


def test_retained_only_insufficient_is_partial_with_zero_provider_calls(
    controller: tuple[ResearchWorkflowController, CorpusService, list[str]],
) -> None:
    workflow, _corpus, provider_calls = controller
    provider_calls.clear()

    result = workflow.run(
        f"absent retained evidence {uuid4().hex}",
        retained_only=True,
        execution_mode="deterministic_debug",
    )

    assert result.disposition == DISPOSITION_PARTIAL
    assert result.result_ready is True
    assert result.objective_satisfied is False
    assert provider_calls == []


def test_low_level_run_without_controller_policy_returns_blocked_directive(
    controller: tuple[ResearchWorkflowController, CorpusService, list[str]],
) -> None:
    workflow, _corpus, provider_calls = controller
    provider_calls.clear()
    status = workflow.run_service.create(
        "issue310 low-level run without controller policy",
        f"fr_{uuid4().hex}",
        execution_mode="deterministic_debug",
        actor_type="test",
        actor_identifier="issue310-review-regression",
    )

    directive = workflow.continue_run(status.external_id or "")

    assert isinstance(directive, WorkflowDirective)
    assert directive.disposition == DISPOSITION_BLOCKED
    assert directive.action_kind == "inspect_blocker"
    assert directive.lifecycle_state == "created"
    assert directive.lifecycle_revision == status.lifecycle_revision
    assert directive.result_ready is False
    assert any(
        "no canonical controller policy" in item for item in directive.diagnostics
    )
    assert provider_calls == []


@pytest.mark.parametrize(
    "restart_state",
    ["created", "planning", "corpus_review", "retrieving"],
)
def test_restart_from_early_automatic_transitions_uses_persisted_authority(
    controller: tuple[ResearchWorkflowController, CorpusService, list[str]],
    restart_state: str,
) -> None:
    workflow, corpus, provider_calls = controller
    _seed_retained(corpus)
    provider_calls.clear()

    status = workflow.run_service.create(
        OBJECTIVE,
        f"fr_{uuid4().hex}",
        execution_mode="deterministic_debug",
        actor_type="controller",
        actor_identifier="ResearchWorkflowController",
    )
    policy = ControllerPolicy(
        retained_only=False,
        evaluated_at=workflow.clock(),
    )
    workflow._record_policy(status, policy)
    bundle = workflow._initialize_planning(status, policy)

    if restart_state in {"planning", "corpus_review", "retrieving"}:
        status = workflow._transition(
            status,
            "planning",
            key=f"test:planning:{status.id}",
            reason="simulate persisted automatic transition",
        )
    if restart_state in {"corpus_review", "retrieving"}:
        status = workflow._transition(
            status,
            "corpus_review",
            key=f"test:corpus-review:{status.id}",
            reason="simulate persisted automatic transition",
        )
    if restart_state == "retrieving":
        status = workflow._enter_retained_review(status, bundle)

    result = workflow.continue_run(status.external_id or "")
    assert result.disposition == DISPOSITION_COMPLETED
    assert provider_calls == []
    invocations = _planning_invocations(workflow, result.run_id)
    assert len(invocations) == 1
    assert invocations[0].status == "complete"


def test_restart_after_planning_persistence_reuses_running_invocation(
    controller: tuple[ResearchWorkflowController, CorpusService, list[str]],
) -> None:
    workflow, corpus, provider_calls = controller
    _seed_retained(corpus)
    provider_calls.clear()

    status = workflow.run_service.create(
        OBJECTIVE,
        f"fr_{uuid4().hex}",
        execution_mode="deterministic_debug",
        actor_type="controller",
        actor_identifier="ResearchWorkflowController",
    )
    policy = ControllerPolicy(False, workflow.clock())
    workflow._record_policy(status, policy)
    invocation = workflow._begin_planning_invocation(status, policy)
    workflow._persist_planning(status, policy, invocation)

    before = _planning_invocations(workflow, status.external_id or "")
    assert len(before) == 1
    assert before[0].id == invocation.id
    assert before[0].status == "running"

    result = workflow.continue_run(status.external_id or "")

    assert result.disposition == DISPOSITION_COMPLETED
    assert provider_calls == []
    after = _planning_invocations(workflow, result.run_id)
    assert len(after) == 1
    assert after[0].id == invocation.id
    assert after[0].status == "complete"


def test_restart_from_retained_coverage_decision_is_deterministic(
    controller: tuple[ResearchWorkflowController, CorpusService, list[str]],
) -> None:
    workflow, corpus, provider_calls = controller
    _seed_retained(corpus)
    provider_calls.clear()

    status = workflow.run_service.create(
        OBJECTIVE,
        f"fr_{uuid4().hex}",
        execution_mode="deterministic_debug",
        actor_type="controller",
        actor_identifier="ResearchWorkflowController",
    )
    policy = ControllerPolicy(False, workflow.clock())
    workflow._record_policy(status, policy)
    bundle = workflow._initialize_planning(status, policy)
    status = workflow._transition(
        status,
        "planning",
        key=f"test:planning:{status.id}",
        reason="simulate automatic transition",
    )
    status = workflow._transition(
        status,
        "corpus_review",
        key=f"test:corpus-review:{status.id}",
        reason="simulate automatic transition",
    )
    status = workflow._enter_retained_review(status, bundle)
    evaluation = workflow.retained_review.evaluate(
        status,
        bundle,
        evaluated_at=policy.evaluated_at,
    )
    assert evaluation.outcome == "sufficient"
    status = workflow._transition(
        status,
        "coverage_review",
        key=f"test:coverage-review:{status.id}",
        reason="simulate crash after retained evaluation",
    )

    result = workflow.continue_run(status.external_id or "")
    assert result.disposition == DISPOSITION_COMPLETED
    assert provider_calls == []


def test_restart_after_retained_membership_seal_reuses_exact_authority(
    controller: tuple[ResearchWorkflowController, CorpusService, list[str]],
) -> None:
    workflow, corpus, provider_calls = controller
    _seed_retained(corpus)
    provider_calls.clear()

    status = workflow.run_service.create(
        OBJECTIVE,
        f"fr_{uuid4().hex}",
        execution_mode="deterministic_debug",
        actor_type="controller",
        actor_identifier="ResearchWorkflowController",
    )
    policy = ControllerPolicy(False, workflow.clock())
    workflow._record_policy(status, policy)
    bundle = workflow._initialize_planning(status, policy)
    status = workflow._transition(
        status,
        "planning",
        key=f"test:seal-restart-planning:{status.id}",
        reason="simulate automatic transition",
    )
    status = workflow._transition(
        status,
        "corpus_review",
        key=f"test:seal-restart-corpus-review:{status.id}",
        reason="simulate automatic transition",
    )
    status = workflow._enter_retained_review(status, bundle)
    evaluation = workflow.retained_review.evaluate(
        status,
        bundle,
        evaluated_at=policy.evaluated_at,
    )
    assert evaluation.outcome == "sufficient"
    status = workflow._transition(
        status,
        "coverage_review",
        key=f"test:seal-restart-coverage-review:{status.id}",
        reason="simulate automatic transition",
    )

    assert workflow._prepare_retained_completion_membership(status) is None
    before = workflow.retained_completion.get_active_seal(status.id)
    assert before is not None
    assert workflow.run_service.status(run_id=status.id).state == "coverage_review"

    result = workflow.continue_run(status.external_id or "")

    assert result.disposition == DISPOSITION_COMPLETED
    assert provider_calls == []
    after = workflow.retained_completion.get_active_seal(status.id)
    assert after is not None
    assert after.id == before.id
    assert after.seal_revision == before.seal_revision
    assert after.lifecycle_revision == before.lifecycle_revision
    assert after.membership_sha256 == before.membership_sha256
    assert after.members == before.members


def test_no_controller_run_exposes_internal_identity_in_public_result(
    controller: tuple[ResearchWorkflowController, CorpusService, list[str]],
) -> None:
    workflow, _corpus, _provider_calls = controller
    latest = workflow.run(
        f"absent retained evidence {uuid4().hex}",
        retained_only=True,
        execution_mode="deterministic_debug",
    )
    payload = latest.to_dict()
    assert payload["run_id"].startswith("fr_")
    for forbidden in (
        "research_spec_id",
        "search_plan_id",
        "invocation_id",
        "membership_fingerprint",
        "candidate_budget_check_id",
    ):
        assert forbidden not in payload


@pytest.fixture
def controller_controller_policy_authority(
    tmp_path: Path,
) -> tuple[ResearchWorkflowController, list[str]]:
    config = replace(
        StoreConfig.from_env(),
        database_url=TEST_DSN,
        blob_root=tmp_path / "blobs",
        embedding_model=f"issue310-policy-{uuid4().hex[:8]}",
        embedding_revision="test",
        embedding_dimension=4,
    )
    run_service = build_run_service(config)
    provider_calls: list[str] = []

    def forbidden_orchestrator_factory(_config: Any) -> Any:
        provider_calls.append("orchestrator_factory")
        raise AssertionError("controller policy blocker reached provider orchestration")

    workflow: Any = object.__new__(ResearchWorkflowController)
    workflow.config = config
    workflow.run_service = run_service
    workflow.controller_config = ControllerConfig()
    workflow.orchestrator_factory = forbidden_orchestrator_factory
    return workflow, provider_calls


def _create_low_level_run(workflow: ResearchWorkflowController) -> Any:
    return workflow.run_service.create(
        "issue310 low-level controller-policy authority",
        f"fr_{uuid4().hex}",
        execution_mode="deterministic_debug",
        actor_type="test",
        actor_identifier="issue310-controller-policy-authority",
    )


def _assert_blocked(directive: Any) -> None:
    assert directive.disposition == DISPOSITION_BLOCKED
    assert directive.action_kind == "inspect_blocker"
    assert directive.lifecycle_state == "created"
    assert directive.result_ready is False


def _malformed_retained_only_policy(retained_only: Any) -> dict[str, Any]:
    schema_version = str(
        getattr(
            controller_contract,
            "CONTROLLER_POLICY_SCHEMA_VERSION",
            "research-controller-policy-v1",
        )
    )
    payload: dict[str, Any] = {
        "schema_version": schema_version,
        "retained_only": retained_only,
        "evaluated_at": "2026-08-24T21:00:00+00:00",
    }
    if schema_version == "research-controller-policy-v2":
        payload["curated"] = False
    return payload


def test_postgres_status_and_continue_both_block_without_controller_policy(
    controller_controller_policy_authority: tuple[
        ResearchWorkflowController, list[str]
    ],
) -> None:
    workflow, provider_calls = controller_controller_policy_authority
    status = _create_low_level_run(workflow)
    public_id = status.external_id or ""

    status_directive = workflow.status(public_id)
    continue_directive = workflow.continue_run(public_id)

    _assert_blocked(status_directive)
    _assert_blocked(continue_directive)
    assert status_directive.lifecycle_revision == status.lifecycle_revision
    assert continue_directive.lifecycle_revision == status.lifecycle_revision
    assert any(
        "no canonical controller policy" in item
        for item in status_directive.diagnostics
    )
    assert any(
        "no canonical controller policy" in item
        for item in continue_directive.diagnostics
    )
    assert provider_calls == []


@pytest.mark.parametrize(
    "retained_only",
    ["false", 0, None],
)
def test_postgres_malformed_retained_only_policy_fails_closed(
    controller_controller_policy_authority: tuple[
        ResearchWorkflowController, list[str]
    ],
    retained_only: Any,
) -> None:
    workflow, provider_calls = controller_controller_policy_authority
    provider_calls.clear()
    status = _create_low_level_run(workflow)
    with workflow.run_service.uow_factory() as uow:
        uow.runs.append_event(
            status.id,
            "controller.policy_recorded",
            "test",
            f"test:malformed-controller-policy:{status.id}",
            actor_identifier="issue310-controller-policy-authority",
            payload=_malformed_retained_only_policy(retained_only),
        )
        uow.commit()

    status_directive = workflow.status(status.external_id or "")
    continue_directive = workflow.continue_run(status.external_id or "")

    _assert_blocked(status_directive)
    _assert_blocked(continue_directive)
    assert any(
        "retained-only policy is malformed" in item
        for item in status_directive.diagnostics
    )
    assert any(
        "retained-only policy is malformed" in item
        for item in continue_directive.diagnostics
    )
    assert provider_calls == []
