"""Route structured semantic work through the run's persisted authority mode."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any, Protocol
from uuid import UUID

from firecrawl_skill import model_gateway
from firecrawl_skill.model_gateway import StructuredResult

from .execution_policy import ExecutionModeError
from .semantic_service import (
    LOCAL_QUERY_PLANNER_AUTHORITY,
    LOCAL_QUERY_PLANNER_STAGES,
)


class HostArtifactSupplier(Protocol):
    def supply(
        self,
        *,
        semantic_context: dict[str, Any],
        schema: Mapping[str, Any],
        **call_kwargs: Any,
    ) -> StructuredResult:
        """Provide a genuinely external host-authored semantic artifact."""
        ...


class _LocalQueryPlannerPersistence:
    """Route query-planner persistence through the dedicated capability boundary."""

    def __init__(self, delegate: Any) -> None:
        self.delegate = delegate

    def start_model_call(self, context: Mapping[str, Any], **kwargs: Any) -> UUID:
        return self.delegate.start_local_query_planner_call(context, **kwargs)

    def finish_model_call(
        self,
        context: Mapping[str, Any],
        call_id: UUID,
        **kwargs: Any,
    ) -> tuple[UUID, ...]:
        return self.delegate.finish_model_call(context, call_id, **kwargs)


def call_local_structured(
    *,
    semantic_service: Any,
    semantic_context: dict[str, Any],
    deterministic_fixture: dict[str, Any],
    actor_identifier: str,
    **call_kwargs: Any,
) -> StructuredResult:
    """Execute local-only query planning under stage-scoped authority.

    Autonomous and agent-led production runs both use the configured local model;
    agent-led mode cannot substitute a host artifact for query planning. The
    global agent-led semantic policy remains unchanged for every other stage.
    The explicit deterministic-debug mode retains fixture authority.
    """

    stage = str(semantic_context.get("stage") or "")
    if stage not in LOCAL_QUERY_PLANNER_STAGES:
        raise ExecutionModeError(
            "local-only semantic authority is restricted to query-planning stages"
        )
    if call_kwargs.get("provider") != "local":
        raise ExecutionModeError("local query planning requires provider='local'")
    run_id = UUID(str(semantic_context["run_id"]))
    with semantic_service.uow_factory() as uow:
        status = uow.runs.get_run_status(run_id=run_id)
    mode = status["execution_mode"]
    if mode == "deterministic_debug":
        if os.environ.get("FIRECRAWL_RELEASE_DETERMINISTIC_FIXTURES") != "1":
            raise ExecutionModeError(
                "deterministic_debug requires an explicit deterministic fixture"
            )
        supplied_context = {
            **semantic_context,
            "supplied_response_metadata": {"not_invoked": True},
        }
        ingested = semantic_service.ingest_deterministic_fixture(
            supplied_context,
            deterministic_fixture,
            call_kwargs["schema"],
            actor_identifier=actor_identifier,
        )
        return _as_structured(ingested, ())
    if mode not in {"autonomous_local", "agent_led"}:
        raise ExecutionModeError(f"unsupported execution mode: {mode}")
    local_context = {
        **semantic_context,
        "semantic_stage_authority": LOCAL_QUERY_PLANNER_AUTHORITY,
    }
    return model_gateway.call_structured(
        **call_kwargs,
        semantic_persistence=_LocalQueryPlannerPersistence(semantic_service),
        semantic_context=local_context,
    )


def call_authorized_structured(
    *,
    semantic_service: Any,
    semantic_context: dict[str, Any],
    deterministic_fixture: dict[str, Any],
    actor_identifier: str,
    host_artifact_supplier: HostArtifactSupplier | None = None,
    **call_kwargs: Any,
) -> StructuredResult:
    run_id = UUID(str(semantic_context["run_id"]))
    with semantic_service.uow_factory() as uow:
        status = uow.runs.get_run_status(run_id=run_id)
    mode = status["execution_mode"]

    if mode == "autonomous_local":
        if semantic_context.get("stage") == "claim_binding":
            call_kwargs = {**call_kwargs, "expand_output_on_length": True}
        return model_gateway.call_structured(
            **call_kwargs,
            semantic_persistence=semantic_service,
            semantic_context=semantic_context,
        )

    if mode == "agent_led":
        if host_artifact_supplier is None:
            raise ExecutionModeError(
                "agent_led semantic decisions require an explicit HostArtifactSupplier"
            )
        generated = host_artifact_supplier.supply(
            semantic_context=semantic_context,
            **call_kwargs,
        )
        if generated.error:
            raise ExecutionModeError(
                f"agent_led host artifact supplier failed: {generated.error}"
            )
        if not generated.value:
            raise ExecutionModeError(
                "agent_led host artifact supplier returned no artifact"
            )
        supplied_context = {
            **semantic_context,
            "supplied_response_metadata": {
                "provenance": generated.provenance,
                "attempts": list(generated.attempts),
                "usage": generated.provenance.get("usage", {}),
            },
        }
        ingested = semantic_service.ingest_host_artifact(
            supplied_context,
            generated.value,
            call_kwargs["schema"],
            actor_identifier=actor_identifier,
        )
        return _as_structured(ingested, generated.attempts)

    if mode == "deterministic_debug":
        if os.environ.get("FIRECRAWL_RELEASE_DETERMINISTIC_FIXTURES") != "1":
            raise ExecutionModeError(
                "deterministic_debug requires an explicit deterministic fixture"
            )
        supplied_context = {
            **semantic_context,
            "supplied_response_metadata": {"not_invoked": True},
        }
        ingested = semantic_service.ingest_deterministic_fixture(
            supplied_context,
            deterministic_fixture,
            call_kwargs["schema"],
            actor_identifier=actor_identifier,
        )
        return _as_structured(ingested, ())

    raise ExecutionModeError(f"unsupported execution mode: {mode}")


def _as_structured(
    result: Any, attempts: tuple[Any, ...] | list[Any]
) -> StructuredResult:
    call_id = result.provenance.get("semantic_call_id")
    artifact_id = result.provenance.get("semantic_artifact_id")
    return StructuredResult(
        result.value,
        result.provenance,
        attempts,
        result.error or "",
        semantic_call_id=UUID(call_id) if call_id else None,
        artifact_ids=(UUID(artifact_id),) if artifact_id else (),
    )


__all__ = ["call_authorized_structured", "call_local_structured"]
