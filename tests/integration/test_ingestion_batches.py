"""Ingestion batch timing, membership and outcomes."""

from __future__ import annotations

import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID, uuid4

import pytest
from asset_promotion_test_support import (
    _advance_to_indexing,
    _insert_candidate,
    _request,
)

from firecrawl_skill.research_store.asset_promotion_service import AssetPromotionService
from firecrawl_skill.research_store.bounded_orchestrator import BoundedExtractionStage
from firecrawl_skill.research_store.composition import (
    build_extraction_service,
    build_run_service,
    build_service,
    build_workflow_operation_service,
)
from firecrawl_skill.research_store.config import StoreConfig
from firecrawl_skill.research_store.domain import IngestRequest
from firecrawl_skill.research_store.ingestion_batch_semantics import (
    _finish_ingestion_batch,
)
from firecrawl_skill.research_store.postgres import PostgresUnitOfWork, connect, migrate
from firecrawl_skill.research_store.read_models import ExtractedAssetRecord
from firecrawl_skill.research_store.temporal_corpus import TemporalCorpusService
from firecrawl_skill.research_store.temporal_provenance import _passage_temporal_rows

TEST_DSN = os.environ.get("RESEARCH_STORE_TEST_DATABASE_URL") or ""
requires_db = pytest.mark.skipif(
    not TEST_DSN, reason="requires explicit disposable PostgreSQL test DSN"
)
UTC = timezone.utc


def _config(tmp_path: Path, database_url: str | None = None) -> StoreConfig:
    return replace(
        StoreConfig.from_env(),
        database_url=database_url or TEST_DSN,
        blob_root=tmp_path / f"blobs-{uuid4().hex}",
        qdrant_collection=f"issue217_{uuid4().hex}",
        embedding_dimension=4,
    )


def _dsn_for_database(dsn: str, database: str) -> str:
    parsed = urlsplit(dsn)
    return urlunsplit(
        (parsed.scheme, parsed.netloc, f"/{database}", parsed.query, parsed.fragment)
    )


def test_contract_is_installed_on_canonical_uow():
    assert PostgresUnitOfWork.finish_ingestion_batch is _finish_ingestion_batch
    assert PostgresUnitOfWork.finish_ingestion_batch.__module__ == (
        "firecrawl_skill.research_store.ingestion_batch_semantics"
    )


@requires_db
def test_direct_batch_persists_exact_constituent_min_max_and_member_ids(tmp_path: Path):
    migrate(TEST_DSN)
    service = build_service(_config(tmp_path))
    invocation_id = f"fc_issue217_direct_{uuid4().hex}"
    t0 = datetime(2026, 8, 8, 1, 0, tzinfo=UTC)
    t1 = t0 + timedelta(minutes=2)
    t2 = t0 + timedelta(minutes=7)
    t3 = t0 + timedelta(minutes=11)

    with service.uow_factory() as uow:
        batch_id = uow.start_ingestion_batch(invocation_id, "issue217_direct")
        uow.record_batch_asset(
            batch_id,
            0,
            "https://example.test/direct/0",
            "complete",
            constituent_started_at=t1,
            constituent_completed_at=t2,
        )
        uow.record_batch_asset(
            batch_id,
            1,
            "https://example.test/direct/1",
            "complete",
            constituent_started_at=t0,
            constituent_completed_at=t3,
        )

    manifest = service.finalize_ingestion_batch(str(batch_id), "complete")
    member_ids = [str(item["batch_asset_id"]) for item in manifest["assets"]]
    summary = manifest["outcome_summary"]

    assert manifest["started_at"] == t0
    assert manifest["completed_at"] == t3
    assert manifest["sealed_at"] is not None
    assert summary["schema_version"] == "ingestion-outcome-summary-v2"
    assert summary["member_count"] == 2
    assert summary["succeeded"] == 2
    assert summary["succeeded_ids"] == member_ids
    assert summary["failed_ids"] == []
    assert summary["cancelled_ids"] == []

    with service.uow_factory() as uow:
        canonical = uow.export_invocation(invocation_id)
    # Both paths must now return the same canonical UUID representation.
    assert isinstance(manifest["batch_id"], UUID)
    assert canonical["batch_id"] == manifest["batch_id"]
    assert canonical["sealed_at"] == manifest["sealed_at"]
    assert canonical["outcome_summary"] == summary
    assert [str(item["batch_asset_id"]) for item in canonical["assets"]] == member_ids


