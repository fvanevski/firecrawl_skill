"""Model calls made by the workflow stages."""

from __future__ import annotations
import json
from contextlib import contextmanager
from types import MethodType
from uuid import UUID, uuid4
from firecrawl_skill import model_gateway
from firecrawl_skill.model_gateway import StructuredResult
from firecrawl_skill.research_store import authorized_semantic, lifecycle_guard
from firecrawl_skill.research_store.authorized_semantic import (
    call_authorized_structured,
)
from firecrawl_skill.research_store.lifecycle_guard import GuardedResearchRunService
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from firecrawl_skill.research_store.acquisition.service import AcquisitionService
from firecrawl_skill.research_store.assessment.coverage import CoverageService
from firecrawl_skill.research_store.config import StoreConfig
from firecrawl_skill.research_store.orchestrator import (
    OrchestratorConfig,
    ResearchOrchestrator,
)
from firecrawl_skill.research_store.run_service import ResearchRunService
from firecrawl_skill.research_store.strategy_service import StrategyRevisionService


@contextmanager
def _status_uow(execution_mode: str = "autonomous_local"):
    class Runs:
        @staticmethod
        def get_run_status(*, run_id):
            del run_id
            return {"execution_mode": execution_mode, "lifecycle_revision": 7}

    class Uow:
        runs = Runs()

    yield Uow()


class _SemanticRecorder:
    def __init__(self) -> None:
        self.started_schema = None
        self.finished_artifacts: list | None = None
        self.finished_status = None
        self.finished_provenance: dict | None = None
        self.host_artifact_supplier = None

    def uow_factory(self):
        return _status_uow()

    def start_model_call(self, context, **kwargs):
        del context
        self.started_schema = kwargs["schema"]
        return uuid4()

    def finish_model_call(
        self,
        context,
        call_id,
        *,
        status,
        provenance,
        attempts,
        artifacts,
        error="",
    ):
        del context, call_id, attempts, error
        self.finished_status = status
        self.finished_provenance = dict(provenance)
        self.finished_artifacts = list(artifacts)
        return tuple(uuid4() for _ in artifacts)


def _citation_schema() -> dict:
    return {
        "type": "object",
        "required": [
            "schema_version",
            "run_id",
            "evidence_packet_revision",
            "draft_revision",
            "pass_status",
            "validation_results",
            "invented_citations",
            "unsupported_claims",
            "entailment_mismatches",
        ],
        "properties": {
            "schema_version": {"type": "string"},
            "run_id": {"type": "string"},
            "evidence_packet_revision": {"type": "integer"},
            "draft_revision": {"type": "integer"},
            "pass_status": {"type": "string"},
            "validation_results": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": [
                        "section_id",
                        "claim_id",
                        "passage_ids",
                        "status",
                        "issue",
                    ],
                    "properties": {
                        "section_id": {"type": "string"},
                        "claim_id": {"type": "string"},
                        "passage_ids": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                        "status": {
                            "type": "string",
                            "enum": [
                                "valid",
                                "invalid",
                                "unsupported",
                                "entailment_mismatch",
                            ],
                        },
                        "issue": {"type": "string"},
                    },
                    "additionalProperties": False,
                },
            },
            "invented_citations": {"type": "array", "items": {"type": "object"}},
            "unsupported_claims": {"type": "array", "items": {"type": "object"}},
            "entailment_mismatches": {
                "type": "array",
                "items": {"type": "object"},
            },
        },
        "additionalProperties": False,
    }


def _citation_fixture(run_id: UUID) -> dict:
    return {
        "schema_version": "synthesis-citation-pass-v1",
        "run_id": str(run_id),
        "evidence_packet_revision": 3,
        "draft_revision": 1,
        "pass_status": "passed",
        "validation_results": [
            {
                "section_id": "section-1",
                "claim_id": "claim-1",
                "passage_ids": ["passage-1", "passage-2"],
                "status": "valid",
                "issue": "",
            }
        ],
        "invented_citations": [],
        "unsupported_claims": [],
        "entailment_mismatches": [],
    }


def test_json_decode_length_retry_expands_output_budget(monkeypatch):
    monkeypatch.setattr(
        model_gateway,
        "probe_local",
        lambda *_args, **_kwargs: {"status": "available"},
    )
    budgets = []
    responses = iter(
        [
            (
                {
                    "id": "attempt-1",
                    "model": "chat",
                    "choices": [
                        {
                            "finish_reason": "length",
                            "message": {"content": '{"ok":'},
                        }
                    ],
                    "usage": {"completion_tokens": 8},
                },
                "req-1",
                200,
            ),
            (
                {
                    "id": "attempt-2",
                    "model": "chat",
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"content": json.dumps({"ok": True})},
                        }
                    ],
                    "usage": {"completion_tokens": 3},
                },
                "req-2",
                200,
            ),
        ]
    )

    def fake_request(_url, payload, _headers, _timeout):
        budgets.append(payload["max_tokens"])
        return next(responses)

    monkeypatch.setattr(model_gateway, "_request_json", fake_request)
    result = model_gateway.call_structured(
        "local",
        "chat",
        "system",
        "user",
        {
            "type": "object",
            "required": ["ok"],
            "properties": {"ok": {"type": "boolean"}},
            "additionalProperties": False,
        },
        max_output_tokens=8,
        max_attempts=2,
        expand_output_on_length=True,
    )

    assert result.error == ""
    assert result.value == {"ok": True}
    assert budgets == [8, 16]
    assert result.attempts[0]["finish_reason"] == "length"


