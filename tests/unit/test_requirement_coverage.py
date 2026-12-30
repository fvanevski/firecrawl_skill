"""Requirements are judged on the evidence of the current packet."""

from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from firecrawl_skill.research_store.evidence_preparation_service import (
    EvidencePreparationService,
)


@pytest.mark.parametrize(
    ("item_type", "requirement"),
    [
        ("source_requirement", {"source_class": "primary", "minimum_count": 1}),
        ("exact_source_requirement", {"canonical_url": "https://example.org/a"}),
        ("freshness_requirement", {"max_age_days": 30}),
    ],
)
def test_a_requirement_without_evidence_is_recorded_as_unmet(
    item_type: str, requirement: dict[str, Any]
) -> None:
    recorded: list[tuple[Any, ...]] = []
    service: Any = object.__new__(EvidencePreparationService)
    service.coverage = SimpleNamespace(
        apply_event=lambda *_args, **event: recorded.append(
            (event["item_id"], event["new_status"], event["payload"]["passage_ids"])
        ),
        apply_freshness_observed=lambda *_args, **_event: None,
    )
    item_id, requirement_id = uuid4(), str(uuid4())
    wanted = [{"requirement_id": requirement_id, **requirement}]
    kinds = {
        "source_requirement": "source_requirements",
        "exact_source_requirement": "exact_source_requirements",
        "freshness_requirement": "freshness_requirements",
    }
    requirements: dict[str, Any] = {
        name: wanted if kind == item_type else [] for kind, name in kinds.items()
    }
    unresolved = service._apply_coverage(
        run_id=uuid4(),
        coverage_revision=1,
        gaps={},
        final_packet=SimpleNamespace(
            claims=(), claim_evidence_bindings=(), passages=(), coverage_revision=1
        ),
        claim_to_item={},
        output_claims={},
        coverage_items=[
            {
                "coverage_item_id": str(item_id),
                "item_type": item_type,
                "subject_id": requirement_id,
            }
        ],
        exact_candidate_groups={requirement_id: frozenset()},
        corpus_passages={},
        spec={"freshness_requirements": requirements.pop("freshness_requirements")},
        **requirements,
    )
    assert recorded == [(item_id, "acquired", [])]
    assert unresolved == ()