@requires_db
def test_v43_finalization_fails_closed_without_extraction_terminal_evidence(
    tmp_path: Path,
):
    migrate(TEST_DSN)
    config = _config(tmp_path)
    runs = build_run_service(config)
    extraction = build_extraction_service(config)
    status = runs.create(
        "issue 217 missing terminal evidence",
        f"fr_issue217_missing_{uuid4().hex}",
        execution_mode="autonomous_local",
    )
    candidate_id = _insert_candidate(status.id, "missing-terminal")
    attempt_id = extraction.create_attempt(
        candidate_id,
        status.id,
        start_time=datetime(2026, 8, 8, 2, 0, tzinfo=UTC),
    )

    with runs.uow_factory() as uow:
        batch_id = uow.start_ingestion_batch(
            f"fc_issue217_missing_{uuid4().hex}", "issue217_missing"
        )
        uow.record_batch_asset(
            batch_id,
            0,
            "https://example.test/missing-terminal",
            "complete",
            extraction_attempt_id=attempt_id,
        )

    with (
        runs.uow_factory() as uow,
        pytest.raises(ValueError, match="lacks authoritative terminal time"),
    ):
        uow.finish_ingestion_batch(batch_id, "complete")

    with connect(TEST_DSN) as connection, connection.cursor() as cursor:
        cursor.execute(
            "SELECT status,sealed_at,completed_at FROM ingestion_batches WHERE id=%s",
            (batch_id,),
        )
        row = cursor.fetchone()
        assert row is not None
        batch_status, sealed_at, completed_at = row
    assert batch_status == "running"
    assert sealed_at is None
    assert completed_at is None


@requires_db
def test_outcome_summary_uses_exact_attempt_outcomes_ids_and_failure_classes(
    tmp_path: Path,
):
    migrate(TEST_DSN)
    config = _config(tmp_path)
    runs = build_run_service(config)
    extraction = build_extraction_service(config)
    status = runs.create(
        "issue 217 exact outcome summary",
        f"fr_issue217_outcomes_{uuid4().hex}",
        execution_mode="autonomous_local",
    )
    candidates = [
        _insert_candidate(status.id, label)
        for label in ("success", "failure", "cancelled")
    ]
    start_times = [
        datetime(2026, 8, 8, 3, 0, tzinfo=UTC),
        datetime(2026, 8, 8, 3, 1, tzinfo=UTC),
        datetime(2026, 8, 8, 3, 2, tzinfo=UTC),
    ]
    end_times = [
        datetime(2026, 8, 8, 3, 6, tzinfo=UTC),
        datetime(2026, 8, 8, 3, 9, tzinfo=UTC),
        datetime(2026, 8, 8, 3, 12, tzinfo=UTC),
    ]
    attempt_ids = [
        extraction.create_attempt(candidate, status.id, start_time=start)
        for candidate, start in zip(candidates, start_times, strict=True)
    ]
    extraction.complete_attempt(attempt_ids[0], "succeeded", end_time=end_times[0])
    extraction.complete_attempt(
        attempt_ids[1],
        "failed",
        failure_class="http_error",
        end_time=end_times[1],
        error_message="classified test failure",
    )
    extraction.complete_attempt(
        attempt_ids[2],
        "cancelled",
        failure_class="timeout",
        end_time=end_times[2],
        error_message="classified test cancellation",
    )

    with runs.uow_factory() as uow:
        batch_id = uow.start_ingestion_batch(
            f"fc_issue217_outcomes_{uuid4().hex}", "issue217_outcomes"
        )
        uow.record_batch_asset(
            batch_id,
            0,
            "https://example.test/outcome/success",
            "complete",
            extraction_attempt_id=attempt_ids[0],
        )
        uow.record_batch_asset(
            batch_id,
            1,
            "https://example.test/outcome/failure",
            "failed",
            error="classified test failure",
            extraction_attempt_id=attempt_ids[1],
        )
        uow.record_batch_asset(
            batch_id,
            2,
            "https://example.test/outcome/cancelled",
            "failed",
            error="classified test cancellation",
            extraction_attempt_id=attempt_ids[2],
        )

    service = build_service(config)
    manifest = service.finalize_ingestion_batch(str(batch_id), "partial")
    by_ordinal = {item["ordinal"]: item for item in manifest["assets"]}
    summary = manifest["outcome_summary"]

    assert manifest["started_at"] == min(start_times)
    assert manifest["completed_at"] == max(end_times)
    assert summary["succeeded"] == 1
    assert summary["failed"] == 1
    assert summary["cancelled"] == 1
    assert summary["succeeded_ids"] == [str(by_ordinal[0]["batch_asset_id"])]
    assert summary["failed_ids"] == [str(by_ordinal[1]["batch_asset_id"])]
    assert summary["cancelled_ids"] == [str(by_ordinal[2]["batch_asset_id"])]
    assert summary["succeeded_extraction_attempt_ids"] == [str(attempt_ids[0])]
    assert summary["failed_extraction_attempt_ids"] == [str(attempt_ids[1])]
    assert summary["cancelled_extraction_attempt_ids"] == [str(attempt_ids[2])]
    assert summary["failure_classes"] == {
        "http_error": {
            "count": 1,
            "ids": [str(by_ordinal[1]["batch_asset_id"])],
        },
        "timeout": {
            "count": 1,
            "ids": [str(by_ordinal[2]["batch_asset_id"])],
        },
    }


