"""Fix the exact set of stored pages an answer may cite, then move the run on."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from .asset_promotion_service import AssetMembershipSeal, AssetPromotionService


def lock_evidence(
    run_service: Any,
    promotions: AssetPromotionService,
    run_id: UUID,
    *,
    lifecycle_revision: int,
    actor_type: str,
    actor_identifier: str,
    policy_version: str = AssetPromotionService.DEFAULT_POLICY_VERSION,
    completion_admission_preview_id: UUID | None = None,
) -> AssetMembershipSeal:
    """Lock the run's pages and advance it from ``indexing`` to ``coverage_review``.

    Nothing here waits for the vector index. Saving a page queues its index jobs
    in the same transaction, the worker completes them, and an answer never reads
    the index. Repeating the call after an interruption is safe: a lock made at
    this lifecycle revision is reused and an older one is replaced.
    """
    seal = promotions.prepare_for_indexing(
        run_id,
        lifecycle_revision=lifecycle_revision,
        actor_type=actor_type,
        actor_identifier=actor_identifier,
        policy_version=policy_version,
        completion_admission_preview_id=completion_admission_preview_id,
    )
    run_service.transition(
        run_id,
        "coverage_review",
        expected_revision=lifecycle_revision,
        idempotency_key=f"evidence-locked:{seal.id}",
        actor_type=actor_type,
        actor_identifier=actor_identifier,
        reason="evidence pages are locked; the index worker catches up separately",
        completion={
            "asset_membership_seal_id": str(seal.id),
            "asset_membership_sha256": seal.membership_sha256,
            "asset_seal_revision": seal.seal_revision,
            "asset_expected": seal.expected_asset_count,
            "asset_expected_chunk_count": seal.expected_chunk_count,
        },
    )
    return seal


__all__ = ["lock_evidence"]