def test_wrong_alternative_is_retried_with_what_to_correct(monkeypatch):
    monkeypatch.setattr(
        model_gateway, "probe_local", lambda *_args, **_kwargs: {"status": "available"}
    )
    prompts = []

    def fake_request(_url, payload, _headers, _timeout):
        prompts.append(payload["messages"][1]["content"])
        relationship = "context" if len(prompts) == 1 else "supports"
        answer = {"claim_id": "a", "relationship": relationship}
        message = {"content": json.dumps(answer)}
        return {"choices": [{"finish_reason": "stop", "message": message}]}, "r", 200

    monkeypatch.setattr(model_gateway, "_request_json", fake_request)
    result = model_gateway.call_structured(
        "local",
        "chat",
        "system",
        "user",
        {
            "type": "object",
            "oneOf": [
                {
                    "properties": {
                        "claim_id": {"const": claim_id},
                        "relationship": {"const": relationship},
                    }
                }
                for claim_id, relationship in (("a", "supports"), ("b", "qualifies"))
            ],
        },
        max_attempts=2,
    )

    assert result.value == {"claim_id": "a", "relationship": "supports"}
    assert "$.relationship: must equal 'supports'" in prompts[1]


def test_alternatives_accept_any_match_but_one_of_needs_exactly_one():
    options = [{"type": "string"}, {"enum": ["x"]}, {"type": "null"}]
    validate = model_gateway.schema_errors

    assert validate("y", {"oneOf": options}) == []
    assert validate("x", {"oneOf": options}) == [
        "$: matches more than one oneOf option"
    ]
    assert validate("x", {"anyOf": options}) == []
    assert validate(3, {"anyOf": options}) != []


def test_claim_binding_forces_length_expansion(monkeypatch):
    service = _SemanticRecorder()
    captured = {}

    def fake_call(**kwargs):
        captured.update(kwargs)
        return StructuredResult({"evaluations": []}, {}, ())

    monkeypatch.setattr(authorized_semantic.model_gateway, "call_structured", fake_call)
    run_id = uuid4()
    result = call_authorized_structured(
        semantic_service=service,
        semantic_context={
            "run_id": str(run_id),
            "run_revision": 7,
            "stage": "claim_binding",
            "schema_name": "claim-binding-v1",
            "schema_version": 1,
            "idempotency_key": "binding-test",
        },
        deterministic_fixture={"evaluations": []},
        actor_identifier="test",
        provider="local",
        model="chat",
        schema={"type": "object"},
        system_prompt="system",
        user_prompt="user",
        max_output_tokens=1024,
        expand_output_on_length=False,
        prompt_version="test-v1",
    )

    assert result.error == ""
    assert captured["expand_output_on_length"] is True


