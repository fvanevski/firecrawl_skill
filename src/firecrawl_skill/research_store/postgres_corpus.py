"""Connection-bound PostgreSQL corpus persistence for Phase-3 issue #256.

The repository receives the exact connection opened by PostgresUnitOfWork.  It
does not own connection lifecycle or transaction control.  Corpus ingestion,
batch membership/finalization, and run-asset linkage therefore participate in
the caller's existing outer transaction and savepoints.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from .domain import BlobReference, IngestRequest, IngestResult
from .domain_authority import url_locale_language
from .ingestion_batch_semantics import (
    _export_invocation,
    _export_invocation_by_batch,
    _finish_ingestion_batch,
    _record_batch_asset,
    _start_ingestion_batch,
)
from .read_models import ExtractedAssetRecord

# When a block's exact text is recoverable from documents.normalized_text via
# [char_start:char_end] (allowing trailing line endings included by
# splitlines(keepends=True)), store only a 240-char preview in
# document_blocks.text (sufficient for inspect_asset's 160-char outline
# previews; derivation_admin reconstructs full block text from
# documents.normalized_text when normalizing).
_DOCUMENT_BLOCK_PREVIEW_CHARS = 240


def _document_block_stored_text(
    text: str,
    *,
    normalized_text: str,
    char_start: int | None,
    char_end: int | None,
) -> str:
    if (
        len(text) > _DOCUMENT_BLOCK_PREVIEW_CHARS
        and char_start is not None
        and char_end is not None
        and 0 <= char_start <= char_end <= len(normalized_text)
        and normalized_text[char_start:char_end].rstrip("\r\n") == text
    ):
        return text[:_DOCUMENT_BLOCK_PREVIEW_CHARS]
    return text


class _BatchPersistenceAdapter:
    """Private compatibility target for the authoritative issue #217 functions."""

    def __init__(self, connection: Any) -> None:
        self.connection = connection

    @staticmethod
    def _has_sealed_at_column(connection):
        with connection.cursor() as cur:
            cur.execute(
                """SELECT 1 FROM information_schema.columns
                WHERE table_name='ingestion_batches'
                  AND column_name='sealed_at'
                LIMIT 1"""
            )
            return cur.fetchone() is not None

    @staticmethod
    def _has_extraction_attempt_id_column(connection):
        with connection.cursor() as cur:
            cur.execute(
                """SELECT 1 FROM information_schema.columns
                WHERE table_name='ingestion_batch_assets'
                  AND column_name='extraction_attempt_id'
                LIMIT 1"""
            )
            return cur.fetchone() is not None


