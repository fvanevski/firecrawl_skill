"""Canonical resume orchestration lifecycle.

This module contains the single authoritative implementation of the
resume control flow. ``ResumableResearchOrchestrator.run`` delegates to
``run_resume`` to avoid duplicating the logic.

State queries are routed through ``ResumeStatePort`` so that no raw SQL
lives in this package. Deterministic reconstruction helpers live in
``resume_support`` and have no dependency on the compatibility facade.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from ..candidate_budget_outcomes import (
    CandidateBudgetHardRejected,
)
from ..coverage_gap_authority import EVIDENCE_PREPARED_EVENT, coverage_gap_authority
from ..exact_source_authority import (
    ExactSourceCoverageUnsatisfied,
    ExactSourceRequirementState,
    candidate_identity_map,
    canonical_source_identity,
    requirement_candidate_groups,
)
from ..orchestrator import OrchestratorResult
from ..run_service import RunStateError, StaleRunRevisionError
from ..stages import ContextKeys
from ..temporal_coverage import (
    TemporalCoverageUnsatisfied,
)
from ..temporal_policy import is_unanswerable_future_outcome
from .commands import RunResearchCommand
from .ports import ResumeOrchestratorPort, ResumeStatePort
from .resume_support import (
    PLANNING_STATES,
    TERMINAL_STATES,
    SmartResumeError,
    coverage_context,
)

logger = logging.getLogger(__name__)


def _active_temporal_gap(state_port: ResumeStatePort, run_id) -> dict[str, Any] | None:
    """Read the optional new resume-port method without breaking older test doubles."""

    reader = getattr(state_port, "temporal_coverage_gap", None)
    if not callable(reader):
        return None
    gap = reader(run_id)
    if gap is None:
        return None
    if not isinstance(gap, dict) or gap.get("kind") != "temporal_coverage_gap":
        raise SmartResumeError("resume state returned malformed temporal coverage gap")
    return dict(gap)


def _active_exact_source_gap(
    state_port: ResumeStatePort, run_id
) -> dict[str, Any] | None:
    reader = getattr(state_port, "exact_source_coverage_gap", None)
    if not callable(reader):
        return None
    gap = reader(run_id)
    if gap is None:
        return None
    if not isinstance(gap, dict) or gap.get("kind") != "exact_source_coverage_gap":
        raise SmartResumeError("resume state returned malformed exact-source gap")
    return dict(gap)


def _missing_exact_source_gap(
    state_port: ResumeStatePort,
    run_id: UUID,
    spec: dict[str, Any],
    coverage_revision: int | None,
) -> dict[str, Any] | None:
    """Derive absent exact-source authority from durable acquired asset identity."""

    requirements = [
        dict(value)
        for value in spec.get("exact_source_requirements", ())
        if isinstance(value, dict)
    ]
    if not requirements:
        return None
    groups = requirement_candidate_groups(
        requirements,
        candidate_identity_map(state_port.assets(run_id)),
    )
    missing: list[ExactSourceRequirementState] = []
    for requirement in requirements:
        requirement_id = str(requirement["requirement_id"])
        if groups[requirement_id]:
            continue
        canonical_url = canonical_source_identity(requirement.get("canonical_url"))
        if canonical_url is None:
            raise SmartResumeError(
                f"exact-source requirement {requirement_id} has invalid canonical URL"
            )
        missing.append(
            ExactSourceRequirementState(
                requirement_id=requirement_id,
                canonical_url=canonical_url,
                reason="required_exact_source_not_acquired",
            )
        )
    if not missing:
        return None
    return ExactSourceCoverageUnsatisfied(tuple(missing)).to_gap(
        coverage_revision=coverage_revision
    )


def _failed_exact_source_gap(
    orchestrator: ResumeOrchestratorPort,
    state_port: ResumeStatePort,
    run_id: UUID,
    spec: dict[str, Any],
    coverage_revision: int | None,
) -> dict[str, Any] | None:
    """Return a gap when a required exact URL was already attempted and failed."""

    requirements = [
        dict(value)
        for value in spec.get("exact_source_requirements", ())
        if isinstance(value, dict)
    ]
    if not requirements:
        return None
    acquired_groups = requirement_candidate_groups(
        requirements,
        candidate_identity_map(state_port.assets(run_id)),
    )
    missing_reqs = [
        req for req in requirements if not acquired_groups[str(req["requirement_id"])]
    ]
    if not missing_reqs:
        return None
    run_service = getattr(orchestrator, "run_service", None)
    uow_factory = getattr(run_service, "uow_factory", None)
    if not callable(uow_factory):
        return None
    with uow_factory() as uow:
        if not hasattr(uow, "candidates") or not hasattr(uow, "extraction_attempts"):
            return None
        candidates = list(uow.candidates.list_candidates(run_id))
        attempts = list(
            uow.extraction_attempts.list_attempts_for_run(run_id, limit=1000, offset=0)
        )
    if not attempts:
        return None
    candidate_groups = requirement_candidate_groups(
        missing_reqs,
        candidate_identity_map(candidates),
    )
    failed_by_candidate: dict[UUID, dict[str, Any]] = {}
    for attempt in attempts:
        if attempt.get("end_time") is None:
            continue
        if str(attempt.get("exit_status") or "") == "succeeded":
            continue
        failed_by_candidate[UUID(str(attempt["candidate_id"]))] = attempt

    failed_states: list[ExactSourceRequirementState] = []
    for req in missing_reqs:
        requirement_id = str(req["requirement_id"])
        canonical_url = canonical_source_identity(req.get("canonical_url"))
        if canonical_url is None:
            raise SmartResumeError(
                f"exact-source requirement {requirement_id} has invalid canonical URL"
            )
        matching_cids = candidate_groups[requirement_id]
        failed_attempts = [
            failed_by_candidate[cid]
            for cid in matching_cids
            if cid in failed_by_candidate
        ]
        if not failed_attempts:
            continue
        http_status = next(
            (
                int(item["http_status"])
                for item in failed_attempts
                if item.get("http_status") is not None
            ),
            None,
        )
        reason = (
            f"required_exact_source_http_{http_status}"
            if http_status is not None
            else "required_exact_source_unreadable"
        )
        failed_states.append(
            ExactSourceRequirementState(
                requirement_id=requirement_id,
                canonical_url=canonical_url,
                candidate_ids=tuple(sorted(str(cid) for cid in matching_cids)),
                reason=reason,
            )
        )
    if not failed_states:
        return None
    return ExactSourceCoverageUnsatisfied(tuple(failed_states)).to_gap(
        coverage_revision=coverage_revision
    )


def _persist_coverage_gap(
    orchestrator: ResumeOrchestratorPort,
    run_id,
    run_revision: int,
    gap: dict[str, Any],
) -> None:
    contract = coverage_gap_authority(gap.get("kind"))
    canonical = json.dumps(gap, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    with orchestrator.run_service.uow_factory() as uow:
        uow.runs.append_event(
            run_id,
            contract.gap_event,
            "orchestrator",
            f"coverage-gap:{contract.kind}:{run_id}:r{run_revision}:{digest}",
            actor_identifier="ResumableResearchOrchestrator",
            payload={contract.payload_key: gap},
        )
        uow.commit()


def _persist_coverage_resolution(
    orchestrator: ResumeOrchestratorPort,
    run_id,
    run_revision: int,
    coverage_revision: int | None,
    kind: str,
) -> None:
    contract = coverage_gap_authority(kind)
    resolved_kind = f"{contract.kind.removesuffix('_gap')}_resolved"
    with orchestrator.run_service.uow_factory() as uow:
        uow.runs.append_event(
            run_id,
            contract.resolved_event,
            "orchestrator",
            f"coverage-gap-resolved:{contract.kind}:{run_id}:r{run_revision}:c{coverage_revision or 0}",
            actor_identifier="ResumableResearchOrchestrator",
            payload={
                "kind": resolved_kind,
                "coverage_revision": coverage_revision,
            },
        )
        uow.commit()


def _record_evidence_prepared(
    orchestrator: ResumeOrchestratorPort, run_id: UUID, run_revision: int
) -> None:
    """Say that this round's evidence is complete, as the very last step.

    A run killed any earlier prepares the evidence again from the start.
    """
    with orchestrator.run_service.uow_factory() as uow:
        uow.runs.append_event(
            run_id,
            EVIDENCE_PREPARED_EVENT,
            "orchestrator",
            f"evidence-prepared:{run_id}:r{run_revision}",
            actor_identifier="ResumableResearchOrchestrator",
        )
        uow.commit()


def run_resume(
    orchestrator: ResumeOrchestratorPort,
    command: RunResearchCommand,
    *,
    state_port: ResumeStatePort,
) -> OrchestratorResult:
    """Execute the canonical persisted smart-run continuation lifecycle."""
    run_id = command.run_id
    spec = command.spec
    search_plan = command.search_plan
    max_adaptive_cycles = command.max_adaptive_cycles
    context = command.context
    max_cycles = (
        max_adaptive_cycles or orchestrator.orchestrator_config.max_adaptive_cycles
    )
    ctx = dict(context or {})
    ctx.update(
        {
            "spec": spec,
            "search_plan": search_plan,
            "execution_mode": orchestrator.orchestrator_config.execution_mode,
            "_max_adaptive_cycles": max_cycles,
        }
    )
    state, revision = orchestrator._refresh(run_id)
    counts = state_port.counts(run_id)
    ctx.setdefault(ContextKeys.WAVE_COUNT, counts.waves)
    ctx.setdefault(ContextKeys.EXTRACTION_ATTEMPTS, counts.attempts)
    ctx.setdefault(ContextKeys.SUCCESSFUL_URLS, counts.assets)
    if state not in PLANNING_STATES and state not in TERMINAL_STATES:
        ctx.update(coverage_context(orchestrator, run_id))
    ctx.setdefault(
        ContextKeys.AUTHORIZED_QUERIES, state_port.authorized_queries(run_id)
    )
    coverage_revision = int(ctx.get("coverage_revision") or 0) or None
    persisted_gap = _active_temporal_gap(state_port, run_id)
    if persisted_gap is not None:
        ctx["temporal_coverage_gap"] = persisted_gap

    if state in TERMINAL_STATES:
        return OrchestratorResult(
            run_id=run_id,
            final_state=state,
            outcome=state,
            coverage_revision=coverage_revision,
            wave_count=counts.waves,
            successful_urls=counts.assets,
        )

    try:
        if state == "created":
            result = orchestrator._execute_stage(
                "planning", run_id, revision, coverage_revision, state, ctx
            )
            if result.error:
                return orchestrator._failed_result(run_id, result.error)
            state, revision = orchestrator._refresh(run_id)
            checkpoint = orchestrator._checkpoint(run_id, ctx, state)
            if checkpoint:
                return checkpoint
        elif state == "planning":
            orchestrator.run_service.transition(
                run_id,
                "corpus_review",
                expected_revision=revision,
                idempotency_key=f"resume:planning-complete:{run_id}",
                actor_type="orchestrator",
                actor_identifier="ResumableResearchOrchestrator",
                triggering_event="run.corpus_review",
                reason="resume from persisted planning tuple",
            )
            state, revision = orchestrator._refresh(run_id)

        if state == "corpus_review":
            result = orchestrator._execute_stage(
                "corpus_review", run_id, revision, coverage_revision, state, ctx
            )
            if result.error:
                return orchestrator._failed_result(run_id, result.error)
            state, revision = orchestrator._refresh(run_id)
            ctx.update(coverage_context(orchestrator, run_id))
            coverage_revision = int(ctx.get("coverage_revision") or 1)
            checkpoint = orchestrator._checkpoint(run_id, ctx, state)
            if checkpoint:
                return checkpoint

        iterations = 0
        while state not in TERMINAL_STATES:
            iterations += 1
            if iterations > max(12, max_cycles * 6):
                raise SmartResumeError("resume loop exceeded its safety bound")

            if state == "acquiring":
                spec_dict = spec if isinstance(spec, dict) else {}
                if int(ctx.get(ContextKeys.WAVE_COUNT, 0)) == 0 and not spec_dict.get(
                    "exact_source_requirements"
                ):
                    future_reason = is_unanswerable_future_outcome(
                        str(spec_dict.get("objective") or ""),
                        today=datetime.now(timezone.utc).date(),
                    )
                    if future_reason:
                        ctx["_future_event_reason"] = future_reason
                        orchestrator.run_service.transition(
                            run_id,
                            "coverage_review",
                            expected_revision=revision,
                            idempotency_key=(
                                f"resume:future-event-unanswerable:{run_id}:{revision}"
                            ),
                            actor_type="orchestrator",
                            actor_identifier="ResumableResearchOrchestrator",
                            triggering_event="run.coverage_review",
                            reason=future_reason,
                        )
                        state, revision = orchestrator._refresh(run_id)
                        continue
                if int(ctx.get(ContextKeys.WAVE_COUNT, 0)) >= max_cycles:
                    ctx["_budget_exhausted"] = True
                    orchestrator.run_service.transition(
                        run_id,
                        "coverage_review",
                        expected_revision=revision,
                        idempotency_key=f"resume:budget-review:{run_id}:{revision}",
                        actor_type="orchestrator",
                        actor_identifier="ResumableResearchOrchestrator",
                        triggering_event="run.coverage_review",
                        reason="adaptive-cycle budget exhausted",
                    )
                else:
                    result = orchestrator._execute_stage(
                        "acquisition",
                        run_id,
                        revision,
                        coverage_revision,
                        state,
                        ctx,
                    )
                    if result.error:
                        return orchestrator._failed_result(run_id, result.error)
                    ctx[ContextKeys.WAVE_COUNT] = (
                        int(ctx.get(ContextKeys.WAVE_COUNT, 0)) + 1
                    )
                state, revision = orchestrator._refresh(run_id)
                checkpoint = orchestrator._checkpoint(run_id, ctx, state)
                if checkpoint:
                    return checkpoint
                continue

            if state == "extracting":
                pages = state_port.pages_to_read(run_id)
                ctx["raw_ingest_requests"] = pages.requests
                ctx["pages_already_stored"] = pages.already_stored
                ctx["candidate_coverage_items"] = pages.coverage_items
                result = orchestrator._execute_stage(
                    "extraction", run_id, revision, coverage_revision, state, ctx
                )
                if result.error:
                    return orchestrator._failed_result(run_id, result.error)
                state, revision = orchestrator._refresh(run_id)
                checkpoint = orchestrator._checkpoint(run_id, ctx, state)
                if checkpoint:
                    return checkpoint
                continue

            if state == "indexing":
                if not state_port.assets(run_id):
                    raise SmartResumeError("indexing state has no persisted chunks")
                result = orchestrator._execute_stage(
                    "indexing", run_id, revision, coverage_revision, state, ctx
                )
                if result.error:
                    return orchestrator._failed_result(run_id, result.error)
                state, revision = orchestrator._refresh(run_id)
                continue

            if state == "coverage_review" and state_port.evidence_is_due(run_id):
                ctx.update(coverage_context(orchestrator, run_id))
                ctx["extracted_assets"] = state_port.assets(run_id)
                prior_gap = _active_temporal_gap(state_port, run_id)
                prior_exact_gap = _active_exact_source_gap(state_port, run_id)
                gap: dict[str, Any] | None = None
                error = ""
                try:
                    error = orchestrator._execute_stage(
                        "evidence_preparation",
                        run_id,
                        revision,
                        coverage_revision,
                        state,
                        ctx,
                    ).error
                except (
                    ExactSourceCoverageUnsatisfied,
                    TemporalCoverageUnsatisfied,
                ) as exc:
                    gap = exc.to_gap(coverage_revision=coverage_revision)
                if gap is not None:
                    _persist_coverage_gap(orchestrator, run_id, revision, gap)
                    ctx[str(gap["kind"])] = gap
                    state, revision = orchestrator._refresh(run_id)
                    continue
                if error:
                    return orchestrator._failed_result(run_id, error)
                for prior in (prior_gap, prior_exact_gap):
                    if prior is not None:
                        kind = str(prior["kind"])
                        _persist_coverage_resolution(
                            orchestrator, run_id, revision, coverage_revision, kind
                        )
                        ctx.pop(kind, None)
                _record_evidence_prepared(orchestrator, run_id, revision)
                state, revision = orchestrator._refresh(run_id)
                checkpoint = orchestrator._checkpoint(run_id, ctx, state)
                if checkpoint:
                    return checkpoint
                continue

            if state == "retrieving":
                orchestrator.run_service.transition(
                    run_id,
                    "coverage_review",
                    expected_revision=revision,
                    idempotency_key=f"resume:retrieval:{run_id}:{revision}",
                    actor_type="orchestrator",
                    actor_identifier="ResumableResearchOrchestrator",
                    triggering_event="run.coverage_review",
                    reason="resume retrieval from authoritative corpus",
                )
                state, revision = orchestrator._refresh(run_id)
                continue

            if state == "coverage_review":
                ctx.update(coverage_context(orchestrator, run_id))
                coverage_revision = int(ctx.get("coverage_revision") or 1)
                active_gap = _active_temporal_gap(state_port, run_id)
                active_exact_gap = _active_exact_source_gap(state_port, run_id)
                if active_gap is not None:
                    ctx["temporal_coverage_gap"] = active_gap
                else:
                    ctx.pop("temporal_coverage_gap", None)
                if active_exact_gap is not None:
                    ctx["exact_source_coverage_gap"] = active_exact_gap
                else:
                    ctx.pop("exact_source_coverage_gap", None)
                failed_exact_gap = _failed_exact_source_gap(
                    orchestrator,
                    state_port,
                    run_id,
                    spec,
                    coverage_revision,
                )
                if failed_exact_gap is not None:
                    ctx["_budget_exhausted"] = True
                    if active_exact_gap is None:
                        _persist_coverage_gap(
                            orchestrator,
                            run_id,
                            revision,
                            failed_exact_gap,
                        )
                        ctx["exact_source_coverage_gap"] = failed_exact_gap
                if int(ctx.get(ContextKeys.WAVE_COUNT, 0)) >= max_cycles:
                    ctx["_budget_exhausted"] = True
                    if active_exact_gap is None:
                        active_exact_gap = _missing_exact_source_gap(
                            state_port,
                            run_id,
                            spec,
                            coverage_revision,
                        )
                        if active_exact_gap is not None:
                            _persist_coverage_gap(
                                orchestrator,
                                run_id,
                                revision,
                                active_exact_gap,
                            )
                            ctx["exact_source_coverage_gap"] = active_exact_gap
                result = orchestrator._execute_stage(
                    "coverage_review",
                    run_id,
                    revision,
                    coverage_revision,
                    state,
                    ctx,
                )
                if result.error:
                    return orchestrator._failed_result(run_id, result.error)
                state, revision = orchestrator._refresh(run_id)
                checkpoint = orchestrator._checkpoint(run_id, ctx, state)
                if checkpoint:
                    return checkpoint
                continue

            if state == "synthesizing":
                # The checked claims are the result; there is nothing left to write.
                packet_revision = state_port.packet_revision(run_id)
                orchestrator.run_service.transition(
                    run_id,
                    "validating",
                    expected_revision=revision,
                    idempotency_key=(
                        f"stage:host_handoff_ready:{run_id}:{packet_revision}"
                    ),
                    actor_type="orchestrator",
                    actor_identifier="ResumableResearchOrchestrator",
                    triggering_event="run.validating",
                    reason="checked evidence is ready to hand over",
                )
                state, revision = orchestrator._refresh(run_id)
                checkpoint = orchestrator._checkpoint(run_id, ctx, state)
                if checkpoint:
                    return checkpoint
                continue

            if state == "validating":
                ctx.update(coverage_context(orchestrator, run_id))
                ctx["_terminal_outcome"] = (
                    "completed"
                    if ctx.get(ContextKeys.OVERALL_STATUS) == "sufficient"
                    else "partial"
                )
                ctx["_terminal_reason"] = "resumed validation checkpoint"
                result = orchestrator._execute_stage(
                    "terminal",
                    run_id,
                    revision,
                    coverage_revision,
                    state,
                    ctx,
                )
                if result.error:
                    return orchestrator._failed_result(run_id, result.error)
                state, revision = orchestrator._refresh(run_id)
                continue

            raise SmartResumeError(f"unsupported persisted state: {state}")

        counts = state_port.counts(run_id)
        return OrchestratorResult(
            run_id=run_id,
            final_state=state,
            outcome=state,
            coverage_revision=coverage_revision,
            wave_count=counts.waves,
            successful_urls=counts.assets,
        )
    except CandidateBudgetHardRejected as exc:
        logger.error("smart-run candidate budget rejected: %s", exc)
        return orchestrator._failed_result(run_id, str(exc))
    except StaleRunRevisionError:
        # Someone else changed the run. That is not a reason to fail it.
        raise
    except (RunStateError, SmartResumeError) as exc:
        logger.error("smart-run resume failed: %s", exc)
        return orchestrator._failed_result(run_id, str(exc))