def test_citation_model_supplies_verdicts_but_persisted_artifact_has_exact_ids(
    monkeypatch,
):
    service = _SemanticRecorder()
    run_id = uuid4()
    fixture = _citation_fixture(run_id)
    full_schema = _citation_schema()
    observed_model_schema = {}

    def fake_call(**kwargs):
        observed_model_schema.update(kwargs["schema"])
        persistence = kwargs["semantic_persistence"]
        context = kwargs["semantic_context"]
        call_id = persistence.start_model_call(
            context,
            provider="local",
            requested_model="chat",
            model_revision="",
            endpoint_alias="local",
            prompt_version="citation-v1",
            prompt_hash="hash",
            schema=kwargs["schema"],
            input_token_estimate=10,
        )
        verdict = {"validation_results": [{"status": "valid", "issue": ""}]}
        kwargs["post_validate"](verdict)
        artifact_ids = persistence.finish_model_call(
            context,
            call_id,
            status="complete",
            provenance={"provider": "local"},
            attempts=[],
            artifacts=[
                {
                    "attempt": 1,
                    "payload": verdict,
                    "validation_errors": [],
                }
            ],
        )
        return StructuredResult(
            verdict,
            {"provider": "local"},
            (),
            semantic_call_id=call_id,
            artifact_ids=artifact_ids,
        )

    monkeypatch.setattr(authorized_semantic.model_gateway, "call_structured", fake_call)
    result = call_authorized_structured(
        semantic_service=service,
        semantic_context={
            "run_id": str(run_id),
            "run_revision": 7,
            "stage": "citation_pass",
            "schema_name": "synthesis-citation-pass-v1",
            "schema_version": 1,
            "idempotency_key": "citation-test",
        },
        deterministic_fixture=fixture,
        actor_identifier="test",
        provider="local",
        model="chat",
        schema=full_schema,
        system_prompt="validate citations",
        user_prompt="draft references",
        prompt_version="citation-v1",
    )

    assert result.error == ""
    assert result.value == fixture
    assert result.provenance["citation_identity_binding"] == "deterministic"
    verdict_item = observed_model_schema["properties"]["validation_results"]["items"]
    assert set(verdict_item["properties"]) == {"status", "issue"}
    assert service.finished_status == "complete"
    assert service.finished_provenance is not None
    assert service.finished_provenance["citation_identity_binding"] == "deterministic"
    assert service.finished_artifacts is not None
    persisted = service.finished_artifacts[-1]["payload"]
    assert persisted == fixture
    assert persisted["validation_results"][0]["section_id"] == "section-1"
    assert persisted["validation_results"][0]["claim_id"] == "claim-1"
    assert persisted["validation_results"][0]["passage_ids"] == [
        "passage-1",
        "passage-2",
    ]


class _PreparedProvenance:
    def completion_fields(self):
        return {
            "source_manifest_sha256": "a" * 64,
            "answer_sha256": "b" * 64,
            "provenance_type": "authoritative",
            "completion_provenance": {"schema_version": "completion-v1"},
        }


@contextmanager
def _empty_uow():
    yield object()


def _guard_with_captured_commit():
    service = object.__new__(GuardedResearchRunService)
    service.uow_factory = _empty_uow
    service.policy_version = "run-state-v1"
    captured = {}

    def resolve_census(_self, _run_id, supplied, *, missing_reason):
        del supplied, missing_reason
        return {"schema_version": "terminal-state-census-v1", "available": True}

    def commit(_self, run_id, **kwargs):
        captured["run_id"] = run_id
        captured.update(kwargs)
        return {
            "transition_id": uuid4(),
            "event_id": uuid4(),
            "prior_state": "validating",
            "next_state": "completed",
            "lifecycle_revision": kwargs["expected_revision"] + 1,
            "reused": False,
            "terminal_decision_id": uuid4(),
        }

    service._resolve_state_census = MethodType(resolve_census, service)
    service.commit_terminal_decision = MethodType(commit, service)
    return service, captured


def test_local_model_objections_reach_the_caller(monkeypatch):
    run_id = uuid4()
    objection = {"status": "entailment_mismatch", "issue": "Invented date."}
    monkeypatch.setattr(
        model_gateway,
        "call_structured",
        lambda **_kwargs: StructuredResult({"validation_results": [objection]}, {}, ()),
    )

    result = call_authorized_structured(
        semantic_service=_SemanticRecorder(),
        semantic_context={"run_id": str(run_id), "stage": "citation_pass"},
        deterministic_fixture=_citation_fixture(run_id),
        actor_identifier="test",
        provider="local",
        schema=_citation_schema(),
        system_prompt="check",
        user_prompt="{}",
    )

    assert result.error is not None
    assert result.provenance["rejected_citations"] == [
        {"section_id": "section-1", "claim_id": "claim-1", "issue": "Invented date."}
    ]


def test_terminal_stage_completion_hydrates_authoritative_provenance(monkeypatch):
    service, captured = _guard_with_captured_commit()
    calls = []

    def load(_uow, run_id, *, for_update):
        calls.append((run_id, for_update))
        return _PreparedProvenance()

    monkeypatch.setattr(
        lifecycle_guard, "load_authoritative_completion_provenance", load
    )
    run_id = uuid4()
    result = service.complete(
        run_id,
        expected_revision=11,
        idempotency_key="terminal-stage-test",
        actor_type="orchestrator",
        actor_identifier="TerminalStage",
        reason="sufficient coverage",
        outcome="completed",
    )

    assert result.next_state == "completed"
    assert calls == [(run_id, False)]
    assert captured["completion"]["source_manifest_sha256"] == "a" * 64
    assert captured["completion"]["answer_sha256"] == "b" * 64
    assert captured["completion"]["provenance_type"] == "authoritative"
    assert captured["completion"]["completion_provenance"] == {
        "schema_version": "completion-v1"
    }


