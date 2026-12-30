"""Evidence lock for a run that saved pages already answer."""

from __future__ import annotations

from .asset_promotion_service import AssetPromotionService


class RetainedCompletionPromotionService(AssetPromotionService):
    """The ordinary evidence lock, taken in ``coverage_review``.

    A run answered from saved pages reads nothing new, so it never enters
    ``indexing``.
    """

    LOCK_STATE = "coverage_review"


__all__ = ["RetainedCompletionPromotionService"]
