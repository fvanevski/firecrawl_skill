"""Typed completion-admission outcomes at the smart-run orchestration boundary.

The authoritative candidate-budget decision remains the persisted PostgreSQL
``corpus_budget_checks`` row. This module classifies an exact persisted decision
without parsing human-readable exception text.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from .asset_promotion_models import AssetPromotionError


@dataclass(frozen=True)
class CandidateBudgetAdmissionContext:
    run_id: UUID
    lifecycle_revision: int
    check_id: UUID
    scope: Mapping[str, Any]
    scope_fingerprint: str
    violated_limits: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": str(self.run_id),
            "lifecycle_revision": self.lifecycle_revision,
            "check_id": str(self.check_id),
            "scope": dict(self.scope),
            "scope_fingerprint": self.scope_fingerprint,
            "violated_limits": list(self.violated_limits),
        }


class CandidateBudgetHardRejected(AssetPromotionError):
    """A set of pages is over one or more limits."""

    def __init__(self, context: CandidateBudgetAdmissionContext) -> None:
        self.context = context
        super().__init__(
            f"candidate budget hard limit rejected: check={context.check_id}; "
            f"limits={','.join(context.violated_limits)}"
        )


def classify_persisted_completion_admission(
    policy: Any,
    run_id: UUID,
    lifecycle_revision: int,
    *,
    check_id: UUID | None = None,
) -> CandidateBudgetHardRejected | None:
    """Classify one exact-revision persisted completion check, if blocked.

    Production callers pass ``check_id`` from the decision that just failed. The
    optional latest-at-revision behavior remains only for bounded inspection/tests;
    it must not be used to reinterpret an unrelated ``AssetPromotionError``.
    """

    matching = [
        check
        for check in policy.list_checks(run_id)
        if check.get("phase") == "completion_admission"
        and int(check.get("lifecycle_revision") or -1) == lifecycle_revision
        and (check_id is None or UUID(str(check.get("id"))) == check_id)
    ]
    if not matching:
        return None
    check = matching[-1]
    limits = {str(item["limit_name"]) for item in check.get("violations") or ()}
    if not limits:
        return None
    context = CandidateBudgetAdmissionContext(
        run_id=run_id,
        lifecycle_revision=lifecycle_revision,
        check_id=UUID(str(check["id"])),
        scope=dict(check.get("scope") or {}),
        scope_fingerprint=str(check.get("content_sha256") or ""),
        violated_limits=tuple(sorted(limits)),
    )
    return CandidateBudgetHardRejected(context)


__all__ = [
    "CandidateBudgetAdmissionContext",
    "CandidateBudgetHardRejected",
    "classify_persisted_completion_admission",
]
