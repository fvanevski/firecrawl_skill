"""Neutral contracts and helpers for resumable research orchestration.

This module owns resume-specific constants, errors, and deterministic reconstruction
helpers shared by the compatibility facade and the canonical resume use case.  It
has no PostgreSQL access and no dependency on ``smart_orchestrator``.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from ..stages import ContextKeys

NETWORK_ENTRY_STATES = frozenset(
    {"created", "planning", "corpus_review", "coverage_review", "acquiring"}
)
PLANNING_STATES = frozenset({"created", "planning"})
TERMINAL_STATES = frozenset({"completed", "partial", "failed", "cancelled"})


class SmartResumeError(RuntimeError):
    """Persisted smart-run state cannot be resumed without guessing."""


def coverage_context(orchestrator: Any, run_id: UUID) -> dict[str, Any]:
    """Rebuild the authoritative coverage projection needed by resume control flow."""
    ledger = orchestrator.coverage_service.rebuild_projection(run_id)
    status = getattr(getattr(ledger, "overall_status", None), "value", None)
    items: list[dict[str, Any]] = []
    targets: dict[str, list[str]] = {}
    for item in getattr(ledger, "items", ()):
        item_id = str(item.coverage_item_id)
        items.append(
            {
                "coverage_item_id": item_id,
                "item_type": getattr(item.item_type, "value", str(item.item_type)),
                "subject_id": str(item.subject_id),
                "remaining_gap": str(item.remaining_gap or ""),
            }
        )
        for candidate_id in getattr(item, "candidate_ids", ()):
            targets.setdefault(str(candidate_id), []).append(item_id)
    context: dict[str, Any] = {
        ContextKeys.COVERAGE_LEDGER: ledger,
        "coverage_items": items,
        "candidate_coverage_items": targets,
        "coverage_revision": int(getattr(ledger, "revision", 0) or 0),
    }
    if status:
        context[ContextKeys.COVERAGE_STATUS] = status
        context[ContextKeys.OVERALL_STATUS] = status
    return context


__all__ = [
    "NETWORK_ENTRY_STATES",
    "PLANNING_STATES",
    "TERMINAL_STATES",
    "SmartResumeError",
    "coverage_context",
]
