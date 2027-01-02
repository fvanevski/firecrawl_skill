"""Coverage-led research application orchestrator.

This module is the staged execution engine used behind the deterministic
``fresearch`` controller and specialist composition roots. It is not the public
smart command surface. The staged engine:

1. Transitions the research run through explicit states via ``ResearchRunService``.
2. Creates coverage items from the ``ResearchSpec`` before acquisition.
3. Evaluates coverage after each meaningful wave.
4. Proposes and authorizes adaptive actions through ``StrategyRevisionService``.
5. Persists every invocation and state transition.
6. Uses successful-page count only as diagnostic metadata.
7. Permits sufficient runs to stop below page targets.
8. Prevents insufficient runs from completing because enough pages succeeded.
9. Resumes after process restart by detecting existing run state.

Normal agents enter through ``scripts/fresearch``; specialist callers may use
lower-level composition explicitly. All state transitions still flow through
``ResearchRunService`` — no second state machine exists. Production construction
belongs exclusively to ``research_store.composition``; this application module
accepts already-composed collaborators.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from firecrawl_skill.research_domain import load_model, serialize_model
from firecrawl_skill.research_domain.models import ResearchSpec
from firecrawl_skill.research_store.acquisition.ports import AcquisitionExecutor

from .assessment.coverage import CoverageService
from .asset_promotion_service import AssetPromotionError, AssetPromotionService
from .budget_policy import needs_comparative_source_follow_up
from .candidate_budget_outcomes import CandidateBudgetHardRejected
from .config import StoreConfig
from .coverage_target_authority import coverage_target_text
from .evidence_lock import lock_evidence
from .publication_scope import CODE_HOSTS, publication_scope
from .query_policy import (
    questions_as_written,
    parse_query_structure,
    semantic_query_proposals,
)
from .run_service import (
    ResearchRunService,
)
from .semantic_service import SemanticCallService
from .temporal_policy import is_unanswerable_future_outcome
from .stages import (
    STRATEGY_DECISION_FAIL,
    STRATEGY_DECISION_PARTIAL,
    STRATEGY_DECISION_SEARCH,
    STRATEGY_DECISION_SYNTHESIZE,
    ContextKeys,
    StageHandler,
    StageOutcome,
    StageResult,
    _coverage_decision,
    decision_to_state,
)
from .strategy_service import StrategyRevisionService

logger = logging.getLogger(__name__)


def _extraction_failure_class(error: object) -> str:
    """Map durable ingest errors onto the registered extraction taxonomy."""
    message = str(error or "").lower()
    if "no scraped markdown" in message or "empty" in message:
        return "empty_content"
    if "timeout" in message or "timed out" in message:
        return "timeout"
    if "network" in message or "connection" in message:
        return "network"
    if "http" in message:
        return "http_error"
    if "parser" in message:
        return "parser"
    if "malformed" in message or "decode" in message:
        return "malformed"
    return "internal"


def _minimum_authoritative_source_target(spec: dict[str, Any]) -> int:
    """Return a substantive, policy-bounded source target for one run."""
    requirements = list(spec.get("required_source_classes", ())) + list(
        spec.get("corroboration_requirements", ())
    )
    declared = [
        int(item.get("minimum_count", item.get("minimum_independent_sources", 0)))
        for item in requirements
    ]
    exact_source_count = len(spec.get("exact_source_requirements", ()))
    return max(3, max(declared, default=0), exact_source_count)


@dataclass(frozen=True)
class OrchestratorConfig:
    """Configuration for the coverage-led orchestrator."""

    execution_mode: str = "autonomous_local"
    budget_policy_version: str = "budget-policy-v1"
    max_adaptive_cycles: int = 10
    host_artifact_supplier: Any = None


@dataclass(frozen=True)
class OrchestratorResult:
    """Final result of an orchestrator invocation."""

    run_id: UUID
    final_state: str
    outcome: str
    coverage_revision: int | None = None
    wave_count: int = 0
    successful_urls: int = 0
    strategy_proposals: int = 0
    strategy_decisions: int = 0
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": str(self.run_id),
            "final_state": self.final_state,
            "outcome": self.outcome,
            "coverage_revision": self.coverage_revision,
            "wave_count": self.wave_count,
            "successful_urls": self.successful_urls,
            "strategy_proposals": self.strategy_proposals,
            "strategy_decisions": self.strategy_decisions,
            "error": self.error,
        }


class PlanningStage:
    """Plan the research: create spec and search plan."""

    def __init__(self, run_service: ResearchRunService, config: StoreConfig) -> None:
        self.run_service = run_service
        self.config = config

    def execute(
        self,
        run_id: UUID,
        run_revision: int,
        coverage_revision: int | None,
        run_state: str,
        context: dict[str, Any],
    ) -> StageResult:
        if run_state not in ("created", "planning"):
            return StageResult.failed(
                "planning",
                f"planning stage requires created/planning state, got {run_state}",
            )
        self.run_service.transition(
            run_id,
            "planning",
            expected_revision=run_revision,
            idempotency_key=f"stage:planning:{run_id}:{uuid4()}",
            actor_type="orchestrator",
            actor_identifier="PlanningStage",
            triggering_event="run.planning",
            reason="coverage-led planning",
        )
        spec = context.get("spec")
        search_plan = context.get("search_plan")
        if spec is None:
            return StageResult.failed(
                "planning",
                "ResearchSpec not provided in orchestrator context; the controller or specialist composition caller must supply persisted planning authority",
            )
        spec_id = context.get(ContextKeys.SPEC_ID)
        spec_revision = context.get(ContextKeys.SPEC_REVISION, 1)
        if spec_id is None:
            spec_revision = 1
            spec_uuid = UUID(str(spec.get("research_spec_id", uuid4())))
            spec["research_spec_id"] = str(spec_uuid)
            if hasattr(self.run_service, "record_research_spec"):
                self.run_service.record_research_spec(
                    run_id,
                    spec=spec,
                    revision=spec_revision,
                )
            plan_payload = search_plan or {
                "schema_version": "search-plan-v1",
                "research_spec_id": str(spec_uuid),
                "revision": spec_revision,
                "queries": [],
            }
            spec_id = self.run_service.record_search_plan(
                run_id,
                research_spec_id=spec_uuid,
                revision=spec_revision,
                search_plan=plan_payload,
                idempotency_key=f"spec:{run_id}:{spec_revision}",
            )
            context[ContextKeys.SPEC_ID] = spec_id
            context[ContextKeys.SPEC_REVISION] = spec_revision
        self.run_service.transition(
            run_id,
            "corpus_review",
            expected_revision=run_revision + 1,
            idempotency_key=f"stage:planning_done:{run_id}:{uuid4()}",
            actor_type="orchestrator",
            actor_identifier="PlanningStage",
            triggering_event="run.corpus_review",
            reason="planning complete, ready for corpus review",
        )
        return StageResult.ok(
            "planning",
            "spec and search plan recorded, transitioned to corpus_review",
            details={
                ContextKeys.SPEC_ID: str(spec_id),
                ContextKeys.SPEC_REVISION: spec_revision,
            },
        )


class CorpusReviewStage:
    """Create coverage items from the ResearchSpec."""

    def __init__(
        self,
        run_service: ResearchRunService,
        coverage_service: CoverageService,
    ) -> None:
        self.run_service = run_service
        self.coverage_service = coverage_service

    def execute(
        self,
        run_id: UUID,
        run_revision: int,
        coverage_revision: int | None,
        run_state: str,
        context: dict[str, Any],
    ) -> StageResult:
        if run_state != "corpus_review":
            return StageResult.failed(
                "corpus_review",
                f"corpus_review stage requires corpus_review state, got {run_state}",
            )
        spec = context.get("spec")
        if spec is None:
            return StageResult.failed(
                "corpus_review", "ResearchSpec not available for coverage creation"
            )
        execution_mode = context.get("execution_mode", "autonomous_local")
        try:
            items = self.coverage_service.create_items_from_spec(
                run_id,
                spec,
                execution_mode=execution_mode,
                idempotency_key=f"coverage:items:{run_id}",
                source_event_id=None,
                source_invocation_id=None,
            )
        except Exception as exc:  # noqa: BLE001
            return StageResult.failed(
                "corpus_review", f"coverage creation failed: {exc}"
            )
        context["coverage_items"] = [
            {
                "coverage_item_id": str(item.coverage_item_id),
                "item_type": item.item_type.value,
                "subject_id": item.subject_id,
                "remaining_gap": item.remaining_gap,
            }
            for item in items
        ]
        try:
            self.coverage_service.create_snapshot(
                run_id,
                ledger={
                    "schema_version": "coverage-ledger-v1",
                    "run_id": str(run_id),
                    "revision": 1,
                    "items": [
                        {
                            "coverage_item_id": str(item.coverage_item_id),
                            "item_type": item.item_type.value,
                            "subject_id": item.subject_id,
                            "status": item.status.value,
                            "candidate_ids": [],
                            "snapshot_ids": [],
                            "passage_ids": [],
                            "independent_source_count": 0,
                            "required_independent_source_count": 0,
                            "authority_classes_present": [],
                            "freshness_status": item.freshness_status.value,
                            "remaining_gap": item.remaining_gap,
                            "confidence": item.confidence,
                        }
                        for item in items
                    ],
                    "overall_status": "unassessed",
                },
                coverage_revision=1,
                idempotency_key=f"snapshot:initial:{run_id}",
            )
        except Exception as exc:  # noqa: BLE001
            return StageResult.failed(
                "corpus_review", f"snapshot creation failed: {exc}"
            )
        self.run_service.transition(
            run_id,
            "acquiring",
            expected_revision=run_revision,
            idempotency_key=f"stage:corpus_review_done:{run_id}:{uuid4()}",
            actor_type="orchestrator",
            actor_identifier="CorpusReviewStage",
            triggering_event="run.acquiring",
            reason=f"coverage items created ({len(items)} items, revision 1)",
        )
        return StageResult.ok(
            "corpus_review",
            f"created {len(items)} coverage items, transitioned to acquiring",
            details={
                ContextKeys.COVERAGE_STATUS: "unassessed",
                ContextKeys.OVERALL_STATUS: "unassessed",
            },
        )


class IndexingStage:
    """Lock the pages this run may cite. The worker indexes them separately."""

    def __init__(self, run_service: ResearchRunService) -> None:
        self.run_service = run_service

    def execute(
        self,
        run_id: UUID,
        run_revision: int,
        coverage_revision: int | None,
        run_state: str,
        context: dict[str, Any],
    ) -> StageResult:
        if run_state != "indexing":
            return StageResult.failed(
                "indexing",
                f"indexing stage requires indexing state, got {run_state}",
            )
        try:
            seal = lock_evidence(
                self.run_service,
                AssetPromotionService(self.run_service.uow_factory),
                run_id,
                lifecycle_revision=run_revision,
                actor_type="orchestrator",
                actor_identifier="IndexingStage",
            )
        except CandidateBudgetHardRejected:
            # The resume layer ends the run with this reason.
            raise
        except AssetPromotionError as exc:
            return StageResult.failed("indexing", f"evidence lock failed: {exc}")
        # Locking may have dropped pages; evidence must use only the locked ones.
        if "extracted_assets" in context:
            locked = set(seal.chunk_ids)
            context["extracted_assets"] = [
                asset
                for asset in context["extracted_assets"]
                if locked.issuperset(asset.chunk_ids)
            ]
        return StageResult.ok(
            "indexing",
            "evidence locked, transitioned to coverage_review",
            details={
                "asset_membership_seal_id": str(seal.id),
                "asset_seal_revision": seal.seal_revision,
            },
        )


class EvidencePreparationStage:
    """Create authoritative claims, bindings, and a validated packet."""

    def __init__(
        self,
        run_service: ResearchRunService,
        coverage_service: CoverageService,
        config: StoreConfig,
        corpus_service: Any | None,
        evidence_service: Any | None = None,
        host_artifact_supplier: Any = None,
    ) -> None:
        self.run_service = run_service
        self.coverage_service = coverage_service
        self.config = config
        self.host_artifact_supplier = host_artifact_supplier
        self.corpus_service = corpus_service
        self.evidence_service = evidence_service or getattr(
            run_service, "evidence_service", None
        )

    def _database_research_spec_id(self, run_id: UUID) -> UUID:
        with self.run_service.uow_factory() as uow:
            spec_record = uow.runs.get_research_spec(run_id)
        if spec_record is None or not spec_record.get("id"):
            raise ValueError(
                "authoritative persisted ResearchSpec identity is unavailable"
            )
        return UUID(str(spec_record["id"]))

    def execute(
        self,
        run_id: UUID,
        run_revision: int,
        coverage_revision: int | None,
        run_state: str,
        context: dict[str, Any],
    ) -> StageResult:
        if run_state != "coverage_review":
            return StageResult.failed(
                "evidence_preparation",
                f"evidence preparation requires coverage_review state, got {run_state}",
            )
        if self.corpus_service is None:
            return StageResult.failed(
                "evidence_preparation", "authoritative corpus service unavailable"
            )
        if self.evidence_service is None:
            return StageResult.failed(
                "evidence_preparation", "authoritative evidence service unavailable"
            )
        from .evidence_preparation_service import (
            EvidencePreparationError,
            EvidencePreparationService,
        )
        from .research_controller_contract import ControllerBlockedError
        from .retained_review_service import with_retained_assets
        from .run_pauses import UNUSABLE_ANSWER, may_pause
        from .semantic_service import SemanticCallService, UnusableModelAnswer

        service = EvidencePreparationService(
            corpus_service=self.corpus_service,
            evidence_service=self.evidence_service,
            coverage_service=self.coverage_service,
            semantic_service=SemanticCallService(
                self.run_service.uow_factory,
                host_artifact_supplier=self.host_artifact_supplier,
            ),
            config=self.config,
        )
        try:
            ledger = self.coverage_service.rebuild_projection(
                run_id,
                idempotency_key=(
                    f"evidence-preparation:coverage:{run_id}:r{run_revision}"
                ),
            )
            packet_coverage_revision = int(ledger.revision)
            if packet_coverage_revision < 1:
                raise EvidencePreparationError(
                    "authoritative coverage revision is unavailable"
                )
            self.coverage_service.create_snapshot(
                run_id,
                serialize_model(ledger),
                coverage_revision=packet_coverage_revision,
                idempotency_key=(
                    "evidence-preparation:coverage-snapshot:"
                    f"{run_id}:c{packet_coverage_revision}"
                ),
            )
            context[ContextKeys.COVERAGE_LEDGER] = ledger
            context["coverage_revision"] = packet_coverage_revision
            prepared = service.prepare(
                run_id=run_id,
                run_revision=run_revision,
                spec=context["spec"],
                research_spec_id=self._database_research_spec_id(run_id),
                coverage_revision=packet_coverage_revision,
                extracted_assets=with_retained_assets(
                    self.run_service.uow_factory,
                    run_id,
                    context.get("extracted_assets", []),
                ),
                coverage_items=context.get("coverage_items", []),
            )
        except UnusableModelAnswer as exc:
            if may_pause(
                self.run_service.uow_factory, run_id, UNUSABLE_ANSWER, str(exc)
            ):
                raise
            self.run_service.partial(
                run_id,
                expected_revision=run_revision,
                idempotency_key=f"stage:evidence_preparation:partial:{run_id}",
                actor_type="orchestrator",
                actor_identifier="EvidencePreparationStage",
                reason="the model gave no usable answer about the evidence",
                outcome="partial",
                error=str(exc),
            )
            return StageResult.terminal("evidence_preparation", str(exc))
        except (
            ControllerBlockedError,
            EvidencePreparationError,
            KeyError,
            ValueError,
        ) as exc:
            return StageResult.failed("evidence_preparation", str(exc))
        context["evidence_packet_revision"] = prepared.packet_revision
        context["evidence_packet_coverage_revision"] = prepared.coverage_revision
        context["evidence_packet_coverage_status"] = prepared.coverage_status
        context["missing_primary_hints"] = list(prepared.missing_primary_hints)
        return StageResult.ok(
            "evidence_preparation",
            "authoritative EvidencePacket validated",
            details={
                "evidence_packet_revision": prepared.packet_revision,
                "coverage_revision": prepared.coverage_revision,
                "coverage_status": prepared.coverage_status,
                "claim_count": prepared.claim_count,
                "binding_count": prepared.binding_count,
                "passage_count": prepared.passage_count,
            },
        )


_FOLLOWUP_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "can",
        "current",
        "do",
        "did",
        "does",
        "for",
        "from",
        "has",
        "have",
        "how",
        "in",
        "is",
        "it",
        "many",
        "much",
        "of",
        "on",
        "or",
        "that",
        "the",
        "their",
        "this",
        "to",
        "total",
        "was",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "with",
        "according",
        "official",
        "documentation",
    }
)
_TERM_RE = re.compile(r"[\w.-]+(?:\+\+|#)?")
_YEAR_RE = re.compile(r"(?:19|20)\d{2}")


def _ranked_followup_terms(text: str) -> list[list[str]]:
    groups: list[list[str]] = []
    previous_end = 0
    for match in _TERM_RE.finditer(text):
        token = match.group().strip(".-")
        if len(token) < 2 or token.casefold() in _FOLLOWUP_STOPWORDS:
            continue
        if (
            groups
            and text[previous_end : match.start()].isspace()
            and groups[-1][0][0].isupper()
            and token[0].isupper()
            and len(groups[-1]) < 4
        ):
            groups[-1].append(token)
        else:
            groups.append([token])
        previous_end = match.end()
    return sorted(
        groups,
        key=lambda group: (
            not bool(_YEAR_RE.fullmatch(group[0])),
            not any(
                any(ch in token for ch in "_.-+#")
                or any(ch.isupper() for ch in token[1:])
                for token in group
            ),
            not group[0][0].isupper(),
        ),
    )


def _allocate_followup_terms(
    texts: Sequence[str], max_terms: int
) -> tuple[str, set[int]]:
    """Preserve word groups and return the indexes represented in the query."""
    pools = [_ranked_followup_terms(text) for text in texts]
    minimums = [min((len(group) for group in pool), default=0) for pool in pools]
    tokens: list[str] = []
    seen: set[str] = set()

    def take_group(pool: list[list[str]], allowance: int) -> None:
        for group in pool:
            key = " ".join(group).casefold()
            if len(group) <= allowance and key not in seen:
                tokens.extend(group)
                seen.add(key)
                break

    for index, pool in enumerate(pools):
        take_group(pool, max_terms - len(tokens) - sum(minimums[index + 1 :]))
    while len(tokens) < max_terms:
        before = len(tokens)
        for pool in pools:
            take_group(pool, max_terms - len(tokens))
        if len(tokens) == before:
            break
    represented = {
        index
        for index, pool in enumerate(pools)
        if any(" ".join(group).casefold() in seen for group in pool)
    }
    return " ".join(tokens), represented


def _concise_query_terms(*texts: str, max_terms: int = 8) -> str:
    return _allocate_followup_terms(texts, max_terms)[0]


def _followup_sites(hint: Mapping[str, Any]) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(
            scope.site
            for site in hint.get("sites") or ()
            if (scope := publication_scope(str(site), allow_bare=True)) is not None
            and scope.port is None
        )
    )


def _official_domain_follow_up_queries(
    *,
    spec_model: ResearchSpec,
    missing_primary_hints: Sequence[Mapping[str, Any]],
    already_run: set[str],
    max_queries: int,
) -> list[dict[str, Any]]:
    """Synthesize concise site:<official_domain> + owner follow-up queries."""
    if not missing_primary_hints or max_queries <= 0 or not spec_model.questions:
        return []
    known_qids = {str(q.question_id) for q in spec_model.questions}
    default_qid = str(spec_model.questions[0].question_id)

    proposals: list[dict[str, Any]] = []
    seen_keys = set(already_run)

    def _add(query: str, qids: Sequence[str], owner: str, domain: str) -> None:
        if len(proposals) >= max_queries:
            return
        q_clean = " ".join(query.split())
        if not q_clean:
            return
        try:
            key = _query_key(q_clean)
        except ValueError:
            return
        if key in seen_keys:
            return
        seen_keys.add(key)
        target_qids = list(dict.fromkeys(qids)) or [default_qid]
        proposals.append(
            {
                "query": q_clean,
                "facet": "official_primary_source_followup",
                "target_question_ids": target_qids,
                "target_claim_ids": [],
                "intended_source_class": "primary or controlling source",
                "expected_organizations": [owner] if owner else [],
                "expected_contribution": (
                    f"retrieve official primary source from {domain or owner}"
                ),
            }
        )

    hints = []
    for hint in missing_primary_hints:
        qid = str(hint.get("question_id") or "")
        hints.append(
            (
                qid if qid in known_qids else default_qid,
                str(hint.get("question") or spec_model.objective),
                str(hint.get("owner") or "").strip(),
                _followup_sites(hint),
            )
        )
    # Merge queries under a tight budget only when they share the same scope.
    groups: dict[tuple[str, int], list[tuple[str, str, str]]] = {}
    merge = len(hints) > max_queries
    for index, (qid, question, owner, sites) in enumerate(hints):
        if sites:
            groups.setdefault((sites[0], 0 if merge else index), []).append(
                (qid, question, owner)
            )
    for (site, _), group in groups.items():
        if len(proposals) >= max_queries:
            break
        terms, represented = _allocate_followup_terms(
            [question for _, question, _ in group], 8
        )
        if not terms:
            terms = _concise_query_terms(spec_model.objective)
        if terms:
            owner = next((name for _, _, name in group if name), "")
            qids = [
                qid for index, (qid, _, _) in enumerate(group) if index in represented
            ]
            _add(f"site:{site} {terms}", qids or [group[0][0]], owner, site)

    # Pass 2: secondary official site or natural owner fallback if budget remains.
    for qid, question, owner, sites in hints:
        if len(proposals) >= max_queries:
            break
        if not sites and not owner:
            continue
        terms = _concise_query_terms(question) or _concise_query_terms(
            spec_model.objective
        )
        if not terms:
            continue
        if len(sites) > 1:
            _add(f"site:{sites[1]} {terms}", [qid], owner, sites[1])
        elif owner:
            owner_clean = _concise_query_terms(owner.split("(")[0], max_terms=4)
            if owner_clean:
                if owner_clean.casefold() not in terms.casefold():
                    terms = f"{owner_clean} {terms}"
                _add(terms, [qid], owner, sites[0] if sites else "")

    return proposals


def _query_key(text: str) -> str:
    return str(
        parse_query_structure(text, allow_repository_sites=True)["query"]
    ).casefold()


class CoverageReviewStage:
    """Evaluate coverage and propose next action."""

    def __init__(
        self,
        run_service: ResearchRunService,
        coverage_service: CoverageService,
        strategy_service: StrategyRevisionService,
        config: StoreConfig,
        host_artifact_supplier: Any = None,
    ) -> None:
        self.run_service = run_service
        self.coverage_service = coverage_service
        self.strategy_service = strategy_service
        self.config = config
        self.semantic_service = SemanticCallService(
            run_service.uow_factory,
            host_artifact_supplier=host_artifact_supplier,
        )

    def execute(
        self,
        run_id: UUID,
        run_revision: int,
        coverage_revision: int | None,
        run_state: str,
        context: dict[str, Any],
    ) -> StageResult:
        if run_state != "coverage_review":
            return StageResult.failed(
                "coverage_review",
                f"coverage_review stage requires coverage_review state, got {run_state}",
            )
        try:
            ledger = self.coverage_service.rebuild_projection(
                run_id,
                idempotency_key=f"rebuild:{run_id}:{coverage_revision or 0}",
            )
        except Exception as exc:  # noqa: BLE001
            return StageResult.failed(
                "coverage_review", f"projection rebuild failed: {exc}"
            )
        overall_status = ledger.overall_status.value if ledger else "unassessed"
        new_coverage_revision = (coverage_revision or 0) + 1
        try:
            self.coverage_service.create_snapshot(
                run_id,
                ledger={
                    "schema_version": "coverage-ledger-v1",
                    "run_id": str(run_id),
                    "revision": new_coverage_revision,
                    "items": [
                        {
                            "coverage_item_id": str(item.coverage_item_id),
                            "item_type": item.item_type.value,
                            "subject_id": item.subject_id,
                            "status": item.status.value,
                            "candidate_ids": [str(cid) for cid in item.candidate_ids],
                            "snapshot_ids": [str(sid) for sid in item.snapshot_ids],
                            "passage_ids": [str(pid) for pid in item.passage_ids],
                            "independent_source_count": item.independent_source_count,
                            "required_independent_source_count": item.required_independent_source_count,
                            "authority_classes_present": list(
                                item.authority_classes_present
                            ),
                            "freshness_status": item.freshness_status.value,
                            "remaining_gap": item.remaining_gap,
                            "confidence": item.confidence,
                        }
                        for item in ledger.items
                    ],
                    "overall_status": overall_status,
                },
                coverage_revision=new_coverage_revision,
                idempotency_key=f"snapshot:review:{run_id}:{new_coverage_revision}",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("coverage snapshot creation failed: %s", exc)
        context[ContextKeys.COVERAGE_LEDGER] = ledger
        context[ContextKeys.COVERAGE_STATUS] = overall_status
        context[ContextKeys.OVERALL_STATUS] = overall_status
        exact_gap = context.get("exact_source_coverage_gap")
        exact_reqs = (
            exact_gap.get("requirements") if isinstance(exact_gap, Mapping) else None
        )
        exact_source_exhausted = bool(
            isinstance(exact_reqs, Sequence)
            and exact_reqs
            and all(
                isinstance(req, Mapping)
                and req.get("acquired") is True
                and req.get("reason") == "required_exact_source_not_evidentially_usable"
                for req in exact_reqs
            )
        )
        spec_ctx = context.get("spec")
        spec_map = spec_ctx if isinstance(spec_ctx, Mapping) else {}
        future_event_unanswerable = bool(context.get("_future_event_reason")) or (
            not spec_map.get("exact_source_requirements")
            and is_unanswerable_future_outcome(
                str(spec_map.get("objective") or ""),
                today=datetime.now(timezone.utc).date(),
            )
            is not None
        )
        decision_type, reason = _coverage_decision(
            overall_status,
            budget_exhausted=context.get("_budget_exhausted", False),
            only_disputes_open={
                item.status.value
                for item in (ledger.items if ledger else ())
                if item.item_type.value in {"question", "claim"}
                and item.status.value not in ("satisfied", "waived")
            }
            == {"contradicted"},
            exact_source_exhausted=exact_source_exhausted,
            future_event_unanswerable=future_event_unanswerable,
        )
        executed_queries: set[str] = set()
        max_search_branches = None
        if decision_type == STRATEGY_DECISION_SEARCH:
            max_search_branches = (
                (context.get("authoritative_budget") or {})
                .get("effective_caps", {})
                .get("max_search_branches")
            )
            executed_queries = {
                text
                for row in self.run_service.list_search_responses(run_id)
                if (text := str(row.get("query_text") or "").strip())
            }
            if (
                max_search_branches is not None
                and len(executed_queries) >= max_search_branches
            ):
                decision_type, reason = _coverage_decision(
                    overall_status, budget_exhausted=True
                )
        state_name = decision_to_state(decision_type)
        if state_name in ("failed", "partial"):
            if state_name == "failed":
                self.run_service.fail(
                    run_id,
                    expected_revision=run_revision,
                    idempotency_key=f"stage:coverage_review:failed:{run_id}:{uuid4()}",
                    actor_type="orchestrator",
                    actor_identifier="CoverageReviewStage",
                    reason=f"coverage {overall_status} -> failed ({reason})",
                    outcome="failed",
                )
            else:
                self.run_service.partial(
                    run_id,
                    expected_revision=run_revision,
                    idempotency_key=f"stage:coverage_review:partial:{run_id}:{uuid4()}",
                    actor_type="orchestrator",
                    actor_identifier="CoverageReviewStage",
                    reason=f"coverage {overall_status} -> partial ({reason})",
                    outcome="partial",
                )
            return StageResult.terminal(
                "coverage_review",
                f"coverage {overall_status}, next action: {state_name} ({reason})",
                details={
                    ContextKeys.COVERAGE_STATUS: overall_status,
                    ContextKeys.OVERALL_STATUS: overall_status,
                    ContextKeys.NEXT_ACTION: state_name,
                    ContextKeys.STRATEGY_PROPOSAL_ID: None,
                },
            )
        proposal_id = self._propose_next_action(
            run_id,
            run_revision,
            new_coverage_revision,
            decision_type,
            reason,
            context,
            executed_queries=executed_queries,
            max_search_branches=max_search_branches,
        )
        if proposal_id is None:
            return StageResult.failed(
                "coverage_review", "strategy authorization rejected — cannot proceed"
            )
        self.run_service.transition(
            run_id,
            state_name,
            expected_revision=run_revision,
            idempotency_key=f"stage:coverage_review:{run_id}:{uuid4()}",
            actor_type="orchestrator",
            actor_identifier="CoverageReviewStage",
            triggering_event="run.coverage_review_decision",
            reason=f"coverage {overall_status} -> {state_name} ({reason})",
            completion={
                "coverage_status": overall_status,
                "next_action": state_name,
            },
        )
        result = StageResult.ok(
            "coverage_review",
            f"coverage {overall_status}, next action: {state_name} ({reason})",
            details={
                ContextKeys.COVERAGE_STATUS: overall_status,
                ContextKeys.OVERALL_STATUS: overall_status,
                ContextKeys.NEXT_ACTION: state_name,
                ContextKeys.STRATEGY_PROPOSAL_ID: str(proposal_id)
                if proposal_id
                else None,
            },
        )
        if state_name == "synthesizing":
            return StageResult.terminal(
                "coverage_review",
                f"coverage {overall_status}, next action: {state_name} ({reason})",
                details=result.details,
            )
        return result

    def _propose_next_action(
        self,
        run_id: UUID,
        run_revision: int,
        coverage_revision: int,
        decision_type: str,
        reason: str,
        context: dict[str, Any],
        *,
        executed_queries: Collection[str],
        max_search_branches: int | None,
    ) -> UUID | None:
        ledger = context.get(ContextKeys.COVERAGE_LEDGER)
        unresolved = [
            item
            for item in (ledger.items if ledger else ())
            if item.status.value not in ("satisfied", "waived", "contradicted")
        ]
        target_items = [str(item.coverage_item_id) for item in unresolved]
        if (
            not target_items
            and decision_type == STRATEGY_DECISION_SYNTHESIZE
            and ledger
        ):
            target_items = [str(item.coverage_item_id) for item in ledger.items]
        if not target_items and decision_type == STRATEGY_DECISION_SEARCH:
            return None
        proposed_queries = []
        if decision_type == STRATEGY_DECISION_SEARCH and target_items:
            try:
                proposed_queries = self._generate_adaptive_queries(
                    run_id=run_id,
                    run_revision=run_revision,
                    coverage_revision=coverage_revision,
                    spec=context.get("spec"),
                    unresolved_items=unresolved[:10],
                    executed_queries=executed_queries,
                    max_search_branches=max_search_branches,
                    later_wave_available=(
                        int(context.get(ContextKeys.WAVE_COUNT) or 0) + 1
                        < int(context.get("_max_adaptive_cycles") or 0)
                    ),
                    missing_primary_hints=context.get("missing_primary_hints") or (),
                )
            except (TypeError, ValueError) as exc:
                logger.warning("local semantic adaptive planning failed: %s", exc)
                return None
        try:
            validation = self.strategy_service.validate_proposal(
                run_id=run_id,
                run_revision=run_revision,
                coverage_revision=coverage_revision,
                decision_type=decision_type,
                target_coverage_item_ids=[UUID(tid) for tid in target_items[:10]],
                proposed_queries=proposed_queries,
                estimated_cost={},
                rationale=f"Next action: {decision_type} because {reason}",
                current_run_revision=run_revision,
                current_coverage_revision=coverage_revision,
                run_state="coverage_review",
                is_terminal=decision_type
                in (STRATEGY_DECISION_PARTIAL, STRATEGY_DECISION_FAIL),
                run_exists=True,
                coverage_items_exist=True,
            )
            if not validation.valid:
                logger.warning(
                    "strategy proposal rejected by validation: %s",
                    validation.rejection_reasons,
                )
                return None
        except Exception as exc:  # noqa: BLE001
            logger.warning("strategy proposal validation failed: %s", exc)
            return None
        try:
            proposal = self.strategy_service.create_proposal(
                run_id=run_id,
                run_revision=run_revision,
                coverage_revision=coverage_revision,
                decision_type=decision_type,
                target_coverage_item_ids=[UUID(tid) for tid in target_items[:10]],
                proposed_queries=proposed_queries,
                expected_contribution=f"coverage_{reason}",
                rationale=f"Next action: {decision_type} because {reason}",
                confidence=0.5,
                idempotency_key=f"proposal:{run_id}:{decision_type}:{coverage_revision}",
            )
            decision = self.strategy_service.authorize(
                run_id=run_id,
                proposal_id=proposal.proposal_id,
                current_run_revision=run_revision,
                current_coverage_revision=coverage_revision,
                run_state="coverage_review",
                is_terminal=decision_type
                in (STRATEGY_DECISION_PARTIAL, STRATEGY_DECISION_FAIL),
            )
            if decision.outcome != "accepted":
                logger.warning(
                    "strategy proposal %s rejected: %s",
                    proposal.proposal_id,
                    decision.rejection_reasons,
                )
                return None
            context[ContextKeys.STRATEGY_PROPOSAL_ID] = proposal.proposal_id
            context[ContextKeys.STRATEGY_DECISION_ID] = decision.decision_id
            context[ContextKeys.STRATEGY_DECISION] = decision_type
            if decision_type == STRATEGY_DECISION_SEARCH and proposal.proposed_queries:
                existing = context.get(ContextKeys.AUTHORIZED_QUERIES, [])
                existing.append(
                    {
                        "proposal_id": str(proposal.proposal_id),
                        "decision_type": decision_type,
                        "proposed_queries": list(proposal.proposed_queries),
                    }
                )
                context[ContextKeys.AUTHORIZED_QUERIES] = existing
            return proposal.proposal_id
        except Exception as exc:  # noqa: BLE001
            logger.warning("strategy proposal creation failed: %s", exc)
            return None

    def _generate_adaptive_queries(
        self,
        *,
        run_id: UUID,
        run_revision: int,
        coverage_revision: int,
        spec: object,
        unresolved_items: list[Any],
        executed_queries: Collection[str] = (),
        max_search_branches: int | None = None,
        later_wave_available: bool = False,
        missing_primary_hints: Sequence[Mapping[str, Any]] = (),
    ) -> list[dict[str, Any]]:
        if not unresolved_items:
            return []
        if not isinstance(spec, dict):
            raise ValueError(
                "adaptive semantic planning requires persisted ResearchSpec"
            )
        spec_model = load_model(spec)
        if not isinstance(spec_model, ResearchSpec):
            raise ValueError("adaptive semantic planning ResearchSpec is malformed")

        targets: list[str] = []
        unresolved_semantic_ids: set[str] = set()
        for item in unresolved_items:
            item_type = getattr(item.item_type, "value", item.item_type)
            subject_id = str(getattr(item, "subject_id", ""))
            targets.append(
                f"{item_type}: {coverage_target_text(spec, str(item_type), subject_id)}"
            )
            if str(item_type) in {"question", "claim"}:
                unresolved_semantic_ids.add(subject_id)

        already_run = {_query_key(text) for text in executed_queries}
        remaining_branches = (
            min(5, max_search_branches - len(executed_queries))
            if max_search_branches is not None
            else 5
        )
        if remaining_branches <= 0:
            return []
        official_queries = _official_domain_follow_up_queries(
            spec_model=spec_model,
            missing_primary_hints=missing_primary_hints,
            already_run=already_run,
            max_queries=remaining_branches,
        )
        # When only source_requirement is open and claim_binding already named
        # the official primary sites, synthesize concise site:<domain> + owner
        # follow-up queries deterministically without an extra LLM call.
        if not unresolved_semantic_ids and official_queries:
            return official_queries

        if (
            later_wave_available
            and remaining_branches > 1
            and needs_comparative_source_follow_up(spec_model)
        ):
            remaining_branches -= 1
            # Use this wave for unresolved answers. An official query belongs in
            # this wave if it can also help answer one of those open questions.
            official_queries = [
                query
                for query in official_queries
                if unresolved_semantic_ids.intersection(query["target_question_ids"])
            ]

        # The planner sees only the unanswered questions and claims. Given the
        # whole ResearchSpec it searches for everything again.
        open_questions = tuple(
            item
            for item in spec_model.questions
            if str(item.question_id) in unresolved_semantic_ids
        )
        if unresolved_semantic_ids:
            spec_model = replace(
                spec_model,
                questions=open_questions or spec_model.questions,
                claims_to_validate=tuple(
                    item
                    for item in spec_model.claims_to_validate
                    if str(item.claim_id) in unresolved_semantic_ids
                ),
            )
        topic = (
            f"{spec_model.objective}\n"
            "Earlier searches already answered part of this objective. Search only "
            "for these unresolved coverage targets:\n- " + "\n- ".join(targets)
        )
        if missing_primary_hints:
            site_lines = [
                f"{h.get('owner') or 'official'}: {', '.join(sites)}"
                for h in missing_primary_hints
                if (sites := _followup_sites(h))
            ]
            if site_lines:
                topic += (
                    "\nKnown official primary sites for missing primary citations "
                    "(use site:<domain> for publisher hosts and use the owner and "
                    "repository as search terms for code hosts):\n- "
                    + "\n- ".join(site_lines)
                )
        if executed_queries:
            topic += (
                "\nThese searches were already run. Do not repeat them:\n- "
                + "\n- ".join(sorted(executed_queries))
            )
        queries, provenance = semantic_query_proposals(
            topic=topic,
            max_queries=min(remaining_branches, len(unresolved_items)),
            semantic_service=self.semantic_service,
            semantic_context={
                "run_id": str(run_id),
                "run_revision": run_revision,
                "coverage_revision": coverage_revision,
                "stage": "adaptive_query_planning",
                "schema_name": "search-query-proposal-v1",
                "schema_version": 1,
                "artifact_type": "search_query_proposal",
                "idempotency_key": (
                    f"adaptive-query-planner:{run_id}:r{run_revision}:c{coverage_revision}"
                ),
                "research_spec": spec,
            },
            spec=spec_model,
        )
        if not queries:
            detail = str(
                provenance.get("error") or provenance.get("status") or "unknown"
            )
            raise ValueError(
                "local semantic adaptive planner produced no authorized queries: "
                + detail
            )
        queries = [
            query
            for query in queries
            if not CODE_HOSTS.intersection(
                site.removeprefix("www.")
                for site in parse_query_structure(query["query"])["domain_restrictions"]
            )
        ]
        fresh = [
            query for query in queries if _query_key(query["query"]) not in already_run
        ]
        if official_queries:
            existing_keys = {_query_key(q["query"]) for q in fresh}
            for oq in official_queries:
                if _query_key(oq["query"]) not in existing_keys:
                    fresh.insert(0, oq)
                    existing_keys.add(_query_key(oq["query"]))
                    break
        if not fresh:
            # Every proposal repeats an earlier search, so ask the open questions
            # as they are written.
            fresh = [
                query
                for query in questions_as_written(spec_model, len(spec_model.questions))
                if _query_key(query["query"]) not in already_run
            ]
        return (fresh or queries)[:remaining_branches]


class TerminalStage:
    """Handle terminal outcomes (completed, partial, failed)."""

    def __init__(self, run_service: ResearchRunService) -> None:
        self.run_service = run_service

    def execute(
        self,
        run_id: UUID,
        run_revision: int,
        coverage_revision: int | None,
        run_state: str,
        context: dict[str, Any],
    ) -> StageResult:
        outcome = context.get("_terminal_outcome", "partial")
        if run_state not in ("validating", "partial", "failed"):
            return StageResult.failed(
                "terminal",
                f"terminal stage requires validating/partial/failed state, got {run_state}",
            )
        if run_state == "validating":
            if outcome == "completed":
                self.run_service.complete(
                    run_id,
                    expected_revision=run_revision,
                    idempotency_key=f"terminal:completed:{run_id}:{uuid4()}",
                    actor_type="orchestrator",
                    actor_identifier="TerminalStage",
                    reason=context.get("_terminal_reason", "sufficient coverage"),
                    outcome="completed",
                )
            elif outcome == "partial":
                self.run_service.partial(
                    run_id,
                    expected_revision=run_revision,
                    idempotency_key=f"terminal:partial:{run_id}:{uuid4()}",
                    actor_type="orchestrator",
                    actor_identifier="TerminalStage",
                    reason=context.get("_terminal_reason", "partial coverage"),
                    outcome="partial",
                )
            else:
                self.run_service.fail(
                    run_id,
                    expected_revision=run_revision,
                    idempotency_key=f"terminal:failed:{run_id}:{uuid4()}",
                    actor_type="orchestrator",
                    actor_identifier="TerminalStage",
                    reason=context.get("_terminal_reason", "research failed"),
                    outcome="failed",
                )
        return StageResult.terminal(
            "terminal",
            f"run ended in {run_state} state",
            details={"outcome": outcome},
        )


class ResearchOrchestrator:
    """The stages of a run and what they share.

    ``ResumableResearchOrchestrator`` drives them; there is one path for new and
    interrupted runs.

    Production callers must construct this class through
    ``firecrawl_skill.research_store.composition``. The application object has
    no config-driven builder and therefore cannot depend back on the canonical
    root.
    """

    def __init__(
        self,
        run_service: ResearchRunService,
        coverage_service: CoverageService,
        strategy_service: StrategyRevisionService,
        acquisition_service: AcquisitionExecutor,
        config: StoreConfig,
        corpus_service: Any | None = None,
        orchestrator_config: OrchestratorConfig | None = None,
        extraction_service: Any | None = None,
        evidence_service: Any | None = None,
        *,
        acquisition_stage_cls: Callable[..., StageHandler],
        extraction_stage_cls: Callable[..., StageHandler],
    ) -> None:
        self.run_service = run_service
        self.coverage_service = coverage_service
        self.strategy_service = strategy_service
        self.acquisition_service = acquisition_service
        self.config = config
        self.orchestrator_config = orchestrator_config or OrchestratorConfig()
        self.corpus_service = corpus_service
        self._planning = PlanningStage(run_service, config)
        self._corpus_review = CorpusReviewStage(run_service, coverage_service)
        self._acquisition = acquisition_stage_cls(
            run_service, acquisition_service, coverage_service, strategy_service, config
        )
        self._extraction = extraction_stage_cls(
            run_service,
            coverage_service,
            config,
            corpus_service=corpus_service,
            extraction_service=extraction_service,
        )
        self._indexing = IndexingStage(run_service)
        self._evidence_preparation = EvidencePreparationStage(
            run_service,
            coverage_service,
            config,
            corpus_service,
            evidence_service=evidence_service,
            host_artifact_supplier=self.orchestrator_config.host_artifact_supplier,
        )
        self._coverage_review = CoverageReviewStage(
            run_service,
            coverage_service,
            strategy_service,
            config,
            host_artifact_supplier=self.orchestrator_config.host_artifact_supplier,
        )
        self._terminal = TerminalStage(run_service)
        self._stages: dict[str, StageHandler] = {
            "planning": self._planning,
            "corpus_review": self._corpus_review,
            "acquisition": self._acquisition,
            "extraction": self._extraction,
            "indexing": self._indexing,
            "evidence_preparation": self._evidence_preparation,
            "coverage_review": self._coverage_review,
            "terminal": self._terminal,
        }

    def _execute_stage(
        self,
        stage_name: str,
        run_id: UUID,
        run_revision: int,
        coverage_revision: int | None,
        run_state: str,
        context: dict[str, Any],
    ) -> StageResult:
        stage = self._stages.get(stage_name)
        if stage is None:
            return StageResult.failed("unknown", f"unknown stage: {stage_name}")
        start = time.monotonic()
        result = stage.execute(
            run_id, run_revision, coverage_revision, run_state, context
        )
        duration_ms = int((time.monotonic() - start) * 1000)
        details = dict(result.details or {})
        details["duration_ms"] = duration_ms
        logger.info(
            "stage %s: outcome=%s summary=%s duration=%dms",
            stage_name,
            result.outcome.value,
            result.summary,
            duration_ms,
        )
        return StageResult(
            stage=result.stage,
            outcome=result.outcome,
            summary=result.summary,
            details=details,
            events=result.events,
            warnings=result.warnings,
            error=result.error,
        )

    def _failed_result(self, run_id: UUID, error: str) -> OrchestratorResult:
        try:
            status = self.run_service.status(run_id=run_id)
            if status.state not in {"completed", "partial", "failed", "cancelled"}:
                self.run_service.fail(
                    run_id,
                    expected_revision=status.lifecycle_revision,
                    idempotency_key=f"orchestrator:failed:{run_id}:{uuid4()}",
                    actor_type="orchestrator",
                    actor_identifier="ResearchOrchestrator",
                    triggering_event="run.failed",
                    reason=error,
                    outcome="failed",
                    error=error,
                )
        except Exception:
            logger.exception("could not persist failed run state for %s", run_id)
        return OrchestratorResult(
            run_id=run_id,
            final_state="failed",
            outcome="failed",
            error=error,
        )


__all__ = [
    "STRATEGY_DECISION_FAIL",
    "STRATEGY_DECISION_PARTIAL",
    "STRATEGY_DECISION_SEARCH",
    "STRATEGY_DECISION_SYNTHESIZE",
    "ContextKeys",
    "CorpusReviewStage",
    "CoverageReviewStage",
    "IndexingStage",
    "OrchestratorConfig",
    "OrchestratorResult",
    "PlanningStage",
    "ResearchOrchestrator",
    "StageHandler",
    "StageOutcome",
    "StageResult",
    "TerminalStage",
    "_coverage_decision",
    "decision_to_state",
]
