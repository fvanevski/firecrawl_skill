"""Route structured semantic work through the run's persisted authority mode."""

from __future__ import annotations

import os
from collections.abc import Mapping
from copy import deepcopy
from typing import Any, Protocol
from uuid import UUID

from firecrawl_skill import model_gateway
from firecrawl_skill.model_gateway import StructuredResult

from .completion_provenance import (
    CompletionProvenanceError,
    rejected_citations,
    validate_citation_artifact,
)
from .execution_policy import ExecutionModeError
from .semantic_service import (
    LOCAL_QUERY_PLANNER_AUTHORITY,
    LOCAL_QUERY_PLANNER_STAGES,
    validate_structured_payload,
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


def _citation_verdict_schema(
    full_schema: Mapping[str, Any], expected_count: int
) -> dict[str, Any]:
    item_schema = full_schema["properties"]["validation_results"]["items"]
    properties = item_schema["properties"]
    verdict_item = {
        "type": "object",
        "required": ["status", "issue"],
        "properties": {
            "status": deepcopy(properties["status"]),
            "issue": deepcopy(properties["issue"]),
        },
        "additionalProperties": True,
    }
    if "oneOf" in item_schema:
        verdict_item["oneOf"] = deepcopy(item_schema["oneOf"])
    return {
        "type": "object",
        "required": ["validation_results"],
        "properties": {
            "validation_results": {
                "type": "array",
                "minItems": expected_count,
                "maxItems": expected_count,
                "items": verdict_item,
            }
        },
        "additionalProperties": True,
    }


def _bind_citation_verdicts(
    deterministic_fixture: Mapping[str, Any], verdict_payload: Mapping[str, Any]
) -> dict[str, Any]:
    expected = list(deterministic_fixture.get("validation_results", ()))
    verdicts = verdict_payload.get("validation_results")
    if not isinstance(verdicts, list):
        raise TypeError("citation verdict output is missing validation_results")
    if len(verdicts) != len(expected):
        raise ValueError(
            "citation verdict count mismatch: "
            f"expected {len(expected)}, got {len(verdicts)}"
        )

    canonical = deepcopy(dict(deterministic_fixture))
    canonical["validation_results"] = [
        {
            "section_id": identity["section_id"],
            "claim_id": identity["claim_id"],
            "passage_ids": list(identity["passage_ids"]),
            "status": verdict["status"],
            "issue": verdict["issue"],
        }
        for identity, verdict in zip(expected, verdicts, strict=True)
    ]
    return canonical


def _citation_identity_tuples(
    deterministic_fixture: Mapping[str, Any],
) -> set[tuple[str, str, tuple[str, ...]]]:
    return {
        (
            str(item["section_id"]),
            str(item["claim_id"]),
            tuple(sorted(str(value) for value in item["passage_ids"])),
        )
        for item in deterministic_fixture.get("validation_results", ())
    }


class _CitationPersistence:
    def __init__(
        self,
        delegate: Any,
        *,
        full_schema: Mapping[str, Any],
        deterministic_fixture: Mapping[str, Any],
    ) -> None:
        self.delegate = delegate
        self.full_schema = full_schema
        self.deterministic_fixture = deterministic_fixture

    def start_model_call(self, context: Mapping[str, Any], **kwargs: Any) -> UUID:
        return self.delegate.start_model_call(context, **kwargs)

    def finish_model_call(
        self,
        context: Mapping[str, Any],
        call_id: UUID,
        *,
        status: str,
        provenance: Mapping[str, Any],
        attempts: list[Mapping[str, Any]],
        artifacts: list[Mapping[str, Any]],
        error: str = "",
    ) -> tuple[UUID, ...]:
        transformed: list[dict[str, Any]] = []
        for artifact in artifacts:
            validation_errors = list(artifact.get("validation_errors", ()))
            try:
                payload = _bind_citation_verdicts(
                    self.deterministic_fixture,
                    artifact.get("payload") or {},
                )
                validation_errors.extend(
                    validate_structured_payload(payload, self.full_schema)
                )
            except (KeyError, TypeError, ValueError) as exc:
                payload = {"model_verdict": deepcopy(artifact.get("payload"))}
                validation_errors.append(
                    f"deterministic citation identity binding failed: {exc}"
                )
            transformed.append(
                {
                    **dict(artifact),
                    "payload": payload,
                    "validation_errors": validation_errors,
                }
            )

        persisted_status = status
        persisted_error = error
        if status == "complete" and (
            not transformed or transformed[-1]["validation_errors"]
        ):
            persisted_status = "failed"
            persisted_error = persisted_error or (
                "canonical citation artifact failed deterministic identity binding"
            )

        return self.delegate.finish_model_call(
            context,
            call_id,
            status=persisted_status,
            provenance={
                **dict(provenance),
                "citation_identity_binding": "deterministic",
            },
            attempts=attempts,
            artifacts=transformed,
            error=persisted_error,
        )


def _call_autonomous_citation(
    *,
    semantic_service: Any,
    semantic_context: dict[str, Any],
    deterministic_fixture: dict[str, Any],
    call_kwargs: dict[str, Any],
) -> StructuredResult:
    full_schema = call_kwargs["schema"]
    expected_count = len(deterministic_fixture.get("validation_results", ()))
    verdict_schema = _citation_verdict_schema(full_schema, expected_count)
    original_post_validate = call_kwargs.get("post_validate")

    def _validate_canonical(payload: Mapping[str, Any]) -> dict[str, Any]:
        canonical = _bind_citation_verdicts(deterministic_fixture, payload)
        validation_errors = validate_structured_payload(canonical, full_schema)
        if validation_errors:
            raise ValueError("; ".join(validation_errors[:10]))
        if original_post_validate is not None:
            original_post_validate(canonical)
        return canonical

    def _validate_verdicts(payload: dict[str, Any]) -> None:
        verdicts = payload.get("validation_results")
        if not isinstance(verdicts, list) or len(verdicts) != expected_count:
            raise ValueError(
                "citation verdict count mismatch: "
                f"expected {expected_count}, got "
                f"{len(verdicts) if isinstance(verdicts, list) else 'non-array'}"
            )
        _validate_canonical(payload)

    kwargs = dict(call_kwargs)
    kwargs["schema"] = verdict_schema
    kwargs["post_validate"] = _validate_verdicts
    kwargs["system_prompt"] = (
        str(call_kwargs["system_prompt"])
        + " Immutable citation identity is bound deterministically outside the model."
        + " Return only validation_results, with exactly one status/issue verdict"
        + " for each draft claim reference in traversal order. Do not reproduce"
        + " section_id, claim_id, or passage_ids."
    )
    kwargs["user_prompt"] = str(call_kwargs["user_prompt"])

    persistence = _CitationPersistence(
        semantic_service,
        full_schema=full_schema,
        deterministic_fixture=deterministic_fixture,
    )
    result = model_gateway.call_structured(
        **kwargs,
        semantic_persistence=persistence,
        semantic_context=semantic_context,
    )
    if result.error:
        return result

    rebound: dict[str, Any] = {}
    try:
        rebound = _bind_citation_verdicts(deterministic_fixture, result.value or {})
        validate_citation_artifact(
            rebound,
            _citation_identity_tuples(deterministic_fixture),
        )
        canonical = _validate_canonical(result.value or {})
    except (CompletionProvenanceError, KeyError, TypeError, ValueError) as exc:
        message = str(exc)
        if "citation-pass semantic validation failed" not in message:
            message = f"citation-pass semantic validation failed: {message}"
        return StructuredResult(
            None,
            {
                **dict(result.provenance),
                "citation_identity_binding": "deterministic",
                "rejected_citations": rejected_citations(rebound),
            },
            result.attempts,
            message,
            semantic_call_id=result.semantic_call_id,
            artifact_ids=result.artifact_ids,
        )

    return StructuredResult(
        canonical,
        {
            **dict(result.provenance),
            "citation_identity_binding": "deterministic",
        },
        result.attempts,
        semantic_call_id=result.semantic_call_id,
        artifact_ids=result.artifact_ids,
    )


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
        if semantic_context.get("stage") == "citation_pass":
            return _call_autonomous_citation(
                semantic_service=semantic_service,
                semantic_context=semantic_context,
                deterministic_fixture=deterministic_fixture,
                call_kwargs=dict(call_kwargs),
            )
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
