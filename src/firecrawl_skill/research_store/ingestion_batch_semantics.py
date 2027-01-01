"""Issue #217 authoritative ingestion-batch contract.

The repository already uses explicit package-level production extension points
for release-candidate corrections (see ``research_store.__init__``). This
module installs the RC-11/RC-12/RC-13 contract on those canonical classes while
keeping PostgreSQL as the only lifecycle, provenance, timing, and exact
membership authority.

New v43 batches are strict:

* every batch member has an exact PostgreSQL constituent timing source;
* extraction-backed members use the exact linked extraction attempt;
* direct-ingestion members persist their own start/completion timestamps;
* finalization fails closed when any constituent lacks authoritative terminal
  evidence;
* ``started_at``/``completed_at`` are exact MIN/MAX constituent timestamps;
* sealing and membership mutation serialize on the same batch row lock; and
* the persisted outcome summary contains deterministic counts and stable member
  IDs, including cancellation and failure-class membership.

Pre-v43 schemas retain their legacy timing semantics without ever referencing
v43-only columns, which keeps rolling code deployment compatible with revision
0042. Historical promotion rows remain unknown unless PostgreSQL contains an
explicit promotion event.
"""

from __future__ import annotations

import json
from collections import defaultdict
from typing import Any
from uuid import UUID


_TERMINAL_EXTRACTION_STATES = frozenset({"succeeded", "partial", "failed", "cancelled"})

_ORIGINAL_PROMOTION_LIST_ASSETS = None


def _has_constituent_timing_columns(connection) -> bool:
    """Return whether the complete v43 per-member timing contract is present."""
    with connection.cursor() as cur:
        cur.execute(
            """SELECT count(*)
                 FROM information_schema.columns
                WHERE table_name='ingestion_batch_assets'
                  AND column_name IN (
                    'constituent_started_at','constituent_completed_at'
                  )"""
        )
        return int(cur.fetchone()[0]) == 2


def _start_ingestion_batch(
    self, invocation_id, operation, research_run_external_id=None, metadata=None
):
    """Start/reopen a batch without referencing columns absent on v42."""
    has_v43 = self._has_sealed_at_column(self.connection)
    with self.connection.cursor() as cur:
        cur.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            (invocation_id,),
        )
        research_run_id = None
        if research_run_external_id is not None:
            cur.execute(
                """SELECT id,state FROM research_runs
                   WHERE external_run_id=%s FOR SHARE""",
                (research_run_external_id,),
            )
            run = cur.fetchone()
            if run is None:
                raise KeyError(research_run_external_id)
            if run[1] in {"completed", "partial", "failed", "cancelled"}:
                raise ValueError("ingestion batches require a nonterminal research run")
            research_run_id = run[0]

        cur.execute(
            """SELECT b.id,b.operation,r.external_run_id,b.status
                 FROM ingestion_batches b
                 LEFT JOIN research_runs r ON r.id=b.research_run_id
                WHERE b.invocation_id=%s FOR UPDATE OF b""",
            (invocation_id,),
        )
        existing = cur.fetchone()
        if existing:
            if existing[1] != operation or existing[2] != research_run_external_id:
                raise ValueError(
                    "invocation ID reuse requires the original operation and research run"
                )
            if existing[3] == "running":
                raise ValueError(
                    "invocation ID is already running; retry only after it is terminal"
                )
            batch_id = existing[0]
            if has_v43:
                cur.execute(
                    """UPDATE ingestion_batches
                          SET status='running',completed_at=NULL,error=NULL,
                              sealed_at=NULL,outcome_summary='{}'::jsonb,
                              metadata=metadata || %s
                        WHERE id=%s""",
                    (json.dumps(metadata or {}), batch_id),
                )
            else:
                cur.execute(
                    """UPDATE ingestion_batches
                          SET status='running',completed_at=NULL,error=NULL,
                              metadata=metadata || %s
                        WHERE id=%s""",
                    (json.dumps(metadata or {}), batch_id),
                )
        else:
            cur.execute(
                """INSERT INTO ingestion_batches(
                       invocation_id,operation,research_run_id,metadata)
                   VALUES(%s,%s,%s,%s)
                   RETURNING id""",
                (
                    invocation_id,
                    operation,
                    research_run_id,
                    json.dumps(metadata or {}),
                ),
            )
            batch_id = cur.fetchone()[0]

        # Invocation retries replace the reconstructable member ledger in the
        # same transaction. A rollback therefore restores the prior terminal
        # ledger and summary.
        cur.execute("DELETE FROM ingestion_batch_assets WHERE batch_id=%s", (batch_id,))
        return batch_id


