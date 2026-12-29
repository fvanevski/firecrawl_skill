"""Budget checks when a run's sources are sealed."""

from __future__ import annotations
from typing import Any
from uuid import UUID, uuid4
import pytest
from asset_promotion_test_support import TEST_DSN
from firecrawl_skill.research_store.acquisition.candidate_ranking import (
    CandidateBudget,
    classify_url,
    is_generic_url_type,
)
from firecrawl_skill.research_store.acquisition.models import ScrapeTransportResult
from firecrawl_skill.research_store.asset_promotion_service import AssetPromotionService
from firecrawl_skill.research_store.operator_action_service import (
    OperatorActionService,
)
from firecrawl_skill.research_store.resume_state_repository import (
    PostgresResumeStateReader,
)
from firecrawl_skill.research_store.domain import IngestRequest
from firecrawl_skill.research_store.composition import (
    build_service,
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
from firecrawl_skill.research_store.postgres import connect
from pathlib import Path
import asset_promotion_test_support as _promotion_support
from asset_promotion_test_support import _seed_retained_assets
from firecrawl_skill.research_store.asset_promotion_models import AssetPromotionError
from firecrawl_skill.research_store.candidate_policy_service import CandidatePolicyError
from dataclasses import replace
from firecrawl_skill.research_store.candidate_budget_outcomes import (
    CandidateBudgetHardRejected,
    CandidateBudgetOverrideRequired,
)
from firecrawl_skill.research_store.smart_result import (
    SMART_RESUMABLE_EXIT,
    OperatorActionOrchestratorResult,
    smart_cli_disposition,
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


def _subject_urls(run_id: UUID) -> dict[str, str]:
    """Map subject id to the URL the budget gate classifies (candidate, else source)."""
    with connect(_test_dsn()) as connection, connection.cursor() as cursor:
        cursor.execute(
            """SELECT subject.id, COALESCE(candidate.canonical_url, source.canonical_url)
                 FROM run_asset_promotion_subjects subject
                 JOIN asset_snapshots snapshot ON snapshot.id=subject.snapshot_id
                 JOIN sources source ON source.id=snapshot.source_id
                 LEFT JOIN search_candidates candidate ON candidate.id=subject.candidate_id
                WHERE subject.run_id=%s""",
            (run_id,),
        )
        return {str(row[0]): str(row[1]) for row in cursor.fetchall()}


def _completion_checks(promotions, run_id: UUID) -> list[dict[str, Any]]:
    return [
        item
        for item in promotions.candidate_policy_service.list_checks(run_id)
        if item["phase"] == "completion_admission"
    ]


def test_soft_preview_failure_stays_acquiring_until_re_curation(
    promotion_config: StoreConfig,
) -> None:
    urls = (
        f"https://apnews.com/article/curated-297-{uuid4().hex}",
        "https://example.com/",
        "https://example.com/topics/ai/",
        "https://en.wikipedia.org/wiki/Topic",
    )
    runs, promotions, curated, external_id, run_id, _revision = _drive_to_retained(
        promotion_config, CandidateBudget(), urls
    )
    url_by_subject = _subject_urls(run_id)
    generic_ids = [
        subject_id
        for subject_id, url in url_by_subject.items()
        if is_generic_url_type(classify_url(url))
    ]
    article_ids = [
        subject_id
        for subject_id, url in url_by_subject.items()
        if not is_generic_url_type(classify_url(url))
    ]
    assert len(generic_ids) == 3
    assert len(article_ids) == 1

    with pytest.raises(CuratedRunError, match="override required"):
        curated.seal_acquisition(external_id)
    assert runs.status(run_id=run_id).state == "acquiring"
    assert promotions.get_active_seal(run_id) is None

    for subject_id in generic_ids:
        curated.reject(external_id, UUID(subject_id), reason="generic page dropped")

    seal = curated.seal_acquisition(external_id)
    assert seal["state"] == "coverage_review"
    assert seal["expected_asset_count"] == 1
    assert runs.status(run_id=run_id).state == "coverage_review"
    assert promotions.get_active_seal(run_id) is not None


def test_hard_preview_failure_stays_acquiring(promotion_config: StoreConfig) -> None:
    urls = tuple(
        f"https://apnews.com/article/hard-297-{i}-{uuid4().hex}" for i in range(4)
    )
    runs, promotions, curated, external_id, run_id, _revision = _drive_to_retained(
        promotion_config, CandidateBudget(max_candidates=2), urls
    )

    with pytest.raises(CuratedRunError, match="hard limit rejected"):
        curated.seal_acquisition(external_id)

    assert runs.status(run_id=run_id).state == "acquiring"
    assert promotions.get_active_seal(run_id) is None
    assert _completion_checks(promotions, run_id) == [] or all(
        not item["accepted_without_override"]
        for item in _completion_checks(promotions, run_id)
    )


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


def test_soft_override_rebinds_onto_authoritative_check(
    promotion_config: StoreConfig,
) -> None:
    urls = (f"https://apnews.com/article/override-297-{uuid4().hex}",)
    budget = CandidateBudget(
        max_per_asset_contribution_chunks=0, max_generic_page_share=1.0
    )
    runs, promotions, curated, external_id, run_id, acquiring_revision = (
        _drive_to_retained(promotion_config, budget, urls)
    )
    policy = promotions.candidate_policy_service

    with pytest.raises(CuratedRunError, match="override required"):
        curated.seal_acquisition(external_id)

    preview = next(
        item
        for item in _completion_checks(promotions, run_id)
        if int(item["lifecycle_revision"]) == int(acquiring_revision)
    )
    policy.record_override(
        run_id,
        UUID(str(preview["id"])),
        "max_per_asset_contribution_chunks",
        reason="single curated asset expected to contribute many chunks",
        author="operator-297",
    )

    seal = curated.seal_acquisition(external_id)
    assert seal["state"] == "coverage_review"

    indexed_checks = [
        item
        for item in _completion_checks(promotions, run_id)
        if int(item["lifecycle_revision"]) > int(acquiring_revision)
    ]
    assert len(indexed_checks) == 1
    assert "max_per_asset_contribution_chunks" in indexed_checks[0]["overridden_limits"]
    assert int(indexed_checks[0]["lifecycle_revision"]) == acquiring_revision + 2
    assert runs.status(run_id=run_id).state == "coverage_review"


def test_interrupted_soft_override_recovers_exact_predecessor_preview(
    promotion_config: StoreConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    urls = (f"https://apnews.com/article/recover-297-{uuid4().hex}",)
    budget = CandidateBudget(
        max_per_asset_contribution_chunks=0, max_generic_page_share=1.0
    )
    runs, promotions, curated, external_id, run_id, acquiring_revision = (
        _drive_to_retained(promotion_config, budget, urls)
    )
    policy = promotions.candidate_policy_service

    with pytest.raises(CuratedRunError, match="override required"):
        curated.seal_acquisition(external_id)
    preview = next(
        item
        for item in _completion_checks(promotions, run_id)
        if int(item["lifecycle_revision"]) == acquiring_revision
    )
    policy.record_override(
        run_id,
        UUID(str(preview["id"])),
        "max_per_asset_contribution_chunks",
        reason="curated single-asset recovery test",
        author="operator-297-recovery",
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
    assert "max_per_asset_contribution_chunks" in indexed[0]["overridden_limits"]


def test_interrupted_between_seal_transitions_recovers_soft_override(
    promotion_config: StoreConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    urls = (f"https://apnews.com/article/extracting-recover-297-{uuid4().hex}",)
    budget = CandidateBudget(
        max_per_asset_contribution_chunks=0, max_generic_page_share=1.0
    )
    runs, promotions, curated, external_id, run_id, acquiring_revision = (
        _drive_to_retained(promotion_config, budget, urls)
    )
    policy = promotions.candidate_policy_service

    with pytest.raises(CuratedRunError, match="override required"):
        curated.seal_acquisition(external_id)
    preview = next(
        item
        for item in _completion_checks(promotions, run_id)
        if int(item["lifecycle_revision"]) == acquiring_revision
    )
    policy.record_override(
        run_id,
        UUID(str(preview["id"])),
        "max_per_asset_contribution_chunks",
        reason="curated extracting-state recovery test",
        author="operator-297-extracting-recovery",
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
    assert "max_per_asset_contribution_chunks" in indexed[0]["overridden_limits"]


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


def test_completion_admission_requires_explicit_soft_override(promotion_config):
    _corpus, runs, status, _manifest = _seed_retained_assets(promotion_config, count=1)
    service = AssetPromotionService(runs.uow_factory)
    service.candidate_budget = CandidateBudget(
        max_per_asset_contribution_chunks=0,
        max_generic_page_share=1.0,
    )

    with pytest.raises(AssetPromotionError, match="override required"):
        service.prepare_for_indexing(
            status.id,
            lifecycle_revision=status.lifecycle_revision,
            actor_type="integration-test",
        )

    checks = service.candidate_policy_service.list_checks(status.id)
    completion = [item for item in checks if item["phase"] == "completion_admission"]
    assert len(completion) == 1
    check = completion[0]
    assert check["overridden_limits"] == []
    assert any(
        item["limit_name"] == "max_per_asset_contribution_chunks"
        for item in check["soft_violations"]
    )

    service.candidate_policy_service.record_override(
        status.id,
        check_id=UUID(check["id"]),
        limit_name="max_per_asset_contribution_chunks",
        reason="Explicitly retain this single authoritative asset for the narrow run.",
        author="integration-test",
    )
    seal = service.prepare_for_indexing(
        status.id,
        lifecycle_revision=status.lifecycle_revision,
        actor_type="integration-test",
    )
    assert seal.status == "sealed"
    assert seal.expected_asset_count == 1


def test_completion_hard_limit_rejects_and_cannot_be_overridden(promotion_config):
    _corpus, runs, status, _manifest = _seed_retained_assets(promotion_config, count=1)
    service = AssetPromotionService(runs.uow_factory)
    service.candidate_budget = CandidateBudget(
        max_chunks=0,
        max_generic_page_share=1.0,
    )

    with pytest.raises(AssetPromotionError, match="hard limit"):
        service.prepare_for_indexing(
            status.id,
            lifecycle_revision=status.lifecycle_revision,
            actor_type="integration-test",
        )
    check = next(
        item
        for item in service.candidate_policy_service.list_checks(status.id)
        if item["phase"] == "completion_admission"
    )
    with pytest.raises(
        CandidatePolicyError,
        match="hard candidate-budget violations cannot be overridden",
    ):
        service.candidate_policy_service.record_override(
            status.id,
            check_id=UUID(check["id"]),
            limit_name="max_chunks",
            reason="hard limit must not be bypassed",
            author="integration-test",
        )
    assert service.get_active_seal(status.id) is None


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


def test_exact_soft_override_resumes_same_run_and_seals_membership(
    promotion_config: StoreConfig,
) -> None:
    _corpus, runs, status, _manifest = _seed_retained_assets(promotion_config)
    run_id = status.id
    revision = status.lifecycle_revision
    budget = replace(CandidateBudget(), max_per_asset_contribution_chunks=0)
    service = AssetPromotionService(runs.uow_factory, candidate_budget=budget)

    with pytest.raises(CandidateBudgetOverrideRequired) as exc_info:
        service.prepare_for_indexing(run_id, lifecycle_revision=revision)

    assert runs.status(run_id=run_id).state == "indexing"
    assert runs.status(run_id=run_id).lifecycle_revision == revision
    assert service.get_active_seal(run_id) is None
    check = _completion_check(service, run_id)
    boundary = exc_info.value
    assert boundary.context.run_id == run_id
    assert boundary.context.lifecycle_revision == revision
    assert boundary.context.check_id == UUID(check["id"])
    assert boundary.context.scope_fingerprint == check["content_sha256"]
    assert boundary.context.violated_limits == ("max_per_asset_contribution_chunks",)
    cli_result = OperatorActionOrchestratorResult(
        run_id=run_id,
        final_state="indexing",
        outcome="operator_action_required",
        operator_action=boundary.to_dict(),
    )
    assert smart_cli_disposition(cli_result).exit_code == SMART_RESUMABLE_EXIT

    override_id = service.candidate_policy_service.record_override(
        run_id,
        boundary.context.check_id,
        "max_per_asset_contribution_chunks",
        reason="issue 305 exact-scope recovery regression",
        author="integration-test",
    )
    assert isinstance(override_id, UUID)

    seal = service.prepare_for_indexing(run_id, lifecycle_revision=revision)

    assert seal.run_id == run_id
    assert seal.lifecycle_revision == revision
    assert seal.status == "sealed"
    assert seal.expected_asset_count == 1
    assert seal.expected_chunk_count == len(seal.chunk_ids)
    assert service.get_active_seal(run_id) == seal
    assert runs.status(run_id=run_id).state == "indexing"
    check_after = _completion_check(service, run_id)
    assert check_after["id"] == check["id"]
    assert check_after["content_sha256"] == check["content_sha256"]
    assert check_after["overridden_limits"] == ["max_per_asset_contribution_chunks"]


def test_hard_completion_violation_cannot_be_overridden_or_sealed(
    promotion_config: StoreConfig,
) -> None:
    _corpus, runs, status, _manifest = _seed_retained_assets(promotion_config)
    run_id = status.id
    revision = status.lifecycle_revision
    budget = replace(CandidateBudget(), max_chunks=0)
    service = AssetPromotionService(runs.uow_factory, candidate_budget=budget)

    with pytest.raises(CandidateBudgetHardRejected) as exc_info:
        service.prepare_for_indexing(run_id, lifecycle_revision=revision)

    assert service.get_active_seal(run_id) is None
    check = _completion_check(service, run_id)
    assert exc_info.value.context.check_id == UUID(check["id"])
    assert [item["limit_name"] for item in check["hard_violations"]] == ["max_chunks"]
    assert check["soft_violations"] == []

    with pytest.raises(
        CandidatePolicyError,
        match="hard candidate-budget violations cannot be overridden",
    ):
        service.candidate_policy_service.record_override(
            run_id,
            UUID(check["id"]),
            "max_chunks",
            reason="must remain forbidden",
            author="integration-test",
        )

    assert service.get_active_seal(run_id) is None
    assert runs.status(run_id=run_id).state == "indexing"
    assert runs.status(run_id=run_id).lifecycle_revision == revision


def _seed_mixed_run(config: StoreConfig, *, articles: int, hubs: int, metadata=None):
    runs = build_run_service(config)
    external_id = f"fr_{uuid4().hex}"
    status = runs.create(
        "generic page share at sealing", external_id, metadata=metadata or {}
    )
    urls = [
        *(f"https://promotion.example/article/{uuid4().hex}" for _ in range(articles)),
        *(f"https://promotion.example/hub/{uuid4().hex}" for _ in range(hubs)),
    ]
    manifest = build_service(config).ingest_batch(
        f"fc_{uuid4().hex}",
        "scrape",
        [IngestRequest(url, f"# Page\n\nEvidence {url}.".encode()) for url in urls],
        research_run_external_id=external_id,
    )
    assert manifest["failure_count"] == 0
    return runs, _promotion_support._advance_to_indexing(runs, status), urls


def test_sealing_drops_extra_generic_pages_and_continues(
    promotion_config: StoreConfig,
) -> None:
    runs, status, _urls = _seed_mixed_run(promotion_config, articles=6, hubs=3)
    promotion = AssetPromotionService(runs.uow_factory)

    seal = promotion.prepare_for_indexing(
        status.id, lifecycle_revision=status.lifecycle_revision
    )

    assert seal.expected_asset_count == 8
    rejected = [
        item
        for item in promotion.list_assets(status.id)
        if item["current_stage"] == "rejected"
    ]
    assert [item["reason_code"] for item in rejected] == ["generic_page_share_exceeded"]
    assert "/hub/" in _subject_urls(status.id)[str(rejected[0]["id"])]
    evidence = PostgresResumeStateReader(runs.uow_factory).assets(status.id)
    assert str(rejected[0]["snapshot_id"]) not in {
        str(item.snapshot_id) for item in evidence
    }


@pytest.mark.parametrize("case", ["curated", "only_generic", "named_by_objective"])
def test_sealing_asks_with_the_numbers_when_dropping_is_not_its_call(
    promotion_config: StoreConfig, case: str
) -> None:
    articles, hubs = {
        "curated": (1, 1),
        "only_generic": (0, 2),
        "named_by_objective": (1, 1),
    }[case]
    runs, status, urls = _seed_mixed_run(
        promotion_config,
        articles=articles,
        hubs=hubs,
        metadata={"run_mode": "curated"} if case == "curated" else None,
    )
    if case == "named_by_objective":
        with runs.uow_factory() as uow:
            uow.runs.record_research_spec(
                status.id,
                spec_revision=1,
                schema_name="research_spec",
                schema_version=1,
                payload={
                    "exact_source_requirements": [
                        {"requirement_id": str(uuid4()), "canonical_url": urls[-1]}
                    ]
                },
                idempotency_key=f"spec:{status.id}",
            )
            uow.commit()
    promotion = AssetPromotionService(runs.uow_factory)

    with pytest.raises(CandidateBudgetOverrideRequired) as stopped:
        promotion.prepare_for_indexing(
            status.id, lifecycle_revision=status.lifecycle_revision
        )

    assert all(
        item["current_stage"] == "evidence_eligible"
        for item in promotion.list_assets(status.id)
    )
    action = OperatorActionService(
        runs.uow_factory,
        candidate_policy=promotion.candidate_policy_service,
        promotion_service=promotion,
    ).ensure_budget_action(status, stopped.value.context)
    public = action.to_public_dict()["public_payload"]
    share = hubs / (articles + hubs)
    assert public["exceeded_limits"] == [
        {
            "limit": "max_generic_page_share",
            "observed": share,
            "allowed": 0.25,
            "generic_pages": hubs,
            "pages": articles + hubs,
        }
    ]
    assert f"{hubs} of 2 pages ({share:.0%}) are generic" in public["reason"]
    assert "the limit is 25%" in public["reason"]
