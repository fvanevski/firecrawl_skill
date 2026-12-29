"""PostgreSQL-authoritative asset promotion and completion membership."""

from __future__ import annotations

from firecrawl_skill.research_store.acquisition.candidate_ranking import CandidateBudget

from .asset_promotion_core import _AssetPromotionCoreMixin
from .asset_promotion_models import (
    AssetMembershipMember,
    AssetMembershipSeal,
    AssetMembershipSealedError,
    AssetPromotionCompatibilityError,
    AssetPromotionError,
    AssetPromotionPending,
)
from .asset_promotion_seal import _AssetPromotionSealMixin
from .asset_promotion_store import _AssetPromotionStoreMixin
from .candidate_policy_service import CandidatePolicyService


class AssetPromotionService(
    _AssetPromotionCoreMixin,
    _AssetPromotionSealMixin,
    _AssetPromotionStoreMixin,
):
    """Advance explicit stages and seal the exact completion-critical set."""

    DEFAULT_POLICY_VERSION = "completion-membership-v1"
    # The lifecycle state in which this service may lock a run's evidence.
    LOCK_STATE = "indexing"

    def __init__(self, uow_factory, *, candidate_budget: CandidateBudget | None = None):
        self.uow_factory = uow_factory
        self.candidate_budget = candidate_budget or CandidateBudget.from_env()
        self.candidate_policy_service = CandidatePolicyService(
            uow_factory, lock_state=self.LOCK_STATE
        )


__all__ = [
    "AssetMembershipMember",
    "AssetMembershipSeal",
    "AssetMembershipSealedError",
    "AssetPromotionCompatibilityError",
    "AssetPromotionError",
    "AssetPromotionPending",
    "AssetPromotionService",
]
