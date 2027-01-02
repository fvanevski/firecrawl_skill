"""Authoritative run-scoped claim and EvidencePacket preparation."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID, uuid5

from firecrawl_skill.research_domain import serialize_model
from firecrawl_skill.research_domain.models import (
    EvidenceClaim,
    MechanicalStatus,
    RetrievalProvenance,
    SemanticStatus,
)
from firecrawl_skill.research_domain.registry import load_model
from firecrawl_skill.research_store.budget_policy import (
    DEFAULT_POLICY,
    PRIMARY_SOURCE_CLASS,
)

from .assessment.claims import ClaimManifestService
from .assessment.coverage import CoverageService
from .assessment.validation import EvidencePacketValidator
from .authorized_semantic import call_authorized_structured as call_structured
from .corpus_service import CorpusService
from .coverage_target_authority import (
    CoverageTargetAuthorityError,
    semantic_coverage_item,
)
from .domain_authority import classify_domain_tier
from .exact_source_authority import (
    ExactSourceCoverageUnsatisfied,
    ExactSourceRequirementState,
    candidate_identity_map,
    canonical_source_identity,
    exact_source_binding_is_authoritative,
    requirement_candidate_groups,
)
from .passage_ranking import rank_passages, share_between_pages
from .read_models import ExtractedAssetRecord
from .semantic_service import (
    SemanticCallService,
    UnusableModelAnswer,
    allow_only_ids,
)
from .temporal_coverage import (
    TemporalCoverageUnsatisfied,
    diagnose_temporal_coverage,
)
from .temporal_policy import (
    has_temporal_obligations,
    passage_temporal_qualification,
    resolved_temporal_basis,
)


@dataclass(frozen=True)
class EvidencePreparationResult:
    packet_revision: int
    coverage_revision: int
    coverage_status: str
    claim_count: int
    binding_count: int
    passage_count: int
    missing_primary_hints: tuple[dict[str, Any], ...] = ()


class EvidencePreparationError(RuntimeError):
    """The strict evidence path could not produce complete authority."""


class UnusableEvidenceAnswer(EvidencePreparationError, UnusableModelAnswer):
    """The model's answer about the evidence cannot be used."""


