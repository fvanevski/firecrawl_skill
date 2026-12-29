"""Evidence lock for a run that saved pages already answer."""

from __future__ import annotations

from .asset_promotion_service import AssetPromotionService


class RetainedCompletionPromotionService(AssetPromotionService):
    """The ordinary evidence lock, taken in ``coverage_review``.

    A run answered from saved pages reads nothing new, so it never enters
    ``indexing``. Its pages were already chosen and assessed, so none are dropped
    here; a person decides if they exceed a limit.
    """

    LOCK_STATE = "coverage_review"

    def _drop_extra_generic_pages(self, run_id, decision, **_provenance):
        return decision


__all__ = ["RetainedCompletionPromotionService"]