def test_other_completed_callers_are_not_auto_hydrated(monkeypatch):
    service, captured = _guard_with_captured_commit()

    def unexpected(*_args, **_kwargs):
        raise AssertionError("non-TerminalStage caller must not auto-load provenance")

    monkeypatch.setattr(
        lifecycle_guard,
        "load_authoritative_completion_provenance",
        unexpected,
    )
    run_id = uuid4()
    service.complete(
        run_id,
        expected_revision=4,
        idempotency_key="explicit-caller-test",
        actor_type="cli",
        actor_identifier="research-db",
        reason="operator completion",
        outcome="completed",
        completion={
            "source_manifest_sha256": "c" * 64,
            "answer_sha256": "d" * 64,
            "provenance_type": "authoritative",
            "completion_provenance": {"schema_version": "completion-v1"},
        },
    )

    assert captured["completion"]["source_manifest_sha256"] == "c" * 64
    assert captured["completion"]["answer_sha256"] == "d" * 64


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def test_orchestrator_propagates_supplier_to_semantic_stages():
    supplier = object()
    orchestrator = ResearchOrchestrator(
        run_service=cast(
            ResearchRunService,
            SimpleNamespace(uow_factory=lambda: None),
        ),
        coverage_service=cast(CoverageService, object()),
        strategy_service=cast(StrategyRevisionService, object()),
        acquisition_service=cast(AcquisitionService, object()),
        config=cast(StoreConfig, object()),
        corpus_service=object(),
        evidence_service=object(),
        orchestrator_config=OrchestratorConfig(host_artifact_supplier=supplier),
    )

    assert orchestrator._evidence_preparation.host_artifact_supplier is supplier
    assert orchestrator._synthesis.host_artifact_supplier is supplier


def test_model_gateway_retry_keeps_schema_constraint(monkeypatch):
    from firecrawl_skill import model_gateway

    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {"status": {"type": "string", "enum": ["ok"]}},
        "required": ["status"],
        "additionalProperties": False,
    }
    schema_echo = {
        "$schema": schema["$schema"],
        "description": "This is the schema, not an instance.",
        "properties": schema["properties"],
        "additionalProperties": False,
    }
    responses = iter(
        [
            (
                {
                    "id": "attempt-1",
                    "model": "chat",
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"content": json.dumps(schema_echo)},
                        }
                    ],
                    "usage": {},
                },
                "request-1",
                200,
            ),
            (
                {
                    "id": "attempt-2",
                    "model": "chat",
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"content": json.dumps({"status": "ok"})},
                        }
                    ],
                    "usage": {},
                },
                "request-2",
                200,
            ),
        ]
    )
    payloads = []

    def fake_request(_url, payload, _headers, _timeout):
        payloads.append(payload)
        return next(responses)

    monkeypatch.setattr(model_gateway, "_request_json", fake_request)
    monkeypatch.setattr(
        model_gateway,
        "probe_local",
        lambda *_args, **_kwargs: {"status": "available"},
    )

    result = model_gateway.call_structured(
        provider="local",
        model="chat",
        system_prompt="Return the required status object.",
        user_prompt="Produce the result.",
        schema=schema,
        max_attempts=2,
    )

    assert result.error == ""
    assert result.value == {"status": "ok"}
    assert [item["response_format"]["type"] for item in payloads] == [
        "json_schema",
        "json_schema",
    ]
    repair_prompt = payloads[1]["messages"][1]["content"]
    assert "Return only a JSON instance" in repair_prompt
    assert "matching this exact schema" not in repair_prompt
    assert '"properties":' not in repair_prompt
    assert '"additionalProperties": false' not in repair_prompt


def test_local_model_call_persists_policy_authority():
    from uuid import uuid4

    from firecrawl_skill.research_store.execution_policy import SemanticAuthority
    from firecrawl_skill.research_store.semantic_service import SemanticCallService

    class Runs:
        request = None

        def get_run_status(self, *, run_id):
            return {
                "lifecycle_revision": 1,
                "execution_mode": "autonomous_local",
            }

        def record_semantic_call(
            self,
            run_id,
            stage,
            provider,
            model,
            prompt_version,
            request,
            idempotency_key,
            **kwargs,
        ):
            self.request = request
            return uuid4()

    class UnitOfWork:
        def __init__(self, runs):
            self.runs = runs
            self.semantic_calls = runs

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    runs = Runs()
    service = SemanticCallService(lambda: UnitOfWork(runs))
    run_id = uuid4()

    service.start_model_call(
        {
            "run_id": str(run_id),
            "run_revision": 1,
            "stage": "draft",
            "schema_name": "synthesis-draft-v1",
            "schema_version": 1,
            "idempotency_key": "draft-call",
        },
        provider="local",
        requested_model="chat",
        model_revision="",
        endpoint_alias="local",
        prompt_version="v1",
        prompt_hash="abc",
        schema={"type": "object"},
        input_token_estimate=1,
    )

    assert runs.request is not None
    assert runs.request["authority"] == SemanticAuthority.LOCAL_MODEL.value
