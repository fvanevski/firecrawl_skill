"""PostgreSQL-authoritative ranking provenance and corpus-budget gates."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from firecrawl_skill.research_store.acquisition.candidate_ranking import (
    BudgetCheckResult,
    CandidateBudget,
    UrlType,
    check_corpus_budget,
    classify_url,
    is_generic_url_type,
)

from .run_budget_authority import load_persisted_candidate_budget


class CandidatePolicyError(RuntimeError):
    """Authoritative candidate-policy persistence or validation failed."""


@dataclass(frozen=True)
class BudgetMetrics:
    candidate_count: int
    total_bytes: int
    total_chunks: int
    generic_page_count: int
    extraction_attempts: int
    per_asset_chunk_counts: Mapping[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_count": self.candidate_count,
            "total_bytes": self.total_bytes,
            "total_chunks": self.total_chunks,
            "generic_page_count": self.generic_page_count,
            "extraction_attempts": self.extraction_attempts,
            "per_asset_chunk_counts": dict(sorted(self.per_asset_chunk_counts.items())),
        }

    def check(self, budget: CandidateBudget, phase: str) -> BudgetCheckResult:
        # Later checks also count saved pages, which cost nothing to use again.
        choosing = phase == "pre_extraction"
        return check_corpus_budget(
            self.candidate_count if choosing else 0,
            self.extraction_attempts,
            budget=budget,
        )


@dataclass(frozen=True)
class BudgetDecision:
    check_id: UUID
    phase: str
    result: BudgetCheckResult
    content_sha256: str

    @property
    def accepted(self) -> bool:
        return self.result.accepted

    def summary(self) -> dict[str, Any]:
        return {
            "budget_check_id": str(self.check_id),
            "phase": self.phase,
            "accepted": self.accepted,
            "violations": [item.to_dict() for item in self.result.violations],
            "content_sha256": self.content_sha256,
        }

    @property
    def message(self) -> str:
        limits = "; ".join(item.message for item in self.result.violations)
        return f"candidate budget exceeded: phase={self.phase} check={self.check_id} {limits}"


def pre_extraction_scope(
    rankings: Sequence[Mapping[str, Any]],
    selected_candidate_ids: Sequence[UUID],
) -> dict[str, Any]:
    """Return the exact candidate scope fingerprinted by pre-extraction checks."""

    ranked_candidates: list[dict[str, Any]] = []
    for row in rankings:
        item: dict[str, Any] = {
            "candidate_id": str(row["candidate_id"]),
            "url_type": str(row["url_type"]),
            "decision": str(row["decision"]),
            "selected_ordinal": row.get("selected_ordinal"),
        }
        for key in ("search_response_id", "candidate_occurrence_id", "decision_reason"):
            value = row.get(key)
            if value is not None:
                item[key] = str(value)
        coverage_items = row.get("coverage_item_ids")
        if coverage_items is not None:
            if not isinstance(coverage_items, Sequence) or isinstance(
                coverage_items, (str, bytes)
            ):
                raise CandidatePolicyError(
                    "pre-extraction coverage_item_ids must be a sequence"
                )
            item["coverage_item_ids"] = [str(value) for value in coverage_items]
        ranked_candidates.append(item)
    return {
        "ranked_candidates": ranked_candidates,
        "selected_candidate_ids": [str(item) for item in selected_candidate_ids],
    }


class CandidatePolicyService:
    """Persist immutable ranking decisions and exact scope-bound budget checks."""

    def __init__(self, uow_factory, *, lock_state: str = "indexing"):
        self.lock_state = lock_state
        self.uow_factory = uow_factory

    @staticmethod
    def _run_candidate_budget(
        uow: Any,
        run_id: UUID,
        fallback: CandidateBudget,
    ) -> CandidateBudget:
        """Prefer candidate policy persisted with a canonical planning snapshot."""

        runs = getattr(uow, "runs", None)
        getter = getattr(runs, "get_latest_budget_snapshot", None)
        if not callable(getter):
            return fallback
        row = getter(run_id)
        if row is None:
            return fallback
        if not isinstance(row, Mapping):
            raise CandidatePolicyError("persisted run budget snapshot row is malformed")
        raw_snapshot = row.get("snapshot")
        if isinstance(raw_snapshot, str):
            try:
                raw_snapshot = json.loads(raw_snapshot)
            except json.JSONDecodeError as exc:
                raise CandidatePolicyError(
                    "persisted run budget snapshot is not valid JSON"
                ) from exc
        if not isinstance(raw_snapshot, Mapping):
            raise CandidatePolicyError("persisted run budget snapshot is malformed")
        try:
            return load_persisted_candidate_budget(raw_snapshot)
        except (TypeError, ValueError) as exc:
            raise CandidatePolicyError(str(exc)) from exc

    def settled_selection(
        self, run_id: UUID, lifecycle_revision: int | None = None
    ) -> dict[str, Any] | None:
        """Return the accepted page selection made at one run revision.

        Without a revision this is the latest round's. A check that exceeded a
        limit is not accepted. Two accepted selections at one revision are
        ambiguous, so that fails.
        """

        max_rows = 100
        with self.uow_factory() as uow:
            connection = getattr(uow, "connection", None)
            if connection is None or not callable(getattr(connection, "cursor", None)):
                return None
            with connection.cursor() as cursor:
                cursor.execute(
                    """SELECT id,scope,hard_violations,content_sha256
                         FROM corpus_budget_checks
                        WHERE run_id=%s AND phase='pre_extraction'
                          AND lifecycle_revision=COALESCE(%s,(
                            SELECT max(lifecycle_revision) FROM corpus_budget_checks
                             WHERE run_id=%s AND phase='pre_extraction'))
                        ORDER BY created_at,id LIMIT %s""",
                    (run_id, lifecycle_revision, run_id, max_rows + 1),
                )
                rows = cursor.fetchall()
                if len(rows) > max_rows:
                    raise CandidatePolicyError("too many page-selection checks")
                settled: list[dict[str, Any]] = []
                for check_id, scope, violations, digest in rows:
                    if violations:
                        continue
                    settled.append(
                        {
                            "check_id": UUID(str(check_id)),
                            "scope": dict(scope),
                            "content_sha256": str(digest),
                        }
                    )
        if len(settled) > 1:
            raise CandidatePolicyError("more than one page selection was accepted")
        return settled[0] if settled else None

    def record_rankings(
        self,
        run_id: UUID,
        search_response_id: UUID,
        invocation_id: UUID,
        rankings: Sequence[Mapping[str, Any]],
    ) -> None:
        from .postgres_acquisition import CandidateRankingConflictError

        try:
            with self.uow_factory() as uow:
                uow.candidates.record_rankings(
                    run_id, search_response_id, invocation_id, rankings
                )
        except CandidateRankingConflictError as exc:
            raise CandidatePolicyError(str(exc)) from exc

    def evaluate_pre_extraction(
        self,
        run_id: UUID,
        invocation_id: UUID | None,
        rankings: Sequence[Mapping[str, Any]],
        selected_candidate_ids: Sequence[UUID],
        budget: CandidateBudget,
        *,
        lifecycle_revision: int | None = None,
    ) -> BudgetDecision:
        with self.uow_factory() as uow, uow.connection.cursor() as cursor:
            budget = self._run_candidate_budget(uow, run_id, budget)
            current = self._asset_metrics(uow, cursor, run_id)
            attempts = self._attempts(cursor, run_id) + len(selected_candidate_ids)
        chosen = {str(item) for item in selected_candidate_ids}
        metrics = BudgetMetrics(
            len(rankings),
            current.total_bytes,
            current.total_chunks,
            sum(
                is_generic_url_type(UrlType(str(row["url_type"])))
                for row in rankings
                if str(row["candidate_id"]) in chosen
            ),
            attempts,
            current.per_asset_chunk_counts,
        )
        scope = pre_extraction_scope(rankings, selected_candidate_ids)
        return self._record_check(
            run_id,
            "pre_extraction",
            metrics,
            budget,
            scope,
            invocation_id=invocation_id,
            lifecycle_revision=lifecycle_revision,
        )

    def evaluate_post_extraction(
        self,
        run_id: UUID,
        invocation_id: UUID,
        budget: CandidateBudget,
    ) -> BudgetDecision:
        with self.uow_factory() as uow, uow.connection.cursor() as cursor:
            budget = self._run_candidate_budget(uow, run_id, budget)
            measured = self._asset_metrics(uow, cursor, run_id)
            metrics = BudgetMetrics(
                measured.candidate_count,
                measured.total_bytes,
                measured.total_chunks,
                measured.generic_page_count,
                self._attempts(cursor, run_id),
                measured.per_asset_chunk_counts,
            )
        return self._record_check(
            run_id,
            "post_extraction",
            metrics,
            budget,
            {"asset_ids": sorted(metrics.per_asset_chunk_counts)},
            invocation_id=invocation_id,
        )

    def evaluate_completion_admission(
        self,
        run_id: UUID,
        lifecycle_revision: int,
        budget: CandidateBudget,
    ) -> BudgetDecision:
        with self.uow_factory() as uow, uow.connection.cursor() as cursor:
            self._require_lock_revision(uow, cursor, run_id, lifecycle_revision)
            budget = self._run_candidate_budget(uow, run_id, budget)
            measured = self._completion_metrics(uow, cursor, run_id, True)
            metrics = BudgetMetrics(
                measured.candidate_count,
                measured.total_bytes,
                measured.total_chunks,
                measured.generic_page_count,
                self._attempts(cursor, run_id),
                measured.per_asset_chunk_counts,
            )
        return self._record_check(
            run_id,
            "completion_admission",
            metrics,
            budget,
            {"subject_ids": sorted(metrics.per_asset_chunk_counts)},
            lifecycle_revision=lifecycle_revision,
        )

    def evaluate_completion_admission_preview(
        self,
        run_id: UUID,
        lifecycle_revision: int,
        budget: CandidateBudget,
    ) -> BudgetDecision:
        """Measure the retained set while the run is still acquiring.

        The preview persists an append-only ``completion_admission`` row bound to
        the acquiring lifecycle revision, so a set that exceeds a limit is refused
        while pages can still be rejected. It never authorizes sealing; the
        authoritative check still runs after the transition.
        """
        with self.uow_factory() as uow, uow.connection.cursor() as cursor:
            self._require_acquiring_revision(uow, cursor, run_id, lifecycle_revision)
            budget = self._run_candidate_budget(uow, run_id, budget)
            measured = _measure(
                uow,
                cursor,
                run_id,
                table="run_asset_promotion_subjects",
                stages=["retained"],
            )
            metrics = BudgetMetrics(
                measured.candidate_count,
                measured.total_bytes,
                measured.total_chunks,
                measured.generic_page_count,
                self._attempts(cursor, run_id),
                measured.per_asset_chunk_counts,
            )
        return self._record_check(
            run_id,
            "completion_admission",
            metrics,
            budget,
            {"subject_ids": sorted(metrics.per_asset_chunk_counts)},
            lifecycle_revision=lifecycle_revision,
        )

    def require_matching_completion_admission_preview(
        self,
        uow: Any,
        cursor: Any,
        run_id: UUID,
        lifecycle_revision: int,
        budget: CandidateBudget,
        preview_check_id: UUID,
    ) -> BudgetDecision:
        """Revalidate an accepted preview under the caller's acquiring run lock.

        This method intentionally accepts an existing UoW/cursor. The caller can
        therefore hold the authoritative run lock, remeasure the retained set,
        prove exact preview identity, and commit the first lifecycle transition
        in the same PostgreSQL transaction.
        """
        self._require_acquiring_revision(uow, cursor, run_id, lifecycle_revision)
        budget = self._run_candidate_budget(uow, run_id, budget)
        measured = _measure(
            uow,
            cursor,
            run_id,
            table="run_asset_promotion_subjects",
            stages=["retained"],
        )
        metrics = BudgetMetrics(
            measured.candidate_count,
            measured.total_bytes,
            measured.total_chunks,
            measured.generic_page_count,
            self._attempts(cursor, run_id),
            measured.per_asset_chunk_counts,
        )
        result = metrics.check(budget, "completion_admission")
        scope = {"subject_ids": sorted(metrics.per_asset_chunk_counts)}
        digest = _check_digest(
            run_id,
            "completion_admission",
            lifecycle_revision,
            metrics,
            budget,
            scope,
            result,
        )
        cursor.execute(
            """SELECT lifecycle_revision,content_sha256
                 FROM corpus_budget_checks
                WHERE id=%s AND run_id=%s AND phase='completion_admission'
                FOR SHARE""",
            (preview_check_id, run_id),
        )
        row = cursor.fetchone()
        if row is None:
            raise CandidatePolicyError(
                f"completion-admission preview {preview_check_id} does not belong "
                f"to run {run_id}"
            )
        stored_revision, stored_digest = row
        if stored_revision is None or int(stored_revision) != lifecycle_revision:
            raise CandidatePolicyError(
                "completion-admission preview revision no longer matches the "
                "acquiring run revision; re-curate and retry seal-acquisition"
            )
        if str(stored_digest) != digest:
            raise CandidatePolicyError(
                "completion-admission preview changed before acquisition seal; "
                "re-curate and retry seal-acquisition"
            )
        decision = self._decision(cursor, preview_check_id, result, digest)
        if not decision.accepted:
            raise CandidatePolicyError(decision.message)
        return decision

    def require_matching_completion_check(
        self,
        uow: Any,
        cursor: Any,
        run_id: UUID,
        lifecycle_revision: int,
        budget: CandidateBudget,
        *,
        include_evidence: bool = False,
    ) -> BudgetDecision:
        self._require_lock_revision(uow, cursor, run_id, lifecycle_revision)
        budget = self._run_candidate_budget(uow, run_id, budget)
        measured = self._completion_metrics(uow, cursor, run_id, include_evidence)
        metrics = BudgetMetrics(
            measured.candidate_count,
            measured.total_bytes,
            measured.total_chunks,
            measured.generic_page_count,
            self._attempts(cursor, run_id),
            measured.per_asset_chunk_counts,
        )
        result = metrics.check(budget, "completion_admission")
        scope = {"subject_ids": sorted(metrics.per_asset_chunk_counts)}
        digest = _check_digest(
            run_id,
            "completion_admission",
            lifecycle_revision,
            metrics,
            budget,
            scope,
            result,
        )
        cursor.execute(
            """SELECT id FROM corpus_budget_checks
               WHERE run_id=%s AND phase='completion_admission'
                 AND content_sha256=%s""",
            (run_id, digest),
        )
        row = cursor.fetchone()
        if row is None:
            raise CandidatePolicyError(
                "completion membership changed after its budget check; rerun admission"
            )
        decision = self._decision(cursor, UUID(str(row[0])), result, digest)
        if not decision.accepted:
            raise CandidatePolicyError(decision.message)
        return decision

    def list_checks(self, run_id: UUID) -> list[dict[str, Any]]:
        with self.uow_factory() as uow, uow.connection.cursor() as cursor:
            cursor.execute(
                """SELECT id,phase,invocation_id,lifecycle_revision,candidate_count,
                   total_bytes,total_chunks,generic_page_count,extraction_attempts,
                   per_asset_chunk_counts,scope,budget,hard_violations,
                   content_sha256,created_at
                   FROM corpus_budget_checks WHERE run_id=%s ORDER BY created_at,id""",
                (run_id,),
            )
            names = (
                "id",
                "phase",
                "invocation_id",
                "lifecycle_revision",
                "candidate_count",
                "total_bytes",
                "total_chunks",
                "generic_page_count",
                "extraction_attempts",
                "per_asset_chunk_counts",
                "scope",
                "budget",
                "violations",
                "content_sha256",
                "created_at",
            )
            result = []
            for row in cursor.fetchall():
                item = dict(zip(names, row, strict=True))
                check_id = UUID(str(item["id"]))
                item["id"] = str(check_id)
                if item["invocation_id"] is not None:
                    item["invocation_id"] = str(item["invocation_id"])
                result.append(item)
            return result

    def _record_check(
        self,
        run_id: UUID,
        phase: str,
        metrics: BudgetMetrics,
        budget: CandidateBudget,
        scope: Mapping[str, Any],
        *,
        invocation_id: UUID | None = None,
        lifecycle_revision: int | None = None,
    ) -> BudgetDecision:
        result = metrics.check(budget, phase)
        digest = _check_digest(
            run_id, phase, lifecycle_revision, metrics, budget, scope, result
        )
        with self.uow_factory() as uow, uow.connection.cursor() as cursor:
            cursor.execute(
                """INSERT INTO corpus_budget_checks(
                   run_id,invocation_id,lifecycle_revision,phase,candidate_count,
                   total_bytes,total_chunks,generic_page_count,extraction_attempts,
                   per_asset_chunk_counts,scope,budget,accepted_without_override,
                   hard_violations,content_sha256)
                   VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT(run_id,phase,content_sha256) DO NOTHING RETURNING id""",
                (
                    run_id,
                    invocation_id,
                    lifecycle_revision,
                    phase,
                    metrics.candidate_count,
                    metrics.total_bytes,
                    metrics.total_chunks,
                    metrics.generic_page_count,
                    metrics.extraction_attempts,
                    json.dumps(dict(sorted(metrics.per_asset_chunk_counts.items()))),
                    json.dumps(scope, sort_keys=True),
                    json.dumps(budget.to_dict(), sort_keys=True),
                    result.accepted,
                    json.dumps([item.to_dict() for item in result.violations]),
                    digest,
                ),
            )
            row = cursor.fetchone()
            if row is None:
                cursor.execute(
                    """SELECT id FROM corpus_budget_checks
                       WHERE run_id=%s AND phase=%s AND content_sha256=%s""",
                    (run_id, phase, digest),
                )
                row = cursor.fetchone()
            if row is None:
                raise CandidatePolicyError("budget check idempotency race")
            return self._decision(cursor, UUID(str(row[0])), result, digest)

    @staticmethod
    def _decision(cursor, check_id, result, digest) -> BudgetDecision:
        return BudgetDecision(
            check_id,
            _phase(cursor, check_id),
            result,
            digest,
        )

    @staticmethod
    def _attempts(cursor, run_id: UUID) -> int:
        cursor.execute(
            "SELECT count(*) FROM extraction_attempts WHERE run_id=%s", (run_id,)
        )
        return int(cursor.fetchone()[0] or 0)

    def _require_lock_revision(self, uow, cursor, run_id, revision) -> None:
        state, current = uow.runs._lock_workflow_run(cursor, run_id)
        if state != self.lock_state:
            raise CandidatePolicyError(
                f"run {run_id} must be {self.lock_state}; got {state}"
            )
        if int(current) != revision:
            raise CandidatePolicyError(
                f"candidate budget revision is stale: expected {revision}, current {current}"
            )

    @staticmethod
    def _require_acquiring_revision(uow, cursor, run_id, revision) -> None:
        state, current = uow.runs._lock_workflow_run(cursor, run_id)
        if state != "acquiring":
            raise CandidatePolicyError(f"run {run_id} must be acquiring; got {state}")
        if int(current) != revision:
            raise CandidatePolicyError(
                f"candidate budget revision is stale: expected {revision}, current {current}"
            )

    @staticmethod
    def _asset_metrics(uow, cursor, run_id) -> BudgetMetrics:
        return _measure(uow, cursor, run_id, table="research_run_assets")

    @staticmethod
    def _completion_metrics(uow, cursor, run_id, include_evidence) -> BudgetMetrics:
        return _measure(
            uow,
            cursor,
            run_id,
            table="run_asset_promotion_subjects",
            include_evidence=include_evidence,
        )


def _phase(cursor, check_id: UUID) -> str:
    cursor.execute("SELECT phase FROM corpus_budget_checks WHERE id=%s", (check_id,))
    row = cursor.fetchone()
    if row is None:
        raise CandidatePolicyError("budget check disappeared")
    return str(row[0])


def _measure(
    uow,
    cursor,
    run_id,
    *,
    table,
    include_evidence=False,
    stages=None,
) -> BudgetMetrics:
    if table == "research_run_assets":
        prefix = """SELECT asset.snapshot_id,COALESCE(snapshot.raw_byte_length,0),
                   COALESCE(candidate.canonical_url,source.canonical_url),
                   count(DISTINCT chunk.id)
                   FROM research_run_assets asset
                   JOIN asset_snapshots snapshot ON snapshot.id=asset.snapshot_id
                   JOIN sources source ON source.id=snapshot.source_id
                   LEFT JOIN run_asset_promotion_subjects subject
                     ON subject.run_id=asset.run_id AND subject.snapshot_id=asset.snapshot_id
                    AND subject.role=asset.role
                   LEFT JOIN search_candidates candidate ON candidate.id=subject.candidate_id"""
        where = "WHERE asset.run_id=%s"
        group = "GROUP BY asset.snapshot_id,snapshot.raw_byte_length,candidate.canonical_url,source.canonical_url"
    else:
        prefix = """SELECT subject.id,COALESCE(snapshot.raw_byte_length,0),
                    COALESCE(candidate.canonical_url,source.canonical_url),
                    count(DISTINCT chunk.id)
                    FROM run_asset_promotion_subjects subject
                    JOIN asset_snapshots snapshot ON snapshot.id=subject.snapshot_id
                    JOIN sources source ON source.id=snapshot.source_id
                    LEFT JOIN search_candidates candidate ON candidate.id=subject.candidate_id"""
        if stages is None:
            stages = ["completion_critical"]
            if include_evidence:
                stages.insert(0, "evidence_eligible")
        where = "WHERE subject.run_id=%s AND subject.current_stage = ANY(%s)"
        group = "GROUP BY subject.id,snapshot.raw_byte_length,candidate.canonical_url,source.canonical_url"
    joins = """LEFT JOIN documents document ON document.snapshot_id=snapshot.id
             AND document.parser_version=%s AND document.normalization_version=%s
             LEFT JOIN chunks chunk ON chunk.document_id=document.id
             AND chunk.chunker_version=%s"""
    params = [
        uow.parser_version,
        uow.normalization_version,
        uow.chunker_version,
        run_id,
    ]
    if table != "research_run_assets":
        params.append(stages)
    cursor.execute(f"{prefix} {joins} {where} {group}", tuple(params))
    rows = cursor.fetchall()
    counts = {str(row[0]): int(row[3] or 0) for row in rows}
    return BudgetMetrics(
        len(rows),
        sum(int(row[1] or 0) for row in rows),
        sum(counts.values()),
        sum(is_generic_url_type(classify_url(str(row[2] or ""))) for row in rows),
        0,
        counts,
    )


def _check_digest(run_id, phase, lifecycle_revision, metrics, budget, scope, result):
    return _sha256(
        {
            "schema_version": "candidate-budget-check-v2",
            "run_id": str(run_id),
            "phase": phase,
            "lifecycle_revision": lifecycle_revision,
            "metrics": metrics.to_dict(),
            "scope": scope,
            "budget": budget.to_dict(),
            "violations": [item.to_dict() for item in result.violations],
        }
    )


def _sha256(value: Mapping[str, Any]) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hashlib.sha256(raw).hexdigest()


__all__ = [
    "BudgetDecision",
    "BudgetMetrics",
    "CandidatePolicyError",
    "CandidatePolicyService",
    "pre_extraction_scope",
]
