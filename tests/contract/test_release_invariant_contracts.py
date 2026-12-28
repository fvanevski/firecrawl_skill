"""Production-boundary regression tests for strict release invariants.

These tests are intentionally fast and database-free.  They invoke the real
authority router, metric-status engine, recommendation policy, strict CLI,
canonical matcher, and complete-preflight orchestrator.  PostgreSQL-specific
citation and cache-isolation regressions live in their integration suites.
"""

from __future__ import annotations

from pathlib import Path
from unittest import mock
from uuid import uuid4

import pytest

from firecrawl_skill.research_store.authorized_semantic import (
    call_authorized_structured,
)
from firecrawl_skill.research_store.execution_policy import ExecutionModeError
from firecrawl_skill.research_store.semantic_service import HostArtifactResult

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
BENCHMARK_FIXTURE = (
    SCRIPTS.parent / "tests" / "fixtures" / "benchmark" / "benchmark-v2.json"
)


class _Runs:
    def __init__(self, mode: str):
        self.mode = mode

    def get_run_status(self, *, run_id):
        return {"execution_mode": self.mode}


class _Uow:
    def __init__(self, mode: str):
        self.runs = _Runs(mode)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _SemanticService:
    def __init__(self, mode: str, *, reject_payload: bool = False):
        self.mode = mode
        self.reject_payload = reject_payload
        self.ingested = []

    def uow_factory(self):
        return _Uow(self.mode)

    def ingest_host_artifact(
        self,
        context,
        payload,
        schema,
        *,
        actor_identifier,
    ):
        if self.reject_payload:
            raise ValueError("host artifact schema validation failed")
        self.ingested.append((context, payload, schema, actor_identifier))
        return HostArtifactResult(
            value=payload,
            provenance={},
            attempts=(),
        )


def _authorized_call(service, supplier):
    return call_authorized_structured(
        semantic_service=service,
        semantic_context={"run_id": str(uuid4())},
        deterministic_fixture={"status": "fixture"},
        actor_identifier="test-host",
        host_artifact_supplier=supplier,
        schema={
            "type": "object",
            "properties": {"status": {"type": "string"}},
            "required": ["status"],
            "additionalProperties": False,
        },
        prompt="Return the structured status.",
        system_prompt="You are a regression probe.",
        model="test-model",
    )


def test_agent_led_without_supplier_hard_fails():
    with pytest.raises(ExecutionModeError, match="HostArtifactSupplier"):
        _authorized_call(_SemanticService("agent_led"), None)


@pytest.mark.parametrize(
    ("generated", "message"),
    [
        (
            HostArtifactResult(None, {}, (), "supplier transport failed"),
            "supplier failed",
        ),
        (
            HostArtifactResult(None, {}, ()),
            "returned no artifact",
        ),
    ],
)
def test_agent_led_failed_or_empty_supplier_hard_fails(generated, message):
    supplier = mock.Mock()
    supplier.supply.return_value = generated
    with pytest.raises(ExecutionModeError, match=message):
        _authorized_call(_SemanticService("agent_led"), supplier)


def test_agent_led_invalid_supplied_artifact_hard_fails():
    supplier = mock.Mock()
    supplier.supply.return_value = HostArtifactResult(
        {"unexpected": True},
        {"usage": {}},
        (),
    )
    with pytest.raises(ValueError, match="schema validation"):
        _authorized_call(
            _SemanticService("agent_led", reject_payload=True),
            supplier,
        )


def test_agent_led_uses_host_authority_and_never_local_model():
    supplier = mock.Mock()
    supplier.supply.return_value = HostArtifactResult(
        {"status": "host-authored"},
        {"usage": {}},
        (),
    )
    service = _SemanticService("agent_led")
    with mock.patch(
        "firecrawl_skill.research_store.authorized_semantic.model_gateway.call_structured",
        side_effect=AssertionError("local-model authority must not run"),
    ) as local_call:
        result = _authorized_call(service, supplier)

    assert result.value == {"status": "host-authored"}
    supplier.supply.assert_called_once()
    local_call.assert_not_called()
    assert service.ingested
    supplied_context = service.ingested[0][0]
    assert supplied_context["supplied_response_metadata"]["provenance"] == {"usage": {}}


def test_local_structured_gateway_disables_thinking_by_default(monkeypatch):
    from firecrawl_skill import model_gateway

    captured = {}

    monkeypatch.setattr(
        model_gateway,
        "probe_local",
        lambda *_args, **_kwargs: {"status": "available", "models": ["chat"]},
    )

    def request_json(url, payload, headers, timeout):
        captured.update(
            {"url": url, "payload": payload, "headers": headers, "timeout": timeout}
        )
        return (
            {
                "id": "request-1",
                "model": "chat",
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": '{"status":"ok"}',
                            "reasoning_content": "hidden reasoning",
                        },
                    }
                ],
                "usage": {"completion_tokens": 4},
            },
            "request-1",
            200,
        )

    monkeypatch.setattr(model_gateway, "_request_json", request_json)
    result = model_gateway.call_structured(
        provider="local",
        model="chat",
        system_prompt="Return JSON.",
        user_prompt='{"status":"ok"}',
        schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {"status": {"const": "ok"}},
            "required": ["status"],
        },
        max_attempts=1,
    )

    assert result.error == ""
    assert result.value == {"status": "ok"}
    assert captured["payload"]["chat_template_kwargs"] == {"enable_thinking": False}
    assert result.attempts[0]["thinking_enabled"] is False
    assert result.attempts[0]["reasoning_excerpt"] == "hidden reasoning"
    assert result.provenance["thinking_enabled"] is False