def _record_batch_asset(
    self,
    batch_id,
    ordinal,
    requested_url,
    status,
    result=None,
    error=None,
    metadata=None,
    extraction_attempt_id=None,
    constituent_started_at=None,
    constituent_completed_at=None,
):
    """Persist one exact batch member while holding the batch membership lock."""
    has_v43 = self._has_sealed_at_column(self.connection)
    if has_v43:
        with self.connection.cursor() as cur:
            cur.execute(
                "SELECT sealed_at FROM ingestion_batches WHERE id=%s FOR UPDATE",
                (batch_id,),
            )
            row = cur.fetchone()
            if row is None:
                raise KeyError(batch_id)
            if row[0] is not None:
                raise ValueError(
                    f"batch {batch_id} is sealed; no new assets may be recorded"
                )

    with self.connection.cursor() as cur:
        has_attempt = self._has_extraction_attempt_id_column(self.connection)
        has_timing = _has_constituent_timing_columns(self.connection)
        if has_v43 and not has_timing:
            raise RuntimeError(
                "ingestion batch schema is incomplete: revision 0043 requires "
                "constituent timing columns"
            )
        if has_attempt and has_timing:
            # A raw repository-level direct member has no separate extraction
            # attempt. In that narrow case, recording the authoritative member
            # is itself the observed constituent event, so a zero-duration
            # interval at the recording instant is truthful. CorpusService
            # supplies the richer prepare/persist interval for ordinary direct
            # ingestion; extraction-backed members always derive timing from
            # their exact extraction attempt instead.
            if extraction_attempt_id is None and (
                constituent_started_at is None or constituent_completed_at is None
            ):
                from .domain import utcnow

                observed_at = utcnow()
                constituent_started_at = constituent_started_at or observed_at
                constituent_completed_at = constituent_completed_at or observed_at
            cur.execute(
                """INSERT INTO ingestion_batch_assets(
                       batch_id,ordinal,requested_url,status,source_id,snapshot_id,
                       document_id,chunk_ids,error,metadata,extraction_attempt_id,
                       constituent_started_at,constituent_completed_at)
                   VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT(batch_id,ordinal) DO UPDATE SET
                     requested_url=excluded.requested_url,
                     status=excluded.status,
                     source_id=excluded.source_id,
                     snapshot_id=excluded.snapshot_id,
                     document_id=excluded.document_id,
                     chunk_ids=excluded.chunk_ids,
                     error=excluded.error,
                     metadata=excluded.metadata,
                     extraction_attempt_id=COALESCE(
                       excluded.extraction_attempt_id,
                       ingestion_batch_assets.extraction_attempt_id
                     ),
                     constituent_started_at=COALESCE(
                       excluded.constituent_started_at,
                       ingestion_batch_assets.constituent_started_at
                     ),
                     constituent_completed_at=COALESCE(
                       excluded.constituent_completed_at,
                       ingestion_batch_assets.constituent_completed_at
                     )""",
                (
                    batch_id,
                    ordinal,
                    requested_url,
                    status,
                    result.source_id if result else None,
                    result.snapshot_id if result else None,
                    result.document_id if result else None,
                    list(result.chunk_ids) if result else [],
                    error,
                    json.dumps(metadata or {}),
                    str(extraction_attempt_id) if extraction_attempt_id else None,
                    constituent_started_at,
                    constituent_completed_at,
                ),
            )
        else:
            # Exact v42 compatibility path: do not mention any v43-only column.
            cur.execute(
                """INSERT INTO ingestion_batch_assets(
                       batch_id,ordinal,requested_url,status,source_id,snapshot_id,
                       document_id,chunk_ids,error,metadata)
                   VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT(batch_id,ordinal) DO UPDATE SET
                     requested_url=excluded.requested_url,status=excluded.status,
                     source_id=excluded.source_id,snapshot_id=excluded.snapshot_id,
                     document_id=excluded.document_id,chunk_ids=excluded.chunk_ids,
                     error=excluded.error,metadata=excluded.metadata""",
                (
                    batch_id,
                    ordinal,
                    requested_url,
                    status,
                    result.source_id if result else None,
                    result.snapshot_id if result else None,
                    result.document_id if result else None,
                    list(result.chunk_ids) if result else [],
                    error,
                    json.dumps(metadata or {}),
                ),
            )


