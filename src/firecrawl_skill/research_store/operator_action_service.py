"""Durable operator-action policy for genuine human research decisions."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

from .asset_promotion_service import AssetPromotionService
from .candidate_budget_outcomes import CandidateBudgetAdmissionContext
from .candidate_policy_service import CandidatePolicyError, CandidatePolicyService
from .coverage_gap_authority import (
    CoverageGapAuthorityError,
    active_coverage_gap,
    coverage_gap_authority,
)
from .research_controller_contract import (
    CONTROLLER_POLICY_SCHEMA_VERSION,
    DELIVERY_SELF_SYNTHESIZED,
    validate_delivery_mode,
)
from .run_service import RunStatus

OPERATOR_ACTION_SCHEMA_VERSION = "operator-action-v1"
OPERATOR_ACTION_POLICY_VERSION = "operator-action-policy-v1"

ACTION_BUDGET = "candidate_budget_authorization"
ACTION_CURATION = "curation_selection_required"
ACTION_SCOPE = "material_scope_change_required"
ACTION_SEMANTIC = "semantic_resolution_required"
ACTION_MANUAL = "manual_environment_resolution"

ACTION_KINDS = frozenset(
    {ACTION_BUDGET, ACTION_CURATION, ACTION_SCOPE, ACTION_SEMANTIC, ACTION_MANUAL}
)


class OperatorActionError(RuntimeError):
    """A requested operator action is invalid or no longer authoritative."""


class StaleOperatorActionError(OperatorActionError):
    """The action was proposed against authority that has since changed."""


class OperatorActionConflictError(OperatorActionError):
    """The action is already resolved with different semantics."""


@dataclass(frozen=True)
class OperatorActionRecord:
    id: UUID
    action_id: str
    run_id: UUID
    public_run_id: str
    lifecycle_revision: int
    kind: str
    status: str
    policy_version: str
    authority_fingerprint: str
    creation_payload: Mapping[str, Any]
    created_at: Any
    resolution_id: UUID | None = None
    resolution_actor: str | None = None
    resolution_reason: str | None = None
    resolution_payload: Mapping[str, Any] | None = None
    resolved_at: Any | None = None

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> OperatorActionRecord:
        return cls(
            id=UUID(str(value["id"])),
            action_id=str(value["external_action_id"]),
            run_id=UUID(str(value["run_id"])),
            public_run_id=str(value["run_external_id"]),
            lifecycle_revision=int(value["lifecycle_revision"]),
            kind=str(value["action_kind"]),
            status=str(value["status"]),
            policy_version=str(value["policy_version"]),
            authority_fingerprint=str(value["authority_fingerprint"]),
            creation_payload=dict(value.get("creation_payload") or {}),
            created_at=value.get("created_at"),
            resolution_id=(
                UUID(str(value["resolution_id"]))
                if value.get("resolution_id") is not None
                else None
            ),
            resolution_actor=(
                str(value["resolution_actor"])
                if value.get("resolution_actor") is not None
                else None
            ),
            resolution_reason=(
                str(value["resolution_reason"])
                if value.get("resolution_reason") is not None
                else None
            ),
            resolution_payload=dict(value.get("resolution_payload") or {}),
            resolved_at=value.get("resolved_at"),
        )

    def to_public_dict(self) -> dict[str, Any]:
        public_payload = dict(self.creation_payload.get("public") or {})
        result: dict[str, Any] = {
            "schema_version": OPERATOR_ACTION_SCHEMA_VERSION,
            "action_id": self.action_id,
            "run_id": self.public_run_id,
            "kind": self.kind,
            "status": self.status,
            "public_payload": public_payload,
            "created_at": _public_timestamp(self.created_at),
            "resolved_at": _public_timestamp(self.resolved_at),
        }
        if self.status != "pending":
            result["resolution"] = {
                "actor": self.resolution_actor,
                "reason": self.resolution_reason,
                "payload": dict(self.resolution_payload or {}),
            }
        return result


def validate_public_action_id(value: str) -> str:
    if not isinstance(value, str) or not value.startswith("oa_"):
        raise ValueError("operator action ID must use public oa_<uuid> form")
    raw = value[3:]
    if len(raw) != 32 or raw != raw.lower():
        raise ValueError("operator action ID must use public oa_<uuid> form")
    try:
        UUID(hex=raw)
    except ValueError as exc:
        raise ValueError("operator action ID must use public oa_<uuid> form") from exc
    return value


def _canonical_sha256(value: Any) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _public_timestamp(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    isoformat = getattr(value, "isoformat", None)
    if callable(isoformat):
        return str(isoformat())
    raise TypeError("operator action timestamp must be a datetime, string, or null")


class OperatorActionService:
    """Persist and resolve human-only decisions without exposing generated policy inputs."""

    def __init__(
        self,
        uow_factory: Any,
        *,
        candidate_policy: CandidatePolicyService | None = None,
        promotion_service: AssetPromotionService | None = None,
    ) -> None:
        self.uow_factory = uow_factory
        self.candidate_policy = candidate_policy or CandidatePolicyService(uow_factory)
        self.promotion_service = promotion_service or AssetPromotionService(uow_factory)

    @staticmethod
    def _require_text(value: str, field: str) -> str:
        normalized = " ".join(str(value).split())
        if not normalized:
            raise ValueError(f"{field} is required")
        return normalized

    def describe(self, action_id: str) -> OperatorActionRecord:
        action_id = validate_public_action_id(action_id)
        with self.uow_factory() as uow:
            return OperatorActionRecord.from_mapping(
                uow.operator_actions.get_action(external_action_id=action_id)
            )

    def active_for_run(self, status: RunStatus) -> OperatorActionRecord | None:
        with self.uow_factory() as uow:
            raw = uow.operator_actions.pending_for_run(status.id, for_update=True)
            if raw is None:
                return None
            action = OperatorActionRecord.from_mapping(raw)
            locked_status = RunStatus.from_mapping(
                uow.runs.get_run_status(run_id=status.id)
            )
            stale_reason = self._stale_reason(uow, action, locked_status)
            if stale_reason is None:
                return action
            self._supersede(uow, action, stale_reason)
            uow.commit()
            return None

    def curation_completed(self, status: RunStatus) -> bool:
        with self.uow_factory() as uow:
            with uow.connection.cursor() as cursor:
                cursor.execute(
                    """SELECT policy_version,resolution_payload
                       FROM operator_actions
                       WHERE run_id=%s AND lifecycle_revision=%s
                         AND action_kind=%s AND status='resolved'
                       ORDER BY resolved_at DESC,id DESC
                       LIMIT 1""",
                    (status.id, status.lifecycle_revision, ACTION_CURATION),
                )
                row = cursor.fetchone()
            if row is None:
                return False
            if str(row[0]) != OPERATOR_ACTION_POLICY_VERSION:
                raise OperatorActionError(
                    "resolved curation authority uses a stale operator-action policy version"
                )
            resolution = row[1] or {}
            if not isinstance(resolution, Mapping):
                raise OperatorActionError("resolved curation authority is malformed")
            retained_values = resolution.get("retained_subject_ids")
            if (
                resolution.get("decision") != "curated"
                or resolution.get("reject_rest") is not True
                or not isinstance(retained_values, list)
                or not retained_values
            ):
                raise OperatorActionError("resolved curation authority is malformed")
            retained_ids = {str(value) for value in retained_values}
            if len(retained_ids) != len(retained_values):
                raise OperatorActionError("resolved curation authority is malformed")
            census = self.promotion_service.curation_census(
                uow,
                status.id,
                lifecycle_revision=status.lifecycle_revision,
                for_update=False,
            )
            current = {
                str(item["subject_id"]): str(item["current_stage"]) for item in census
            }
            return set(current) == retained_ids and all(
                stage == "retained" for stage in current.values()
            )

    def ensure_budget_action(
        self,
        status: RunStatus,
        context: CandidateBudgetAdmissionContext,
    ) -> OperatorActionRecord:
        if (
            context.run_id != status.id
            or context.lifecycle_revision != status.lifecycle_revision
        ):
            raise StaleOperatorActionError(
                "candidate-budget action does not match the current run revision"
            )
        with self.uow_factory() as uow:
            unresolved = self.candidate_policy.require_soft_override_action_binding(
                uow,
                status.id,
                context.check_id,
                status.lifecycle_revision,
                context.scope_fingerprint,
                context.violated_limits,
            )
            limits, explanation = self.candidate_policy.describe_soft_limits(
                uow, context.check_id, unresolved
            )
            payload = {
                "internal": {
                    "check_id": str(context.check_id),
                    "soft_limits": list(unresolved),
                    "scope_fingerprint": context.scope_fingerprint,
                },
                "public": {
                    "authorization_required": True,
                    "reason": f"{explanation}. Approve to continue anyway.",
                    "exceeded_limits": limits,
                },
            }
            action = self._ensure_action(
                uow,
                status,
                ACTION_BUDGET,
                context.scope_fingerprint,
                payload,
            )
            uow.commit()
            return action

    def ensure_coverage_gap_action(
        self,
        status: RunStatus,
        gap: Mapping[str, Any],
    ) -> OperatorActionRecord:
        try:
            contract = coverage_gap_authority(gap.get("kind"))
        except CoverageGapAuthorityError as exc:
            raise OperatorActionError(str(exc)) from exc
        with self.uow_factory() as uow, uow.connection.cursor() as cursor:
            state, revision = uow.runs._lock_workflow_run(cursor, status.id)
            if int(revision) != status.lifecycle_revision or str(state) != status.state:
                raise StaleOperatorActionError(
                    "coverage-gap action does not match current lifecycle authority"
                )
            spec = uow.runs.get_research_spec(status.id)
            try:
                active_gap = active_coverage_gap(uow, status.id, contract.kind)
            except CoverageGapAuthorityError as exc:
                raise OperatorActionError(str(exc)) from exc
            if active_gap != dict(gap):
                raise StaleOperatorActionError(
                    "coverage-gap authority changed before action persistence"
                )
            spec_id = str(spec["id"]) if spec else None
            spec_revision = int(spec["spec_revision"]) if spec else None
            fingerprint = _canonical_sha256(
                {
                    "gap": active_gap,
                    "spec_id": spec_id,
                    "spec_revision": spec_revision,
                }
            )
            payload = {
                "internal": {
                    "gap": active_gap,
                    "spec_id": spec_id,
                    "spec_revision": spec_revision,
                },
                "public": {
                    "scope_change_required": True,
                    "gap_kind": contract.kind,
                    "reason": contract.operator_reason,
                },
            }
            action = self._ensure_action(
                uow, status, ACTION_SCOPE, fingerprint, payload
            )
            uow.commit()
            return action

    def ensure_curation_action(self, status: RunStatus) -> OperatorActionRecord:
        with self.uow_factory() as uow:
            census = self.promotion_service.curation_census(
                uow,
                status.id,
                lifecycle_revision=status.lifecycle_revision,
                for_update=True,
            )
            if not census:
                raise OperatorActionError(
                    "curated selection requires at least one authoritative asset subject"
                )
            fingerprint = _canonical_sha256(census)
            payload = {
                "internal": {"census": census},
                "public": {
                    "subjects": [
                        {
                            "subject_id": item["subject_id"],
                            "snapshot_id": item["snapshot_id"],
                            "role": item["role"],
                        }
                        for item in census
                    ],
                    "reject_rest_required": True,
                },
            }
            action = self._ensure_action(
                uow, status, ACTION_CURATION, fingerprint, payload
            )
            uow.commit()
            return action

    def ensure_semantic_resolution_action(
        self,
        status: RunStatus,
        *,
        intent: Mapping[str, Any],
        semantic_provenance: Mapping[str, Any],
        planning_invocation_id: str,
    ) -> OperatorActionRecord:
        from .smart_objective_intent import ambiguity_resolution_contract

        if str(intent.get("objective") or "") != status.objective:
            raise OperatorActionError(
                "semantic resolution proposal does not preserve the exact run objective"
            )
        if not planning_invocation_id.startswith("fc_"):
            raise OperatorActionError(
                "semantic resolution proposal is missing planning invocation authority"
            )
        if not semantic_provenance.get("semantic_call_id"):
            raise OperatorActionError(
                "semantic resolution proposal is missing semantic-call provenance"
            )
        public = ambiguity_resolution_contract(intent, objective=status.objective)
        internal = {
            "objective": status.objective,
            "intent": dict(intent),
            "semantic_provenance": dict(semantic_provenance),
            "planning_invocation_id": planning_invocation_id,
        }
        fingerprint = _canonical_sha256(internal)
        payload = {"internal": internal, "public": public}
        with self.uow_factory() as uow:
            with uow.connection.cursor() as cursor:
                cursor.execute(
                    """SELECT external_action_id FROM operator_actions
                       WHERE run_id=%s AND lifecycle_revision=%s
                         AND action_kind=%s AND policy_version=%s
                       ORDER BY created_at,id
                       LIMIT 2""",
                    (
                        status.id,
                        status.lifecycle_revision,
                        ACTION_SEMANTIC,
                        OPERATOR_ACTION_POLICY_VERSION,
                    ),
                )
                existing_ids = [str(row[0]) for row in cursor.fetchall()]
            if len(existing_ids) > 1:
                raise OperatorActionConflictError(
                    "multiple semantic resolution authorities exist for one run revision"
                )
            if existing_ids:
                existing = OperatorActionRecord.from_mapping(
                    uow.operator_actions.get_action(
                        external_action_id=existing_ids[0], for_update=True
                    )
                )
                locked_status = RunStatus.from_mapping(
                    uow.runs.get_run_status(run_id=status.id)
                )
                stale_reason = self._stale_reason(uow, existing, locked_status)
                if stale_reason is not None:
                    raise StaleOperatorActionError(stale_reason)
                if existing.status in {"pending", "resolved"}:
                    return existing
                raise OperatorActionConflictError(
                    "semantic resolution authority is no longer reusable for this run revision"
                )
            action = self._ensure_action(
                uow, status, ACTION_SEMANTIC, fingerprint, payload
            )
            uow.commit()
            return action

    def semantic_resolution_for_run(
        self, status: RunStatus
    ) -> OperatorActionRecord | None:
        with self.uow_factory() as uow, uow.connection.cursor() as cursor:
            cursor.execute(
                """SELECT external_action_id FROM operator_actions
                   WHERE run_id=%s AND lifecycle_revision=%s
                     AND action_kind=%s AND status='resolved'
                   ORDER BY resolved_at DESC,id DESC
                   LIMIT 2""",
                (status.id, status.lifecycle_revision, ACTION_SEMANTIC),
            )
            rows = [str(row[0]) for row in cursor.fetchall()]
            if not rows:
                return None
            if len(rows) > 1:
                raise OperatorActionError(
                    "multiple resolved semantic actions exist for one run revision"
                )
            action = OperatorActionRecord.from_mapping(
                uow.operator_actions.get_action(external_action_id=rows[0])
            )
            stale_reason = self._stale_reason(uow, action, status)
            if stale_reason is not None:
                raise StaleOperatorActionError(stale_reason)
            resolution = dict(action.resolution_payload or {})
            if resolution != {"decision": "accepted_proposed_intent"}:
                raise OperatorActionError(
                    "resolved semantic authority has contradictory resolution semantics"
                )
            return action

    def semantic_fork_child_for_run(self, status: RunStatus) -> str | None:
        with self.uow_factory() as uow, uow.connection.cursor() as cursor:
            cursor.execute(
                """SELECT external_action_id FROM operator_actions
                   WHERE run_id=%s AND lifecycle_revision=%s
                     AND action_kind=%s AND status='resolved'
                   ORDER BY resolved_at DESC,id DESC
                   LIMIT 2""",
                (status.id, status.lifecycle_revision, ACTION_SEMANTIC),
            )
            rows = [str(row[0]) for row in cursor.fetchall()]
            if not rows:
                return None
            if len(rows) > 1:
                raise OperatorActionError(
                    "multiple resolved semantic actions exist for one run revision"
                )
            action = OperatorActionRecord.from_mapping(
                uow.operator_actions.get_action(external_action_id=rows[0])
            )
            stale_reason = self._stale_reason(uow, action, status)
            if stale_reason is not None:
                raise StaleOperatorActionError(stale_reason)
            resolution = dict(action.resolution_payload or {})
            if resolution.get("decision") != "forked":
                return None
            child_run_id = str(resolution.get("child_run_id") or "")
            if not child_run_id.startswith("fr_"):
                raise OperatorActionError(
                    "forked semantic authority has malformed child-run identity"
                )
            return child_run_id

    def approve(
        self,
        action_id: str,
        *,
        reason: str,
        authorized_by: str,
    ) -> OperatorActionRecord:
        reason = self._require_text(reason, "approval reason")
        authorized_by = self._require_text(authorized_by, "authorizing actor")
        action_id = validate_public_action_id(action_id)
        with self.uow_factory() as uow:
            action = self._locked_action(uow, action_id, ACTION_BUDGET)
            expected_resolution = {"decision": "approved"}
            if action.status == "resolved":
                return self._reuse_resolution(
                    action,
                    actor=authorized_by,
                    reason=reason,
                    payload=expected_resolution,
                )
            internal = dict(action.creation_payload.get("internal") or {})
            check_id = UUID(str(internal.get("check_id")))
            soft_limits = tuple(str(item) for item in internal.get("soft_limits") or ())
            fingerprint = str(internal.get("scope_fingerprint") or "")
            self.candidate_policy.require_soft_override_action_binding(
                uow,
                action.run_id,
                check_id,
                action.lifecycle_revision,
                fingerprint,
                soft_limits,
            )
            self.candidate_policy.record_action_overrides(
                uow,
                action.run_id,
                check_id,
                soft_limits,
                reason=reason,
                author=authorized_by,
            )
            resolved = self._resolve(
                uow,
                action,
                actor=authorized_by,
                reason=reason,
                payload=expected_resolution,
            )
            uow.commit()
            return resolved

    def resolve_semantic(
        self,
        action_id: str,
        *,
        accept_proposed_intent: bool,
        reason: str,
        authorized_by: str,
    ) -> OperatorActionRecord:
        reason = self._require_text(reason, "semantic-resolution reason")
        authorized_by = self._require_text(authorized_by, "authorizing actor")
        if not accept_proposed_intent:
            raise OperatorActionError(
                "semantic resolution requires --accept-proposed-intent; use fork for material scope change"
            )
        action_id = validate_public_action_id(action_id)
        expected_resolution = {"decision": "accepted_proposed_intent"}
        with self.uow_factory() as uow:
            action = self._locked_action(uow, action_id, ACTION_SEMANTIC)
            if action.status == "resolved":
                return self._reuse_resolution(
                    action,
                    actor=authorized_by,
                    reason=reason,
                    payload=expected_resolution,
                )
            internal = dict(action.creation_payload.get("internal") or {})
            from .smart_objective_intent import ambiguity_resolution_contract

            ambiguity_resolution_contract(
                dict(internal.get("intent") or {}),
                objective=str(internal.get("objective") or ""),
            )
            resolved = self._resolve(
                uow,
                action,
                actor=authorized_by,
                reason=reason,
                payload=expected_resolution,
            )
            uow.commit()
            return resolved

    def curate(
        self,
        action_id: str,
        *,
        retain_subject_ids: Sequence[UUID],
        reject_rest: bool,
        reason: str,
        authorized_by: str,
    ) -> OperatorActionRecord:
        reason = self._require_text(reason, "curation reason")
        authorized_by = self._require_text(authorized_by, "authorizing actor")
        if not reject_rest:
            raise OperatorActionError(
                "curation submission must disposition the full action census with --reject-rest"
            )
        retain = tuple(UUID(str(item)) for item in retain_subject_ids)
        if not retain:
            raise OperatorActionError("curation must retain at least one subject")
        if len(set(retain)) != len(retain):
            raise OperatorActionError("curation contains duplicate retained subjects")
        action_id = validate_public_action_id(action_id)
        expected_resolution = {
            "decision": "curated",
            "retained_subject_ids": sorted(str(item) for item in retain),
            "reject_rest": True,
        }
        with self.uow_factory() as uow:
            action = self._locked_action(uow, action_id, ACTION_CURATION)
            if action.status == "resolved":
                return self._reuse_resolution(
                    action,
                    actor=authorized_by,
                    reason=reason,
                    payload=expected_resolution,
                )
            census = self.promotion_service.curation_census(
                uow,
                action.run_id,
                lifecycle_revision=action.lifecycle_revision,
                for_update=True,
            )
            if _canonical_sha256(census) != action.authority_fingerprint:
                raise StaleOperatorActionError(
                    "curation subject membership changed after action creation"
                )
            allowed = {UUID(str(item["subject_id"])) for item in census}
            unknown = set(retain) - allowed
            if unknown:
                raise OperatorActionError(
                    "curation contains subject(s) outside the exact action census"
                )
            self.promotion_service.apply_curated_selection(
                uow,
                action.run_id,
                lifecycle_revision=action.lifecycle_revision,
                retain_subject_ids=set(retain),
                reason=reason,
                actor_identifier=authorized_by,
            )
            resolved = self._resolve(
                uow,
                action,
                actor=authorized_by,
                reason=reason,
                payload=expected_resolution,
            )
            uow.commit()
            return resolved

    def fork(
        self,
        action_id: str,
        revised_objective: str,
        *,
        reason: str,
        authorized_by: str,
    ) -> tuple[OperatorActionRecord, str]:
        revised_objective = self._require_text(revised_objective, "revised objective")
        reason = self._require_text(reason, "scope-change reason")
        authorized_by = self._require_text(authorized_by, "authorizing actor")
        action_id = validate_public_action_id(action_id)
        with self.uow_factory() as uow:
            action = self._locked_action(
                uow, action_id, (ACTION_SCOPE, ACTION_SEMANTIC)
            )
            if action.status == "resolved":
                payload = dict(action.resolution_payload or {})
                if (
                    action.resolution_actor == authorized_by
                    and action.resolution_reason == reason
                    and payload.get("decision") == "forked"
                    and payload.get("child_objective") == revised_objective
                    and str(payload.get("child_run_id") or "").startswith("fr_")
                ):
                    return action, str(payload["child_run_id"])
                raise OperatorActionConflictError(
                    f"operator action {action_id} is already resolved with different semantics"
                )
            parent = uow.runs.get_run_status(run_id=action.run_id)
            if revised_objective == " ".join(str(parent["objective"]).split()):
                raise OperatorActionError(
                    "fork requires a materially revised objective/scope; unchanged scope stays on the parent run"
                )
            stale_reason = self._stale_reason(
                uow, action, RunStatus.from_mapping(parent)
            )
            if stale_reason is not None:
                raise StaleOperatorActionError(stale_reason)
            internal = dict(action.creation_payload.get("internal") or {})
            parent_spec_id = (
                UUID(str(internal["spec_id"])) if internal.get("spec_id") else None
            )
            parent_spec_revision = (
                int(internal["spec_revision"])
                if internal.get("spec_revision") is not None
                else None
            )
            parent_policy = self._controller_policy_for_run(uow, action.run_id)
            child_external_id = f"fr_{uuid4().hex}"
            execution_mode = str(parent["execution_mode"])
            child_id = uow.runs.start_run(
                revised_objective,
                {
                    "external_run_id": child_external_id,
                    "execution_mode": execution_mode,
                    "metadata": {
                        "controller": "research-controller-v1",
                        "retained_only": parent_policy["retained_only"],
                        "curated": parent_policy["curated"],
                        "run_mode": (
                            "curated" if parent_policy["curated"] else "autonomous"
                        ),
                        "lineage_parent_run_id": action.public_run_id,
                        "lineage_operator_action_id": action.action_id,
                        "delivery_mode": parent_policy["delivery_mode"],
                    },
                },
            )
            uow.runs.append_event(
                child_id,
                "run_started",
                "operator",
                f"operator-action:fork:{action.action_id}:run-started",
                actor_identifier=authorized_by,
                payload={
                    "objective": revised_objective,
                    "execution_mode": execution_mode,
                    "policy_version": "run-state-v1",
                },
            )
            uow.runs.append_event(
                child_id,
                "controller.policy_recorded",
                "controller",
                f"controller:policy:{child_id}",
                actor_identifier="ResearchWorkflowController",
                payload={
                    "schema_version": CONTROLLER_POLICY_SCHEMA_VERSION,
                    "retained_only": parent_policy["retained_only"],
                    "curated": parent_policy["curated"],
                    "evaluated_at": self._utc_now_iso(),
                    "delivery_mode": parent_policy["delivery_mode"],
                },
            )
            uow.operator_actions.record_lineage(
                child_run_id=child_id,
                parent_run_id=action.run_id,
                operator_action_id=action.id,
                parent_spec_id=parent_spec_id,
                parent_spec_revision=parent_spec_revision,
                reason=reason,
                child_objective=revised_objective,
            )
            resolved = self._resolve(
                uow,
                action,
                actor=authorized_by,
                reason=reason,
                payload={
                    "decision": "forked",
                    "child_run_id": child_external_id,
                    "parent_run_id": action.public_run_id,
                    "child_objective": revised_objective,
                },
            )
            uow.commit()
            return resolved, child_external_id

    def _ensure_action(
        self,
        uow: Any,
        status: RunStatus,
        kind: str,
        fingerprint: str,
        payload: dict[str, Any],
    ) -> OperatorActionRecord:
        if kind not in ACTION_KINDS:
            raise OperatorActionError(f"unsupported operator action kind: {kind}")
        pending = uow.operator_actions.pending_for_run(status.id, for_update=True)
        if pending is not None:
            current = OperatorActionRecord.from_mapping(pending)
            locked_status = RunStatus.from_mapping(
                uow.runs.get_run_status(run_id=status.id)
            )
            if (
                locked_status.lifecycle_revision != status.lifecycle_revision
                or locked_status.state != status.state
            ):
                raise StaleOperatorActionError(
                    "operator action request does not match current lifecycle authority"
                )
            stale_reason = self._stale_reason(uow, current, locked_status)
            if stale_reason is None:
                if (
                    current.kind == kind
                    and current.policy_version == OPERATOR_ACTION_POLICY_VERSION
                    and current.authority_fingerprint == fingerprint
                    and dict(current.creation_payload) == payload
                ):
                    return current
                raise OperatorActionConflictError(
                    "a different valid pending operator action already exists for this run"
                )
            self._supersede(uow, current, stale_reason)
        action_id = f"oa_{uuid4().hex}"
        creation_sha256 = _canonical_sha256(payload)
        raw = uow.operator_actions.create_action(
            external_action_id=action_id,
            run_id=status.id,
            lifecycle_revision=status.lifecycle_revision,
            action_kind=kind,
            policy_version=OPERATOR_ACTION_POLICY_VERSION,
            authority_fingerprint=fingerprint,
            creation_payload=payload,
            creation_sha256=creation_sha256,
        )
        action = OperatorActionRecord.from_mapping(raw)
        if action.status != "pending":
            raise OperatorActionConflictError(
                f"operator action identity {action.action_id} is already {action.status}"
            )
        return action

    def _locked_action(
        self,
        uow: Any,
        action_id: str,
        expected_kind: str | Sequence[str],
    ) -> OperatorActionRecord:
        raw = uow.operator_actions.get_action(
            external_action_id=action_id, for_update=True
        )
        action = OperatorActionRecord.from_mapping(raw)
        expected_kinds = (
            {expected_kind} if isinstance(expected_kind, str) else set(expected_kind)
        )
        if action.kind not in expected_kinds:
            expected = ", ".join(sorted(expected_kinds))
            raise OperatorActionError(
                f"operator action {action_id} is {action.kind}, not one of {expected}"
            )
        if action.status == "superseded":
            raise OperatorActionConflictError(
                f"operator action {action_id} is already superseded"
            )
        if action.status == "pending":
            status = RunStatus.from_mapping(
                uow.runs.get_run_status(run_id=action.run_id)
            )
            stale_reason = self._stale_reason(uow, action, status)
            if stale_reason is not None:
                raise StaleOperatorActionError(stale_reason)
        return action

    @staticmethod
    def _reuse_resolution(
        action: OperatorActionRecord,
        *,
        actor: str,
        reason: str,
        payload: Mapping[str, Any],
    ) -> OperatorActionRecord:
        if (
            action.status == "resolved"
            and action.resolution_actor == actor
            and action.resolution_reason == reason
            and dict(action.resolution_payload or {}) == dict(payload)
        ):
            return action
        raise OperatorActionConflictError(
            f"operator action {action.action_id} is already resolved with different semantics"
        )

    def _stale_reason(
        self,
        uow: Any,
        action: OperatorActionRecord,
        status: RunStatus,
    ) -> str | None:
        if action.lifecycle_revision != status.lifecycle_revision:
            return (
                "operator action lifecycle revision is stale: "
                f"action={action.lifecycle_revision}, current={status.lifecycle_revision}"
            )
        if action.policy_version != OPERATOR_ACTION_POLICY_VERSION:
            return (
                "operator action policy version is stale: "
                f"action={action.policy_version}, "
                f"current={OPERATOR_ACTION_POLICY_VERSION}"
            )
        if action.kind == ACTION_BUDGET:
            internal = dict(action.creation_payload.get("internal") or {})
            try:
                self.candidate_policy.require_soft_override_action_binding(
                    uow,
                    action.run_id,
                    UUID(str(internal.get("check_id"))),
                    action.lifecycle_revision,
                    str(internal.get("scope_fingerprint") or ""),
                    tuple(str(item) for item in internal.get("soft_limits") or ()),
                )
            except (CandidatePolicyError, TypeError, ValueError) as exc:
                return f"candidate-budget authority changed: {exc}"
            return None
        if action.kind == ACTION_CURATION:
            try:
                census = self.promotion_service.curation_census(
                    uow,
                    action.run_id,
                    lifecycle_revision=action.lifecycle_revision,
                    for_update=False,
                )
            except (KeyError, RuntimeError, ValueError) as exc:
                return f"curation authority changed: {exc}"
            if _canonical_sha256(census) != action.authority_fingerprint:
                return "curation subject membership changed after action creation"
            return None
        if action.kind == ACTION_SEMANTIC:
            internal = dict(action.creation_payload.get("internal") or {})
            if str(internal.get("objective") or "") != status.objective:
                return "semantic resolution objective changed after action creation"
            intent = internal.get("intent")
            if not isinstance(intent, Mapping):
                return "semantic resolution intent is malformed"
            if str(intent.get("objective") or "") != status.objective:
                return "semantic resolution intent no longer matches the run objective"
            if not str(internal.get("planning_invocation_id") or "").startswith("fc_"):
                return "semantic resolution planning invocation authority is malformed"
            semantic_provenance = internal.get("semantic_provenance")
            if not isinstance(
                semantic_provenance, Mapping
            ) or not semantic_provenance.get("semantic_call_id"):
                return "semantic resolution provenance is malformed"
            return None
        if action.kind == ACTION_SCOPE:
            internal = dict(action.creation_payload.get("internal") or {})
            persisted_gap = internal.get("gap")
            if not isinstance(persisted_gap, Mapping):
                return "coverage-gap action has malformed persisted authority"
            try:
                contract = coverage_gap_authority(persisted_gap.get("kind"))
                active_gap = active_coverage_gap(uow, action.run_id, contract.kind)
            except CoverageGapAuthorityError as exc:
                return f"coverage-gap authority changed: {exc}"
            spec = uow.runs.get_research_spec(action.run_id)
            current = _canonical_sha256(
                {
                    "gap": active_gap,
                    "spec_id": str(spec["id"]) if spec else None,
                    "spec_revision": int(spec["spec_revision"]) if spec else None,
                }
            )
            if active_gap is None or current != action.authority_fingerprint:
                return "coverage-gap authority changed after action creation"
            if active_gap != dict(persisted_gap):
                return "coverage gap changed after action creation"
            return None
        return None

    def _resolve(
        self,
        uow: Any,
        action: OperatorActionRecord,
        *,
        actor: str,
        reason: str,
        payload: dict[str, Any],
    ) -> OperatorActionRecord:
        resolution_sha256 = _canonical_sha256(
            {
                "action_id": action.action_id,
                "actor": actor,
                "reason": reason,
                "payload": payload,
            }
        )
        raw = uow.operator_actions.finish_action(
            action.id,
            status="resolved",
            resolution_id=uuid4(),
            resolution_actor=actor,
            resolution_reason=reason,
            resolution_payload=payload,
            resolution_sha256=resolution_sha256,
        )
        return OperatorActionRecord.from_mapping(raw)

    def _supersede(
        self,
        uow: Any,
        action: OperatorActionRecord,
        reason: str,
    ) -> OperatorActionRecord:
        raw = uow.operator_actions.finish_action(
            action.id,
            status="superseded",
            resolution_id=uuid4(),
            resolution_actor="controller",
            resolution_reason=reason,
            resolution_payload={"decision": "superseded"},
            resolution_sha256=_canonical_sha256(
                {
                    "action_id": action.action_id,
                    "decision": "superseded",
                    "reason": reason,
                }
            ),
        )
        return OperatorActionRecord.from_mapping(raw)

    @staticmethod
    def _controller_policy_for_run(uow: Any, run_id: UUID) -> dict[str, Any]:
        events = uow.runs.list_events(
            run_id,
            event_type="controller.policy_recorded",
            limit=2,
            offset=0,
        )
        if len(events) != 1:
            raise OperatorActionError(
                "scope-fork parent has no unique canonical controller policy"
            )
        payload = events[0].get("payload") or {}
        if not isinstance(payload, Mapping):
            raise OperatorActionError(
                "scope-fork parent controller policy is malformed"
            )
        if payload.get("schema_version") != CONTROLLER_POLICY_SCHEMA_VERSION:
            raise OperatorActionError(
                "scope-fork parent controller policy is malformed"
            )
        retained_only = payload.get("retained_only")
        curated = payload.get("curated")
        if not isinstance(retained_only, bool) or not isinstance(curated, bool):
            raise OperatorActionError(
                "scope-fork parent controller policy is malformed"
            )
        try:
            delivery_mode = validate_delivery_mode(
                str(payload.get("delivery_mode", DELIVERY_SELF_SYNTHESIZED))
            )
        except ValueError as exc:
            raise OperatorActionError(
                "scope-fork parent controller delivery mode is malformed"
            ) from exc
        return {
            "retained_only": retained_only,
            "curated": curated,
            "delivery_mode": delivery_mode,
        }

    @staticmethod
    def _utc_now_iso() -> str:
        from datetime import datetime, timezone

        return datetime.now(timezone.utc).isoformat()


__all__ = [
    "ACTION_BUDGET",
    "ACTION_CURATION",
    "ACTION_MANUAL",
    "ACTION_SCOPE",
    "ACTION_SEMANTIC",
    "OPERATOR_ACTION_POLICY_VERSION",
    "OPERATOR_ACTION_SCHEMA_VERSION",
    "OperatorActionConflictError",
    "OperatorActionError",
    "OperatorActionRecord",
    "OperatorActionService",
    "StaleOperatorActionError",
    "validate_public_action_id",
]