class PostgresCorpusRepository:
    """Canonical corpus/asset persistence bound to one UoW-owned connection."""

    def __init__(
        self,
        connection: Any,
        *,
        embedding_model: str,
        embedding_revision: str,
        embedding_dimension: int,
        indexing_persistence_error: type[Exception],
    ) -> None:
        self.__connection = connection
        self.__batch_adapter = _BatchPersistenceAdapter(connection)
        self.embedding_model = embedding_model
        self.embedding_revision = embedding_revision
        self.embedding_dimension = embedding_dimension
        self._indexing_persistence_error = indexing_persistence_error

    def upsert_source(self, canonical_url: str, metadata: dict[str, Any]):
        """Upsert one canonical source using the same row-locking conflict path."""
        domain = urlsplit(canonical_url).hostname
        with self.__connection.cursor() as cur:
            cur.execute(
                """INSERT INTO sources(canonical_url, registered_domain, metadata)
                VALUES (%s,%s,%s) ON CONFLICT(canonical_url) DO UPDATE
                SET last_seen_at=now(), metadata=sources.metadata || excluded.metadata
                RETURNING id""",
                (canonical_url, domain, json.dumps(metadata)),
            )
            return cur.fetchone()[0]

    def persist_ingest(
        self,
        request: IngestRequest,
        canonical_url: str,
        blob: BlobReference,
        normalized_text: str,
        blocks,
        chunks,
        parser_version: str,
        chunker_version: str,
        normalization_version: str,
        chunker_name: str = "structural",
        parser_name: str = "markdown",
    ) -> IngestResult:
        domain = urlsplit(canonical_url).hostname
        document_hash = hashlib.sha256(normalized_text.encode()).hexdigest()
        with self.__connection.cursor() as cur:
            # The conflict update takes a row lock. All snapshot decisions for
            # one canonical source are serialized before the unique
            # (source_id, content_sha256) key is consulted.
            cur.execute(
                """INSERT INTO sources(canonical_url, registered_domain, metadata)
                VALUES (%s,%s,%s) ON CONFLICT(canonical_url) DO UPDATE SET last_seen_at=now(), metadata=sources.metadata || excluded.metadata
                RETURNING id""",
                (canonical_url, domain, json.dumps(request.metadata)),
            )
            source_id = cur.fetchone()[0]
            cur.execute(
                "SELECT id FROM asset_snapshots WHERE source_id=%s AND content_sha256=%s",
                (source_id, blob.sha256),
            )
            existing = cur.fetchone()
            reused_snapshot = existing is not None
            if existing:
                snapshot_id = existing[0]
            else:
                cur.execute(
                    """SELECT id FROM asset_snapshots WHERE source_id=%s
                    ORDER BY retrieved_at DESC, id DESC LIMIT 1""",
                    (source_id,),
                )
                prior = cur.fetchone()
                cur.execute(
                    """INSERT INTO asset_snapshots(source_id,requested_url,final_url,retrieved_at,http_status,etag,last_modified,mime_type,
                    content_sha256,raw_blob_uri,raw_byte_length,firecrawl_version,crawl_options,parent_snapshot_id,extraction_attempt_id)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                    (
                        source_id,
                        request.requested_url,
                        request.final_url,
                        request.retrieved_at,
                        request.http_status,
                        request.etag,
                        request.last_modified,
                        request.mime_type,
                        blob.sha256,
                        blob.uri,
                        blob.byte_length,
                        request.firecrawl_version,
                        json.dumps(request.crawl_options),
                        prior[0] if prior else None,
                        request.extraction_attempt_id,
                    ),
                )
                snapshot_id = cur.fetchone()[0]

            cur.execute(
                """SELECT id FROM documents
                WHERE snapshot_id=%s AND parser_name=%s AND parser_version=%s
                  AND normalization_version=%s AND document_sha256=%s""",
                (
                    snapshot_id,
                    parser_name,
                    parser_version,
                    normalization_version,
                    document_hash,
                ),
            )
            row = cur.fetchone()
            reused_document = row is not None
            if row:
                document_id = row[0]
                cur.execute(
                    "SELECT id,ordinal FROM document_blocks WHERE document_id=%s",
                    (document_id,),
                )
                block_ids = {ordinal: block_id for block_id, ordinal in cur.fetchall()}
            else:
                raw_lang = (
                    request.metadata.get("language")
                    if isinstance(request.metadata, dict)
                    else None
                )
                doc_language = (
                    raw_lang.strip()
                    if isinstance(raw_lang, str) and raw_lang.strip()
                    else url_locale_language(request.final_url or request.requested_url)
                )
                cur.execute(
                    """INSERT INTO documents(snapshot_id,title,published_at,language,normalized_text,parser_name,
                    parser_version,normalization_version,document_sha256,metadata,extraction_attempt_id)
                    VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                    (
                        snapshot_id,
                        request.title,
                        request.published_at,
                        doc_language,
                        normalized_text,
                        parser_name,
                        parser_version,
                        normalization_version,
                        document_hash,
                        json.dumps(request.metadata),
                        request.extraction_attempt_id,
                    ),
                )
                document_id = cur.fetchone()[0]
                block_ids = {}
                for block in blocks:
                    cur.execute(
                        """INSERT INTO document_blocks(document_id,block_type,heading_path,ordinal,char_start,char_end,text,metadata,parser_version)
                        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                        (
                            document_id,
                            block.block_type,
                            list(block.heading_path),
                            block.ordinal,
                            block.char_start,
                            block.char_end,
                            _document_block_stored_text(
                                block.text,
                                normalized_text=normalized_text,
                                char_start=block.char_start,
                                char_end=block.char_end,
                            ),
                            json.dumps(block.metadata),
                            parser_version,
                        ),
                    )
                    block_ids[block.ordinal] = cur.fetchone()[0]

            tokenizer_name = chunks[0].tokenizer_name if chunks else None

            if tokenizer_name is not None:
                cur.execute(
                    """SELECT id FROM chunks WHERE document_id=%s
                    AND chunker_name=%s AND chunker_version=%s AND tokenizer_name=%s ORDER BY ordinal""",
                    (document_id, chunker_name, chunker_version, tokenizer_name),
                )
            else:
                cur.execute(
                    """SELECT id FROM chunks WHERE document_id=%s
                    AND chunker_name=%s AND chunker_version=%s AND tokenizer_name IS NULL ORDER BY ordinal""",
                    (document_id, chunker_name, chunker_version),
                )
            chunk_ids = [row[0] for row in cur.fetchall()]
            reused_chunks = bool(chunk_ids)
            if not chunk_ids:
                for chunk in chunks:
                    metadata_dict: dict[str, object] = {
                        "heading_path": list(chunk.heading_path),
                    }
                    if chunk.tokenizer_name is not None:
                        metadata_dict["tokenizer_name"] = chunk.tokenizer_name
                    if chunk.parent_block_ordinal is not None:
                        metadata_dict["parent_block_ordinal"] = (
                            chunk.parent_block_ordinal
                        )

                    cur.execute(
                        """INSERT INTO chunks(document_id,first_block_id,last_block_id,ordinal,text,token_count,content_sha256,
                        chunker_name,chunker_version,tokenizer_name,parent_block_id,metadata) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                        (
                            document_id,
                            block_ids.get(chunk.first_block_ordinal),
                            block_ids.get(chunk.last_block_ordinal),
                            chunk.ordinal,
                            chunk.text,
                            chunk.token_count,
                            chunk.content_sha256,
                            chunker_name,
                            chunker_version,
                            chunk.tokenizer_name,
                            block_ids.get(chunk.parent_block_ordinal)
                            if chunk.parent_block_ordinal is not None
                            else None,
                            json.dumps(metadata_dict),
                        ),
                    )
                    chunk_ids.append(cur.fetchone()[0])

            try:
                definition = self._ensure_index_definition(cur)
                for chunk_id in chunk_ids:
                    cur.execute(
                        """INSERT INTO embedding_manifests(
                        chunk_id,model_name,model_revision,dimension,distance_metric,
                        normalization,instruction_template_hash,qdrant_collection,
                        qdrant_point_id,index_status,index_definition_id)
                        VALUES(%s,%s,%s,%s,'Cosine','unit-length','',%s,%s,'pending',%s)
                        ON CONFLICT(chunk_id,index_definition_id) DO UPDATE
                        SET qdrant_collection=excluded.qdrant_collection
                        RETURNING id""",
                        (
                            chunk_id,
                            self.embedding_model,
                            self.embedding_revision,
                            self.embedding_dimension,
                            definition["physical_collection"],
                            chunk_id,
                            definition["id"],
                        ),
                    )
                    manifest_id = cur.fetchone()[0]
                    cur.execute(
                        """INSERT INTO index_jobs(
                        entity_type,entity_id,index_name,operation,status,manifest_id,index_definition_id)
                        VALUES('chunk',%s,%s,'upsert','pending',%s,%s)
                        ON CONFLICT(manifest_id,operation) DO NOTHING""",
                        (
                            chunk_id,
                            definition["physical_collection"],
                            manifest_id,
                            definition["id"],
                        ),
                    )
            except Exception as exc:
                raise self._indexing_persistence_error(
                    f"index manifest/job persistence failed: {exc}"
                ) from exc
            return IngestResult(
                source_id,
                snapshot_id,
                document_id,
                tuple(chunk_ids),
                blob.sha256,
                reused_snapshot,
                reused_document,
                reused_chunks,
            )

    def _ensure_index_definition(self, cur):
        fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "model": self.embedding_model,
                    "revision": self.embedding_revision,
                    "dimension": self.embedding_dimension,
                    "distance": "Cosine",
                    "normalization": "unit-length",
                    "instruction_template_hash": "",
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        physical = f"research_chunks_{fingerprint[:12]}"
        cur.execute(
            """INSERT INTO index_definitions(
            fingerprint,physical_collection,model_name,model_revision,dimension,
            distance_metric,normalization,instruction_template_hash)
            VALUES(%s,%s,%s,%s,%s,'Cosine','unit-length','')
            ON CONFLICT(fingerprint) DO UPDATE SET fingerprint=excluded.fingerprint
            RETURNING id,fingerprint,physical_collection,model_name,model_revision,
              dimension,distance_metric,normalization,instruction_template_hash,lifecycle_status""",
            (
                fingerprint,
                physical,
                self.embedding_model,
                self.embedding_revision,
                self.embedding_dimension,
            ),
        )
        keys = (
            "id",
            "fingerprint",
            "physical_collection",
            "model_name",
            "model_revision",
            "dimension",
            "distance_metric",
            "normalization",
            "instruction_template_hash",
            "lifecycle_status",
        )
        return dict(zip(keys, cur.fetchone()))

    def ensure_index_definition(self):
        with self.__connection.cursor() as cur:
            return self._ensure_index_definition(cur)

    def link_run_asset(
        self, external_run_id, snapshot_id, role="acquired", metadata=None
    ):
        with self.__connection.cursor() as cur:
            cur.execute(
                """INSERT INTO research_run_assets(run_id,snapshot_id,role,metadata)
                SELECT id,%s,%s,%s FROM research_runs
                WHERE external_run_id=%s AND state NOT IN ('completed','partial','failed','cancelled')
                ON CONFLICT(run_id,snapshot_id,role) DO UPDATE
                SET metadata=research_run_assets.metadata || excluded.metadata""",
                (snapshot_id, role, json.dumps(metadata or {}), external_run_id),
            )
            if cur.rowcount != 1:
                raise KeyError(external_run_id)

    def count_run_assets(self, run_id) -> int:
        """Count distinct acquired snapshots retained by the run.

        Run membership is authoritative in ``research_run_assets``.  Snapshot
        ownership cannot be used here because content-addressed ingestion may
        reuse a snapshot first created by an earlier run.
        """
        with self.__connection.cursor() as cur:
            cur.execute(
                """SELECT count(DISTINCT snapshot_id)
                   FROM research_run_assets
                   WHERE run_id=%s AND role='acquired'""",
                (run_id,),
            )
            row = cur.fetchone()
        return int(row[0] or 0)

    def list_run_blob_references(
        self,
        run_id,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """List unique run-owned snapshot references whose hashes are BLOB keys."""
        if limit < 1 or limit > 1000:
            raise ValueError("limit must be between 1 and 1000")
        if offset < 0:
            raise ValueError("offset must be non-negative")
        with self.__connection.cursor() as cur:
            cur.execute(
                """SELECT s.id,s.content_sha256,s.raw_blob_uri
                   FROM asset_snapshots s
                   WHERE EXISTS (
                       SELECT 1 FROM research_run_assets rra
                       WHERE rra.snapshot_id=s.id AND rra.run_id=%s
                   ) OR EXISTS (
                       SELECT 1 FROM extraction_attempts ea
                       WHERE ea.id=s.extraction_attempt_id AND ea.run_id=%s
                   )
                   ORDER BY s.id
                   LIMIT %s OFFSET %s""",
                (run_id, run_id, limit, offset),
            )
            return [
                {
                    "id": row[0],
                    "content_sha256": row[1],
                    "raw_blob_uri": row[2],
                }
                for row in cur.fetchall()
            ]

    def completed_candidate_ids(self, run_id) -> set[str]:
        """Candidate IDs with authoritative persisted extraction membership.

        Bounded ingestion records the current run's attempt in
        ``ingestion_batch_assets`` even when the resulting snapshot is reused.
        The snapshot-owner branch remains as compatibility for direct/legacy
        ingestion paths that do not create an ingestion batch.
        """
        with self.__connection.cursor() as cur:
            cur.execute(
                """WITH params AS (SELECT %s::uuid AS run_id),
                   batch_candidates AS (
                     SELECT DISTINCT ea.candidate_id
                     FROM params p
                     JOIN ingestion_batches ib ON ib.research_run_id=p.run_id
                     JOIN ingestion_batch_assets iba ON iba.batch_id=ib.id
                     JOIN extraction_attempts ea
                       ON ea.id=iba.extraction_attempt_id AND ea.run_id=p.run_id
                     WHERE iba.status='complete'
                       AND iba.snapshot_id IS NOT NULL
                   ),
                   owned_candidates AS (
                     SELECT DISTINCT ea.candidate_id
                     FROM params p
                     JOIN extraction_attempts ea ON ea.run_id=p.run_id
                     JOIN asset_snapshots s ON s.extraction_attempt_id=ea.id
                   )
                   SELECT candidate_id FROM batch_candidates
                   UNION
                   SELECT candidate_id FROM owned_candidates""",
                (run_id,),
            )
            return {str(row[0]) for row in cur.fetchall()}

    def rejected_snapshot_ids(self, run_id) -> set[str]:
        """Return the snapshots that a person rejected for this run."""
        with self.__connection.cursor() as cur:
            cur.execute(
                """SELECT snapshot_id FROM run_asset_promotion_subjects
                   WHERE run_id=%s AND snapshot_id IS NOT NULL
                   GROUP BY snapshot_id
                   HAVING bool_and(current_stage='rejected')""",
                (run_id,),
            )
            return {str(row[0]) for row in cur.fetchall()}

    def unread_pages(self, run_id: UUID) -> tuple[int, list[tuple[str, str]]]:
        """Count the pages the run chose; list those it could not read, and why."""
        with self.__connection.cursor() as cur:
            cur.execute(
                """SELECT candidate.canonical_url,
                          bool_or(attempt.exit_status='succeeded'),
                          (array_agg(attempt.error_message
                                     ORDER BY attempt.end_time DESC NULLS LAST)
                             FILTER (WHERE attempt.error_message IS NOT NULL))[1]
                     FROM extraction_attempts attempt
                     JOIN search_candidates candidate
                       ON candidate.id=attempt.candidate_id
                    WHERE attempt.run_id=%s GROUP BY 1 ORDER BY 1""",
                (run_id,),
            )
            pages = cur.fetchall()
        unread = [
            (str(url), str(error or "no reason given"))
            for url, was_read, error in pages
            if not was_read
        ]
        return len(pages), unread

    def resume_assets_for_run(self, run_id) -> list[ExtractedAssetRecord]:
        """Return exact run-owned resume assets, including reused snapshots.

        ``ingestion_batch_assets`` is the preferred bounded-ingestion authority:
        it preserves the current run's extraction attempt and chunk identities
        even when content-addressed persistence reuses an older snapshot.  Direct
        scrapes have no batch: their snapshot belongs to the attempt, or, when
        another run stored the same page first, is linked to the run by candidate.
        One snapshot is emitted once, preferring batch membership.
        """
        with self.__connection.cursor() as cur:
            cur.execute(
                """WITH params AS (SELECT %s::uuid AS run_id),
                   latest_curation AS (
                       SELECT oa.resolution_payload
                       FROM operator_actions oa, params p
                       WHERE oa.run_id=p.run_id
                         AND oa.action_kind='curation_selection_required'
                         AND oa.status='resolved'
                         AND oa.policy_version='operator-action-policy-v1'
                       ORDER BY oa.resolved_at DESC,oa.id DESC
                       LIMIT 1
                   ),
                   batch_assets AS (
                       SELECT iba.extraction_attempt_id AS attempt_id,
                              ea.candidate_id,
                              iba.snapshot_id,
                              iba.requested_url,
                              s.final_url,
                              src.canonical_url,
                              iba.chunk_ids,
                              0 AS source_rank
                       FROM params p
                       JOIN ingestion_batches ib ON ib.research_run_id=p.run_id
                       JOIN ingestion_batch_assets iba ON iba.batch_id=ib.id
                       JOIN extraction_attempts ea
                         ON ea.id=iba.extraction_attempt_id AND ea.run_id=p.run_id
                       JOIN asset_snapshots s ON s.id=iba.snapshot_id
                       JOIN sources src ON src.id=s.source_id
                       WHERE iba.status='complete'
                         AND iba.snapshot_id IS NOT NULL
                         AND cardinality(iba.chunk_ids)>0
                   ),
                   owned_assets AS (
                       SELECT ea.id AS attempt_id,
                              ea.candidate_id,
                              s.id AS snapshot_id,
                              s.requested_url,
                              s.final_url,
                              src.canonical_url,
                              array_agg(ch.id ORDER BY ch.ordinal) AS chunk_ids,
                              1 AS source_rank
                       FROM params p
                       JOIN extraction_attempts ea ON ea.run_id=p.run_id
                       JOIN asset_snapshots s ON s.extraction_attempt_id=ea.id
                       JOIN sources src ON src.id=s.source_id
                       JOIN documents d ON d.snapshot_id=s.id
                       JOIN chunks ch ON ch.document_id=d.id
                       GROUP BY ea.id,ea.candidate_id,s.id,s.requested_url,s.final_url,src.canonical_url
                   ),
                   linked_assets AS (
                       SELECT ea.id AS attempt_id,
                              ea.candidate_id,
                              s.id AS snapshot_id,
                              s.requested_url,
                              s.final_url,
                              src.canonical_url,
                              array_agg(ch.id ORDER BY ch.ordinal) AS chunk_ids,
                              2 AS source_rank
                       FROM params p
                       JOIN research_run_assets link ON link.run_id=p.run_id
                       JOIN extraction_attempts ea
                         ON ea.run_id=p.run_id AND ea.selected
                        AND ea.candidate_id::text=link.metadata->>'candidate_id'
                       JOIN asset_snapshots s ON s.id=link.snapshot_id
                       JOIN sources src ON src.id=s.source_id
                       JOIN documents d ON d.snapshot_id=s.id
                       JOIN chunks ch ON ch.document_id=d.id
                       GROUP BY ea.id,ea.candidate_id,s.id,s.requested_url,s.final_url,src.canonical_url
                   ),
                   resume_assets AS (
                       SELECT DISTINCT ON (snapshot_id)
                              attempt_id,candidate_id,snapshot_id,requested_url,
                              final_url,canonical_url,chunk_ids
                       FROM (
                           SELECT * FROM batch_assets
                           UNION ALL
                           SELECT * FROM owned_assets
                           UNION ALL
                           SELECT * FROM linked_assets
                       ) combined
                       ORDER BY snapshot_id,source_rank,attempt_id
                   )
                   SELECT ra.attempt_id,ra.candidate_id,ra.snapshot_id,
                          ra.requested_url,ra.chunk_ids,ra.final_url,ra.canonical_url
                   FROM resume_assets ra, params p
                   WHERE (
                       NOT EXISTS (SELECT 1 FROM latest_curation)
                       OR EXISTS (
                         SELECT 1
                         FROM latest_curation curation
                         JOIN run_asset_promotion_subjects selected
                           ON selected.run_id=p.run_id
                          AND selected.snapshot_id=ra.snapshot_id
                          AND selected.current_stage<>'rejected'
                         WHERE selected.id::text IN (
                           SELECT jsonb_array_elements_text(
                             curation.resolution_payload->'retained_subject_ids'
                           )
                         )
                       )
                   )
                   AND NOT EXISTS (
                       SELECT 1 FROM run_asset_promotion_subjects rejected
                       WHERE rejected.run_id=p.run_id
                         AND rejected.snapshot_id=ra.snapshot_id
                         AND rejected.current_stage='rejected'
                         AND NOT EXISTS (
                           SELECT 1 FROM run_asset_promotion_subjects surviving
                           WHERE surviving.run_id=p.run_id
                             AND surviving.snapshot_id=ra.snapshot_id
                             AND surviving.current_stage<>'rejected'
                         )
                   )
                   ORDER BY ra.snapshot_id""",
                (run_id,),
            )
            return [
                ExtractedAssetRecord.from_repository_row(row) for row in cur.fetchall()
            ]

    # Issue #217 remains the active batch-semantics authority. These thin
    # wrappers execute its exact functions against a private adapter carrying
    # the UoW-owned connection. The public repository object therefore does
    # not expose the raw connection or transaction controls.
    def start_ingestion_batch(self, *args, **kwargs):
        return _start_ingestion_batch(self.__batch_adapter, *args, **kwargs)

    def record_batch_asset(self, *args, **kwargs):
        return _record_batch_asset(self.__batch_adapter, *args, **kwargs)

    def finish_ingestion_batch(self, *args, **kwargs):
        return _finish_ingestion_batch(self.__batch_adapter, *args, **kwargs)

    def export_invocation(self, *args, **kwargs):
        return _export_invocation(self.__batch_adapter, *args, **kwargs)

    def export_invocation_by_batch(self, *args, **kwargs):
        return _export_invocation_by_batch(self.__batch_adapter, *args, **kwargs)