@requires_db
def test_v43_retry_replaces_exact_member_summary_without_stale_accumulation(
    tmp_path: Path,
):
    migrate(TEST_DSN)
    service = build_service(_config(tmp_path))
    invocation_id = f"fc_issue217_retry_{uuid4().hex}"
    requests = [
        _request("retry-success"),
        {
            "requested_url": "https://example.test/retry-failure",
            "error": "synthetic retry failure",
        },
    ]

    first = service.ingest_batch(invocation_id, "issue217_retry", requests)
    first = service.finalize_ingestion_batch(first["batch_id"], "partial")
    first_summary = first["outcome_summary"]
    first_ids = {str(item["batch_asset_id"]) for item in first["assets"]}
    assert first_summary["member_count"] == 2
    assert first_summary["succeeded"] == 1
    assert first_summary["failed"] == 1
    assert (
        set(first_summary["succeeded_ids"] + first_summary["failed_ids"]) == first_ids
    )

    second = service.ingest_batch(invocation_id, "issue217_retry", requests)
    second = service.finalize_ingestion_batch(second["batch_id"], "partial")
    second_summary = second["outcome_summary"]
    second_ids = {str(item["batch_asset_id"]) for item in second["assets"]}

    assert second["batch_id"] == first["batch_id"]
    assert second_summary["member_count"] == 2
    assert second_summary["succeeded"] == 1
    assert second_summary["failed"] == 1
    assert second_summary["cancelled"] == 0
    assert (
        set(second_summary["succeeded_ids"] + second_summary["failed_ids"])
        == second_ids
    )
    assert first_ids.isdisjoint(second_ids)
    assert second_summary["failure_classes"] == {
        "ingestion_error": {
            "count": 1,
            "ids": second_summary["failed_ids"],
        }
    }

    with service.uow_factory() as uow:
        canonical = uow.export_invocation(invocation_id)
    assert canonical["outcome_summary"] == second_summary
    assert {str(item["batch_asset_id"]) for item in canonical["assets"]} == second_ids


@requires_db
def test_concurrent_bounded_ingest_batches_isolate_provenance_and_state(
    tmp_path: Path,
):
    """Two concurrent bounded_ingest_batch calls on independent services must
    complete with fully isolated provenance and no shared mutable state."""
    migrate(TEST_DSN)

    config_a = _config(tmp_path)
    config_b = _config(tmp_path)
    corpus_a = build_service(config_a)
    corpus_b = build_service(config_b)
    extraction_a = build_extraction_service(config_a)
    extraction_b = build_extraction_service(config_b)

    run_a = build_run_service(config_a)
    run_b = build_run_service(config_b)
    status_a = run_a.create(
        "concurrent-bounded-a",
        f"fc_concurrent_a_{uuid4().hex}",
        execution_mode="autonomous_local",
    )
    status_b = run_b.create(
        "concurrent-bounded-b",
        f"fc_concurrent_b_{uuid4().hex}",
        execution_mode="autonomous_local",
    )
    candidate_a = _insert_candidate(status_a.id, "concurrent-a")
    candidate_b = _insert_candidate(status_b.id, "concurrent-b")

    attempt_a = extraction_a.create_attempt(candidate_a, status_a.id)
    attempt_b = extraction_b.create_attempt(candidate_b, status_b.id)

    req_a = replace(_request("concurrent-a"), extraction_attempt_id=attempt_a)
    req_b = replace(_request("concurrent-b"), extraction_attempt_id=attempt_b)

    invocation_a = f"fc_concurrent_inv_a_{uuid4().hex}"
    invocation_b = f"fc_concurrent_inv_b_{uuid4().hex}"

    barrier = threading.Barrier(2)

    def ingest_a() -> dict:
        barrier.wait(timeout=5)
        return corpus_a.bounded_ingest_batch(
            invocation_a,
            "concurrent-test-a",
            [req_a],
        )

    def ingest_b() -> dict:
        barrier.wait(timeout=5)
        return corpus_b.bounded_ingest_batch(
            invocation_b,
            "concurrent-test-b",
            [req_b],
        )

    complete_before_a = corpus_a.bounded_ingest_batch
    complete_before_b = corpus_b.bounded_ingest_batch

    with ThreadPoolExecutor(max_workers=2) as executor:
        future_a = executor.submit(ingest_a)
        future_b = executor.submit(ingest_b)
        manifest_a = future_a.result(timeout=10)
        manifest_b = future_b.result(timeout=10)

    # Bound-method objects are recreated on each access; compare the underlying
    # function to verify no monkeypatching changed the production contract.
    assert corpus_a.bounded_ingest_batch.__func__ is complete_before_a.__func__
    assert corpus_b.bounded_ingest_batch.__func__ is complete_before_b.__func__

    assert manifest_a["failure_count"] == 0
    assert manifest_b["failure_count"] == 0

    assets_a = manifest_a.get("assets", [])
    assets_b = manifest_b.get("assets", [])
    assert len(assets_a) == 1
    assert len(assets_b) == 1
    assert assets_a[0]["extraction_attempt_id"] == attempt_a
    assert assets_b[0]["extraction_attempt_id"] == attempt_b

    assert manifest_a["batch_id"] != manifest_b["batch_id"]
    assert isinstance(manifest_a["batch_id"], UUID)
    assert isinstance(manifest_b["batch_id"], UUID)

    with corpus_a.uow_factory() as uow_a:
        canonical_a = uow_a.export_invocation(invocation_a)
    with corpus_b.uow_factory() as uow_b:
        canonical_b = uow_b.export_invocation(invocation_b)

    assert canonical_a["batch_id"] == manifest_a["batch_id"]
    assert canonical_b["batch_id"] == manifest_b["batch_id"]
    assert canonical_a["assets"][0]["extraction_attempt_id"] == attempt_a
    assert canonical_b["assets"][0]["extraction_attempt_id"] == attempt_b


