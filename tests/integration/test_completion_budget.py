"""Budget checks when a run's sources are sealed."""

from __future__ import annotations
from typing import Any
from uuid import UUID, uuid4
import pytest
from asset_promotion_test_support import TEST_DSN
from firecrawl_skill.research_store.acquisition.candidate_ranking import (
    CandidateBudget,
)
from firecrawl_skill.research_store.acquisition.models import ScrapeTransportResult
from firecrawl_skill.research_store.asset_promotion_service import AssetPromotionService
from firecrawl_skill.research_store.composition import (
    build_fscrape_service,
    build_run_service,
    build_workflow_operation_service,
)
from firecrawl_skill.research_store.config import StoreConfig
from firecrawl_skill.research_store.curated_run_service import (
    CuratedRunError,
    CuratedRunService,
)
from firecrawl_skill.research_store.fscrape_contract import FScrapeRequest
from pathlib import Path
import asset_promotion_test_support as _promotion_support
from asset_promotion_test_support import _seed_retained_assets
from firecrawl_skill.research_store.asset_promotion_models import AssetPromotionError
from dataclasses import replace
from firecrawl_skill.research_store.candidate_budget_outcomes import (
    CandidateBudgetHardRejected,
)


pytest_plugins = ("asset_promotion_test_support",)


pytestmark = pytest.mark.skipif(
    not TEST_DSN, reason="requires explicit disposable PostgreSQL test DSN"
)


def _test_dsn() -> str:
    dsn = TEST_DSN
    assert dsn is not None, "integration test requires disposable PostgreSQL DSN"
    return dsn


class _ScrapeAdapter:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def scrape(self, url: str, **_kwargs) -> ScrapeTransportResult:
        self.calls.append(url)
        token = uuid4().hex
        return ScrapeTransportResult(
            raw_payload=(
                f"# Curated 297 asset\n\nPostgreSQL-authoritative evidence {token}."
            ).encode(),
            http_status=200,
            final_url=url,
            title="Curated 297 asset",
            provider_request_id=f"scrape-{token}",
            metadata={"test": True},
        )


def _curated_with_budget(config: StoreConfig, budget: CandidateBudget):
    runs = build_run_service(config)
    workflow = build_workflow_operation_service(config)
    promotions = AssetPromotionService(runs.uow_factory, candidate_budget=budget)
    return runs, promotions, CuratedRunService(runs, workflow, promotions)


def _drive_to_retained(
    config: StoreConfig, budget: CandidateBudget, urls: tuple[str, ...]
):
    runs, promotions, curated = _curated_with_budget(config, budget)
    external_id = f"fr_{uuid4().hex}"
    curated.start("issue 297 completion admission", external_id, run_mode="curated")
    prepared = curated.prepare(external_id)
    assert prepared.run.state == "acquiring"
    run_id = prepared.run.id
    acquiring_revision = prepared.run.lifecycle_revision

    adapter = _ScrapeAdapter()
    scrape_result = build_fscrape_service(
        config, adapter_factory=lambda: adapter
    ).execute(
        FScrapeRequest(
            urls=urls,
            research_run_id=external_id,
            external_invocation_id=f"fc_{uuid4().hex}",
        )
    )
    assert scrape_result.status == "complete"
    assert len(adapter.calls) == len(urls)

    subjects = [item for item in curated.assets(external_id)["assets"] if item["id"]]
    assert len(subjects) == len(urls)
    for subject in subjects:
        assert curated.retain(external_id, UUID(str(subject["id"])))[
            "current_stage"
        ] == ("retained")
    return runs, promotions, curated, external_id, run_id, acquiring_revision


def _completion_checks(promotions, run_id: UUID) -> list[dict[str, Any]]:
    return [
        item
        for item in promotions.candidate_policy_service.list_checks(run_id)
        if item["phase"] == "completion_admission"
    ]


def test_chosen_home_and_reference_pages_are_sealed(
    promotion_config: StoreConfig,
) -> None:
    urls = (
        "https://example.com/",
        "https://example.com/topics/ai/",
        "https://en.wikipedia.org/wiki/Topic",
    )
    runs, promotions, curated, external_id, run_id, _revision = _drive_to_retained(
        promotion_config, CandidateBudget(), urls
    )

    seal = curated.seal_acquisition(external_id)

    assert seal["state"] == "coverage_review"
    assert seal["expected_asset_count"] == 3
    assert runs.status(run_id=run_id).state == "coverage_review"
    assert promotions.get_active_seal(run_id) is not None