def _finish_ingestion_batch(self, batch_id, status, error=None):
    """Seal a batch from exact persisted constituent evidence.

    On v43 the method has no wall-clock completion fallback. Every member must
    expose a start and terminal timestamp before the batch can seal. Extraction
    members derive those timestamps and outcome classification from their exact
    ``extraction_attempt_id``; direct members use their persisted per-member
    timing columns.
    """
    from .domain import utcnow

    has_v43 = self._has_sealed_at_column(self.connection)
    if not has_v43:
        # Rolling deployment compatibility. Revision 0042 did not have the
        # constituent contract, so retain its documented statement-time finish
        # behavior without mentioning v43-only columns.
        with self.connection.cursor() as cur:
            cur.execute(
                """UPDATE ingestion_batches
                      SET status=%s,error=%s,completed_at=now()
                    WHERE id=%s""",
                (status, error, batch_id),
            )
            if cur.rowcount != 1:
                raise KeyError(batch_id)
        return

    if not _has_constituent_timing_columns(self.connection):
        raise RuntimeError(
            "ingestion batch schema is incomplete: revision 0043 requires "
            "constituent timing columns"
        )

    with self.connection.cursor() as cur:
        # The same row lock is taken by record_batch_asset(), so sealing and
        # membership mutation have one deterministic serial order.
        cur.execute(
            "SELECT 1 FROM ingestion_batches WHERE id=%s FOR UPDATE",
            (batch_id,),
        )
        if cur.fetchone() is None:
            raise KeyError(batch_id)

        cur.execute(
            """SELECT iba.id,iba.ordinal,iba.status,iba.extraction_attempt_id,
                      CASE WHEN iba.extraction_attempt_id IS NOT NULL
                           THEN ea.start_time
                           ELSE iba.constituent_started_at END AS member_started_at,
                      CASE WHEN iba.extraction_attempt_id IS NOT NULL
                           THEN ea.end_time
                           ELSE iba.constituent_completed_at END AS member_completed_at,
                      ea.exit_status,ea.failure_class
                 FROM ingestion_batch_assets iba
                 LEFT JOIN extraction_attempts ea
                   ON ea.id=iba.extraction_attempt_id
                WHERE iba.batch_id=%s
                ORDER BY iba.ordinal,iba.id""",
            (batch_id,),
        )
        members = cur.fetchall()
        if not members:
            raise ValueError(
                f"batch {batch_id} cannot be finalized without constituent members"
            )

        starts = []
        completions = []
        succeeded_ids: list[str] = []
        failed_ids: list[str] = []
        cancelled_ids: list[str] = []
        succeeded_attempt_ids: list[str] = []
        failed_attempt_ids: list[str] = []
        cancelled_attempt_ids: list[str] = []
        failure_ids: dict[str, list[str]] = defaultdict(list)
        member_records: list[dict[str, Any]] = []

        for (
            member_id,
            ordinal,
            asset_status,
            attempt_id,
            member_started_at,
            member_completed_at,
            exit_status,
            failure_class,
        ) in members:
            member_key = str(member_id)
            attempt_key = str(attempt_id) if attempt_id is not None else None

            if member_started_at is None:
                raise ValueError(
                    f"batch {batch_id} member {member_key} lacks authoritative start time"
                )
            if member_completed_at is None:
                raise ValueError(
                    f"batch {batch_id} member {member_key} lacks authoritative terminal time"
                )
            if member_completed_at < member_started_at:
                raise ValueError(
                    f"batch {batch_id} member {member_key} completes before it starts"
                )

            starts.append(member_started_at)
            completions.append(member_completed_at)

            if attempt_id is not None:
                if exit_status not in _TERMINAL_EXTRACTION_STATES:
                    raise ValueError(
                        f"batch {batch_id} member {member_key} extraction attempt is nonterminal"
                    )
                if exit_status == "succeeded":
                    outcome = "succeeded"
                    if asset_status != "complete":
                        raise ValueError(
                            f"batch {batch_id} member {member_key} has successful "
                            "attempt but failed ingestion status"
                        )
                elif exit_status == "cancelled":
                    outcome = "cancelled"
                    if asset_status != "failed":
                        raise ValueError(
                            f"batch {batch_id} cancelled member {member_key} must "
                            "have failed ingestion status"
                        )
                else:
                    outcome = "failed"
                    if asset_status != "failed":
                        raise ValueError(
                            f"batch {batch_id} failed member {member_key} must "
                            "have failed ingestion status"
                        )
            else:
                outcome = "succeeded" if asset_status == "complete" else "failed"

            normalized_failure_class = None
            if outcome in {"failed", "cancelled"}:
                if attempt_id is not None and failure_class not in (None, "", "none"):
                    normalized_failure_class = str(failure_class)
                elif attempt_id is not None:
                    normalized_failure_class = "unclassified"
                else:
                    normalized_failure_class = "ingestion_error"
                failure_ids[normalized_failure_class].append(member_key)

            if outcome == "succeeded":
                succeeded_ids.append(member_key)
                if attempt_key:
                    succeeded_attempt_ids.append(attempt_key)
            elif outcome == "cancelled":
                cancelled_ids.append(member_key)
                if attempt_key:
                    cancelled_attempt_ids.append(attempt_key)
            else:
                failed_ids.append(member_key)
                if attempt_key:
                    failed_attempt_ids.append(attempt_key)

            member_records.append(
                {
                    "id": member_key,
                    "ordinal": int(ordinal),
                    "extraction_attempt_id": attempt_key,
                    "outcome": outcome,
                    "failure_class": normalized_failure_class,
                }
            )

        derived_status = (
            "complete"
            if len(succeeded_ids) == len(members)
            else "failed"
            if not succeeded_ids
            else "partial"
        )
        if status != derived_status:
            raise ValueError(
                f"batch {batch_id} status {status!r} disagrees with exact "
                f"constituent outcome {derived_status!r}"
            )

        started_at = min(starts)
        completed_at = max(completions)
        failure_classes = {
            classification: {
                "count": len(ids),
                "ids": ids,
            }
            for classification, ids in sorted(failure_ids.items())
        }
        outcome_summary = {
            "schema_version": "ingestion-outcome-summary-v2",
            "id_type": "ingestion_batch_asset_id",
            "member_count": len(members),
            "succeeded": len(succeeded_ids),
            "succeeded_ids": succeeded_ids,
            "succeeded_extraction_attempt_ids": succeeded_attempt_ids,
            "failed": len(failed_ids),
            "failed_ids": failed_ids,
            "failed_extraction_attempt_ids": failed_attempt_ids,
            "cancelled": len(cancelled_ids),
            "cancelled_ids": cancelled_ids,
            "cancelled_extraction_attempt_ids": cancelled_attempt_ids,
            "failure_classes": failure_classes,
            "members": member_records,
        }
        sealed_at = utcnow()
        cur.execute(
            """UPDATE ingestion_batches
                  SET status=%s,error=%s,started_at=%s,completed_at=%s,
                      sealed_at=%s,outcome_summary=%s::jsonb
                WHERE id=%s""",
            (
                derived_status,
                error,
                started_at,
                completed_at,
                sealed_at,
                json.dumps(outcome_summary, sort_keys=True),
                batch_id,
            ),
        )