@requires_db
def test_reused_snapshot_keeps_original_provenance_and_batch_uses_current_attempt(
    tmp_path: Path,
):
    migrate(TEST_DSN)
    config = _config(tmp_path)
    corpus = build_service(config)
    runs = build_run_service(config)
    extraction = build_extraction_service(config)
    status = runs.create(
        "issue 217 reused snapshot",
        f"fr_issue217_reuse_{uuid4().hex}",
        execution_mode="autonomous_local",
    )
    candidate_id = _insert_candidate(status.id, "reused-snapshot")
    request = _request("same-content")
    first_start = datetime(2026, 8, 8, 4, 0, tzinfo=UTC)
    first_end = first_start + timedelta(minutes=3)
    second_start = first_start + timedelta(hours=1)
    second_end = second_start + timedelta(minutes=8)

    first_attempt = extraction.create_attempt(
        candidate_id, status.id, start_time=first_start
    )
    first_manifest = corpus.ingest_batch(
        f"fc_issue217_reuse_first_{uuid4().hex}",
        "issue217_reuse",
        [replace(request, extraction_attempt_id=first_attempt)],
    )
    extraction.complete_attempt(first_attempt, "succeeded", end_time=first_end)
    first_manifest = corpus.finalize_ingestion_batch(
        first_manifest["batch_id"], "complete"
    )

    second_attempt = extraction.create_attempt(
        candidate_id, status.id, start_time=second_start
    )
    second_manifest = corpus.ingest_batch(
        f"fc_issue217_reuse_second_{uuid4().hex}",
        "issue217_reuse",
        [replace(request, extraction_attempt_id=second_attempt)],
    )
    extraction.complete_attempt(second_attempt, "succeeded", end_time=second_end)
    second_manifest = corpus.finalize_ingestion_batch(
        second_manifest["batch_id"], "complete"
    )

    first_snapshot = UUID(str(first_manifest["assets"][0]["snapshot_id"]))
    second_snapshot = UUID(str(second_manifest["assets"][0]["snapshot_id"]))
    assert second_snapshot == first_snapshot
    assert second_manifest["assets"][0]["extraction_attempt_id"] == second_attempt
    assert second_manifest["started_at"] == second_start
    assert second_manifest["completed_at"] == second_end
    assert second_manifest["outcome_summary"]["succeeded_extraction_attempt_ids"] == [
        str(second_attempt)
    ]

    with connect(TEST_DSN) as connection, connection.cursor() as cursor:
        cursor.execute(
            "SELECT extraction_attempt_id FROM asset_snapshots WHERE id=%s",
            (first_snapshot,),
        )
        snapshot_attempt = cursor.fetchone()
        assert snapshot_attempt is not None
        snapshot_attempt = snapshot_attempt[0]
    assert UUID(str(snapshot_attempt)) == first_attempt