def test_hard_preview_failure_stays_acquiring(promotion_config: StoreConfig) -> None:
    urls = tuple(
        f"https://apnews.com/article/hard-297-{i}-{uuid4().hex}" for i in range(4)
    )
    runs, promotions, curated, external_id, run_id, _revision = _drive_to_retained(
        promotion_config, CandidateBudget(max_exploratory_extraction_attempts=2), urls
    )

    with pytest.raises(
        CuratedRunError,
        match="max_exploratory_extraction_attempts observed=4 exceeds limit=2",
    ):
        curated.seal_acquisition(external_id)

    assert runs.status(run_id=run_id).state == "acquiring"
    assert promotions.get_active_seal(run_id) is None
    assert all(item["violations"] for item in _completion_checks(promotions, run_id))


def test_accepted_preview_is_revalidated_before_first_transition(
    promotion_config: StoreConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    urls = tuple(
        f"https://apnews.com/article/race-297-{i}-{uuid4().hex}" for i in range(2)
    )
    runs, promotions, curated, external_id, run_id, acquiring_revision = (
        _drive_to_retained(promotion_config, CandidateBudget(), urls)
    )
    retained = [
        item
        for item in curated.assets(external_id)["assets"]
        if item["current_stage"] == "retained"
    ]
    victim = UUID(str(retained[0]["id"]))
    policy = promotions.candidate_policy_service
    original = policy.evaluate_completion_admission_preview

    def _preview_then_curate(
        preview_run_id: UUID,
        lifecycle_revision: int,
        budget: CandidateBudget,
    ):
        decision = original(preview_run_id, lifecycle_revision, budget)
        assert decision.accepted
        curated.reject(
            external_id,
            victim,
            reason="simulate curation after accepted preview",
        )
        return decision

    monkeypatch.setattr(
        policy, "evaluate_completion_admission_preview", _preview_then_curate
    )

    with pytest.raises(CuratedRunError, match="changed before acquisition seal"):
        curated.seal_acquisition(external_id)

    current = runs.status(run_id=run_id)
    assert current.state == "acquiring"
    assert current.lifecycle_revision == acquiring_revision
    assert promotions.get_active_seal(run_id) is None
    assert (
        curated.reject(
            external_id,
            UUID(str(retained[1]["id"])),
            reason="retain/reject remains legal after rejected locked preview",
        )["current_stage"]
        == "rejected"
    )


def test_a_seal_interrupted_between_pages_can_be_repeated(
    promotion_config: StoreConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    urls = (f"https://apnews.com/article/recover-297-{uuid4().hex}",)
    runs, promotions, curated, external_id, run_id, acquiring_revision = (
        _drive_to_retained(promotion_config, CandidateBudget(), urls)
    )

    original_after_step = promotions._after_promotion_step
    failed = False

    def _fail_once(step: tuple[UUID, str]) -> None:
        nonlocal failed
        if not failed:
            failed = True
            raise RuntimeError(f"injected issue297 interruption after {step}")
        original_after_step(step)

    monkeypatch.setattr(promotions, "_after_promotion_step", _fail_once)
    with pytest.raises(RuntimeError, match="injected issue297 interruption"):
        curated.seal_acquisition(external_id)
    assert runs.status(run_id=run_id).state == "indexing"
    assert promotions.get_active_seal(run_id) is None

    monkeypatch.setattr(promotions, "_after_promotion_step", original_after_step)
    repaired = curated.seal_acquisition(external_id)
    assert repaired["state"] == "coverage_review"
    assert promotions.get_active_seal(run_id) is not None
    checks = _completion_checks(promotions, run_id)
    indexed = [
        item
        for item in checks
        if int(item["lifecycle_revision"]) == acquiring_revision + 2
    ]
    assert len(indexed) == 1
    assert indexed[0]["violations"] == []


def test_a_seal_interrupted_between_states_can_be_repeated(
    promotion_config: StoreConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    urls = (f"https://apnews.com/article/extracting-recover-297-{uuid4().hex}",)
    runs, promotions, curated, external_id, run_id, acquiring_revision = (
        _drive_to_retained(promotion_config, CandidateBudget(), urls)
    )

    workflow = curated.workflow_service
    original_seal = workflow.seal_acquisition
    interrupted = False

    def _interrupt_once(
        requested_external_id: str,
        *,
        idempotency_key: str | None = None,
    ):
        nonlocal interrupted
        if not interrupted:
            interrupted = True
            raise RuntimeError("injected interruption before extracting-to-indexing")
        return original_seal(
            requested_external_id,
            idempotency_key=idempotency_key,
        )

    monkeypatch.setattr(workflow, "seal_acquisition", _interrupt_once)
    with pytest.raises(RuntimeError, match="before extracting-to-indexing"):
        curated.seal_acquisition(external_id)

    intermediate = runs.status(run_id=run_id)
    assert intermediate.state == "extracting"
    assert intermediate.lifecycle_revision == acquiring_revision + 1
    assert promotions.get_active_seal(run_id) is None

    repaired = curated.seal_acquisition(external_id)
    assert repaired["state"] == "coverage_review"
    assert runs.status(run_id=run_id).lifecycle_revision == acquiring_revision + 3
    assert promotions.get_active_seal(run_id) is not None

    indexed = [
        item
        for item in _completion_checks(promotions, run_id)
        if int(item["lifecycle_revision"]) == acquiring_revision + 2
    ]
    assert len(indexed) == 1
    assert indexed[0]["violations"] == []


def test_reseal_is_idempotent_and_creates_no_extra_admission_rows(
    promotion_config: StoreConfig,
) -> None:
    urls = tuple(
        f"https://apnews.com/article/idem-297-{i}-{uuid4().hex}" for i in range(2)
    )
    runs, promotions, curated, external_id, _run_id, acquiring_revision = (
        _drive_to_retained(promotion_config, CandidateBudget(), urls)
    )

    first_seal = curated.seal_acquisition(external_id)
    second_seal = curated.seal_acquisition(external_id)
    assert first_seal == second_seal
    assert first_seal["state"] == "coverage_review"

    completion_checks = _completion_checks(promotions, first_seal["run_id"])
    assert {int(item["lifecycle_revision"]) for item in completion_checks} == {
        int(acquiring_revision),
        int(acquiring_revision) + 2,
    }
    assert len(completion_checks) == 2
    assert runs.status(external_id=external_id).state == "coverage_review"


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


promotion_config = _promotion_support.promotion_config


def test_direct_completion_promotion_cannot_bypass_missing_budget_check(
    promotion_config,
):
    _corpus, runs, status, _manifest = _seed_retained_assets(promotion_config, count=1)
    service = AssetPromotionService(runs.uow_factory)
    asset = service.list_assets(status.id)[0]
    service.promote(
        UUID(asset["id"]),
        "evidence_eligible",
        expected_lifecycle_revision=status.lifecycle_revision,
        expected_run_id=status.id,
        actor_type="integration-test",
        actor_identifier="issue-215",
        policy_version="candidate-budget-v1",
        reason_code="test_evidence",
        reason="prepare bypass test",
    )
    with pytest.raises(AssetPromotionError, match="budget check"):
        service.promote(
            UUID(asset["id"]),
            "completion_critical",
            expected_lifecycle_revision=status.lifecycle_revision,
            expected_run_id=status.id,
            actor_type="integration-test",
            actor_identifier="issue-215",
            policy_version="candidate-budget-v1",
            reason_code="test_bypass",
            reason="must fail",
        )


def _completion_check(service: AssetPromotionService, run_id: UUID) -> dict:
    checks = [
        item
        for item in service.candidate_policy_service.list_checks(run_id)
        if item["phase"] == "completion_admission"
    ]
    assert len(checks) == 1
    return checks[0]


def test_pages_over_a_limit_are_not_sealed(
    promotion_config: StoreConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _corpus, runs, status, _manifest = _seed_retained_assets(promotion_config)
    run_id = status.id
    revision = status.lifecycle_revision
    budget = replace(CandidateBudget(), max_exploratory_extraction_attempts=2)
    service = AssetPromotionService(runs.uow_factory, candidate_budget=budget)
    monkeypatch.setattr(service.candidate_policy_service, "_attempts", lambda *_: 3)

    with pytest.raises(CandidateBudgetHardRejected) as exc_info:
        service.prepare_for_indexing(run_id, lifecycle_revision=revision)

    assert service.get_active_seal(run_id) is None
    check = _completion_check(service, run_id)
    assert exc_info.value.context.check_id == UUID(check["id"])
    assert [item["limit_name"] for item in check["violations"]] == [
        "max_exploratory_extraction_attempts"
    ]

    assert service.get_active_seal(run_id) is None
    assert runs.status(run_id=run_id).state == "indexing"
    assert runs.status(run_id=run_id).lifecycle_revision == revision