def partition_temporal_passages(
    passages: list[dict[str, Any]],
    spec: dict[str, Any],
    *,
    now: datetime,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Partition claim-eligible passages from retained temporal context."""

    if not has_temporal_obligations(spec):
        return list(passages), []
    qualifying: list[dict[str, Any]] = []
    context_only: list[dict[str, Any]] = []
    for passage in passages:
        qualification = passage_temporal_qualification(passage, spec, now=now)
        target = qualifying if qualification.status == "satisfies" else context_only
        target.append(passage)
    return qualifying, context_only


def _each_once(ids: Iterable[UUID]) -> list[str]:
    """List each ID once: several cited passages can be from one page."""
    return list(dict.fromkeys(map(str, ids)))


def _evidence_candidate_row(
    passage: dict[str, Any],
    chunk_to_candidate: dict[UUID, UUID],
    spec: dict[str, Any],
    *,
    temporal_required: bool,
    now: datetime,
) -> dict[str, Any]:
    """Project one corpus passage into EvidenceService candidate semantics."""

    publication_date = (
        passage["published_at"].isoformat()
        if passage.get("published_at") is not None
        and hasattr(passage["published_at"], "isoformat")
        else None
    )
    row: dict[str, Any] = {
        "candidate_id": chunk_to_candidate[UUID(str(passage["chunk_id"]))],
        "snapshot_id": passage["snapshot_id"],
        "chunk_id": passage["chunk_id"],
        "text": passage["text"],
        "url": passage["url"],
        "date": publication_date,
    }
    if temporal_required:
        qualification = passage_temporal_qualification(passage, spec, now=now)
        # Presence is authoritative for temporal packets: None deliberately blocks
        # the legacy publication-date fallback for nonqualifying passages.
        row["freshness_date"] = (
            qualification.authoritative_time
            if qualification.status == "satisfies"
            else None
        )
    return row


class EvidencePreparationService:
    """Build claims, bindings, and a validated packet from exact run assets."""

    PROMPT_VERSION = "claim-extraction-v5"

    # Passages offered to the model for the whole run, and how many of those may be
    # kept from the round before. Bounded to keep claim_extraction and claim_binding
    # prompt tokens compact while preserving multi-source coverage.
    MAX_POOL_PASSAGES = 24
    MAX_POOL_TOKENS = 10000
    ANSWERING_FIRST = 8

    def __init__(
        self,
        *,
        corpus_service: CorpusService,
        evidence_service: Any,
        coverage_service: CoverageService,
        semantic_service: SemanticCallService,
        config: Any,
    ) -> None:
        self.corpus = corpus_service
        self.evidence = evidence_service
        self.coverage = coverage_service
        self.semantic = semantic_service
        self.config = config
        schema_path = (
            Path(__file__).resolve().parents[3]
            / "schemas"
            / "research-workflow"
            / "claim-extraction-v3.json"
        )
        self.schema = json.loads(schema_path.read_text(encoding="utf-8"))

    def _exact_passages_for_item(
        self,
        item_text: str,
        req_passages: Sequence[dict[str, Any]],
        *,
        max_tokens: int | None = None,
        max_passages: int | None = None,
    ) -> list[dict[str, Any]]:
        """Rank all chunks of an acquired exact source specifically for one item."""
        if len(req_passages) <= 1:
            return list(req_passages)
        token_cap = max(
            1, max_tokens if max_tokens is not None else self.MAX_POOL_TOKENS
        )
        passage_cap = max(
            1, max_passages if max_passages is not None else self.MAX_POOL_PASSAGES
        )
        order = rank_passages(
            [item_text],
            [str(passage.get("text", "")) for passage in req_passages],
        )
        selected: list[dict[str, Any]] = []
        used_tokens = 0
        for idx in order:
            passage = req_passages[idx]
            raw_tokens = passage.get("token_count")
            tokens = (
                int(raw_tokens)
                if isinstance(raw_tokens, int) and raw_tokens > 0
                else max(1, len(str(passage.get("text", ""))) // 4)
            )
            if selected and (
                len(selected) >= passage_cap or used_tokens + tokens > token_cap
            ):
                break
            selected.append(passage)
            used_tokens += tokens
        return selected

    def _select_exact_source_passages(
        self,
        *,
        run_id: UUID,
        run_revision: int,
        coverage_revision: int,
        semantic_items: list[dict[str, Any]],
        exact_requirements: list[dict[str, Any]],
        exact_passages: dict[str, list[dict[str, Any]]],
        exact_groups: dict[str, frozenset[UUID]],
    ) -> dict[str, list[dict[str, Any]]]:
        """Select one directly usable passage per item and exact-source requirement."""

        max_pairs_per_call = 8
        if len(semantic_items) > 1:
            selected: dict[str, list[dict[str, Any]]] = {}
            for item in semantic_items:
                selected.update(
                    self._select_exact_source_passages(
                        run_id=run_id,
                        run_revision=run_revision,
                        coverage_revision=coverage_revision,
                        semantic_items=[item],
                        exact_requirements=exact_requirements,
                        exact_passages=exact_passages,
                        exact_groups=exact_groups,
                    )
                )
            return selected
        if len(exact_requirements) > max_pairs_per_call:
            item_id = str(semantic_items[0]["coverage_item_id"])
            selected = {item_id: []}
            for offset in range(0, len(exact_requirements), max_pairs_per_call):
                requirement_batch = exact_requirements[
                    offset : offset + max_pairs_per_call
                ]
                requirement_ids = {
                    str(requirement["requirement_id"])
                    for requirement in requirement_batch
                }
                partial = self._select_exact_source_passages(
                    run_id=run_id,
                    run_revision=run_revision,
                    coverage_revision=coverage_revision,
                    semantic_items=semantic_items,
                    exact_requirements=requirement_batch,
                    exact_passages={
                        requirement_id: exact_passages[requirement_id]
                        for requirement_id in requirement_ids
                    },
                    exact_groups={
                        requirement_id: exact_groups[requirement_id]
                        for requirement_id in requirement_ids
                    },
                )
                selected[item_id].extend(partial[item_id])
            return selected

        expected_pairs = [
            (str(item["coverage_item_id"]), str(requirement["requirement_id"]))
            for item in semantic_items
            for requirement in exact_requirements
        ]
        requirement_ids = [str(value["requirement_id"]) for value in exact_requirements]
        item_ids = [str(value["coverage_item_id"]) for value in semantic_items]
        item_text = str(semantic_items[0].get("text", ""))
        req_count = max(1, len(requirement_ids))
        per_req_tokens = max(1, self.MAX_POOL_TOKENS // req_count)
        per_req_passages = max(1, self.MAX_POOL_PASSAGES // req_count)
        scoped_exact_passages = {
            requirement_id: self._exact_passages_for_item(
                item_text,
                exact_passages[requirement_id],
                max_tokens=per_req_tokens,
                max_passages=per_req_passages,
            )
            for requirement_id in requirement_ids
        }
        all_passage_ids = sorted(
            {
                str(passage["chunk_id"])
                for passages in scoped_exact_passages.values()
                for passage in passages
            }
        )
        schema = {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "selections": {
                    "type": "array",
                    "minItems": len(expected_pairs),
                    "maxItems": len(expected_pairs),
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "coverage_item_id": {"type": "string", "enum": item_ids},
                            "requirement_id": {
                                "type": "string",
                                "enum": requirement_ids,
                            },
                            "source_passage_id": {
                                "anyOf": [
                                    {"type": "string", "enum": all_passage_ids},
                                    {"type": "null"},
                                ]
                            },
                            "evidence_usable": {"type": "boolean"},
                            "rationale": {"type": "string", "maxLength": 240},
                        },
                        "required": [
                            "coverage_item_id",
                            "requirement_id",
                            "source_passage_id",
                            "evidence_usable",
                            "rationale",
                        ],
                    },
                }
            },
            "required": ["selections"],
        }
        prompt_requirements = []
        for requirement in exact_requirements:
            requirement_id = str(requirement["requirement_id"])
            prompt_requirements.append(
                {
                    "requirement_id": requirement_id,
                    "canonical_url": requirement["canonical_url"],
                    "passages": [
                        {
                            "passage_id": str(passage["chunk_id"]),
                            "source_url": passage.get("url")
                            or passage.get("source_url"),
                            "text": passage["text"],
                        }
                        for passage in scoped_exact_passages[requirement_id]
                    ],
                }
            )
        pair_fingerprint = hashlib.sha256(
            "|".join(
                f"{item_id}:{requirement_id}"
                for item_id, requirement_id in expected_pairs
            ).encode("utf-8")
        ).hexdigest()[:16]
        deterministic_fixture = {
            "selections": [
                {
                    "coverage_item_id": item_id,
                    "requirement_id": requirement_id,
                    "source_passage_id": None,
                    "evidence_usable": False,
                    "rationale": "semantic exact-source relevance was not evaluated",
                }
                for item_id, requirement_id in expected_pairs
            ]
        }
        result = call_structured(
            semantic_service=self.semantic,
            semantic_context={
                "run_id": str(run_id),
                "run_revision": run_revision,
                "stage": "exact_source_passage_selection",
                "schema_name": "exact-source-passage-selection-v1",
                "schema_version": 1,
                "idempotency_key": (
                    f"{run_id}-c{coverage_revision}-exact-source-passage-selection-"
                    f"{pair_fingerprint}"
                ),
                "input_artifact_ids": all_passage_ids,
            },
            deterministic_fixture=deterministic_fixture,
            actor_identifier="release-campaign-exact-source-selector",
            host_artifact_supplier=self.semantic.host_artifact_supplier,
            provider="local",
            model=self.config.generative_model,
            schema=schema,
            system_prompt=(
                "For every coverage item and exact-source requirement, determine whether "
                "one supplied passage from that exact source directly provides evidence "
                "usable to answer or evaluate the item. Select the single strongest "
                "passage when direct support exists. Otherwise set evidence_usable=false "
                "and source_passage_id=null. Do not use another source, infer facts not "
                "stated in the passage, or treat a link/mention as evidence from the "
                "required exact source. Return exactly one selection for every supplied "
                "coverage-item/requirement pair."
            ),
            user_prompt=json.dumps(
                {
                    "coverage_items": [
                        {
                            "coverage_item_id": str(item["coverage_item_id"]),
                            "text": item.get("text", ""),
                        }
                        for item in semantic_items
                    ],
                    "exact_source_requirements": prompt_requirements,
                },
                indent=2,
                default=str,
            ),
            max_output_tokens=min(4096, max(1024, len(expected_pairs) * 256)),
            expand_output_on_length=False,
            prompt_version="exact-source-passage-selection-v1",
        )
        if result.error or not result.value:
            raise UnusableEvidenceAnswer(
                "exact-source passage selection failed: "
                f"{result.error or 'empty output'}"
            )
        selections = result.value.get("selections", [])
        by_pair: dict[tuple[str, str], dict[str, Any]] = {}
        for selection in selections:
            pair = (
                str(selection.get("coverage_item_id")),
                str(selection.get("requirement_id")),
            )
            if pair not in expected_pairs:
                raise UnusableEvidenceAnswer(
                    f"exact-source passage selection returned unknown pair {pair}"
                )
            if pair in by_pair:
                raise UnusableEvidenceAnswer(
                    f"exact-source passage selection duplicated pair {pair}"
                )
            by_pair[pair] = selection
        if set(by_pair) != set(expected_pairs):
            raise UnusableEvidenceAnswer(
                "exact-source passage selection did not evaluate every required pair"
            )

        passage_by_requirement = {
            requirement_id: {
                str(passage["chunk_id"]): passage
                for passage in scoped_exact_passages[requirement_id]
            }
            for requirement_id in requirement_ids
        }
        selected_by_item = {item_id: [] for item_id in item_ids}
        unusable_requirements: set[str] = set()
        for item_id, requirement_id in expected_pairs:
            selection = by_pair[(item_id, requirement_id)]
            passage_id = selection.get("source_passage_id")
            usable = selection.get("evidence_usable") is True
            if not usable or passage_id is None:
                unusable_requirements.add(requirement_id)
                continue
            passage_id = str(passage_id)
            passage = passage_by_requirement[requirement_id].get(passage_id)
            if passage is None:
                raise UnusableEvidenceAnswer(
                    "exact-source passage selection crossed requirement authority"
                )
            selected_by_item[item_id].append(passage)

        if unusable_requirements:
            requirements_by_id = {
                str(value["requirement_id"]): value for value in exact_requirements
            }
            raise ExactSourceCoverageUnsatisfied(
                tuple(
                    ExactSourceRequirementState(
                        requirement_id=requirement_id,
                        canonical_url=str(
                            requirements_by_id[requirement_id]["canonical_url"]
                        ),
                        candidate_ids=tuple(
                            str(value)
                            for value in sorted(exact_groups[requirement_id], key=str)
                        ),
                        acquired=True,
                        selected=False,
                        satisfied=False,
                        reason="required_exact_source_not_evidentially_usable",
                    )
                    for requirement_id in sorted(unusable_requirements)
                )
            )
        return selected_by_item

    def _rank_run_chunks(
        self,
        *,
        run_id: UUID,
        ordered_assets: list[ExtractedAssetRecord],
        questions: list[str],
        spec: dict[str, Any],
        now: datetime,
    ) -> list[tuple[UUID, UUID]]:
        """Order every chunk of the run as ``(chunk_id, candidate_id)``, best first.

        Passages that meet the run's temporal obligations come before those that
        do not, because only the former can support a claim.
        """
        ranked, _ = self._rank_and_lead_chunks(
            run_id=run_id,
            ordered_assets=ordered_assets,
            questions=questions,
            spec=spec,
            now=now,
        )
        return ranked

    def _rank_and_lead_chunks(
        self,
        *,
        run_id: UUID,
        ordered_assets: list[ExtractedAssetRecord],
        questions: list[str],
        spec: dict[str, Any],
        now: datetime,
    ) -> tuple[list[tuple[UUID, UUID]], dict[UUID, UUID]]:
        """Order every chunk best first and record each fresh page's opening chunk."""
        owner: dict[UUID, UUID] = {}
        page_of: dict[UUID, UUID] = {}
        position: dict[UUID, int] = {}
        retained_chunks: set[UUID] = set()
        for index, asset in enumerate(ordered_assets):
            is_retained = (
                hasattr(asset, "extraction_attempt_id")
                and asset.extraction_attempt_id is None
            )
            snapshot_id = getattr(asset, "snapshot_id", asset.candidate_id)
            for chunk_id in asset.chunk_ids:
                if owner.setdefault(chunk_id, asset.candidate_id) == asset.candidate_id:
                    position.setdefault(chunk_id, index)
                    page_of.setdefault(chunk_id, snapshot_id)
                    if is_retained:
                        retained_chunks.add(chunk_id)
        if not owner:
            return [], {}
        # Asset chunk lists are not always in page order (a membership seal sorts
        # them by identifier), so order by the persisted ordinal instead.
        passages = sorted(
            self.corpus.load_run_passages(run_id, list(owner)),
            key=lambda passage: (
                position[UUID(str(passage["chunk_id"]))],
                passage.get("ordinal", 0),
            ),
        )
        qualifying, context_only = partition_temporal_passages(passages, spec, now=now)
        leads: dict[UUID, UUID] = {}
        for passage in qualifying:
            chunk_id = UUID(str(passage["chunk_id"]))
            if chunk_id not in retained_chunks:
                leads.setdefault(page_of[chunk_id], chunk_id)
        ranked: list[tuple[UUID, UUID]] = []
        for group in (qualifying, context_only):
            # Rank passages fetched for this run ahead of retained corpus hits so
            # unrelated cached pages cannot crowd out freshly scraped sources.
            fresh_group = [
                p for p in group if UUID(str(p["chunk_id"])) not in retained_chunks
            ]
            retained_group = [
                p for p in group if UUID(str(p["chunk_id"])) in retained_chunks
            ]
            for subgroup in (fresh_group, retained_group):
                for index in rank_passages(
                    questions, [str(passage.get("text", "")) for passage in subgroup]
                ):
                    chunk_id = UUID(str(subgroup[index]["chunk_id"]))
                    ranked.append((chunk_id, owner[chunk_id]))
        return ranked, leads

    def _answering_passages(self, run_id: UUID) -> set[UUID]:
        """Return the passages that supported an answer in the round before.

        Every round answers all questions again, so without them a page found
        later could replace a good answer with a worse one. For the same reason
        the passages on both sides of a disputed answer are kept.
        """
        packet = self.evidence.export_packet(run_id)
        while packet and not packet["payload"]["claim_evidence_bindings"]:
            # A round that was cut short, or that found nothing, answers nothing.
            earlier = int(packet["packet_revision"]) - 1
            packet = self.evidence.export_packet(run_id, earlier) if earlier else None
        if not packet:
            return set()
        status = {
            claim["claim_id"]: claim["semantic_status"]
            for claim in packet["payload"]["claims"]
        }
        return {
            UUID(str(passage_id))
            for binding in packet["payload"]["claim_evidence_bindings"]
            if status[binding["claim_id"]] == "contradicted"
            or exact_source_binding_is_authoritative(
                status[binding["claim_id"]], binding["relationship"]
            )
            for passage_id in binding["passage_ids"]
        }

    def _passage_pool(
        self,
        ranked: list[tuple[UUID, UUID]],
        answering: set[UUID],
        questions: int,
        retained: set[UUID] | frozenset[UUID] = frozenset(),
        leads: dict[UUID, UUID] | None = None,
        page_tiers: dict[UUID, int] | None = None,
    ) -> list[UUID]:
        """Take what answered before, then freshly acquired pages, then retained backfill."""

        kept = [chunk_id for chunk_id, _ in ranked if chunk_id in answering]
        fresh = [item for item in ranked if item[0] not in retained]
        saved = [item for item in ranked if item[0] in retained]
        pool_cap = (
            min(32, max(self.MAX_POOL_PASSAGES, questions * 3))
            if questions > 4
            else self.MAX_POOL_PASSAGES
        )
        kept_cap = (
            min(max(self.ANSWERING_FIRST, questions), pool_cap // 2)
            if questions > 2
            else self.ANSWERING_FIRST
        )
        pool = dict.fromkeys(
            [
                *kept[:kept_cap],
                *share_between_pages(
                    fresh, questions, leads=leads, page_tiers=page_tiers
                ),
                *share_between_pages(saved, questions, page_tiers=page_tiers),
            ]
        )
        return list(pool)[:pool_cap]

    def prepare(
        self,
        *,
        run_id: UUID,
        run_revision: int,
        spec: dict[str, Any],
        research_spec_id: UUID,
        coverage_revision: int,
        extracted_assets: list[ExtractedAssetRecord],
        coverage_items: list[dict[str, Any]],
    ) -> EvidencePreparationResult:
        if not extracted_assets:
            raise EvidencePreparationError("no authoritative extracted assets")

        exact_requirements = list(spec.get("exact_source_requirements", ()))
        exact_items = {
            str(item.get("subject_id")): item
            for item in coverage_items
            if item.get("item_type") == "exact_source_requirement"
        }
        for requirement in exact_requirements:
            requirement_id = str(requirement["requirement_id"])
            if requirement_id not in exact_items:
                raise EvidencePreparationError(
                    f"exact-source requirement {requirement_id} has no coverage item"
                )

        initial_identities = candidate_identity_map(extracted_assets)
        initial_groups = requirement_candidate_groups(
            exact_requirements, initial_identities
        )
        exact_candidate_ids = {
            candidate_id
            for candidate_ids in initial_groups.values()
            for candidate_id in candidate_ids
        }
        ordered_assets = sorted(
            extracted_assets,
            key=lambda asset: (
                asset.candidate_id not in exact_candidate_ids,
                asset.ordinal,
                str(asset.candidate_id),
            ),
        )

        try:
            semantic_items = [
                semantic_coverage_item(spec, item)
                for item in coverage_items
                if item.get("item_type") in {"question", "claim"}
            ]
        except CoverageTargetAuthorityError as exc:
            raise EvidencePreparationError(
                f"coverage semantic target is not bound to ResearchSpec: {exc}"
            ) from exc

        temporal_required = has_temporal_obligations(spec)
        temporal_reference = datetime.now(timezone.utc)
        questions = [str(item.get("text", "")) for item in semantic_items]
        ranked_chunks, lead_chunks = self._rank_and_lead_chunks(
            run_id=run_id,
            ordered_assets=ordered_assets,
            questions=questions,
            spec=spec,
            now=temporal_reference,
        )
        chunk_to_candidate: dict[UUID, UUID] = {}
        chunk_ids: list[UUID] = []
        if exact_requirements:
            # Exact authority needs a bounded passage pool, not an arbitrary
            # first-chunk representative. Interleave exact-source chunks so one
            # large document cannot starve another required exact source, then
            # use any remaining capacity for one contextual chunk per substitute.
            max_run_passages = self.MAX_POOL_PASSAGES
            chunks_by_candidate: dict[UUID, list[UUID]] = {}
            for chunk_id, candidate_id in ranked_chunks:
                chunks_by_candidate.setdefault(candidate_id, []).append(chunk_id)
            exact_assets = [
                asset
                for asset in ordered_assets
                if asset.candidate_id in exact_candidate_ids
            ]
            contextual_assets = [
                asset
                for asset in ordered_assets
                if asset.candidate_id not in exact_candidate_ids
            ]
            exact_chunks = [
                (
                    asset.candidate_id,
                    chunks_by_candidate.get(asset.candidate_id, []),
                )
                for asset in exact_assets
            ]
            max_depth = max((len(values) for _, values in exact_chunks), default=0)
            for depth in range(max_depth):
                for candidate_id, values in exact_chunks:
                    if len(chunk_ids) >= max_run_passages:
                        break
                    if depth >= len(values):
                        continue
                    chunk_id = values[depth]
                    if chunk_id in chunk_to_candidate:
                        continue
                    chunk_ids.append(chunk_id)
                    chunk_to_candidate[chunk_id] = candidate_id
                if len(chunk_ids) >= max_run_passages:
                    break
            for asset in contextual_assets:
                if len(chunk_ids) >= max_run_passages:
                    break
                candidate_id = asset.candidate_id
                for chunk_id in chunks_by_candidate.get(candidate_id, [])[:1]:
                    if chunk_id in chunk_to_candidate:
                        continue
                    chunk_ids.append(chunk_id)
                    chunk_to_candidate[chunk_id] = candidate_id
        else:
            # A saved passage has its own candidate, so only the snapshot says
            # which passages belong to one page.
            page = {
                chunk_id: asset.snapshot_id
                for asset in ordered_assets
                for chunk_id in asset.chunk_ids
            }
            retained_ids = {
                chunk_id
                for asset in ordered_assets
                if asset.extraction_attempt_id is None
                for chunk_id in asset.chunk_ids
            }
            page_tiers = {
                asset.snapshot_id: int(
                    classify_domain_tier(
                        asset.final_url or asset.canonical_url or asset.requested_url
                    )
                )
                for asset in ordered_assets
            }
            chunk_ids = self._passage_pool(
                [(chunk_id, page[chunk_id]) for chunk_id, _ in ranked_chunks],
                self._answering_passages(run_id),
                len(questions),
                retained=retained_ids,
                leads=lead_chunks,
                page_tiers=page_tiers,
            )
            owner = dict(ranked_chunks)
            chunk_to_candidate = {chunk_id: owner[chunk_id] for chunk_id in chunk_ids}
        if not chunk_ids:
            raise EvidencePreparationError("extracted assets contain no chunks")

        execution, passages = self.corpus.select_run_passages(
            run_id,
            chunk_ids,
            max_tokens=self.MAX_POOL_TOKENS,
            max_passages=len(chunk_ids),
        )
        if (
            execution.mechanical_status is not MechanicalStatus.SUCCEEDED
            or not passages
        ):
            raise EvidencePreparationError("run-scoped passage retrieval failed")

        qualifying_passages, _context_only_passages = partition_temporal_passages(
            passages,
            spec,
            now=temporal_reference,
        )
        semantic_passages = qualifying_passages if temporal_required else passages

        exact_groups: dict[str, frozenset[UUID]] = {}
        exact_passages: dict[str, list[dict[str, Any]]] = {}
        selected_exact_by_item: dict[str, list[dict[str, Any]]] = {}
        required_exact_passages: list[dict[str, Any]] = []
        if exact_requirements:
            identities = candidate_identity_map(
                extracted_assets,
                passages=passages,
                chunk_to_candidate=chunk_to_candidate,
            )
            exact_groups = requirement_candidate_groups(exact_requirements, identities)
            resolved_exact_candidate_ids = {
                candidate_id
                for candidate_ids in exact_groups.values()
                for candidate_id in candidate_ids
            }
            # Load ALL chunks belonging to acquired exact-source assets so large
            # documents (e.g. RFCs, config files) are never truncated before
            # per-question exact-source passage selection.
            exact_chunk_owner: dict[UUID, UUID] = {}
            for asset in ordered_assets:
                if asset.candidate_id in resolved_exact_candidate_ids:
                    for cid in asset.chunk_ids:
                        exact_chunk_owner.setdefault(cid, asset.candidate_id)
            loaded_exact_passages = (
                self.corpus.load_run_passages(run_id, list(exact_chunk_owner))
                if exact_chunk_owner
                else []
            )
            if loaded_exact_passages:
                qualifying_exact, _ = partition_temporal_passages(
                    loaded_exact_passages,
                    spec,
                    now=temporal_reference,
                )
                full_exact_semantic = (
                    qualifying_exact if temporal_required else loaded_exact_passages
                )
            else:
                full_exact_semantic = semantic_passages
            asset_by_candidate = {
                asset.candidate_id: asset for asset in extracted_assets
            }
            missing_states: list[ExactSourceRequirementState] = []
            for requirement in exact_requirements:
                requirement_id = str(requirement["requirement_id"])
                canonical_url = canonical_source_identity(requirement["canonical_url"])
                if canonical_url is None:
                    raise EvidencePreparationError(
                        f"exact-source requirement {requirement_id} has invalid canonical URL"
                    )
                candidate_ids = exact_groups[requirement_id]
                item_id = UUID(str(exact_items[requirement_id]["coverage_item_id"]))
                if not candidate_ids:
                    missing_states.append(
                        ExactSourceRequirementState(
                            requirement_id=requirement_id,
                            canonical_url=canonical_url,
                            reason="required_exact_source_not_acquired",
                        )
                    )
                    continue
                snapshots = {
                    str(asset_by_candidate[candidate_id].snapshot_id)
                    for candidate_id in candidate_ids
                    if candidate_id in asset_by_candidate
                }
                self.coverage.apply_event(
                    run_id,
                    "item_status_changed",
                    item_id=item_id,
                    item_type="exact_source_requirement",
                    subject_id=requirement_id,
                    new_status="acquired",
                    payload={
                        "candidate_ids": [
                            str(value) for value in sorted(candidate_ids, key=str)
                        ],
                        "snapshot_ids": sorted(snapshots),
                        "exact_source_identity": canonical_url,
                        "remaining_gap": "exact source acquired but not yet bound",
                    },
                    idempotency_key=(
                        f"exact-source-acquired:{run_id}:{item_id}:{coverage_revision}"
                    ),
                )
                matches = [
                    passage
                    for passage in full_exact_semantic
                    if exact_chunk_owner.get(
                        UUID(str(passage["chunk_id"])),
                        chunk_to_candidate.get(UUID(str(passage["chunk_id"]))),
                    )
                    in candidate_ids
                ]
                for passage in matches:
                    pid_uuid = UUID(str(passage["chunk_id"]))
                    owner_cid = exact_chunk_owner.get(pid_uuid)
                    if owner_cid is not None:
                        chunk_to_candidate.setdefault(pid_uuid, owner_cid)
                exact_passages[requirement_id] = matches
                if not matches:
                    missing_states.append(
                        ExactSourceRequirementState(
                            requirement_id=requirement_id,
                            canonical_url=canonical_url,
                            candidate_ids=tuple(
                                str(value) for value in sorted(candidate_ids, key=str)
                            ),
                            acquired=True,
                            reason=(
                                "required_exact_source_temporally_unqualified"
                                if temporal_required
                                else "required_exact_source_has_no_evidentiary_passage"
                            ),
                        )
                    )
                    continue
            if missing_states:
                raise ExactSourceCoverageUnsatisfied(tuple(missing_states))

        if temporal_required and not qualifying_passages:
            raise TemporalCoverageUnsatisfied(
                diagnose_temporal_coverage(
                    passages,
                    spec,
                    now=temporal_reference,
                )
            )

        if not semantic_items:
            raise EvidencePreparationError("no question or claim coverage items")

        if exact_requirements:
            selected_exact_by_item = self._select_exact_source_passages(
                run_id=run_id,
                run_revision=run_revision,
                coverage_revision=coverage_revision,
                semantic_items=semantic_items,
                exact_requirements=exact_requirements,
                exact_passages=exact_passages,
                exact_groups=exact_groups,
            )
            selected_by_chunk = {
                UUID(str(passage["chunk_id"])): passage
                for selected in selected_exact_by_item.values()
                for passage in selected
            }
            required_exact_passages = list(selected_by_chunk.values())

        if required_exact_passages:
            required_ids = {
                UUID(str(passage["chunk_id"])) for passage in required_exact_passages
            }
            passages = [
                *required_exact_passages,
                *[
                    passage
                    for passage in passages
                    if UUID(str(passage["chunk_id"])) not in required_ids
                ],
            ]
            semantic_passages = required_exact_passages

        allowed_item_ids = [str(item["coverage_item_id"]) for item in semantic_items]
        # Exact-source items arrive with their passage already selected. Other items
        # choose from the whole pool, and either kind may turn out unanswered.
        assigned_passage_by_item: dict[str, dict[str, Any]] = {}
        required_exact_passage_ids_by_item: dict[str, list[str]] = {}
        if exact_requirements:
            assigned_passage_by_item = {
                item_id: selected_exact_by_item[item_id][0]
                for item_id in allowed_item_ids
            }
            required_exact_passage_ids_by_item = {
                item_id: [
                    str(passage["chunk_id"])
                    for passage in selected_exact_by_item[item_id]
                ]
                for item_id in allowed_item_ids
            }
        offered_passages = (
            list(
                {
                    str(passage["chunk_id"]): passage
                    for passage in assigned_passage_by_item.values()
                }.values()
            )
            if exact_requirements
            else semantic_passages
        )
        offered_ids = [str(passage["chunk_id"]) for passage in offered_passages]
        required_exact_passage_ids = [
            str(passage["chunk_id"]) for passage in required_exact_passages
        ]

        schema = json.loads(json.dumps(self.schema))
        claim_fields = schema["properties"]["claims"]["items"]["properties"]
        allow_only_ids(claim_fields["coverage_item_id"], allowed_item_ids)
        allow_only_ids(claim_fields["source_passage_ids"], offered_ids)
        requirements = spec.get("required_source_classes", ())
        check_sources = any(
            r["source_class"] == PRIMARY_SOURCE_CLASS for r in requirements
        )
        other_classes = [
            r for r in requirements if r["source_class"] != PRIMARY_SOURCE_CLASS
        ]
        required_authority_classes = [str(r["source_class"]) for r in other_classes]
        claim_fields["authority_class"]["enum"] = sorted(
            {*required_authority_classes, "unclassified"}
        )
        schema["properties"]["claims"]["minItems"] = len(allowed_item_ids)
        schema["properties"]["claims"]["maxItems"] = len(allowed_item_ids)
        prompt_payload = {
            "objective": spec.get("objective", ""),
            "today": temporal_reference.date().isoformat(),
            "coverage_items": [
                {
                    **item,
                    **(
                        {"source_passage_ids": [str(assigned["chunk_id"])]}
                        if (
                            assigned := assigned_passage_by_item.get(
                                str(item["coverage_item_id"])
                            )
                        )
                        else {}
                    ),
                }
                for item in semantic_items
            ],
            "required_source_classes": other_classes,
            "temporal_policy": {
                "bounded": temporal_required,
                "publication_window": (
                    spec.get("time_window", {}) if temporal_required else {}
                ),
                "freshness_requirements": spec.get("freshness_requirements", []),
                "retrieval_time_is_not_publication": True,
            },
            "passages": [
                {
                    "passage_id": str(passage["chunk_id"]),
                    "source_url": passage["url"],
                    "published_at": (
                        passage["published_at"].isoformat()
                        if passage.get("published_at") is not None
                        and hasattr(passage["published_at"], "isoformat")
                        else passage.get("published_at")
                    ),
                    "updated_at": passage.get("updated_at")
                    or passage.get("last_modified"),
                    "retrieved_at": passage["retrieved_at"].isoformat(),
                    "text": passage["text"],
                }
                for passage in offered_passages
            ],
        }
        deterministic_claims = []
        for item in semantic_items:
            passage = (
                assigned_passage_by_item.get(str(item["coverage_item_id"]))
                or offered_passages[0]
            )
            excerpt = " ".join(str(passage["text"]).split())[:600]
            deterministic_claims.append(
                {
                    "coverage_item_id": str(item["coverage_item_id"]),
                    "answered": True,
                    "source_passage_ids": [str(passage["chunk_id"])],
                    "gap": "",
                    "statement": (
                        "The authoritative source evidence for "
                        f"{item.get('text', 'the research item')} states: {excerpt}"
                    ),
                    "authority_class": (
                        required_authority_classes[0]
                        if required_authority_classes
                        else "unclassified"
                    ),
                    "freshness_status": (
                        "satisfied" if temporal_required else "not_applicable"
                    ),
                }
            )
        result = call_structured(
            semantic_service=self.semantic,
            semantic_context={
                "run_id": str(run_id),
                "run_revision": run_revision,
                "stage": "claim_extraction",
                "schema_name": "claim-extraction-v3",
                "schema_version": 3,
                "idempotency_key": (f"{run_id}-c{coverage_revision}-claim-extraction"),
                "input_artifact_ids": [str(p["chunk_id"]) for p in passages],
            },
            deterministic_fixture={"claims": deterministic_claims},
            actor_identifier="release-campaign-host-claim-extractor",
            host_artifact_supplier=self.semantic.host_artifact_supplier,
            provider="local",
            model=self.config.generative_model,
            schema=schema,
            system_prompt=(
                "Return exactly one entry for each supplied question or claim coverage "
                "item. Answer only from the supplied passages; when the item already "
                "names source_passage_ids, consider only those. If they answer the "
                "item, set answered=true, leave gap empty, and write a concise "
                "statement of facts that the passages explicitly state. List in "
                "source_passage_ids every passage the statement relies on, at most "
                "four, the most direct one first. Every cited passage must itself state "
                "at least part of the statement, and every part of the statement must "
                "be stated in a cited passage. Answer as precisely as the item asks: "
                "for a latest version or a current figure, give the most specific and "
                "most recent one that any passage states. Words such as current mean "
                "as of today, which is given. When the item names a date or a period, "
                "answer for that. When the item asks for a "
                "comparison, reasons or trade-offs, use passages from different sources "
                "where they agree, and leave out a point on which they contradict each "
                "other. For a single fact, cite one passage, or two from different "
                "sources. ALWAYS cite the official primary source (official "
                "documentation, specification, or issuing organization's site) "
                "when one of the supplied passages states the answer directly; "
                "do not cite only third-party blogs or tutorials when an "
                "official primary passage states the same fact. "
                "Do not infer consequences or add anything the passages do not "
                "state. If no supplied passage states an answer, set answered=false, "
                "source_passage_ids=[] and an empty statement, and say in gap what "
                "information is missing. Never write a statement saying that the answer "
                "is unavailable: that is answered=false. A passage that is merely on the "
                "same topic is not an answer. If the item asks for a specific number, "
                "limit, size, date, version, or exact value, a vague summary or pointer "
                "to another page without stating that value does not answer it: set "
                "answered=false and name the missing value or referenced page in gap. "
                "The statement must be about exactly what "
                "the item names. Passages about another version, product, person, place "
                "or year than the one named do not answer it, however similar: then set "
                "answered=false. Classify source authority and freshness. "
                "Do not invent facts, identifiers, sources, or missing coverage."
            ),
            user_prompt=json.dumps(prompt_payload, separators=(",", ":"), default=str),
            prompt_version=self.PROMPT_VERSION,
        )
        if result.error or not result.value:
            raise UnusableEvidenceAnswer(
                f"semantic claim extraction failed: {result.error or 'empty output'}"
            )

        output_claims = result.value.get("claims", [])
        by_item = {str(claim["coverage_item_id"]): claim for claim in output_claims}
        if set(by_item) != set(allowed_item_ids) or len(output_claims) != len(by_item):
            raise UnusableEvidenceAnswer(
                "claim extraction did not return exactly one claim per coverage item"
            )
        answered_ids = [
            item_id for item_id in allowed_item_ids if by_item[item_id]["answered"]
        ]
        gaps = {
            item_id: str(by_item[item_id]["gap"]).strip()
            or "the acquired sources do not answer this item"
            for item_id in allowed_item_ids
            if item_id not in answered_ids
        }
        for item_id in answered_ids:
            generated = by_item[item_id]
            allowed_passage_ids = (
                [str(assigned_passage_by_item[item_id]["chunk_id"])]
                if item_id in assigned_passage_by_item
                else offered_ids
            )
            cited = list(dict.fromkeys(generated["source_passage_ids"]))
            generated["source_passage_ids"] = cited
            if not cited or not set(cited) <= set(allowed_passage_ids):
                raise UnusableEvidenceAnswer(
                    "claim extraction did not preserve its assigned passage provenance"
                )
            if not str(generated["statement"]).strip():
                raise UnusableEvidenceAnswer(
                    "claim extraction returned an answer without a statement"
                )
        if exact_requirements and gaps:
            raise ExactSourceCoverageUnsatisfied(
                tuple(
                    ExactSourceRequirementState(
                        requirement_id=str(requirement["requirement_id"]),
                        canonical_url=str(requirement["canonical_url"]),
                        candidate_ids=tuple(
                            sorted(
                                str(value)
                                for value in exact_groups[
                                    str(requirement["requirement_id"])
                                ]
                            )
                        ),
                        acquired=True,
                        reason="required_exact_source_not_evidentially_usable",
                    )
                    for requirement in exact_requirements
                )
            )

        questions = {
            str(item["coverage_item_id"]): str(item["text"]) for item in semantic_items
        }
        claim_to_item: dict[UUID, UUID] = {}
        claims: list[EvidenceClaim] = []
        for item_id in answered_ids:
            generated = by_item[item_id]
            statement = str(generated["statement"]).strip()
            # A run can prepare evidence more than once. Each preparation owns its
            # claims, so the same statement and passage never collide.
            claim_id = uuid5(run_id, f"{coverage_revision}:{item_id}:{statement}")
            claim_to_item[claim_id] = UUID(item_id)
            claims.append(
                EvidenceClaim(
                    claim_id=claim_id,
                    statement=statement,
                    semantic_status=SemanticStatus.UNASSESSED,
                    uncertainty="pending evidence binding",
                )
            )

        spec_model = load_model(spec)
        budget = DEFAULT_POLICY.evaluate(
            spec_model,
            spec_revision=1,
            run_revision=run_revision,
        )
        cited_packet_ids = {
            passage_id
            for item_id in answered_ids
            for passage_id in by_item[item_id]["source_passage_ids"]
        }
        if exact_requirements:
            passages = self._packet_passages(
                passages,
                cited_ids=cited_packet_ids | set(required_exact_passage_ids),
                max_tokens=budget.effective_caps.max_evidence_packet_tokens,
            )
        else:
            passages = self._packet_passages(
                semantic_passages,
                cited_ids=cited_packet_ids,
                max_tokens=budget.effective_caps.max_evidence_packet_tokens,
            )
        candidate_rows = [
            _evidence_candidate_row(
                passage,
                chunk_to_candidate,
                spec,
                temporal_required=temporal_required,
                now=temporal_reference,
            )
            for passage in passages
        ]
        packet = self.evidence.build_evidence_packet(
            run_id=run_id,
            research_spec_id=research_spec_id,
            coverage_revision=coverage_revision,
            candidates=candidate_rows,
            retrieval_events=[
                RetrievalProvenance(
                    retrieval_event_id=execution.execution_id,
                    requested_mode=execution.requested_mode,
                    executed_mode=execution.executed_mode,
                    mechanical_status=execution.mechanical_status,
                    component_errors=(),
                    selected_passage_ids=tuple(
                        UUID(str(passage["chunk_id"])) for passage in passages
                    ),
                )
            ],
            effective_caps=budget.effective_caps,
            claims=tuple(claims),
        )
        if required_exact_passage_ids:
            included_ids = {str(passage.passage_id) for passage in packet.passages}
            missing_required = set(required_exact_passage_ids) - included_ids
            if missing_required:
                raise ExactSourceCoverageUnsatisfied(
                    tuple(
                        ExactSourceRequirementState(
                            requirement_id=str(requirement["requirement_id"]),
                            canonical_url=str(requirement["canonical_url"]),
                            candidate_ids=tuple(
                                str(value)
                                for value in sorted(
                                    exact_groups[str(requirement["requirement_id"])],
                                    key=str,
                                )
                            ),
                            acquired=True,
                            reason="required_exact_source_omitted_by_evidence_budget",
                        )
                        for requirement in exact_requirements
                    )
                )
        planned_revision = self.evidence.next_packet_revision(run_id)

        primary_sources: dict[str, set[str]] = {}
        unowned_claims: set[str] = set()
        primary_hints: dict[str, dict[str, Any]] = {}
        bound_packet: Any = packet
        if claims:
            from .assessment.binding import ClaimBindingService

            binding_service = ClaimBindingService(self.semantic, self.evidence)
            bound_packet = binding_service.evaluate_packet(
                run_id=run_id,
                packet_dict=serialize_model(packet),
                packet_revision=planned_revision,
                prompt_version="claim-binding-v4-specificity"
                if check_sources
                else "claim-binding-v3-specificity",
                primary_sources=primary_sources if check_sources else None,
                unowned_claims=unowned_claims if check_sources else None,
                primary_hints=primary_hints if check_sources else None,
                time_window=spec.get("time_window"),
                temporal_basis=resolved_temporal_basis(spec),
                research_archetype=str(spec.get("research_archetype") or "general"),
                model_name=self.config.generative_model,
                provider="local",
                questions={
                    str(claim_id): questions[str(item_id)]
                    for claim_id, item_id in claim_to_item.items()
                },
                today=temporal_reference.date().isoformat(),
                page_dates={
                    str(passage["chunk_id"]): str(passage["published_at"])[:10]
                    for passage in passages
                    if passage.get("published_at")
                },
                # Whoever names a page wants to know what that page says.
                compare_with_others=not exact_requirements,
                required_passage_ids_by_claim={
                    str(claim_id): list(
                        required_exact_passage_ids_by_item.get(
                            str(item_id),
                            by_item[str(item_id)]["source_passage_ids"],
                        )
                    )
                    for claim_id, item_id in claim_to_item.items()
                },
            )
        final_packet = self.evidence.group_packet(bound_packet)
        final_revision = planned_revision
        validation = EvidencePacketValidator().validate(
            final_packet,
            effective_caps=budget.effective_caps,
            coverage_items=frozenset(
                UUID(str(i["coverage_item_id"])) for i in coverage_items
            ),
            candidate_ids=frozenset(chunk_to_candidate.values()),
            snapshot_ids=frozenset(UUID(str(p["snapshot_id"])) for p in passages),
        )
        if not validation.is_valid:
            raise EvidencePreparationError(validation.summary)
        if exact_requirements:
            evaluated = EvidencePacketValidator.EVALUATED_STATUSES
            passage_by_id = {
                passage.passage_id: passage for passage in final_packet.passages
            }
            bindings_by_claim: dict[UUID, list[Any]] = {}
            for binding in final_packet.claim_evidence_bindings:
                bindings_by_claim.setdefault(binding.claim_id, []).append(binding)

            def claim_has_authoritative_exact_binding(
                claim: Any, selected_passage_ids: set[UUID]
            ) -> bool:
                matching = [
                    binding
                    for binding in bindings_by_claim.get(claim.claim_id, ())
                    if any(
                        passage_id in selected_passage_ids
                        for passage_id in binding.passage_ids
                    )
                ]
                return (
                    claim.semantic_status in evaluated
                    and bool(matching)
                    and all(
                        exact_source_binding_is_authoritative(
                            claim.semantic_status, binding.relationship
                        )
                        for binding in matching
                    )
                )

            unsatisfied_states: list[ExactSourceRequirementState] = []
            for requirement in exact_requirements:
                requirement_id = str(requirement["requirement_id"])
                candidate_ids = exact_groups[requirement_id]
                selected_passage_ids = {
                    passage_id
                    for binding in final_packet.claim_evidence_bindings
                    for passage_id in binding.passage_ids
                    if passage_id in passage_by_id
                    and passage_by_id[passage_id].candidate_id in candidate_ids
                }
                all_claims_exact = all(
                    claim_has_authoritative_exact_binding(claim, selected_passage_ids)
                    for claim in final_packet.claims
                )
                if not selected_passage_ids or not all_claims_exact:
                    unsatisfied_states.append(
                        ExactSourceRequirementState(
                            requirement_id=requirement_id,
                            canonical_url=str(requirement["canonical_url"]),
                            candidate_ids=tuple(
                                str(value) for value in sorted(candidate_ids, key=str)
                            ),
                            acquired=True,
                            selected=bool(selected_passage_ids),
                            satisfied=False,
                            passage_ids=tuple(
                                str(value)
                                for value in sorted(selected_passage_ids, key=str)
                            ),
                            reason="required_exact_source_not_evidentially_usable",
                        )
                    )
            if unsatisfied_states:
                raise ExactSourceCoverageUnsatisfied(tuple(unsatisfied_states))
        blocking_warnings = [
            finding
            for finding in validation.warnings
            if temporal_required or finding.code != "NO_FRESHNESS_DATES"
        ]
        if blocking_warnings:
            raise EvidencePreparationError(
                f"packet is valid but incomplete ({len(blocking_warnings)} warnings)"
            )

        unresolved_item_ids = self._apply_coverage(
            run_id=run_id,
            coverage_revision=coverage_revision,
            gaps=gaps,
            final_packet=final_packet,
            claim_to_item=claim_to_item,
            output_claims=by_item,
            primary_sources=primary_sources,
            unowned_claims=unowned_claims if check_sources else None,
            coverage_items=coverage_items,
            source_requirements=spec.get("required_source_classes", []),
            exact_source_requirements=exact_requirements,
            exact_candidate_groups=exact_groups,
            spec=spec,
            corpus_passages={UUID(str(p["chunk_id"])): p for p in passages},
        )

        # Evidence evaluation mutates coverage after the first packet is built.
        # Seal one final coverage snapshot after those events, then persist a new
        # packet revision bound to that exact snapshot.  Terminal completion must
        # never be authorized by a later projection than the packet itself names.
        terminal_coverage = self.coverage.rebuild_projection(
            run_id,
            idempotency_key=(
                f"evidence-preparation:terminal-coverage:{run_id}:p{final_revision}"
            ),
        )
        terminal_coverage_revision = int(terminal_coverage.revision)
        if terminal_coverage_revision < 1:
            raise EvidencePreparationError(
                "terminal packet coverage revision is unavailable"
            )
        self.coverage.create_snapshot(
            run_id,
            serialize_model(terminal_coverage),
            coverage_revision=terminal_coverage_revision,
            idempotency_key=(
                "evidence-preparation:terminal-coverage-snapshot:"
                f"{run_id}:c{terminal_coverage_revision}"
            ),
        )
        final_packet = replace(
            final_packet,
            coverage_revision=terminal_coverage_revision,
            unresolved_items=unresolved_item_ids,
        )
        rebound_validation = EvidencePacketValidator().validate(
            final_packet,
            effective_caps=budget.effective_caps,
            coverage_items=frozenset(
                UUID(str(i["coverage_item_id"])) for i in coverage_items
            ),
            candidate_ids=frozenset(chunk_to_candidate.values()),
            snapshot_ids=frozenset(UUID(str(p["snapshot_id"])) for p in passages),
        )
        if not rebound_validation.is_valid:
            raise EvidencePreparationError(rebound_validation.summary)
        final_revision = self.evidence.persist_packet(final_packet)

        # Claims and links must identify the final, coverage-bound packet
        # revision rather than the superseded pre-coverage packet revision.
        manifest = ClaimManifestService(self.semantic.uow_factory)
        passage_by_id = {
            passage.passage_id: passage for passage in final_packet.passages
        }
        for claim in final_packet.claims:
            manifest.create_claim(
                run_id,
                claim.claim_id,
                claim.statement,
                semantic_status=claim.semantic_status.value,
                uncertainty=claim.uncertainty,
                evidence_packet_revision=final_revision,
            )
        for binding in final_packet.claim_evidence_bindings:
            for passage_id in binding.passage_ids:
                passage = passage_by_id[passage_id]
                manifest.create_evidence_link(
                    run_id,
                    binding.claim_id,
                    passage_id,
                    passage.snapshot_id,
                    source_url=passage.source_url,
                    relationship=binding.relationship.value,
                    confidence=binding.confidence,
                )

        bound_primary_by_claim: dict[str, bool] = {}
        for binding in final_packet.claim_evidence_bindings:
            if binding.relationship.value not in {"supports", "qualifies"}:
                continue
            cid_str = str(binding.claim_id)
            official_pids = primary_sources.get(cid_str, set())
            if any(str(pid) in official_pids for pid in binding.passage_ids):
                bound_primary_by_claim[cid_str] = True

        item_subject_by_id = {
            str(item.get("coverage_item_id")): str(item.get("subject_id") or "")
            for item in coverage_items
            if item.get("coverage_item_id") is not None
        }
        missing_primary_hints: list[dict[str, Any]] = []
        seen_hint_keys: set[tuple[str, tuple[str, ...]]] = set()
        for cid, hint in primary_hints.items():
            if bound_primary_by_claim.get(cid):
                continue
            item_id = claim_to_item.get(UUID(cid))
            question_text = questions.get(str(item_id), "") if item_id else ""
            subject_id = item_subject_by_id.get(str(item_id), "") if item_id else ""
            sites = tuple(hint.get("sites") or ())
            owner = str(hint.get("owner") or "")
            dedup_key = (subject_id or question_text, sites)
            if dedup_key in seen_hint_keys:
                continue
            seen_hint_keys.add(dedup_key)
            missing_primary_hints.append(
                {
                    "question_id": subject_id,
                    "question": question_text,
                    "owner": owner,
                    "sites": list(sites),
                }
            )

        return EvidencePreparationResult(
            packet_revision=final_revision,
            coverage_revision=terminal_coverage_revision,
            coverage_status=terminal_coverage.overall_status.value,
            claim_count=len(final_packet.claims),
            binding_count=len(final_packet.claim_evidence_bindings),
            passage_count=len(final_packet.passages),
            missing_primary_hints=tuple(missing_primary_hints),
        )

    def _packet_passages(
        self,
        passages: list[dict[str, Any]],
        *,
        cited_ids: set[str],
        max_tokens: int,
    ) -> list[dict[str, Any]]:
        """Keep the cited passages, and the best others that the packet has room for.

        The check can only find a page that disagrees if the packet holds it.
        """

        cited = [item for item in passages if str(item["chunk_id"]) in cited_ids]
        others = [item for item in passages if str(item["chunk_id"]) not in cited_ids]
        tokenizer = getattr(self.evidence, "tokenizer", None)
        size = tokenizer.encode if tokenizer is not None else str.split
        room = max_tokens - sum(len(size(item["text"])) for item in cited)
        kept = cited
        for item in others:
            tokens = len(size(item["text"]))
            if tokens <= room:
                kept.append(item)
                room -= tokens
        return kept

    def _apply_coverage(
        self,
        *,
        run_id: UUID,
        coverage_revision: int,
        gaps: dict[str, str],
        final_packet: Any,
        claim_to_item: dict[UUID, UUID],
        output_claims: dict[str, dict[str, Any]],
        coverage_items: list[dict[str, Any]],
        source_requirements: list[dict[str, Any]],
        primary_sources: dict[str, set[str]] | None = None,
        unowned_claims: set[str] | None = None,
        exact_source_requirements: list[dict[str, Any]],
        exact_candidate_groups: dict[str, frozenset[UUID]],
        spec: dict[str, Any],
        corpus_passages: dict[UUID, dict[str, Any]],
    ) -> tuple[UUID, ...]:
        """Record what the evidence settled and return the questions it did not.

        Every item is judged on this packet alone. What an earlier round met is
        withdrawn if its evidence is no longer cited.
        """

        def unmet(item_id: UUID, gap: str, status: str = "acquired") -> None:
            self.coverage.apply_event(
                run_id,
                "item_status_changed",
                item_id=item_id,
                new_status=status,
                payload={
                    "snapshot_ids": [],
                    "passage_ids": [],
                    "independent_source_count": 0,
                    "authority_classes_present": [],
                    "confidence": 0.0,
                    "remaining_gap": gap,
                },
                idempotency_key=f"unanswered:{run_id}:{item_id}:{coverage_revision}",
            )

        gaps = dict(gaps)
        bindings: dict[UUID, list[Any]] = {}
        for binding in final_packet.claim_evidence_bindings:
            bindings.setdefault(binding.claim_id, []).append(binding)
        passages = {p.passage_id: p for p in final_packet.passages}
        supported_passage_ids: set[UUID] = set()
        sources_by_class: dict[str, set[UUID]] = {}
        missing_primary_questions: set[UUID] = set()
        unowned_questions: set[UUID] = set()

        disputed: set[UUID] = set()
        for claim in final_packet.claims:
            item_id = claim_to_item[claim.claim_id]
            claim_bindings = bindings.get(claim.claim_id, [])
            if not claim_bindings:
                raise EvidencePreparationError(
                    f"claim {claim.claim_id} has no authoritative evidence binding"
                )
            if (
                claim.semantic_status is SemanticStatus.CONTRADICTED
                and len({binding.relationship for binding in claim_bindings}) > 1
            ):
                # One page states the answer and another page states a different one.
                disputed.add(item_id)
            claim_bindings = [
                binding
                for binding in claim_bindings
                if exact_source_binding_is_authoritative(
                    claim.semantic_status, binding.relationship
                )
            ]
            if not claim_bindings:
                gaps[str(item_id)] = (
                    "a page contradicts the proposed answer"
                    if claim.semantic_status is SemanticStatus.CONTRADICTED
                    else "the cited passage does not support the proposed answer "
                    f"({claim.semantic_status.value})"
                ) + (f": {claim.uncertainty[:300]}" if claim.uncertainty else "")
                continue
            bound_ids = list(
                dict.fromkeys(
                    passage_id
                    for binding in claim_bindings
                    for passage_id in binding.passage_ids
                )
            )
            bound = [passages[pid] for pid in bound_ids]
            passage_ids = [str(p.passage_id) for p in bound]
            supported_passage_ids.update(p.passage_id for p in bound)
            classified = str(output_claims[str(item_id)]["authority_class"])
            classes = set()
            if classified not in {"unclassified", PRIMARY_SOURCE_CLASS}:
                sources_by_class.setdefault(classified, set()).update(bound_ids)
                classes.add(classified)
            official = (primary_sources or {}).get(str(claim.claim_id), set())
            primary = {p.passage_id for p in bound if str(p.passage_id) in official}
            if primary:
                classes.add(PRIMARY_SOURCE_CLASS)
                sources_by_class.setdefault(PRIMARY_SOURCE_CLASS, set()).update(primary)
            elif primary_sources is not None:
                if unowned_claims is not None and str(claim.claim_id) in unowned_claims:
                    unowned_questions.add(item_id)
                else:
                    missing_primary_questions.add(item_id)
            self.coverage.apply_evidence_retrieved(
                run_id,
                item_id,
                passage_ids=passage_ids,
                idempotency_key=f"evidence:{run_id}:{item_id}:{final_packet.coverage_revision}",
            )
            self.coverage.apply_event(
                run_id,
                "item_status_changed",
                item_id=item_id,
                new_status="satisfied",
                payload={
                    "candidate_ids": _each_once(p.candidate_id for p in bound),
                    "snapshot_ids": _each_once(p.snapshot_id for p in bound),
                    "passage_ids": passage_ids,
                    "independent_source_count": len({p.source_url for p in bound}),
                    "authority_classes_present": sorted(classes),
                    "confidence": min(binding.confidence for binding in claim_bindings),
                    "remaining_gap": "",
                },
                idempotency_key=f"support:{run_id}:{item_id}:{final_packet.coverage_revision}",
            )

        for unresolved_id, gap in gaps.items():
            item_id = UUID(unresolved_id)
            unmet(item_id, gap, "contradicted" if item_id in disputed else "acquired")

        for item in coverage_items:
            if item.get("item_type") != "source_requirement":
                continue
            item_id = UUID(str(item["coverage_item_id"]))
            matching_requirement = next(
                (
                    requirement
                    for requirement in source_requirements
                    if str(requirement.get("requirement_id"))
                    == str(item.get("subject_id"))
                ),
                None,
            )
            if matching_requirement is None:
                raise EvidencePreparationError(
                    f"source coverage item {item_id} has no spec requirement"
                )
            required_class = str(matching_requirement["source_class"])
            minimum_count = int(matching_requirement["minimum_count"])
            matching = [
                passages[pid]
                for pid in sorted(sources_by_class.get(required_class, set()))
            ]
            source_count = len({p.source_url for p in matching})
            if required_class == PRIMARY_SOURCE_CLASS and missing_primary_questions:
                unmet(
                    item_id,
                    f"the answer cites no {required_class}"
                    if not matching
                    else f"not every answer cites a {required_class}",
                )
                continue
            if source_count < minimum_count:
                if (
                    required_class == PRIMARY_SOURCE_CLASS
                    and unowned_questions
                    and not missing_primary_questions
                ):
                    supported = [passages[pid] for pid in sorted(supported_passage_ids)]
                    if len({p.source_url for p in supported}) >= minimum_count:
                        matching = supported
                        source_count = len({p.source_url for p in matching})
            if source_count < minimum_count:
                unmet(
                    item_id,
                    f"the answer cites no {required_class}"
                    if not matching
                    else f"the answer cites fewer than {minimum_count} sources",
                )
                continue
            self.coverage.apply_event(
                run_id,
                "item_status_changed",
                item_id=item_id,
                new_status="satisfied",
                payload={
                    "snapshot_ids": _each_once(p.snapshot_id for p in matching),
                    "passage_ids": [str(p.passage_id) for p in matching],
                    "independent_source_count": source_count,
                    "authority_classes_present": [required_class],
                    "confidence": 1.0,
                    "remaining_gap": "",
                },
                idempotency_key=(
                    f"source-requirement:{run_id}:{item_id}:"
                    f"{final_packet.coverage_revision}"
                ),
            )

        for item in coverage_items:
            if item.get("item_type") != "exact_source_requirement":
                continue
            item_id = UUID(str(item["coverage_item_id"]))
            requirement = next(
                (
                    value
                    for value in exact_source_requirements
                    if str(value.get("requirement_id")) == str(item.get("subject_id"))
                ),
                None,
            )
            if requirement is None:
                raise EvidencePreparationError(
                    f"exact-source coverage item {item_id} has no spec requirement"
                )
            candidate_ids = exact_candidate_groups[str(requirement["requirement_id"])]
            selected = [
                passage
                for passage_id in supported_passage_ids
                if (passage := passages.get(passage_id)) is not None
                and passage.candidate_id in candidate_ids
            ]
            if not selected:
                unmet(item_id, "the required source is not cited")
                continue
            self.coverage.apply_event(
                run_id,
                "item_status_changed",
                item_id=item_id,
                item_type="exact_source_requirement",
                subject_id=str(requirement["requirement_id"]),
                new_status="satisfied",
                payload={
                    "candidate_ids": [
                        str(value) for value in sorted(candidate_ids, key=str)
                    ],
                    "snapshot_ids": _each_once(p.snapshot_id for p in selected),
                    "passage_ids": [str(value.passage_id) for value in selected],
                    "independent_source_count": len(
                        {value.source_url for value in selected}
                    ),
                    "exact_source_identity": requirement["canonical_url"],
                    "confidence": 1.0,
                    "remaining_gap": "",
                },
                idempotency_key=(
                    f"exact-source-satisfied:{run_id}:{item_id}:"
                    f"{final_packet.coverage_revision}"
                ),
            )

        for item in coverage_items:
            if item.get("item_type") != "freshness_requirement":
                continue
            item_id = UUID(str(item["coverage_item_id"]))
            qualifying: list[UUID] = []
            has_temporal_signal = False
            for passage_id in supported_passage_ids:
                temporal = corpus_passages.get(passage_id)
                if temporal is None:
                    continue
                judged = passage_temporal_qualification(temporal, spec)
                has_temporal_signal |= judged.status == "violates"
                if judged.status == "satisfies":
                    qualifying.append(passage_id)
            freshness_status = (
                "satisfied"
                if qualifying
                else "unsatisfied"
                if has_temporal_signal
                else "uncertain"
            )
            self.coverage.apply_freshness_observed(
                run_id,
                item_id,
                freshness_status=freshness_status,
                idempotency_key=(
                    f"freshness:{run_id}:{item_id}:{final_packet.coverage_revision}"
                ),
            )
            if not qualifying:
                unmet(item_id, "no cited page is shown to have such a date")
                continue
            snapshots = {
                passages[passage_id].snapshot_id
                for passage_id in qualifying
                if passage_id in passages
            }
            self.coverage.apply_event(
                run_id,
                "item_status_changed",
                item_id=item_id,
                new_status="satisfied",
                payload={
                    "snapshot_ids": [
                        str(value) for value in sorted(snapshots, key=str)
                    ],
                    "passage_ids": [
                        str(value) for value in sorted(qualifying, key=str)
                    ],
                    "confidence": 1.0,
                    "remaining_gap": "",
                    "temporal_authority": "publication_or_explicit_update",
                },
                idempotency_key=(
                    f"freshness-support:{run_id}:{item_id}:"
                    f"{final_packet.coverage_revision}"
                ),
            )
        return tuple(UUID(value) for value in gaps)