@requires_db
def test_reused_snapshot_preserves_current_run_temporal_authority_and_attempt_blobs(
    tmp_path: Path,
):
    """A reused markdown snapshot must not erase fresh acquisition authority.

    The extraction attempt owns exact invocation evidence (provider envelope as
    raw, markdown as normalized), while the corpus may reuse markdown-identical
    content.  Run-scoped temporal reads must therefore prefer the fresh
    research_run_assets provenance over stale shared-document provenance.
    """
    migrate(TEST_DSN)
    config = _config(tmp_path)
    corpus = build_service(config)
    runs = build_run_service(config)
    extraction = build_extraction_service(config)
    temporal = TemporalCorpusService(corpus, runs.uow_factory)

    label = "temporal-reuse"
    url = f"https://example.test/{label}"
    markdown = b"# Stable canonical body\n\nThe semantic body is unchanged."
    historical_publication = datetime(2020, 1, 2, tzinfo=UTC)
    historical_update = datetime(2020, 1, 3, tzinfo=UTC)
    historical_provenance = {
        "published_at": historical_publication.isoformat(),
        "updated_at": historical_update.isoformat(),
        "retrieved_at": historical_update.isoformat(),
        "publication_status": "explicit_valid",
        "update_status": "explicit_valid",
        "publication_authority": "explicit_request_only",
        "update_authority": "explicit_request_only",
        "retrieval_is_publication": False,
        "retrieval_is_update": False,
    }
    first = corpus.ingest(
        IngestRequest(
            requested_url=url,
            final_url=url,
            content=markdown,
            normalized_content=markdown,
            published_at=historical_publication,
            last_modified=historical_update.isoformat(),
            metadata={"temporal_provenance": historical_provenance},
        )
    )

    external_id = f"fr_issue217_temporal_reuse_{uuid4().hex}"
    status = runs.create(
        "issue 217 reused snapshot temporal authority",
        external_id,
        execution_mode="autonomous_local",
    )
    candidate_id = _insert_candidate(status.id, label)
    attempt_id = extraction.create_attempt(
        candidate_id,
        status.id,
        requested_format="markdown,rawHtml",
    )
    raw_html = "<html><body>Last updated on Jun 10, 2026</body></html>"
    provider_envelope = (
        b'{"markdown": '
        + json.dumps(markdown.decode()).encode()
        + b', "rawHtml": '
        + json.dumps(raw_html).encode()
        + b"}"
    )
    raw_blob = extraction.store_raw_blob(provider_envelope)
    normalized_blob = extraction.store_normalized_blob(markdown)
    request_metadata = {
        "candidate_id": str(candidate_id),
        "firecrawl": {"result_index": 0, "status_code": 200},
        "_temporal_provenance_sidecar": {
            "content": raw_html,
            "mime_type": "text/html",
            "source": "firecrawl_raw_html",
        },
    }
    request = IngestRequest(
        requested_url=url,
        final_url=url,
        content=markdown,
        normalized_content=markdown,
        http_status=200,
        metadata=request_metadata,
        extraction_attempt_id=attempt_id,
    )

    manifest = temporal.bounded_ingest_batch(
        f"fc_issue217_temporal_reuse_{uuid4().hex}",
        "issue217_temporal_reuse",
        [
            {
                "requested_url": url,
                "request": request,
                "metadata": request_metadata,
                "extraction_attempt_id": attempt_id,
                "_extraction_raw_blob": raw_blob,
                "_extraction_normalized_blob": normalized_blob,
            }
        ],
        research_run_external_id=external_id,
    )
    asset = manifest["assets"][0]
    assert UUID(str(asset["snapshot_id"])) == first.snapshot_id
    assert UUID(str(asset["extraction_attempt_id"])) == attempt_id

    replayed = extraction.complete_attempt(
        attempt_id,
        "succeeded",
        raw_blob=raw_blob,
        normalized_blob=normalized_blob,
        parser_used=config.parser_version,
        http_status=200,
        backend_status="complete",
    )
    assert replayed.id == attempt_id
    assert replayed.raw_blob is not None
    assert replayed.raw_blob.sha256 == raw_blob.sha256
    assert replayed.normalized_blob is not None
    assert replayed.normalized_blob.sha256 == normalized_blob.sha256
    temporal.finalize_ingestion_batch(manifest["batch_id"], "complete")

    chunk_id = UUID(str(asset["chunk_ids"][0]))
    passage_id = uuid4()
    with runs.uow_factory() as uow:
        with uow.connection.cursor() as cursor:
            cursor.execute(
                """SELECT metadata FROM research_run_assets
                     WHERE run_id=%s AND snapshot_id=%s AND role='acquired'""",
                (status.id, first.snapshot_id),
            )
            run_asset_metadata = cursor.fetchone()[0]
            cursor.execute(
                """SELECT metadata FROM ingestion_batch_assets
                     WHERE batch_id=%s AND ordinal=0""",
                (manifest["batch_id"],),
            )
            batch_metadata = cursor.fetchone()[0]
            cursor.execute(
                """SELECT d.published_at,a.last_modified
                     FROM documents d JOIN asset_snapshots a ON a.id=d.snapshot_id
                    WHERE d.id=%s""",
                (first.document_id,),
            )
            shared_publication, shared_update = cursor.fetchone()
        passages = uow.documents.fetch_run_passages(status.id, [chunk_id], 1000, 10)
        terminal_rows = _passage_temporal_rows(
            uow,
            status.id,
            {passage_id},
            {passage_id: chunk_id},
        )

    assert shared_publication == historical_publication
    assert shared_update == historical_update.isoformat()
    assert "_temporal_provenance_sidecar" not in batch_metadata
    assert "temporal_provenance" in batch_metadata
    run_provenance = run_asset_metadata["temporal_provenance"]
    assert run_provenance["published_at"] is None
    assert run_provenance["updated_at"].startswith("2026-06-10T00:00:00")
    assert run_provenance["retrieval_is_publication"] is False
    assert run_provenance["retrieval_is_update"] is False

    assert len(passages) == 1
    assert passages[0]["published_at"] is None
    assert passages[0]["last_modified"].startswith("2026-06-10T00:00:00")
    assert passages[0]["temporal_provenance"] == run_provenance
    terminal_row = terminal_rows[passage_id]
    assert terminal_row["published_at"] is None
    assert terminal_row["updated_at"].startswith("2026-06-10T00:00:00")
    assert terminal_row["temporal_provenance"] == run_provenance