def _asset_export_rows(cur, batch_id, *, v43: bool) -> list[dict[str, Any]]:
    if v43:
        cur.execute(
            """SELECT a.id,a.ordinal,a.requested_url,a.status,a.source_id,
                      a.snapshot_id,a.document_id,a.chunk_ids,a.error,a.metadata,
                      d.document_sha256,a.extraction_attempt_id,
                      a.constituent_started_at,a.constituent_completed_at
                 FROM ingestion_batch_assets a
                 LEFT JOIN documents d ON d.id=a.document_id
                WHERE a.batch_id=%s ORDER BY a.ordinal,a.id""",
            (batch_id,),
        )
        keys = (
            "batch_asset_id",
            "ordinal",
            "requested_url",
            "status",
            "source_id",
            "snapshot_id",
            "document_id",
            "chunk_ids",
            "error",
            "metadata",
            "content_sha256",
            "extraction_attempt_id",
            "constituent_started_at",
            "constituent_completed_at",
        )
    else:
        cur.execute(
            """SELECT a.id,a.ordinal,a.requested_url,a.status,a.source_id,
                      a.snapshot_id,a.document_id,a.chunk_ids,a.error,a.metadata,
                      d.document_sha256
                 FROM ingestion_batch_assets a
                 LEFT JOIN documents d ON d.id=a.document_id
                WHERE a.batch_id=%s ORDER BY a.ordinal,a.id""",
            (batch_id,),
        )
        keys = (
            "batch_asset_id",
            "ordinal",
            "requested_url",
            "status",
            "source_id",
            "snapshot_id",
            "document_id",
            "chunk_ids",
            "error",
            "metadata",
            "content_sha256",
        )
    return [dict(zip(keys, row, strict=True)) for row in cur.fetchall()]


