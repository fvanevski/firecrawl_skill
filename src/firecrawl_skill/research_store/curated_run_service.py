"""Explicit autonomous/curated run commands over PostgreSQL authority."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from firecrawl_skill.research_domain.registry import serialize_model

from .asset_promotion_service import AssetMembershipSeal, AssetPromotionService
from .candidate_policy_service import CandidatePolicyError, decision_error_message
from .curated_evidence_service import CuratedEvidenceError, CuratedEvidenceNotNow
from .evidence_lock import lock_evidence
from .fallback_temporal_spec import (
    FallbackTemporalError,
    materialize_smart_fallback_spec,
)
from .run_service import TERMINAL_STATES, ResearchRunService, RunStateError, RunStatus
from .workflow_service import WorkflowBoundaryError, WorkflowOperationService

logger = logging.getLogger(__name__)

RUN_MODES = frozenset({"autonomous", "curated"})
LEGACY_RUN_MODE = "legacy_unspecified"


# Sealing takes the pages in these stages; the others are unread or dropped.
_ANSWERABLE_STAGES = frozenset({"retained", "evidence_eligible", "completion_critical"})


class CuratedRunError(WorkflowBoundaryError):
    """An explicit curated-run command violates run-mode policy."""


@dataclass(frozen=True)
class RunModeStatus:
    run: RunStatus
    run_mode: str

    def to_dict(self) -> dict[str, Any]:
        result = self.run.to_dict()
        result["run_mode"] = self.run_mode
        return result


class CuratedRunService:
    """Coordinate explicit direct-acquisition and curation commands."""

    def __init__(
        self,
        run_service: ResearchRunService,
        workflow_service: WorkflowOperationService,
        promotion_service: AssetPromotionService | Any,
        evidence_service: Callable[[], Any] | None = None,
    ) -> None:
        self.run_service = run_service
        self.workflow_service = workflow_service
        self.promotion_service = promotion_service
        self.evidence_service = evidence_service
        self.uow_factory = run_service.uow_factory

    @staticmethod
    def _validate_run_mode(run_mode: str) -> str:
        normalized = run_mode.strip().lower()
        if normalized not in RUN_MODES:
            raise ValueError(
                f"unsupported run mode {run_mode!r}; expected autonomous or curated"
            )
        return normalized

    def start(
        self,
        objective: str,
        external_id: str,
        *,
        run_mode: str,
        execution_mode: str = "autonomous_local",
        idempotency_key: str | None = None,
    ) -> RunModeStatus:
        normalized_mode = self._validate_run_mode(run_mode)
        spec = None
        if normalized_mode == "curated":
            try:
                spec = materialize_smart_fallback_spec(
                    objective,
                    execution_mode=execution_mode,
                    evaluated_at=datetime.now(timezone.utc),
                )
            except FallbackTemporalError as exc:
                raise CuratedRunError(
                    "frun does not understand the dates in this objective; use "
                    "'fresearch run --curated', which asks the model to read them"
                ) from exc
        status = self.run_service.create(
            objective,
            external_id,
            execution_mode=execution_mode,
            idempotency_key=idempotency_key,
            actor_type="cli",
            actor_identifier="frun",
            metadata={"run_mode": normalized_mode},
        )
        if spec is not None:
            # The objective is the question that the chosen pages have to answer.
            self.run_service.record_research_spec(status.id, serialize_model(spec))
        return RunModeStatus(status, self.mode(status.id))

    def mode(self, run_id: UUID) -> str:
        with self.uow_factory() as uow, uow.connection.cursor() as cursor:
            cursor.execute(
                "SELECT metadata->>'run_mode' FROM research_runs WHERE id=%s",
                (run_id,),
            )
            row = cursor.fetchone()
        if row is None:
            raise KeyError(run_id)
        value = row[0]
        if value is None:
            return LEGACY_RUN_MODE
        normalized = str(value)
        if normalized not in RUN_MODES:
            raise CuratedRunError(
                f"run {run_id} has unsupported persisted run mode {normalized!r}"
            )
        return normalized

    def status(self, external_run_id: str) -> RunModeStatus:
        status = self.run_service.status(external_id=external_run_id)
        return RunModeStatus(status, self.mode(status.id))

    def _require_curated(self, external_run_id: str) -> RunStatus:
        mode_status = self.status(external_run_id)
        if mode_status.run_mode != "curated":
            raise CuratedRunError(
                f"run {external_run_id} is {mode_status.run_mode}, not curated; "
                "assets, retain, reject and seal-acquisition are curated-only commands"
            )
        return mode_status.run

    def prepare(
        self,
        external_run_id: str,
        *,
        idempotency_key: str | None = None,
    ) -> RunModeStatus:
        status = self.workflow_service.prepare_run(
            external_run_id,
            idempotency_key=idempotency_key,
        )
        return RunModeStatus(status, self.mode(status.id))

    def assets(self, external_run_id: str) -> dict[str, Any]:
        status = self._require_curated(external_run_id)
        assets = self.promotion_service.list_assets(status.id)
        return {
            "run_id": str(status.id),
            "external_id": status.external_id,
            "state": status.state,
            "lifecycle_revision": status.lifecycle_revision,
            "run_mode": "curated",
            "asset_count": len(assets),
            "assets": assets,
        }

    def retain(
        self,
        external_run_id: str,
        subject_id: UUID,
        *,
        reason: str = "operator retained asset for curated completion",
    ) -> dict[str, Any]:
        status = self._require_curated(external_run_id)
        if status.state != "acquiring":
            raise CuratedRunError(
                f"cannot retain assets while run {external_run_id} is in "
                f"state {status.state}; retain or reject before seal-acquisition"
            )
        if any(
            asset["id"] == str(subject_id) and asset["current_stage"] == "rejected"
            for asset in self.promotion_service.list_assets(status.id)
        ):
            raise CuratedRunError(f"page {subject_id} was rejected; that is final")
        return self.promotion_service.promote(
            subject_id,
            "retained",
            expected_lifecycle_revision=status.lifecycle_revision,
            expected_run_id=status.id,
            actor_type="operator",
            actor_identifier="frun",
            policy_version="curated-run-v1",
            reason_code="curated_asset_retained",
            reason=reason,
        )

    def reject(
        self,
        external_run_id: str,
        subject_id: UUID,
        *,
        reason: str,
    ) -> dict[str, Any]:
        if not reason.strip():
            raise ValueError("rejection reason is required")
        status = self._require_curated(external_run_id)
        if status.state != "acquiring":
            raise CuratedRunError(
                f"cannot reject assets while run {external_run_id} is in "
                f"state {status.state}; retain or reject before seal-acquisition"
            )
        return self.promotion_service.reject(
            subject_id,
            expected_lifecycle_revision=status.lifecycle_revision,
            expected_run_id=status.id,
            actor_type="operator",
            actor_identifier="frun",
            policy_version="curated-run-v1",
            reason_code="curated_asset_rejected",
            reason=reason,
        )

    def _commit_preview_guarded_extracting(
        self,
        external_run_id: str,
        status: RunStatus,
        preview_check_id: UUID,
    ) -> RunStatus:
        policy = self.promotion_service.candidate_policy_service
        budget = self.promotion_service.candidate_budget
        try:
            with self.uow_factory() as uow, uow.connection.cursor() as cursor:
                policy.require_matching_completion_admission_preview(
                    uow,
                    cursor,
                    status.id,
                    status.lifecycle_revision,
                    budget,
                    preview_check_id,
                )
                uow.runs.apply_run_transition(
                    status.id,
                    "extracting",
                    status.lifecycle_revision,
                    f"curated:seal-acquisition:{external_run_id}:to:extracting",
                    "wrapper",
                    self.run_service.policy_version,
                    permitted_prior_states=frozenset({"acquiring"}),
                    actor_identifier="firecrawl-skill",
                    event_type="run.wrapper.extracting",
                    reason="operator explicitly sealed direct acquisition",
                    completion={},
                )
        except CandidatePolicyError as exc:
            raise CuratedRunError(str(exc)) from exc
        except ValueError as exc:
            raise CuratedRunError(str(exc)) from exc
        return self.run_service.status(run_id=status.id)

    def seal_acquisition(self, external_run_id: str) -> dict[str, Any]:
        status = self._require_curated(external_run_id)
        if status.state == "coverage_review":
            seal = self.promotion_service.get_active_seal(status.id)
            if seal is not None:
                return self._seal_result(status, seal)
        if not any(
            asset["current_stage"] in _ANSWERABLE_STAGES
            for asset in self.promotion_service.list_assets(status.id)
        ):
            raise CuratedRunError(
                f"run {external_run_id} has no page to answer from; read one with "
                f"'fscrape <url> --research-run-id {external_run_id}' or retain one "
                f"that 'frun assets {external_run_id}' lists"
            )
        preview_check_id: UUID | None = None
        if status.state == "acquiring":
            preview = self.promotion_service.candidate_policy_service.evaluate_completion_admission_preview(
                status.id,
                status.lifecycle_revision,
                self.promotion_service.candidate_budget,
            )
            if not preview.accepted:
                raise CuratedRunError(decision_error_message(preview))
            preview_check_id = preview.check_id
            status = self._commit_preview_guarded_extracting(
                external_run_id,
                status,
                preview_check_id,
            )

        status = self.workflow_service.seal_acquisition(
            external_run_id,
            idempotency_key=f"curated:seal-acquisition:{external_run_id}",
        )
        if preview_check_id is None and status.state == "indexing":
            try:
                preview_check_id = self.promotion_service.candidate_policy_service.find_matching_completion_admission_preview(
                    status.id,
                    status.lifecycle_revision,
                    self.promotion_service.candidate_budget,
                )
            except CandidatePolicyError as exc:
                raise CuratedRunError(str(exc)) from exc

        seal = lock_evidence(
            self.run_service,
            self.promotion_service,
            status.id,
            lifecycle_revision=status.lifecycle_revision,
            actor_type="operator",
            actor_identifier="frun",
            policy_version="curated-run-v1",
            completion_admission_preview_id=preview_check_id,
        )
        return self._seal_result(self.run_service.status(run_id=status.id), seal)

    @staticmethod
    def _seal_result(status: RunStatus, seal: AssetMembershipSeal) -> dict[str, Any]:
        return {
            "run_id": str(status.id),
            "external_id": status.external_id,
            "state": status.state,
            "lifecycle_revision": status.lifecycle_revision,
            "run_mode": "curated",
            "seal_id": str(seal.id),
            "seal_revision": seal.seal_revision,
            "membership_sha256": seal.membership_sha256,
            "expected_asset_count": seal.expected_asset_count,
            "expected_chunk_count": seal.expected_chunk_count,
        }

    def resume(self, external_run_id: str) -> dict[str, Any]:
        mode_status = self.status(external_run_id)
        status = mode_status.run
        if mode_status.run_mode != "curated":
            return {
                **mode_status.to_dict(),
                "next_action": f"fresearch continue {external_run_id}",
            }
        if status.state in {"created", "planning", "corpus_review"}:
            next_action = f"frun prepare {external_run_id}"
        elif status.state in {"acquiring", "extracting", "indexing"}:
            next_action = f"frun seal-acquisition {external_run_id}"
        elif status.state in {"coverage_review", "synthesizing", "validating"}:
            next_action = f"frun finish {external_run_id} --outcome satisfied"
        else:
            next_action = "none"
        return {**mode_status.to_dict(), "next_action": next_action}

    def _check_evidence(self, status: RunStatus, outcome: str) -> str | None:
        """Turn the sealed sources into checked claims before the run closes.

        Returns why there are none, if the operator accepts a partial result.
        """
        if self.evidence_service is None:
            raise CuratedRunError(
                "curated evidence dependency was not injected; construct the service "
                "through the canonical composition root"
            )
        partial = f"frun finish {status.external_id} --outcome partial"
        try:
            evidence = self.evidence_service().prepare(status.id)
        except (CuratedEvidenceNotNow, RunStateError) as exc:
            raise CuratedRunError(f"{exc}; run the same command again later") from exc
        except CuratedEvidenceError as exc:
            if outcome == "partial":
                # Nothing more can be learned from these sources, and the operator
                # has already said that the result is incomplete.
                logger.warning("finishing without checked claims: %s", exc)
                return str(exc)
            raise CuratedRunError(f"{exc}; to finish anyway, run '{partial}'") from exc
        if outcome != "partial" and evidence.coverage_status != "sufficient":
            raise CuratedRunError(
                "the retained sources do not answer every research question "
                f"(coverage: {evidence.coverage_status}); finish with '{partial}'"
            )
        return None

    def finish(
        self,
        external_run_id: str,
        *,
        outcome: str,
        status_name: str = "complete",
        source_manifest_sha256: str | None = None,
        answer_sha256: str | None = None,
        provenance_type: str | None = None,
    ) -> RunModeStatus:
        current = self._require_curated(external_run_id)
        unchecked = None
        if status_name != "failed" and current.state not in TERMINAL_STATES:
            if self.promotion_service.get_active_seal(current.id) is None:
                raise CuratedRunError(
                    f"run {external_run_id} has no active completion membership; "
                    f"run 'frun seal-acquisition {external_run_id}' before finish"
                )
            unchecked = self._check_evidence(current, outcome)
        status = self.workflow_service.finish_run(
            external_run_id,
            outcome=outcome,
            status_name=status_name,
            source_manifest_sha256=source_manifest_sha256,
            answer_sha256=answer_sha256,
            provenance_type=provenance_type,
            error=unchecked,
            idempotency_key=(
                f"curated:finish:{external_run_id}:{status_name}:{outcome}:"
                f"{source_manifest_sha256 or ''}:{answer_sha256 or ''}"
            ),
        )
        return RunModeStatus(status, "curated")