@requires_db
def test_bounded_wave_persists_success_failed_and_cancelled_preflight_members(
    tmp_path: Path,
):
    migrate(TEST_DSN)
    config = _config(tmp_path)
    runs = build_run_service(config)
    external_id = f"fr_issue217_wave_{uuid4().hex}"
    runs.create(
        "issue 217 mixed bounded extraction wave",
        external_id,
        execution_mode="autonomous_local",
    )
    build_workflow_operation_service(config).prepare_run(external_id)
    status = runs.status(external_id=external_id)
    runs.transition(
        status.id,
        "extracting",
        expected_revision=status.lifecycle_revision,
        idempotency_key=f"issue217:extracting:{status.id}",
        actor_type="test",
        actor_identifier="test_issue_217",
        triggering_event="run.extracting",
        reason="exercise mixed authoritative extraction batch membership",
    )
    status = runs.status(run_id=status.id)
    candidates = [
        _insert_candidate(status.id, label)
        for label in ("wave-success", "wave-failed", "wave-cancelled")
    ]

    success_url = "https://example.test/wave/success"
    failed_url = "https://example.test/wave/failed"
    cancelled_url = "https://example.test/wave/cancelled"
    raw_requests = [
        {
            "requested_url": success_url,
            "request": IngestRequest(
                success_url,
                b"# authoritative bounded extraction evidence",
            ),
            "metadata": {
                "candidate_id": str(candidates[0]),
                "firecrawl": {"result_index": 0, "status_code": 200},
            },
        },
        {
            "requested_url": failed_url,
            "metadata": {
                "candidate_id": str(candidates[1]),
                "firecrawl": {"result_index": 1, "status_code": 503},
                "preflight_classification": "http_error",
                "preflight_terminal": True,
                "preflight_cancelled": False,
                "preflight_retryable": False,
                "preflight_reason_code": "http_503",
                "preflight_reason": "authoritative test HTTP failure",
                "preflight_failure_stage": "provider_operation",
                "preflight_http_status": 503,
            },
        },
        {
            "requested_url": cancelled_url,
            "metadata": {
                "candidate_id": str(candidates[2]),
                "firecrawl": {"result_index": 2},
                "preflight_classification": "timeout",
                "preflight_terminal": True,
                "preflight_cancelled": True,
                "preflight_retryable": False,
                "preflight_reason_code": "provider_operation_timeout",
                "preflight_reason": "authoritative test timeout",
                "preflight_failure_stage": "provider_operation",
                "preflight_elapsed_seconds": 1.25,
            },
        },
    ]
    stage = BoundedExtractionStage(
        run_service=runs,
        coverage_service=MagicMock(),
        config=config,
        corpus_service=build_service(config),
        extraction_service=build_extraction_service(config),
    )
    context = {
        "raw_ingest_requests": raw_requests,
        "candidate_coverage_items": {},
    }

    result = stage.execute(
        status.id,
        status.lifecycle_revision,
        None,
        "extracting",
        context,
    )
    assert result.error is None
    assert result.details is not None
    assert len(context["extracted_assets"]) == 1
    assert isinstance(context["extracted_assets"][0], ExtractedAssetRecord)
    assert context["extracted_assets"][0].candidate_id == candidates[0]
    assert isinstance(result.details["extracted_assets"][0], dict)

    with runs.uow_factory() as uow:
        with uow.connection.cursor() as cursor:
            cursor.execute(
                "SELECT id FROM ingestion_batches WHERE research_run_id=%s "
                "ORDER BY started_at,id",
                (status.id,),
            )
            batches = [row[0] for row in cursor.fetchall()]
        manifests = [uow.export_invocation_by_batch(batch) for batch in batches]
    summaries = {}
    for manifest in manifests:
        (page,) = manifest["assets"]
        assert page["extraction_attempt_id"] is not None
        summaries[page["requested_url"]] = manifest["outcome_summary"]
    assert set(summaries) == {success_url, failed_url, cancelled_url}
    for url, outcome in (
        (success_url, "succeeded"),
        (failed_url, "failed"),
        (cancelled_url, "cancelled"),
    ):
        summary = summaries[url]
        assert summary["member_count"] == 1
        assert summary[outcome] == 1
        assert len(summary[f"{outcome}_extraction_attempt_ids"]) == 1
    failures = summaries[failed_url]["failure_classes"]
    assert failures["http_error"]["count"] == 1
    assert summaries[cancelled_url]["failure_classes"]["timeout"]["count"] == 1