def _export_invocation(self, invocation_id):
    """Export one invocation with exact v42/v43 positional schemas."""
    v43 = self._has_sealed_at_column(self.connection)
    with self.connection.cursor() as cur:
        if v43:
            cur.execute(
                """SELECT b.id,b.invocation_id,b.operation,b.status,b.started_at,
                          b.completed_at,b.error,b.metadata,b.sealed_at,
                          b.outcome_summary,r.external_run_id
                     FROM ingestion_batches b
                     LEFT JOIN research_runs r ON r.id=b.research_run_id
                    WHERE b.invocation_id=%s""",
                (invocation_id,),
            )
            keys = (
                "batch_id",
                "invocation_id",
                "operation",
                "status",
                "started_at",
                "completed_at",
                "error",
                "metadata",
                "sealed_at",
                "outcome_summary",
                "research_run_id",
            )
        else:
            cur.execute(
                """SELECT b.id,b.invocation_id,b.operation,b.status,b.started_at,
                          b.completed_at,b.error,b.metadata,r.external_run_id
                     FROM ingestion_batches b
                     LEFT JOIN research_runs r ON r.id=b.research_run_id
                    WHERE b.invocation_id=%s""",
                (invocation_id,),
            )
            keys = (
                "batch_id",
                "invocation_id",
                "operation",
                "status",
                "started_at",
                "completed_at",
                "error",
                "metadata",
                "research_run_id",
            )
        row = cur.fetchone()
        if not row:
            raise KeyError(invocation_id)
        result = dict(zip(keys, row, strict=True))
        # Preserve a stable API shape while making unsupported v43 values
        # explicitly unknown rather than positionally corrupting the run ID.
        result.setdefault("sealed_at", None)
        result.setdefault("outcome_summary", None)
        result["research_run_external_id"] = result.get("research_run_id")
        result["assets"] = _asset_export_rows(cur, result["batch_id"], v43=v43)
        return result


def _export_invocation_by_batch(self, batch_id):
    """Export one invocation by batch ID with the same canonical shape."""
    v43 = self._has_sealed_at_column(self.connection)
    with self.connection.cursor() as cur:
        if v43:
            cur.execute(
                """SELECT b.id,b.invocation_id,b.operation,b.status,b.started_at,
                          b.completed_at,b.error,b.metadata,b.sealed_at,
                          b.outcome_summary,r.external_run_id
                     FROM ingestion_batches b
                     LEFT JOIN research_runs r ON r.id=b.research_run_id
                    WHERE b.id=%s""",
                (batch_id,),
            )
            keys = (
                "batch_id",
                "invocation_id",
                "operation",
                "status",
                "started_at",
                "completed_at",
                "error",
                "metadata",
                "sealed_at",
                "outcome_summary",
                "research_run_id",
            )
        else:
            cur.execute(
                """SELECT b.id,b.invocation_id,b.operation,b.status,b.started_at,
                          b.completed_at,b.error,b.metadata,r.external_run_id
                     FROM ingestion_batches b
                     LEFT JOIN research_runs r ON r.id=b.research_run_id
                    WHERE b.id=%s""",
                (batch_id,),
            )
            keys = (
                "batch_id",
                "invocation_id",
                "operation",
                "status",
                "started_at",
                "completed_at",
                "error",
                "metadata",
                "research_run_id",
            )
        row = cur.fetchone()
        if not row:
            raise KeyError(batch_id)
        result = dict(zip(keys, row, strict=True))
        result.setdefault("sealed_at", None)
        result.setdefault("outcome_summary", None)
        result["research_run_external_id"] = result.get("research_run_id")
        result["assets"] = _asset_export_rows(cur, batch_id, v43=v43)
        return result


