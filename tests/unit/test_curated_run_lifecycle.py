"""Regression contracts for issue #212 curated direct-acquisition lifecycle."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from firecrawl_skill.research_store.completion_provenance import CompletionProvenance
from firecrawl_skill.research_store.curated_evidence_service import (
    CuratedEvidence,
    CuratedEvidenceError,
    CuratedEvidenceNotNow,
)
from firecrawl_skill.research_store.curated_run_service import (
    CuratedRunError,
    CuratedRunService,
)
from firecrawl_skill.research_store.direct_invocation_service import (
    DirectInvocationService,
)
from firecrawl_skill.research_store.invocation_service import InvocationError
from firecrawl_skill.research_store.run_service import (
    PERMITTED_TRANSITIONS,
    ResearchRunService,
    RunStatus,
)
from firecrawl_skill.research_store.workflow_service import (
    RunIndexProgress,
    WorkflowOperationService,
)


def _status(run_id, external_id, state="created", revision=0):
    return RunStatus(
        id=run_id,
        external_id=external_id,
        state=state,
        lifecycle_revision=revision,
        reopened_from_revision=None,
        execution_mode="autonomous_local",
        objective="curated issue 212 test",
        declared_outcome=None,
        completed_at=None,
        error=None,
    )


class _RunService:
    def __init__(self):
        self.run_id = uuid4()
        self.external_id = f"fr_{uuid4().hex}"
        self.current = _status(self.run_id, self.external_id)
        self.transitions: list[str] = []
        self.run_mode = "curated"
        self.uow_factory = lambda: None

    def create(self, objective, external_id, *, metadata, **_options):
        assert objective
        assert metadata == {"run_mode": "curated"}
        self.external_id = external_id
        self.current = _status(self.run_id, external_id)
        return self.current

    def record_research_spec(self, run_id, spec):
        assert run_id == self.run_id
        self.spec = spec

    def status(self, *, run_id=None, external_id=None):
        assert run_id in (None, self.run_id)
        assert external_id in (None, self.external_id)
        return self.current

    def transition(self, run_id, next_state, *, expected_revision, **_metadata):
        assert run_id == self.run_id
        assert expected_revision == self.current.lifecycle_revision
        assert next_state in PERMITTED_TRANSITIONS[self.current.state]
        self.transitions.append(next_state)
        self.current = _status(
            self.run_id,
            self.external_id,
            next_state,
            self.current.lifecycle_revision + 1,
        )


class _InvocationService:
    def __init__(self, runs):
        self.runs = runs
        self.records: dict[str, SimpleNamespace] = {}

    def begin(self, run_id, external_id, operation, input_data, **_metadata):
        current = self.runs.current
        record = self.records.get(external_id)
        if record is None:
            record = SimpleNamespace(
                id=uuid4(),
                run_id=run_id,
                external_invocation_id=external_id,
                operation=operation,
                status="running",
                lifecycle_revision=current.lifecycle_revision,
                metadata={
                    "lifecycle_state": current.state,
                    "lifecycle_revision": current.lifecycle_revision,
                },
                input=input_data,
                output=None,
                error=None,
            )
            self.records[external_id] = record
        return record

    def status(self, *, external_invocation_id, **_filters):
        return self.records[external_invocation_id]

    def complete(self, _run_id, invocation_id, status, *, output, error, **_metadata):
        record = next(
            item for item in self.records.values() if item.id == invocation_id
        )
        record.status = "complete" if status == "succeeded" else "failed"
        record.output = output
        record.error = error
        return record


class _LifecycleCompletion:
    source_manifest_sha256 = "a" * 64
    answer_sha256 = "b" * 64

    def completion_fields(self):
        return {
            "source_manifest_sha256": self.source_manifest_sha256,
            "answer_sha256": self.answer_sha256,
            "provenance_type": "authoritative",
            "completion_provenance": {
                "schema_version": "completion-provenance-v1",
                "source": "issue-212-lifecycle-unit-fixture",
            },
        }


class _Workflow(WorkflowOperationService):
    def __init__(self, runs: _RunService, invocations: _InvocationService):
        super().__init__(
            cast(ResearchRunService, runs),
            cast(DirectInvocationService, invocations),
        )
        self._test_runs = runs
        self.progress = RunIndexProgress(
            assets=4,
            chunks=4,
            pending=0,
            running=0,
            failed=0,
            dead=0,
            complete=4,
        )

    def index_progress(self, run_id: UUID) -> RunIndexProgress:
        assert run_id == self._test_runs.run_id
        return self.progress

    def _assert_completion_gates(
        self,
        run_id: UUID,
        *,
        source_manifest_sha256: str | None,
        answer_sha256: str | None,
        provenance_type: str | None,
    ) -> CompletionProvenance:
        assert run_id == self._test_runs.run_id
        return cast(CompletionProvenance, _LifecycleCompletion())


class _PreviewPolicy:
    def __init__(self):
        self.calls = 0

    def evaluate_completion_admission_preview(self, run_id, lifecycle_revision, budget):
        self.calls += 1
        return SimpleNamespace(accepted=True, check_id=uuid4())

    def find_matching_completion_admission_preview(
        self, run_id, lifecycle_revision, budget
    ):
        return None


class _PromotionService:
    def __init__(self, runs, subjects, *, fail_seal_once=False):
        self.runs = runs
        self.stages = {subject: "extracted" for subject in subjects}
        self.seal = None
        self.prepare_calls = 0
        self.fail_seal_once = fail_seal_once
        self.failed_seal = False
        self.candidate_budget = None
        self.candidate_policy_service = _PreviewPolicy()

    def list_assets(self, _run_id):
        return [{"id": uuid4(), "current_stage": "retained"}]

    def promote(self, subject_id, target_stage, **metadata):
        assert metadata["expected_run_id"] == self.runs.run_id
        assert self.runs.current.state == "acquiring"
        current = self.stages[subject_id]
        if current == target_stage:
            return {"id": subject_id, "current_stage": current}
        assert current == "extracted"
        assert target_stage == "retained"
        self.stages[subject_id] = target_stage
        return {"id": subject_id, "current_stage": target_stage}

    def reject(self, subject_id, **metadata):
        assert metadata["expected_run_id"] == self.runs.run_id
        assert self.runs.current.state == "acquiring"
        self.stages[subject_id] = "rejected"
        return {"id": subject_id, "current_stage": "rejected"}

    def prepare_for_indexing(self, run_id, *, lifecycle_revision, **_metadata):
        assert run_id == self.runs.run_id
        assert self.runs.current.state == "indexing"
        assert lifecycle_revision == self.runs.current.lifecycle_revision
        assert set(self.stages.values()) == {"retained"}
        self.prepare_calls += 1
        if self.fail_seal_once and not self.failed_seal:
            self.failed_seal = True
            raise RuntimeError("injected membership seal interruption")
        if self.seal is None:
            self.seal = SimpleNamespace(
                id=uuid4(),
                seal_revision=1,
                membership_sha256="a" * 64,
                expected_asset_count=len(self.stages),
                expected_chunk_count=len(self.stages),
            )
        return self.seal

    def get_active_seal(self, run_id):
        assert run_id == self.runs.run_id
        return self.seal


class _Evidence:
    """The checked evidence of a run, or the reason there is none."""

    def __init__(self) -> None:
        self.result: Any = CuratedEvidence(1, "sufficient", 4)

    def prepare(self, _run_id: UUID) -> CuratedEvidence:
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class _CuratedService(CuratedRunService):
    def __init__(
        self,
        run_service: _RunService,
        workflow_service: WorkflowOperationService,
        promotion_service: Any,
    ) -> None:
        self._test_runs = run_service
        self.evidence = _Evidence()
        super().__init__(
            cast(ResearchRunService, run_service),
            workflow_service,
            promotion_service,
            lambda: self.evidence,
        )

    def mode(self, run_id: UUID) -> str:
        assert run_id == self._test_runs.run_id
        return self._test_runs.run_mode

    def _commit_preview_guarded_extracting(
        self,
        external_run_id: str,
        status: RunStatus,
        preview_check_id: UUID,
    ) -> RunStatus:
        assert external_run_id == self._test_runs.external_id
        assert preview_check_id
        self._test_runs.transition(
            status.id,
            "extracting",
            expected_revision=status.lifecycle_revision,
        )
        return self._test_runs.current


def _service(*, subject_count=4, fail_seal_once=False):
    runs = _RunService()
    invocations = _InvocationService(runs)
    workflow = _Workflow(runs, invocations)
    subjects = [uuid4() for _ in range(subject_count)]
    promotions = _PromotionService(
        runs,
        subjects,
        fail_seal_once=fail_seal_once,
    )
    return (
        runs,
        workflow,
        subjects,
        promotions,
        _CuratedService(runs, workflow, promotions),
    )


def test_curated_four_asset_flow_completes_without_smart_expansion():
    runs, workflow, subjects, promotions, service = _service()

    started = service.start("four AP assets", runs.external_id, run_mode="curated")
    assert started.run_mode == "curated"
    prepared = service.prepare(runs.external_id)
    assert prepared.run.state == "acquiring"

    search_id = f"fc_{uuid4().hex}"
    search = workflow.begin_operation(
        runs.external_id,
        search_id,
        "fsearch",
        {"query": "four exact assets"},
    )
    workflow.complete_operation(
        runs.external_id,
        search_id,
        succeeded=True,
        output={"records": [{"persisted": True}]},
    )
    scrape_id = f"fc_{uuid4().hex}"
    scrape = workflow.begin_operation(
        runs.external_id,
        scrape_id,
        "fscrape",
        {"urls": [f"https://example.test/{index}" for index in range(4)]},
    )
    workflow.complete_operation(
        runs.external_id,
        scrape_id,
        succeeded=True,
        output={"records": [{"persisted": True} for _ in range(4)]},
    )

    assert search.metadata["lifecycle_state"] == "acquiring"
    assert scrape.metadata["lifecycle_state"] == "acquiring"
    assert search.lifecycle_revision == scrape.lifecycle_revision == 3
    for subject in subjects:
        service.retain(runs.external_id, subject)

    first_seal = service.seal_acquisition(runs.external_id)
    second_seal = service.seal_acquisition(runs.external_id)
    assert first_seal["seal_id"] == second_seal["seal_id"]
    assert first_seal["expected_asset_count"] == 4
    assert promotions.prepare_calls == 1
    assert first_seal == second_seal
    assert first_seal["state"] == "coverage_review"

    first_finish = service.finish(runs.external_id, outcome="satisfied")
    second_finish = service.finish(runs.external_id, outcome="satisfied")
    assert first_finish.run.state == second_finish.run.state == "completed"
    assert service.resume(runs.external_id)["next_action"] == "none"
    assert runs.transitions == [
        "planning",
        "corpus_review",
        "acquiring",
        "extracting",
        "indexing",
        "coverage_review",
        "synthesizing",
        "validating",
        "completed",
    ]


def test_an_interrupted_lock_is_completed_by_repeating_the_command():
    runs, _workflow, subjects, promotions, service = _service(
        subject_count=1,
        fail_seal_once=True,
    )
    service.start("recoverable curated seal", runs.external_id, run_mode="curated")
    service.prepare(runs.external_id)
    service.retain(runs.external_id, subjects[0])

    with pytest.raises(RuntimeError, match="seal interruption"):
        service.seal_acquisition(runs.external_id)

    assert runs.current.state == "indexing"
    assert promotions.get_active_seal(runs.run_id) is None
    resume = service.resume(runs.external_id)
    assert resume["next_action"] == f"frun seal-acquisition {runs.external_id}"
    with pytest.raises(CuratedRunError, match="no active completion membership"):
        service.finish(runs.external_id, outcome="satisfied")

    repaired = service.seal_acquisition(runs.external_id)
    assert repaired["state"] == "coverage_review"
    assert repaired["expected_asset_count"] == 1
    assert runs.transitions.count("extracting") == 1
    assert runs.transitions.count("indexing") == 1
    assert service.resume(runs.external_id)["next_action"] == (
        f"frun finish {runs.external_id} --outcome satisfied"
    )


@pytest.mark.parametrize(
    ("evidence", "said", "partial_is_possible"),
    [
        (CuratedEvidence(1, "partial", 1), "--outcome partial", True),
        (CuratedEvidence(1, "insufficient", 0), "--outcome partial", True),
        (CuratedEvidenceError("no page was usable"), "--outcome partial", True),
        (CuratedEvidenceNotNow("the model is down"), "again later", False),
    ],
)
def test_finish_depends_on_what_the_retained_sources_answer(
    evidence: Any, said: str, partial_is_possible: bool
) -> None:
    runs, _workflow, subjects, _promotions, service = _service(subject_count=1)
    service.start("unanswered", runs.external_id, run_mode="curated")
    service.prepare(runs.external_id)
    service.retain(runs.external_id, subjects[0])
    service.seal_acquisition(runs.external_id)
    service.evidence.result = evidence

    with pytest.raises(CuratedRunError, match=said):
        service.finish(runs.external_id, outcome="satisfied")
    assert runs.current.state == "coverage_review"
    if partial_is_possible:
        finished = service.finish(runs.external_id, outcome="partial")
        assert finished.run.state == "partial"
    else:
        with pytest.raises(CuratedRunError, match=said):
            service.finish(runs.external_id, outcome="partial")
        assert runs.current.state == "coverage_review"


def test_a_curated_run_has_its_objective_as_its_question() -> None:
    runs, _workflow, _subjects, _promotions, service = _service()
    service.start("Which port is used?", runs.external_id, run_mode="curated")
    assert [item["text"] for item in runs.spec["questions"]] == ["Which port is used?"]


def test_a_curated_run_with_unclear_dates_is_not_started() -> None:
    runs, _workflow, _subjects, _promotions, service = _service()
    runs.create = lambda *_args, **_kwargs: pytest.fail("the run was created")
    with pytest.raises(CuratedRunError, match="fresearch run --curated"):
        service.start("What changed since last week?", "fr_x", run_mode="curated")


def test_curated_commands_reject_autonomous_or_legacy_modes():
    runs, workflow, subjects, promotions, _service_value = _service(subject_count=1)
    runs.run_mode = "autonomous"
    service = _CuratedService(runs, workflow, promotions)

    with pytest.raises(CuratedRunError, match="not curated"):
        service.retain(runs.external_id, subjects[0])


class _DirectCursor:
    def __init__(self, connection):
        self.connection = connection
        self.row = None

    def execute(self, query, params=None):
        normalized = " ".join(query.split())
        self.connection.statements.append((normalized, params))
        if normalized.startswith("SELECT state,lifecycle_revision"):
            assert "FOR SHARE" in normalized
            self.row = (self.connection.state, self.connection.revision)
        elif normalized.startswith("SELECT id,run_id,operation,status,input"):
            self.row = None
        elif normalized.startswith("INSERT INTO research_invocations"):
            assert params is not None
            self.connection.insert_metadata = json.loads(params[-1])
            self.row = (self.connection.invocation_id,)
        else:
            raise AssertionError(normalized)

    def fetchone(self):
        return self.row


class _DirectRuns:
    def __init__(self, connection):
        self.connection = connection

    def append_event(self, *args, **kwargs):
        self.connection.event = (args, kwargs)

    def get_invocation_status(self, *, invocation_id):
        assert invocation_id == self.connection.invocation_id
        now = datetime.now(timezone.utc)
        return {
            "id": invocation_id,
            "run_id": self.connection.run_id,
            "parent_invocation_id": None,
            "external_invocation_id": "fc_direct",
            "operation": "fsearch",
            "status": "running",
            "lifecycle_revision": self.connection.revision,
            "input": {"query": "exact"},
            "output": None,
            "error": None,
            "metadata": self.connection.insert_metadata,
            "started_at": now,
            "completed_at": None,
            "created_at": now,
        }


class _DirectConnection:
    def __init__(self, *, state="acquiring", revision=7):
        self.run_id = uuid4()
        self.invocation_id = uuid4()
        self.state = state
        self.revision = revision
        self.statements = []
        self.insert_metadata = None
        self.event = None

    def cursor(self):
        return _DirectCursor(self)


class _DirectUow:
    def __init__(self, connection):
        self.connection = connection
        self.runs = _DirectRuns(connection)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None


def test_direct_invocation_locks_and_persists_exact_state_revision():
    connection = _DirectConnection()
    service = DirectInvocationService(lambda: _DirectUow(connection))

    record = service.begin(
        connection.run_id,
        "fc_direct",
        "fsearch",
        {"query": "exact"},
        actor_type="wrapper",
    )

    assert record.lifecycle_revision == 7
    assert record.metadata["lifecycle_state"] == "acquiring"
    assert record.metadata["lifecycle_revision"] == 7
    select_index = next(
        index
        for index, (statement, _params) in enumerate(connection.statements)
        if statement.startswith("SELECT state,lifecycle_revision")
    )
    insert_index = next(
        index
        for index, (statement, _params) in enumerate(connection.statements)
        if statement.startswith("INSERT INTO research_invocations")
    )
    assert select_index < insert_index
    assert connection.event is not None
    assert connection.event[1]["payload"]["lifecycle_state"] == "acquiring"
    assert connection.event[1]["payload"]["lifecycle_revision"] == 7


def test_direct_invocation_rejects_locked_ineligible_state_without_side_effects():
    connection = _DirectConnection(state="indexing")
    service = DirectInvocationService(lambda: _DirectUow(connection))

    with pytest.raises(InvocationError, match="state indexing"):
        service.begin(
            connection.run_id,
            "fc_direct",
            "fsearch",
            {"query": "exact"},
            actor_type="wrapper",
        )

    assert not any(
        statement.startswith("INSERT INTO research_invocations")
        for statement, _params in connection.statements
    )
    assert connection.event is None