@requires_db
def test_v42_retry_and_export_are_schema_compatible_and_positionally_safe(
    tmp_path: Path,
):
    from psycopg import sql

    database = f"firecrawl_issue217_v42_test_{uuid4().hex}"
    admin_dsn = _dsn_for_database(TEST_DSN, "postgres")
    isolated_dsn = _dsn_for_database(TEST_DSN, database)
    with connect(admin_dsn) as admin:
        admin.autocommit = True
        with admin.cursor() as cursor:
            cursor.execute(
                sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database))
            )

    try:
        assert migrate(isolated_dsn, "0042_candidate_ranking_budgets") == 42
        config = _config(tmp_path, isolated_dsn)
        runs = build_run_service(config)
        corpus = build_service(config)
        status = runs.create(
            "issue 217 v42 rolling compatibility",
            f"fr_issue217_v42_{uuid4().hex}",
            execution_mode="autonomous_local",
        )
        invocation_id = f"fc_issue217_v42_{uuid4().hex}"

        first = corpus.ingest_batch(
            invocation_id,
            "issue217_v42",
            [_request("v42-first")],
            research_run_external_id=status.external_id,
        )
        first = corpus.finalize_ingestion_batch(first["batch_id"], "complete")
        first_batch_id = first["batch_id"]
        assert first["sealed_at"] is None
        assert first["outcome_summary"] is None
        assert first["research_run_id"] == status.external_id
        assert first["research_run_external_id"] == status.external_id

        second = corpus.ingest_batch(
            invocation_id,
            "issue217_v42",
            [_request("v42-retry")],
            research_run_external_id=status.external_id,
        )
        second = corpus.finalize_ingestion_batch(second["batch_id"], "complete")
        assert second["batch_id"] == first_batch_id
        assert second["status"] == "complete"
        assert second["sealed_at"] is None
        assert second["outcome_summary"] is None
        assert second["research_run_external_id"] == status.external_id
    finally:
        with connect(admin_dsn) as admin:
            admin.autocommit = True
            with admin.cursor() as cursor:
                cursor.execute(
                    sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                        sql.Identifier(database)
                    )
                )


@requires_db
def test_arc05_canonical_read_exposes_stage_specific_selection_semantics(
    tmp_path: Path,
):
    migrate(TEST_DSN)
    config = _config(tmp_path)
    runs = build_run_service(config)
    corpus = build_service(config)
    extraction = build_extraction_service(config)
    status = runs.create(
        "issue 217 stage-specific semantics",
        f"fr_issue217_stages_{uuid4().hex}",
        execution_mode="autonomous_local",
    )
    candidate_id = _insert_candidate(status.id, "stage-flags")
    request = _request("stage-flags")
    attempt_id = extraction.create_attempt(candidate_id, status.id)
    promotions = AssetPromotionService(runs.uow_factory)

    selected = promotions.list_assets(status.id)[0]
    assert selected["current_stage"] == "selected_for_extraction"
    assert selected["selected_for_extraction"] is True
    assert selected["extraction_succeeded"] is False
    assert selected["retained"] is False

    raw_blob = extraction.store_raw_blob(request.content)
    normalized_blob = extraction.store_normalized_blob(
        request.normalized_content or request.content
    )
    extraction.complete_attempt(
        attempt_id,
        "succeeded",
        raw_blob=raw_blob,
        normalized_blob=normalized_blob,
        parser_used=config.parser_version,
    )
    extracted = promotions.list_assets(status.id)[0]
    assert extracted["selected_for_extraction"] is True
    assert extracted["extraction_succeeded"] is True
    assert extracted["retained"] is False

    ingest = corpus.ingest(replace(request, extraction_attempt_id=attempt_id))
    with connect(TEST_DSN) as connection, connection.cursor() as cursor:
        cursor.execute(
            """INSERT INTO research_run_assets(run_id,snapshot_id,role,metadata)
                 VALUES(%s,%s,'acquired','{}')""",
            (status.id, ingest.snapshot_id),
        )
    retained = promotions.list_assets(status.id)[0]
    assert retained["retained"] is True
    assert retained["evidence_eligible"] is False
    assert retained["completion_critical"] is False

    current = _advance_to_indexing(runs, status)
    promotions.prepare_for_indexing(
        status.id, lifecycle_revision=current.lifecycle_revision
    )
    final = promotions.list_assets(status.id)[0]
    assert final["selected_for_extraction"] is True
    assert final["extraction_succeeded"] is True
    assert final["retained"] is True
    assert final["evidence_eligible"] is True
    assert final["completion_critical"] is True