def _get_trace(self, execution_id):
    """Expose retrieval selection with an explicit stage-specific name.

    ``selected`` is retained only as the pre-existing compatibility field;
    callers should consume ``selected_for_retrieval``.
    """
    fields = (
        "stage",
        "query",
        "filters",
        "retriever",
        "candidate_type",
        "candidate_id",
        "raw_score",
        "normalized_score",
        "rank",
        "reranker_score",
        "selected",
        "rejection_reason",
    )
    with self.connection.cursor() as cur:
        cur.execute(
            f"""SELECT {",".join(fields)}
                  FROM retrieval_events
                 WHERE retrieval_execution_id=%s
                 ORDER BY created_at,
                          CASE stage
                            WHEN 'lexical' THEN 1
                            WHEN 'semantic' THEN 2
                            WHEN 'fused' THEN 3
                            WHEN 'reranked' THEN 4
                            ELSE 5
                          END,
                          rank""",
            (execution_id,),
        )
        rows = []
        for row in cur.fetchall():
            item = dict(zip(fields, row, strict=True))
            item["selected_for_retrieval"] = bool(item["selected"])
            rows.append(item)
        return rows


def _corpus_ingest_batch(
    self,
    invocation_id: str,
    operation: str,
    requests: list,
    *,
    research_run_external_id: str | None = None,
    metadata: dict | None = None,
) -> dict:
    """Persist exact batch membership and direct constituent timing evidence."""
    import logging

    from .domain import IngestRequest, utcnow

    failures = 0
    with self.uow_factory() as uow:
        batch_id = uow.start_ingestion_batch(
            invocation_id, operation, research_run_external_id, metadata
        )
        seen_ordinals = set()
        for fallback_ordinal, item in enumerate(requests):
            ordinal = fallback_ordinal
            item_mapping = item if isinstance(item, dict) else None
            if item_mapping is not None:
                result_index = (
                    item_mapping.get("metadata", {})
                    .get("firecrawl", {})
                    .get("result_index")
                )
                if isinstance(result_index, int) and result_index >= 0:
                    ordinal = result_index
            if ordinal in seen_ordinals:
                raise ValueError(f"duplicate ingestion result ordinal: {ordinal}")
            seen_ordinals.add(ordinal)

            request = item if isinstance(item, IngestRequest) else item.get("request")
            requested_url = (
                request.requested_url
                if request is not None
                else item.get("requested_url") or item.get("url") or "unknown:"
            )
            item_metadata = item.get("metadata") if isinstance(item, dict) else None
            explicit_attempt_id = (
                item.get("extraction_attempt_id") if isinstance(item, dict) else None
            )
            attempt_id = (
                request.extraction_attempt_id
                if request is not None and request.extraction_attempt_id is not None
                else explicit_attempt_id
            )
            constituent_started_at = utcnow()
            try:
                if request is None:
                    raise RuntimeError(item.get("error") or "acquisition failed")
                prepared = self._prepare_ingest(request)
                with uow.savepoint():
                    result = uow.persist_ingest(*prepared.persist_args())
                    constituent_completed_at = utcnow()
                    uow.record_batch_asset(
                        batch_id,
                        ordinal,
                        requested_url,
                        "complete",
                        result,
                        metadata=item_metadata,
                        extraction_attempt_id=attempt_id,
                        constituent_started_at=constituent_started_at,
                        constituent_completed_at=constituent_completed_at,
                    )
                    if research_run_external_id:
                        try:
                            uow.snapshots.link_run_asset(
                                research_run_external_id,
                                result.snapshot_id,
                                "acquired",
                            )
                        except KeyError:
                            logging.getLogger(__name__).warning(
                                "link_run_asset failed for batch %s, ordinal %s: "
                                "run %s not found or not running",
                                batch_id,
                                ordinal,
                                research_run_external_id,
                            )
            except Exception as exc:  # noqa: BLE001
                failures += 1
                constituent_completed_at = utcnow()
                uow.record_batch_asset(
                    batch_id,
                    ordinal,
                    requested_url,
                    "failed",
                    error=f"{type(exc).__name__}: {exc}",
                    metadata=item_metadata,
                    extraction_attempt_id=attempt_id,
                    constituent_started_at=constituent_started_at,
                    constituent_completed_at=constituent_completed_at,
                )
        manifest = uow.export_invocation(invocation_id)
    manifest["failure_count"] = failures
    return manifest


