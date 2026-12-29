"""Durable provenance for structured semantic proposals."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import UUID

from .execution_policy import ExecutionModeError, ExecutionModePolicy, SemanticAuthority

if TYPE_CHECKING:
    from .authorized_semantic import HostArtifactSupplier

_SENSITIVE_KEY = re.compile(
    r"^(?:authorization|proxy[-_]authorization|cookie|set[-_]cookie|password|passwd|secret|client[-_]secret|api[-_]?key|apikey|access[-_]token|refresh[-_]token|auth[-_]token|token)$",
    re.IGNORECASE,
)
_BEARER = re.compile(r"(?i)(\bbearer\s+)[^\s,;]+")
_QUERY_SECRET = re.compile(
    r"(?i)([?&](?:api[_-]?key|access[_-]?token|refresh[_-]?token|token|password|secret|key)=)[^&#\s]+"
)
_URL_PASSWORD = re.compile(r"(://[^/@:\s\"'\\]*:)[^/\s\"'\\]+(?=@)")
# Page text reaches a prompt inside JSON, so a quote may have backslashes before it.
_QUOTE = r"\\*[\"']"
_ASSIGNMENT_SECRET = re.compile(
    rf"""(?ix)
    (                                     # the name, and what separates it
      (?<![\w-])
      (?: [\w-]*? (?: password | passwd | passphrase | pwd | [_-]pass | secret
                    | (?:api|access|private|secret)[_-]?key
                    | (?:access|refresh|auth|api|session|client)[_-]?token
                    | x-amz-(?:signature|credential) )
        | (?-i:[A-Z0-9_]+_TOKEN) | token )
      (?:{_QUOTE})? \s* (?: => | [:=] ) \s*
    | (?<![\w-]) [\w-]+ token (?:{_QUOTE})? \s* [:=] \s*  # may be a term, such as pad_token
      (?=(?:{_QUOTE})?(?=[^\s,;&\"'\\]{{7}})[^\s,;&\"'\\]*\d)
    | \b key \s* [:=] \s* (?=[^\s,;&]{{16}})  # too common a word to hide more
    )
    (?: (?P<quote>{_QUOTE}) .*? (?P=quote) | [^\s,;&]+ )"""
)
_AUTHORIZATION = re.compile(
    rf"(?i)(authorization(?:{_QUOTE})?\s*[:=]\s*(?:{_QUOTE})?"
    r"(?:basic|digest|token|apikey)\s+)[^\s\"'\\,;]+"
)
# A word without a digit is more likely to be the next word of a sentence.
_FLAG_SECRET = re.compile(
    r"(?i)(?<![\w-])(--[\w-]*(?:password|passwd|secret|token|api-key)\s+)"
    r"(?=\S*\d)[^\s\"'\\,;]+"
)
_COOKIE = re.compile(
    rf"(?i)(\bcookie(?:{_QUOTE})?\s*:\s*(?:{_QUOTE})?)(?=[\w.-]+=)[^\r\n\"'\\]+"
)
_PRIVATE_KEY = re.compile(
    r"(?s)(-----BEGIN [A-Z ]*PRIVATE KEY-----).{0,9999}?(-----END [A-Z ]*PRIVATE KEY-----)"
)
_KNOWN_KEY = re.compile(
    r"\b(?:sk-[\w-]{20,}|gh[pousr]_\w{36,}|github_pat_\w{20,}|AKIA[0-9A-Z]{16}"
    r"|xox[abprs]-[\w-]{10,}|AIza[\w-]{35}|glpat-[\w-]{20,}|hf_[A-Za-z0-9]{30,}"
    r"|npm_[A-Za-z0-9]{36}|eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]+)"
)

LOCAL_QUERY_PLANNER_AUTHORITY = "local-query-planner-v1"
LOCAL_QUERY_PLANNER_STAGES = frozenset({"planning", "adaptive_query_planning"})
LOCAL_QUERY_PLANNER_SCHEMA_NAME = "search-query-proposal-v1"
LOCAL_QUERY_PLANNER_SCHEMA_VERSION = 1
LOCAL_QUERY_PLANNER_PROMPT_VERSION = "search-query-proposal-v1"


class UnusableModelAnswer(RuntimeError):
    """The model answered, but not with something the code can accept."""


def _hide_value(match: re.Match[str]) -> str:
    quote = match["quote"] or ""
    return f"{match[1]}{quote}[REDACTED]{quote}"


def redact_sensitive(value: Any) -> Any:
    """Return a JSON-compatible value with credential material removed."""
    if isinstance(value, Mapping):
        return {
            str(key): "[REDACTED]"
            if _SENSITIVE_KEY.search(str(key))
            else redact_sensitive(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_sensitive(item) for item in value]
    if isinstance(value, str):
        text = _BEARER.sub(r"\1[REDACTED]", value)
        text = _QUERY_SECRET.sub(r"\1[REDACTED]", text)
        text = _URL_PASSWORD.sub(r"\1[REDACTED]", text)
        text = _AUTHORIZATION.sub(r"\1[REDACTED]", text)
        text = _FLAG_SECRET.sub(r"\1[REDACTED]", text)
        text = _COOKIE.sub(r"\1[REDACTED]", text)
        text = _PRIVATE_KEY.sub(r"\1[REDACTED]\2", text)
        text = _KNOWN_KEY.sub("[REDACTED]", text)
        return _ASSIGNMENT_SECRET.sub(_hide_value, text)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact_sensitive(str(value))


def _redact_schema(value: Any) -> Any:
    """Preserve schema property names while sanitizing embedded examples/defaults."""
    if isinstance(value, Mapping):
        return {str(key): _redact_schema(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_schema(item) for item in value]
    return redact_sensitive(value)


def _context_invocation_id(context: Mapping[str, Any]) -> UUID | None:
    """Normalize optional semantic invocation provenance to PostgreSQL UUID authority."""
    value = context.get("invocation_id")
    if value in (None, ""):
        return None
    if isinstance(value, UUID):
        return value
    return UUID(str(value))


def allow_only_ids(field: dict[str, Any], ids: Iterable[object]) -> None:
    """Limit an ID field of a reply schema, or a list of IDs, to ``ids``.

    Every model call that returns IDs uses this, so the server cannot produce an
    ID that was not offered. A prompt shows the model other IDs too, and without
    the limit it sometimes copies one of those.
    """
    allowed = list(dict.fromkeys(str(value) for value in ids))
    if field.get("type") == "array":
        field["maxItems"] = min(len(allowed), field.get("maxItems", len(allowed)))
        if not allowed:
            return
        field = field["items"]
    field["enum"] = allowed


def validate_structured_payload(
    value: Any, schema: Mapping[str, Any], path: str = "$"
) -> list[str]:
    """Validate the JSON-Schema subset used by current semantic contracts."""
    errors: list[str] = []
    expected = schema.get("type")
    types = (
        tuple(expected)
        if isinstance(expected, list)
        else (expected,)
        if expected
        else ()
    )
    matches = (
        ("object" in types and isinstance(value, dict))
        or ("array" in types and isinstance(value, list))
        or ("string" in types and isinstance(value, str))
        or ("boolean" in types and isinstance(value, bool))
        or (
            "integer" in types
            and isinstance(value, int)
            and not isinstance(value, bool)
        )
        or (
            "number" in types
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
        )
        or ("null" in types and value is None)
    )
    if types and not matches:
        return [f"{path}: expected {'|'.join(types)}"]
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: value is not in enum")
    if "const" in schema and value != schema["const"]:
        errors.append(f"{path}: must equal {schema['const']!r}")
    for keyword in ("oneOf", "anyOf"):
        if not schema.get(keyword):
            continue
        outcomes = [
            validate_structured_payload(value, option, path)
            for option in schema[keyword]
        ]
        matched = sum(not outcome for outcome in outcomes)
        if not matched:
            # Report the nearest option, so a retry is told what to correct.
            errors.extend(min(outcomes, key=len))
        elif keyword == "oneOf" and matched > 1:
            errors.append(f"{path}: matches more than one oneOf option")
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        for key in schema.get("required", []):
            if key not in value:
                errors.append(f"{path}: missing required field {key}")
        if schema.get("additionalProperties") is False:
            for key in set(value) - set(properties):
                errors.append(f"{path}: unexpected field {key}")
        for key, item in value.items():
            if key in properties:
                errors.extend(
                    validate_structured_payload(item, properties[key], f"{path}.{key}")
                )
    if isinstance(value, list):
        if "minItems" in schema and len(value) < int(schema["minItems"]):
            errors.append(f"{path}: fewer than minItems")
        if "maxItems" in schema and len(value) > int(schema["maxItems"]):
            errors.append(f"{path}: more than maxItems")
        if schema.get("items"):
            for index, item in enumerate(value):
                errors.extend(
                    validate_structured_payload(
                        item, schema["items"], f"{path}[{index}]"
                    )
                )
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: below minimum")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: above maximum")
    return errors


@dataclass(frozen=True)
class HostArtifactResult:
    value: dict[str, Any] | None
    provenance: dict[str, Any]
    attempts: tuple[dict[str, Any], ...]
    error: str = ""


class SemanticCallService:
    """Persist model calls and host-agent proposals through one validation path."""

    def __init__(
        self,
        uow_factory: Callable,
        host_artifact_supplier: HostArtifactSupplier | None = None,
    ):
        self.uow_factory = uow_factory
        self.execution_policy = ExecutionModePolicy()
        self.host_artifact_supplier = host_artifact_supplier

    def _authorize(
        self, context: Mapping[str, Any], authority: SemanticAuthority
    ) -> tuple[UUID, dict[str, Any]]:
        run_id = UUID(str(context.get("run_id")))
        if context.get("run_revision") is None:
            raise ValueError("semantic call context is missing: run_revision")
        with self.uow_factory() as uow:
            status = uow.runs.get_run_status(run_id=run_id)
        expected_revision = int(context["run_revision"])
        if status["lifecycle_revision"] != expected_revision:
            raise ValueError(
                "stale semantic decision revision: "
                f"expected {expected_revision}, current {status['lifecycle_revision']}"
            )
        self.execution_policy.authorize(status["execution_mode"], authority)
        return run_id, status

    def _authorize_local_query_planner(
        self,
        context: Mapping[str, Any],
        *,
        provider: str,
        endpoint_alias: str | None,
        prompt_version: str,
        schema: Mapping[str, Any],
        system_prompt_hash: str,
    ) -> tuple[UUID, dict[str, Any]]:
        """Authorize the narrow local query-planner capability at persistence."""

        from .query_policy import QUERY_PLANNER_SYSTEM_PROMPT, is_query_proposal_schema

        run_id, stage, schema_name, schema_version, _ = self._required_context(context)
        expected_system_prompt_hash = hashlib.sha256(
            QUERY_PLANNER_SYSTEM_PROMPT.encode("utf-8")
        ).hexdigest()
        properties = schema.get("properties")
        version_property = (
            properties.get("schema_version")
            if isinstance(properties, Mapping)
            else None
        )
        queries_property = (
            properties.get("queries") if isinstance(properties, Mapping) else None
        )
        contract_valid = (
            context.get("semantic_stage_authority") == LOCAL_QUERY_PLANNER_AUTHORITY
            and stage in LOCAL_QUERY_PLANNER_STAGES
            and context.get("artifact_type") == "search_query_proposal"
            and schema_name == LOCAL_QUERY_PLANNER_SCHEMA_NAME
            and schema_version == LOCAL_QUERY_PLANNER_SCHEMA_VERSION
            and provider == "local"
            and endpoint_alias == "local"
            and prompt_version == LOCAL_QUERY_PLANNER_PROMPT_VERSION
            and system_prompt_hash == expected_system_prompt_hash
            and is_query_proposal_schema(schema)
            and schema.get("$id") == LOCAL_QUERY_PLANNER_SCHEMA_NAME
            and schema.get("type") == "object"
            and schema.get("additionalProperties") is False
            and isinstance(version_property, Mapping)
            and version_property.get("const") == LOCAL_QUERY_PLANNER_SCHEMA_NAME
            and isinstance(queries_property, Mapping)
            and queries_property.get("type") == "array"
            and {"schema_version", "queries"}.issubset(
                set(schema.get("required") or ())
            )
        )
        if not contract_valid:
            raise ExecutionModeError(
                "local query-planner persistence contract is invalid"
            )
        with self.uow_factory() as uow:
            status = uow.runs.get_run_status(run_id=run_id)
        expected_revision = int(context["run_revision"])
        if status["lifecycle_revision"] != expected_revision:
            raise ValueError(
                "stale semantic decision revision: "
                f"expected {expected_revision}, current {status['lifecycle_revision']}"
            )
        if status["execution_mode"] != "agent_led":
            self.execution_policy.authorize(
                status["execution_mode"], SemanticAuthority.LOCAL_MODEL
            )
        return run_id, status

    @staticmethod
    def _required_context(
        context: Mapping[str, Any],
    ) -> tuple[UUID, str, str, int, str]:
        required = (
            "run_id",
            "stage",
            "schema_name",
            "schema_version",
            "idempotency_key",
        )
        missing = [name for name in required if context.get(name) in (None, "")]
        if missing:
            raise ValueError(f"semantic call context is missing: {', '.join(missing)}")
        schema_version = int(context["schema_version"])
        if schema_version < 1:
            raise ValueError("semantic schema version must be positive")
        return (
            UUID(str(context["run_id"])),
            str(context["stage"]),
            str(context["schema_name"]),
            schema_version,
            str(context["idempotency_key"]),
        )

    def _record_model_call(
        self,
        context: Mapping[str, Any],
        *,
        status: Mapping[str, Any],
        provider: str,
        requested_model: str,
        model_revision: str,
        endpoint_alias: str | None,
        prompt_version: str,
        prompt_hash: str,
        schema: Mapping[str, Any],
        input_token_estimate: int,
        system_prompt_hash: str = "",
        system_prompt: str = "",
        user_prompt: str = "",
    ) -> UUID:
        run_id, stage, schema_name, schema_version, idempotency_key = (
            self._required_context(context)
        )
        request = redact_sensitive(
            {
                "authority": SemanticAuthority.LOCAL_MODEL.value,
                "endpoint_alias": endpoint_alias,
                "prompt_hash": prompt_hash,
                "system_prompt_hash": system_prompt_hash,
                "schema_name": schema_name,
                "schema_version": schema_version,
                "input_artifact_ids": [
                    str(item) for item in context.get("input_artifact_ids", ())
                ],
                "input_token_estimate": input_token_estimate,
                "policy_version": context.get("policy_version"),
                "semantic_stage_authority": context.get("semantic_stage_authority"),
                "fallback_from_call_id": context.get("fallback_from_call_id"),
            }
        )
        request["schema"] = _redact_schema(schema)
        # Stored as sent. The gateway has removed the secrets; doing it again here
        # could change the text.
        request["system_prompt"] = system_prompt
        request["user_prompt"] = user_prompt
        with self.uow_factory() as uow:
            return uow.semantic_calls.record_semantic_call(
                run_id,
                stage,
                provider,
                requested_model,
                prompt_version,
                request,
                idempotency_key,
                invocation_id=_context_invocation_id(context),
                model_revision=model_revision,
                status="running",
                expected_revision=int(context["run_revision"]),
                expected_execution_mode=str(status["execution_mode"]),
            )

    def start_model_call(
        self,
        context: Mapping[str, Any],
        *,
        provider: str,
        requested_model: str,
        model_revision: str,
        endpoint_alias: str | None,
        prompt_version: str,
        prompt_hash: str,
        schema: Mapping[str, Any],
        input_token_estimate: int,
        system_prompt_hash: str = "",
        system_prompt: str = "",
        user_prompt: str = "",
    ) -> UUID:
        _run_id, status = self._authorize(context, SemanticAuthority.LOCAL_MODEL)
        return self._record_model_call(
            context,
            status=status,
            provider=provider,
            requested_model=requested_model,
            model_revision=model_revision,
            endpoint_alias=endpoint_alias,
            prompt_version=prompt_version,
            prompt_hash=prompt_hash,
            schema=schema,
            input_token_estimate=input_token_estimate,
            system_prompt_hash=system_prompt_hash,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
        )

    def start_local_query_planner_call(
        self,
        context: Mapping[str, Any],
        *,
        provider: str,
        requested_model: str,
        model_revision: str,
        endpoint_alias: str | None,
        prompt_version: str,
        prompt_hash: str,
        schema: Mapping[str, Any],
        input_token_estimate: int,
        system_prompt_hash: str = "",
        system_prompt: str = "",
        user_prompt: str = "",
    ) -> UUID:
        _run_id, status = self._authorize_local_query_planner(
            context,
            provider=provider,
            endpoint_alias=endpoint_alias,
            prompt_version=prompt_version,
            schema=schema,
            system_prompt_hash=system_prompt_hash,
        )
        return self._record_model_call(
            context,
            status=status,
            provider=provider,
            requested_model=requested_model,
            model_revision=model_revision,
            endpoint_alias=endpoint_alias,
            prompt_version=prompt_version,
            prompt_hash=prompt_hash,
            schema=schema,
            input_token_estimate=input_token_estimate,
            system_prompt_hash=system_prompt_hash,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
        )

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
        run_id, _stage, schema_name, schema_version, idempotency_key = (
            self._required_context(context)
        )
        response_metadata = redact_sensitive(
            {
                "provenance": provenance,
                "attempts": attempts,
                "attempt_count": len(attempts),
                "fallback_from_call_id": context.get("fallback_from_call_id"),
            }
        )
        artifact_ids = []
        with self.uow_factory() as uow:
            uow.semantic_calls.finalize_semantic_call(
                run_id,
                call_id,
                status,
                response_metadata,
                redact_sensitive(error) if error else None,
            )
            for artifact in artifacts:
                attempt_number = int(artifact["attempt"])
                artifact_ids.append(
                    uow.semantic_calls.record_semantic_artifact(
                        run_id,
                        call_id,
                        str(context.get("artifact_type") or schema_name),
                        schema_name,
                        schema_version,
                        redact_sensitive(artifact["payload"]),
                        f"{idempotency_key}:artifact:{attempt_number}",
                        validation_status="valid"
                        if not artifact.get("validation_errors")
                        else "invalid",
                        validation_errors=redact_sensitive(
                            artifact.get("validation_errors", [])
                        ),
                    )
                )
        return tuple(artifact_ids)

    def mark_fallback(
        self, run_id: UUID, call_id: UUID, *, provider: str, model: str
    ) -> None:
        with self.uow_factory() as uow:
            uow.semantic_calls.annotate_semantic_call(
                run_id,
                call_id,
                {
                    "fallback": {
                        "used": True,
                        "provider": provider,
                        "requested_model": model,
                    }
                },
            )

    def ingest_host_artifact(
        self,
        context: Mapping[str, Any],
        payload: dict[str, Any],
        schema: Mapping[str, Any],
        *,
        actor_identifier: str | None = None,
    ) -> HostArtifactResult:
        self._authorize(context, SemanticAuthority.HOST_AGENT)
        return self._ingest_supplied_artifact(
            context,
            payload,
            schema,
            authority=SemanticAuthority.HOST_AGENT,
            actor_identifier=actor_identifier,
        )

    def ingest_deterministic_fixture(
        self,
        context: Mapping[str, Any],
        payload: dict[str, Any],
        schema: Mapping[str, Any],
        *,
        actor_identifier: str | None = None,
    ) -> HostArtifactResult:
        self._authorize(context, SemanticAuthority.DETERMINISTIC_FIXTURE)
        return self._ingest_supplied_artifact(
            context,
            payload,
            schema,
            authority=SemanticAuthority.DETERMINISTIC_FIXTURE,
            actor_identifier=actor_identifier,
        )

    def _ingest_supplied_artifact(
        self,
        context: Mapping[str, Any],
        payload: dict[str, Any],
        schema: Mapping[str, Any],
        *,
        authority: SemanticAuthority,
        actor_identifier: str | None,
    ) -> HostArtifactResult:
        run_id, stage, schema_name, schema_version, idempotency_key = (
            self._required_context(context)
        )
        sanitized_payload = redact_sensitive(payload)
        validation_errors = validate_structured_payload(sanitized_payload, schema)
        request = redact_sensitive(
            {
                "authority": authority.value,
                "schema_name": schema_name,
                "schema_version": schema_version,
                "input_artifact_ids": [
                    str(item) for item in context.get("input_artifact_ids", ())
                ],
                "actor_identifier": actor_identifier,
                "policy_version": context.get("policy_version"),
                "semantic_stage_authority": context.get("semantic_stage_authority"),
            }
        )
        request["schema"] = _redact_schema(schema)
        with self.uow_factory() as uow:
            call_id = uow.semantic_calls.record_semantic_call(
                run_id,
                stage,
                authority.value,
                "",
                str(context.get("prompt_version") or f"{authority.value}-supplied"),
                request,
                idempotency_key,
                invocation_id=_context_invocation_id(context),
                status="running",
                expected_revision=int(context["run_revision"]),
                expected_execution_mode={
                    SemanticAuthority.HOST_AGENT: "agent_led",
                    SemanticAuthority.DETERMINISTIC_FIXTURE: "deterministic_debug",
                }[authority],
            )
            artifact_id = uow.semantic_calls.record_semantic_artifact(
                run_id,
                call_id,
                str(context.get("artifact_type") or schema_name),
                schema_name,
                schema_version,
                sanitized_payload,
                f"{idempotency_key}:artifact:1",
                validation_status="invalid" if validation_errors else "valid",
                validation_errors=redact_sensitive(validation_errors),
            )
            response_metadata = {
                "authority": authority.value,
                "actor_identifier": actor_identifier,
                "validation_errors": redact_sensitive(validation_errors),
                "transport_attempts": [],
                "semantic_coverage": (
                    "unassessed"
                    if authority == SemanticAuthority.DETERMINISTIC_FIXTURE
                    else "assessed"
                ),
            }
            supplied_metadata = context.get("supplied_response_metadata")
            if isinstance(supplied_metadata, Mapping):
                response_metadata.update(redact_sensitive(dict(supplied_metadata)))
            uow.semantic_calls.finalize_semantic_call(
                run_id,
                call_id,
                "failed" if validation_errors else "complete",
                response_metadata,
                "; ".join(validation_errors) if validation_errors else None,
            )
        provenance = {
            "semantic_call_id": str(call_id),
            "semantic_artifact_id": str(artifact_id),
            "authority": authority.value,
            "schema_name": schema_name,
            "schema_version": schema_version,
        }
        return HostArtifactResult(
            None if validation_errors else sanitized_payload,
            provenance,
            (),
            "; ".join(validation_errors),
        )

    def decide(
        self,
        context: Mapping[str, Any],
        schema: Mapping[str, Any],
        *,
        host_artifact: dict[str, Any] | None = None,
        deterministic_fixture: dict[str, Any] | None = None,
        local_decision: Callable[..., Any] | None = None,
        actor_identifier: str | None = None,
    ) -> Any:
        """Route one decision without allowing silent semantic-authority fallback."""
        run_id = UUID(str(context.get("run_id")))
        with self.uow_factory() as uow:
            status = uow.runs.get_run_status(run_id=run_id)
        authority = self.execution_policy.route(
            status["execution_mode"],
            host_artifact_supplied=host_artifact is not None,
            deterministic_fixture_supplied=deterministic_fixture is not None,
        )
        if authority == SemanticAuthority.HOST_AGENT:
            return self.ingest_host_artifact(
                context, host_artifact, schema, actor_identifier=actor_identifier
            )
        if authority == SemanticAuthority.DETERMINISTIC_FIXTURE:
            return self.ingest_deterministic_fixture(
                context,
                deterministic_fixture,
                schema,
                actor_identifier=actor_identifier,
            )
        if local_decision is None:
            raise ValueError(
                "autonomous_local semantic decisions require a local model stage"
            )
        return local_decision(
            semantic_persistence=self,
            semantic_context=dict(context),
        )

    def inspect(self, run_id: UUID, call_id: UUID) -> dict[str, Any]:
        with self.uow_factory() as uow:
            return uow.semantic_calls.get_semantic_call(run_id, call_id)


__all__ = [
    "HostArtifactResult",
    "LOCAL_QUERY_PLANNER_AUTHORITY",
    "LOCAL_QUERY_PLANNER_PROMPT_VERSION",
    "LOCAL_QUERY_PLANNER_SCHEMA_NAME",
    "LOCAL_QUERY_PLANNER_SCHEMA_VERSION",
    "LOCAL_QUERY_PLANNER_STAGES",
    "SemanticCallService",
    "redact_sensitive",
    "validate_structured_payload",
]