@requires_db
def test_arc05_failed_and_rejected_subjects_keep_stage_specific_truth(tmp_path: Path):
    migrate(TEST_DSN)
    config = _config(tmp_path)
    runs = build_run_service(config)
    extraction = build_extraction_service(config)
    status = runs.create(
        "issue 217 failed and rejected stage semantics",
        f"fr_issue217_rejected_{uuid4().hex}",
        execution_mode="autonomous_local",
    )
    candidate_id = _insert_candidate(status.id, "rejected-stage-flags")
    attempt_id = extraction.create_attempt(candidate_id, status.id)
    extraction.complete_attempt(
        attempt_id,
        "failed",
        failure_class="http_error",
        error_message="authoritative test failure",
    )
    promotions = AssetPromotionService(runs.uow_factory)

    failed = promotions.list_assets(status.id)[0]
    assert failed["current_stage"] == "selected_for_extraction"
    assert failed["selected_for_extraction"] is True
    assert failed["extraction_succeeded"] is False
    assert failed["retained"] is False
    assert failed["evidence_eligible"] is False
    assert failed["completion_critical"] is False

    current = runs.status(run_id=status.id)
    promotions.reject(
        UUID(str(failed["id"])),
        expected_lifecycle_revision=current.lifecycle_revision,
        expected_run_id=status.id,
        actor_type="test",
        actor_identifier="test_issue_217",
        policy_version="issue217-test-v1",
        reason_code="test_rejection",
        reason="verify rejected stage-specific semantics",
    )
    rejected = promotions.list_assets(status.id)[0]
    assert rejected["current_stage"] == "rejected"
    assert rejected["selected_for_extraction"] is True
    assert rejected["extraction_succeeded"] is False
    assert rejected["retained"] is False
    assert rejected["evidence_eligible"] is False
    assert rejected["completion_critical"] is False


@requires_db
def test_complete_attempt_rejects_divergent_succeeded_replay(tmp_path: Path):
    """Reissuing a succeeded completion with matching evidence returns the
    existing record without writing.  Divergent evidence must raise RuntimeError
    and leave the terminal row unchanged."""
    migrate(TEST_DSN)
    config = _config(tmp_path)
    runs = build_run_service(config)
    extraction = build_extraction_service(config)

    status = runs.create(
        "divergent-replay-immutable",
        f"fc_divergent_{uuid4().hex}",
        execution_mode="autonomous_local",
    )
    candidate_id = _insert_candidate(status.id, "divergent-replay")
    attempt_id = extraction.create_attempt(candidate_id, status.id)

    raw_blob = extraction.store_raw_blob(b"original-content")
    normalized_blob = extraction.store_normalized_blob(b"original-content")

    # Terminalize the attempt.
    first_end = datetime(2026, 8, 9, 10, 0, tzinfo=UTC)
    extraction.complete_attempt(
        attempt_id,
        "succeeded",
        raw_blob=raw_blob,
        normalized_blob=normalized_blob,
        parser_used=config.parser_version,
        http_status=200,
        backend_status="complete",
        end_time=first_end,
    )

    # Read back the canonical record.
    with extraction.uow_factory() as uow:
        original = uow.extraction_attempts.get_attempt(attempt_id)
    original_end = original["end_time"]
    original_status = original["exit_status"]

    # Reissue identical evidence — must return the existing record unchanged.
    returned = extraction.complete_attempt(
        attempt_id,
        "succeeded",
        raw_blob=raw_blob,
        normalized_blob=normalized_blob,
        parser_used=config.parser_version,
        http_status=200,
        backend_status="complete",
        end_time=first_end,
    )
    assert returned.id == attempt_id
    assert returned.exit_status == "succeeded"

    with extraction.uow_factory() as uow:
        after_same = uow.extraction_attempts.get_attempt(attempt_id)
    assert after_same["end_time"] == original_end
    assert after_same["exit_status"] == original_status
    assert after_same["http_status"] == 200
    assert after_same["backend_status"] == "complete"

    # --- Divergent replays must all raise RuntimeError ---
    divergences: list[tuple[str, dict[str, Any]]] = [
        ("different raw blob", {"raw_blob": extraction.store_raw_blob(b"different")}),
        (
            "different normalized blob",
            {"normalized_blob": extraction.store_normalized_blob(b"different")},
        ),
        ("different http_status", {"http_status": 500}),
        ("different backend_status", {"backend_status": "error"}),
        ("different parser", {"parser_used": "v99"}),
        ("different end_time", {"end_time": datetime(2027, 1, 1, tzinfo=UTC)}),
    ]

    for label, kwargs in divergences:
        with pytest.raises(RuntimeError, match="already finalized"):
            extraction.complete_attempt(attempt_id, "succeeded", **kwargs)

    # The original terminal row must remain untouched after every divergence.
    with extraction.uow_factory() as uow:
        final = uow.extraction_attempts.get_attempt(attempt_id)
    assert final["end_time"] == original_end
    assert final["exit_status"] == original_status
    assert final["http_status"] == 200
    assert final["backend_status"] == "complete"