def _corpus_finalize_ingestion_batch(
    self, batch_id: str, status: str, error: str | None = None
) -> dict:
    """Finalize and return the canonical exact-member outcome manifest."""
    with self.uow_factory() as uow:
        uow.finish_ingestion_batch(batch_id, status, error=error)
        manifest = uow.export_invocation_by_batch(batch_id)
    self._notify(
        chunk_id
        for asset in manifest.get("assets", [])
        if asset["status"] == "complete"
        for chunk_id in asset["chunk_ids"]
    )
    summary = manifest.get("outcome_summary") or {}
    # Normalize batch identity to the canonical UUID representation so that
    # downstream consumers (export, assertions, callers) always see the same
    # type PostgreSQL returns from export_invocation / export_invocation_by_batch.
    manifest["batch_id"] = UUID(str(batch_id))
    manifest["status"] = manifest.get("status", status)
    if summary:
        manifest["failure_count"] = int(summary.get("failed", 0)) + int(
            summary.get("cancelled", 0)
        )
    else:
        manifest["failure_count"] = sum(
            1 for asset in manifest.get("assets", []) if asset.get("status") == "failed"
        )
    return manifest


def _promotion_list_assets(self, run_id: UUID) -> list[dict[str, Any]]:
    """Expose explicit ARC-05 stage flags without inferring historical intent."""
    assert _ORIGINAL_PROMOTION_LIST_ASSETS is not None
    items = _ORIGINAL_PROMOTION_LIST_ASSETS(self, run_id)
    events = self.list_events(run_id)
    reached: dict[str, set[str]] = defaultdict(set)
    for event in events:
        subject_id = event.get("subject_id")
        to_stage = event.get("to_stage")
        if subject_id is not None and to_stage:
            reached[str(subject_id)].add(str(to_stage))

    for item in items:
        item["selection_semantics_version"] = "asset-promotion-stage-flags-v1"
        if item.get("id") is None or item.get("current_stage") == "unknown":
            # Unknown remains unknown. False would incorrectly assert that the
            # historical asset never passed the stage.
            for field in (
                "selected_for_extraction",
                "extraction_succeeded",
                "retained",
                "evidence_eligible",
                "completion_critical",
            ):
                item[field] = None
            continue

        subject_key = str(item["id"])
        stages = set(reached.get(subject_key, set()))
        current_stage = str(item.get("current_stage") or "")
        if current_stage:
            stages.add(current_stage)
        item["selected_for_extraction"] = "selected_for_extraction" in stages
        item["extraction_succeeded"] = "extracted" in stages
        item["retained"] = "retained" in stages
        item["evidence_eligible"] = "evidence_eligible" in stages
        item["completion_critical"] = "completion_critical" in stages
    return items


def install_issue_217_contract(postgres_module, service_module) -> None:
    """Install the issue #217 contract on the canonical production classes."""
    global _ORIGINAL_PROMOTION_LIST_ASSETS

    uow = postgres_module.PostgresUnitOfWork
    uow._has_constituent_timing_columns = staticmethod(_has_constituent_timing_columns)
    uow.start_ingestion_batch = _start_ingestion_batch
    uow.record_batch_asset = _record_batch_asset
    uow.finish_ingestion_batch = _finish_ingestion_batch
    uow.export_invocation = _export_invocation
    uow.export_invocation_by_batch = _export_invocation_by_batch
    uow.get_trace = _get_trace

    service_module.CorpusService.ingest_batch = _corpus_ingest_batch
    service_module.CorpusService.finalize_ingestion_batch = (
        _corpus_finalize_ingestion_batch
    )

    from .asset_promotion_service import AssetPromotionService

    if _ORIGINAL_PROMOTION_LIST_ASSETS is None:
        _ORIGINAL_PROMOTION_LIST_ASSETS = AssetPromotionService.list_assets
    AssetPromotionService.list_assets = _promotion_list_assets
