from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import cast


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS))


from firecrawl_skill.research_store.acquisition.service import AcquisitionService
from firecrawl_skill.research_store.assessment.coverage import CoverageService
from firecrawl_skill.research_store.config import StoreConfig
from firecrawl_skill.research_store.orchestrator import (
    OrchestratorConfig,
    ResearchOrchestrator,
)
from firecrawl_skill.research_store.run_service import ResearchRunService
from firecrawl_skill.research_store.strategy_service import StrategyRevisionService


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
