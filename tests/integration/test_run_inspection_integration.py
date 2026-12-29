"""Run inspection views on PostgreSQL."""

from __future__ import annotations
import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4
import pytest
from firecrawl_skill.research_store.config import StoreConfig
from firecrawl_skill.research_store.inspection_contract import PageRequest
from firecrawl_skill.research_store.inspection_service import InspectionService
from firecrawl_skill.research_store.postgres import connect
from dataclasses import replace
from firecrawl_skill.research_store.composition import build_run_service, build_service
from firecrawl_skill.research_store.domain import IngestRequest
from firecrawl_skill.research_store.postgres import migrate
from firecrawl_skill.research_store.retrieval.projection.index_checkpoint_service import (
    IndexCheckpointService,
)
from uuid import UUID
from firecrawl_skill.research_store.blob import ContentAddressedBlobStore
from firecrawl_skill.research_store.composition import build_uow_factory
from firecrawl_skill.research_store.corpus_service import CorpusService
from types import SimpleNamespace
from firecrawl_skill.research_store.identity_resolver import resolve_corpus_identity
from firecrawl_skill.research_store.retrieval_admin import fetch_passages
from firecrawl_skill.research_store.inspection_contract import PassageBounds


DSN = os.environ.get("RESEARCH_STORE_TEST_DATABASE_URL") or ""


pytestmark = pytest.mark.skipif(
    not DSN, reason="disposable PostgreSQL is not configured"
)


def _config(tmp_path: Path) -> StoreConfig:
    values: dict[str, Any] = StoreConfig.from_env().__dict__ | {
        "database_url": DSN,
        "blob_root": tmp_path,
    }
    return StoreConfig(**values)


def test_operations_is_union_without_redefining_invocations_or_attempts(tmp_path: Path):
    run_id = uuid4()
    external_id = f"fr_{run_id.hex}"
    candidate_ids = [uuid4() for _ in range(6)]
    invocation_ids = [uuid4() for _ in range(3)]
    attempt_ids = [uuid4() for _ in range(6)]
    now = datetime.now(timezone.utc)

    with connect(DSN) as connection, connection.cursor() as cursor:
        cursor.execute(
            """INSERT INTO research_runs
               (id,objective,state,execution_mode,external_run_id)
               VALUES(%s,'issue 302 operations','created','autonomous_local',%s)""",
            (run_id, external_id),
        )
        for index, candidate_id in enumerate(candidate_ids):
            url = f"https://operations-{run_id.hex}.example/{index}"
            cursor.execute(
                """INSERT INTO search_candidates
                   (id,run_id,canonical_url,canonical_url_sha256,original_url,
                    domain,backend)
                   VALUES(%s,%s,%s,%s,%s,%s,'firecrawl')""",
                (
                    candidate_id,
                    run_id,
                    url,
                    hashlib.sha256(url.encode()).hexdigest(),
                    url,
                    f"operations-{run_id.hex}.example",
                ),
            )
        for index, invocation_id in enumerate(invocation_ids):
            stamp = now - timedelta(seconds=index)
            cursor.execute(
                """INSERT INTO research_invocations
                   (id,run_id,operation,status,lifecycle_revision,idempotency_key,
                    input,output,started_at,completed_at,created_at)
                   VALUES(%s,%s,'fsearch','complete',0,%s,%s,'{}',%s,%s,%s)""",
                (
                    invocation_id,
                    run_id,
                    f"issue302:search:{index}:{run_id}",
                    json.dumps({"query_text": f"query {index}"}),
                    stamp,
                    stamp,
                    stamp,
                ),
            )
        for index, (attempt_id, candidate_id) in enumerate(
            zip(attempt_ids, candidate_ids, strict=True)
        ):
            stamp = now - timedelta(seconds=10 + index)
            failed = index == 5
            cursor.execute(
                """INSERT INTO extraction_attempts
                   (id,candidate_id,run_id,attempt_number,method,method_version,
                    requested_format,start_time,end_time,exit_status,http_status,
                    backend_status,failure_class,disposition,error_message,selected,
                    created_at)
                   VALUES(%s,%s,%s,%s,'firecrawl_main_content','test-v1','markdown',
                          %s,%s,%s,%s,%s,%s,'acceptable',%s,%s,%s)""",
                (
                    attempt_id,
                    candidate_id,
                    run_id,
                    index + 1,
                    stamp,
                    stamp,
                    "cancelled" if failed else "succeeded",
                    None if failed else 200,
                    "preflight:first_byte_timeout" if failed else "complete",
                    "timeout" if failed else "none",
                    "first byte timeout" if failed else None,
                    not failed,
                    stamp,
                ),
            )
        connection.commit()

    inspector = InspectionService(_config(tmp_path))
    invocations = inspector.list_invocations(run_id, PageRequest(limit=20))
    attempts = inspector.list_extraction_attempts(
        run=run_id, page=PageRequest(limit=20)
    )
    operations = inspector.list_operations(run_id, PageRequest(limit=20))

    assert invocations["item_count"] == 3
    assert attempts["item_count"] == 6
    assert operations["item_count"] == 9
    assert {item["record_kind"] for item in operations["items"]} == {
        "invocation",
        "extraction_attempt",
    }
    timeout = [
        item
        for item in operations["items"]
        if item["record_kind"] == "extraction_attempt"
        and item["failure_class"] == "timeout"
    ]
    assert len(timeout) == 1
    assert timeout[0]["related_attempt_id"] == str(attempt_ids[5])
    assert timeout[0]["operation_kind"] == "scrape"

    first = inspector.list_operations(run_id, PageRequest(limit=4))
    second = inspector.list_operations(
        run_id, PageRequest(limit=4, cursor=first["next_cursor"])
    )
    third = inspector.list_operations(
        run_id, PageRequest(limit=4, cursor=second["next_cursor"])
    )
    paged_ids = [
        item["id"] for page in (first, second, third) for item in page["items"]
    ]
    assert len(paged_ids) == 9
    assert len(set(paged_ids)) == 9


def test_operations_uses_explicit_taxonomy_and_operation_appropriate_targets(
    tmp_path: Path,
):
    run_id = uuid4()
    external_id = f"fr_{run_id.hex}"
    candidate_id = uuid4()
    invocation_ids = {
        name: uuid4()
        for name in (
            "fresearch_planning",
            "search_provider",
            "fscrape",
            "direct_scrape",
            "research",
            "searchable",
            "scrape_metadata",
        )
    }
    attempt_id = uuid4()
    now = datetime.now(timezone.utc)
    scrape_url = f"https://taxonomy-{run_id.hex}.example/article"

    invocation_inputs = {
        "fresearch_planning": {"objective": "research the current state"},
        "search_provider": {"query_text": "authoritative provider query"},
        "fscrape": {"urls": [scrape_url]},
        "direct_scrape": {
            "requests": [
                {
                    "url": scrape_url,
                    "candidate_id": str(candidate_id),
                }
            ]
        },
        "research": {"query_text": "not a provider query"},
        "searchable": {"query_text": "not a provider query"},
        "scrape_metadata": {"requests": [{"url": scrape_url}]},
    }

    with connect(DSN) as connection, connection.cursor() as cursor:
        cursor.execute(
            """INSERT INTO research_runs
               (id,objective,state,execution_mode,external_run_id)
               VALUES(%s,'issue 368 taxonomy','created','autonomous_local',%s)""",
            (run_id, external_id),
        )
        cursor.execute(
            """INSERT INTO search_candidates
               (id,run_id,canonical_url,canonical_url_sha256,original_url,
                domain,backend)
               VALUES(%s,%s,%s,%s,%s,%s,'firecrawl')""",
            (
                candidate_id,
                run_id,
                scrape_url,
                hashlib.sha256(scrape_url.encode()).hexdigest(),
                scrape_url,
                f"taxonomy-{run_id.hex}.example",
            ),
        )
        for index, (operation, invocation_id) in enumerate(invocation_ids.items()):
            stamp = now - timedelta(seconds=index)
            cursor.execute(
                """INSERT INTO research_invocations
                   (id,run_id,operation,status,lifecycle_revision,idempotency_key,
                    input,output,started_at,completed_at,created_at)
                   VALUES(%s,%s,%s,'complete',0,%s,%s,'{}',%s,%s,%s)""",
                (
                    invocation_id,
                    run_id,
                    operation,
                    f"issue368:{operation}:{run_id}",
                    json.dumps(invocation_inputs[operation]),
                    stamp,
                    stamp,
                    stamp,
                ),
            )
        attempt_stamp = now - timedelta(seconds=20)
        cursor.execute(
            """INSERT INTO extraction_attempts
               (id,candidate_id,run_id,invocation_id,attempt_number,method,
                method_version,requested_format,start_time,end_time,exit_status,
                http_status,backend_status,failure_class,disposition,selected,
                created_at)
               VALUES(%s,%s,%s,%s,1,'firecrawl_main_content','test-v1','markdown',
                      %s,%s,'succeeded',200,'complete','none','acceptable',TRUE,%s)""",
            (
                attempt_id,
                candidate_id,
                run_id,
                invocation_ids["direct_scrape"],
                attempt_stamp,
                attempt_stamp,
                attempt_stamp,
            ),
        )
        connection.commit()

    operations = InspectionService(_config(tmp_path)).list_operations(
        run_id, PageRequest(limit=20)
    )
    by_id = {item["id"]: item for item in operations["items"]}

    planning = by_id[str(invocation_ids["fresearch_planning"])]
    assert planning["operation_kind"] == "fresearch_planning"
    assert planning["target"] is None

    provider_search = by_id[str(invocation_ids["search_provider"])]
    assert provider_search["operation_kind"] == "search"
    assert provider_search["target"] == "authoritative provider query"

    wrapper_scrape = by_id[str(invocation_ids["fscrape"])]
    assert wrapper_scrape["operation_kind"] == "scrape"
    assert wrapper_scrape["target"] == scrape_url

    provider_scrape = by_id[str(invocation_ids["direct_scrape"])]
    assert provider_scrape["operation_kind"] == "scrape"
    assert provider_scrape["target"] == scrape_url

    for operation in ("research", "searchable", "scrape_metadata"):
        item = by_id[str(invocation_ids[operation])]
        assert item["operation_kind"] == operation
        assert item["target"] is None

    extraction = by_id[str(attempt_id)]
    assert extraction["record_kind"] == "extraction_attempt"
    assert extraction["operation_kind"] == "scrape"
    assert extraction["target"] == scrape_url
    assert extraction["related_attempt_id"] == str(attempt_id)
    assert extraction["related_invocation_id"] == str(invocation_ids["direct_scrape"])
    assert extraction["id"] != extraction["related_invocation_id"]


TEST_DSN = os.environ.get("RESEARCH_STORE_TEST_DATABASE_URL") or ""


def test_checkpoint_presentation_conserves_document_chunk_membership(tmp_path: Path):
    migrate(TEST_DSN)
    config = replace(
        StoreConfig.from_env(),
        database_url=TEST_DSN,
        blob_root=tmp_path / "blobs",
        qdrant_collection=f"issue302_checkpoint_{uuid4().hex}",
        embedding_dimension=4,
    )
    runs = build_run_service(config)
    corpus = build_service(config)
    external_id = f"fr_issue302_checkpoint_{uuid4().hex}"
    status = runs.create(
        "issue 302 checkpoint observability",
        external_id,
        execution_mode="autonomous_local",
    )
    manifest = corpus.ingest_batch(
        f"fc_issue302_checkpoint_{uuid4().hex}",
        "scrape",
        [
            IngestRequest(
                f"https://checkpoint-302.example/{uuid4().hex}",
                ("# First\n\n" + "alpha beta gamma " * 300).encode(),
            ),
            IngestRequest(
                f"https://checkpoint-302.example/{uuid4().hex}",
                ("# Second\n\n" + "delta epsilon zeta " * 300).encode(),
            ),
        ],
        research_run_external_id=external_id,
    )
    assert manifest["failure_count"] == 0

    revision = status.lifecycle_revision
    for next_state in (
        "planning",
        "corpus_review",
        "acquiring",
        "extracting",
        "indexing",
    ):
        runs.transition(
            status.id,
            next_state,
            expected_revision=revision,
            idempotency_key=f"issue302-checkpoint:{status.id}:{next_state}",
            actor_type="integration-test",
        )
        revision += 1
    current = runs.status(run_id=status.id)
    checkpoints = IndexCheckpointService(
        runs.uow_factory, max_attempts=config.max_index_attempts
    )
    checkpoint = checkpoints.ensure(
        current.id,
        lifecycle_revision=current.lifecycle_revision,
        fingerprint=checkpoints.active_fingerprint(current.id),
        idempotency_key=f"issue302-checkpoint:{current.id}:ensure",
    )

    described = checkpoints.describe_checkpoint(checkpoint)
    counts = described["per_document_chunk_counts"]
    assert described["expected_chunk_count"] == checkpoint.expected_count
    assert described["complete_chunk_count"] == checkpoint.complete_count
    assert described["document_count"] == 2
    assert counts["truncated"] is False
    assert counts["returned_count"] == 2
    assert described["expected_chunk_count"] == sum(
        item["chunk_count"] for item in counts["items"]
    )
    assert described["mapped_chunk_count"] == described["expected_chunk_count"]
    assert described["chunk_count_conserved"] is True
    assert described["entity_ids"] == [str(value) for value in checkpoint.entity_ids]


def test_valid_retained_chunk_under_budget_is_returned(tmp_path: Path):
    """F7 is non-reproducing: preserve the currently correct retrieval invariant."""

    migrate(TEST_DSN)
    config = replace(
        StoreConfig.from_env(),
        database_url=TEST_DSN,
        blob_root=tmp_path / "blobs",
    )
    runs = build_run_service(config)
    status = runs.create(
        "issue 302 retained passage regression",
        f"fr_issue302_passage_{uuid4().hex}",
        execution_mode="autonomous_local",
    )
    assert status.external_id is not None

    corpus = CorpusService(
        config,
        build_uow_factory(config),
        ContentAddressedBlobStore(config.blob_root),
    )
    result = corpus.ingest(
        IngestRequest(
            f"https://issue302-passage.example/{uuid4().hex}",
            b"# Retained passage\n\nA valid retained chunk must be returned under its token budget.",
        ),
        external_run_id=status.external_id,
    )
    assert result.chunk_ids
    chunk_id = UUID(str(result.chunk_ids[0]))

    passages = corpus.fetch_passages(
        [chunk_id],
        max_tokens=2_000,
        max_passages=8,
    )

    assert len(passages) == 1
    assert passages[0]["chunk_id"] == chunk_id
    assert passages[0]["token_count"] <= 2_000
    assert "valid retained chunk" in passages[0]["text"]


def _insert_lineage(connection, label: str) -> dict[str, UUID]:
    ids = {
        "run": uuid4(),
        "promotion_subject": UUID(int=0),
        "search_candidate": uuid4(),
        "extraction_attempt": uuid4(),
        "source": uuid4(),
        "snapshot": uuid4(),
        "document": uuid4(),
        "derivation": uuid4(),
        "chunk": uuid4(),
    }
    now = datetime.now(timezone.utc)
    host = f"issue305-{label}-{ids['run'].hex}.example.test"
    url = f"https://{host}/evidence"
    content = f"authoritative identity evidence for {label}".encode()
    digest = hashlib.sha256(content).hexdigest()
    with connection.cursor() as cursor:
        cursor.execute(
            """INSERT INTO research_runs
               (id,objective,state,execution_mode,external_run_id)
               VALUES(%s,%s,'created','agent_led',%s)""",
            (ids["run"], f"issue 305 identity {label}", f"fr_{ids['run'].hex}"),
        )
        cursor.execute(
            """INSERT INTO search_candidates
               (id,run_id,canonical_url,canonical_url_sha256,original_url,
                domain,backend)
               VALUES(%s,%s,%s,%s,%s,%s,'firecrawl')""",
            (
                ids["search_candidate"],
                ids["run"],
                url,
                hashlib.sha256(url.encode()).hexdigest(),
                url,
                host,
            ),
        )
        cursor.execute(
            """INSERT INTO extraction_attempts
               (id,candidate_id,run_id,attempt_number,method,method_version,
                requested_format,start_time,end_time,exit_status,http_status,
                backend_status,raw_blob_sha256,failure_class,disposition,selected)
               VALUES(%s,%s,%s,1,'firecrawl_main_content','issue305-v1',
                      'markdown',%s,%s,'succeeded',200,'complete',%s,'none',
                      'acceptable',true)""",
            (
                ids["extraction_attempt"],
                ids["search_candidate"],
                ids["run"],
                now,
                now,
                digest,
            ),
        )
        cursor.execute(
            """INSERT INTO sources
               (id,canonical_url,registered_domain,source_type)
               VALUES(%s,%s,%s,'web')""",
            (ids["source"], url, host),
        )
        cursor.execute(
            """INSERT INTO asset_snapshots
               (id,source_id,extraction_attempt_id,requested_url,final_url,
                retrieved_at,mime_type,content_sha256,raw_blob_uri,
                raw_byte_length,crawl_options)
               VALUES(%s,%s,%s,%s,%s,%s,'text/markdown',%s,%s,%s,'{}')""",
            (
                ids["snapshot"],
                ids["source"],
                ids["extraction_attempt"],
                url,
                url,
                now,
                digest,
                f"blob://sha256/{digest}",
                len(content),
            ),
        )
        cursor.execute(
            """INSERT INTO documents
               (id,snapshot_id,extraction_attempt_id,title,parser_name,
                parser_version,normalization_version,document_sha256,metadata)
               VALUES(%s,%s,%s,%s,'markdown','issue305-v1','issue305-v1',%s,'{}')""",
            (
                ids["document"],
                ids["snapshot"],
                ids["extraction_attempt"],
                f"Issue 305 {label}",
                digest,
            ),
        )
        cursor.execute(
            """INSERT INTO chunks
               (id,document_id,ordinal,text,token_count,content_sha256,
                chunker_name,chunker_version,tokenizer_name,metadata)
               VALUES(%s,%s,0,%s,%s,%s,'hierarchical','issue305-v1',
                      'cl100k_base','{}')""",
            (
                ids["chunk"],
                ids["document"],
                content.decode(),
                max(1, len(content) // 4),
                digest,
            ),
        )
        cursor.execute(
            """INSERT INTO document_derivations
               (id,document_id,snapshot_id,status,parser_version,
                normalization_version,chunker_name,chunker_version,
                tokenizer_name,chunk_count,block_count,configuration_sha256)
               VALUES(%s,%s,%s,'active','issue305-v1','issue305-v1',
                      'hierarchical','issue305-v1','cl100k_base',1,0,%s)""",
            (
                ids["derivation"],
                ids["document"],
                ids["snapshot"],
                hashlib.sha256(f"issue305-{label}".encode()).hexdigest(),
            ),
        )
        cursor.execute(
            """INSERT INTO research_run_assets(run_id,snapshot_id,role,metadata)
               VALUES(%s,%s,'completion_evidence','{}')""",
            (ids["run"], ids["snapshot"]),
        )
        cursor.execute(
            """SELECT id,current_stage,snapshot_id,role
                 FROM run_asset_promotion_subjects
                WHERE run_id=%s AND candidate_id=%s
                ORDER BY created_at,id""",
            (ids["run"], ids["search_candidate"]),
        )
        subjects = cursor.fetchall()
        assert len(subjects) == 1
        subject_id, stage, snapshot_id, role = subjects[0]
        assert stage == "retained"
        assert UUID(str(snapshot_id)) == ids["snapshot"]
        assert role == "completion_evidence"
        ids["promotion_subject"] = UUID(str(subject_id))
    return ids


def _assert_complete_lineage(resolved, expected: dict[str, UUID]) -> None:
    assert resolved.run_ids == (expected["run"],)
    assert resolved.promotion_subject_ids == (expected["promotion_subject"],)
    assert resolved.search_candidate_ids == (expected["search_candidate"],)
    assert resolved.extraction_attempt_ids == (expected["extraction_attempt"],)
    assert resolved.source_ids == (expected["source"],)
    assert resolved.snapshot_ids == (expected["snapshot"],)
    assert resolved.document_ids == (expected["document"],)
    assert resolved.derivation_ids == (expected["derivation"],)
    assert resolved.chunk_ids == (expected["chunk"],)


@pytest.mark.skipif(not TEST_DSN, reason="requires disposable PostgreSQL test DSN")
def test_identity_resolver_crosswalks_complete_lineage_without_cross_run_leakage() -> (
    None
):
    migrate(TEST_DSN)
    with connect(TEST_DSN) as connection:
        first = _insert_lineage(connection, "first")
        second = _insert_lineage(connection, "second")

        for identity_type in (
            "promotion_subject",
            "search_candidate",
            "extraction_attempt",
            "source",
            "snapshot",
            "document",
            "derivation",
            "chunk",
        ):
            resolved = resolve_corpus_identity(connection, first[identity_type])
            assert resolved.identity_type == identity_type
            _assert_complete_lineage(resolved, first)
            assert second["run"] not in resolved.run_ids
            assert second["promotion_subject"] not in resolved.promotion_subject_ids
            assert second["search_candidate"] not in resolved.search_candidate_ids
            assert second["extraction_attempt"] not in resolved.extraction_attempt_ids
            assert second["snapshot"] not in resolved.snapshot_ids
            assert second["document"] not in resolved.document_ids
            assert second["derivation"] not in resolved.derivation_ids
            assert second["chunk"] not in resolved.chunk_ids

        class _NoFetchService:
            called = False

            def fetch_passages(self, *_args, **_kwargs):
                self.called = True
                raise AssertionError(
                    "wrong identity must be rejected before passage fetch"
                )

        class _BorrowedUow:
            def __init__(self, borrowed_connection):
                self.connection = borrowed_connection

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        def borrowed_uow_factory(_config):
            return lambda: _BorrowedUow(connection)

        args = SimpleNamespace(
            ids=[str(first["search_candidate"])],
            max_tokens=2000,
            max_passages=8,
            research_run_id=None,
        )
        service = _NoFetchService()
        with pytest.raises(ValueError) as exc_info:
            fetch_passages(
                service,
                object(),
                args,
                resolve_run_id=lambda _config, _run: None,
                uow_factory=borrowed_uow_factory,
            )
        diagnostic = json.loads(str(exc_info.value))
        assert diagnostic["code"] == "wrong_identity_type"
        assert diagnostic["expected_identity_type"] == "chunk"
        assert diagnostic["detected_identity_type"] == "search_candidate"
        assert diagnostic["provided_id"] == str(first["search_candidate"])
        assert "finspect passages" in diagnostic["guidance"]
        assert service.called is False

        connection.rollback()


def test_fetch_passages_contract_names_chunk_identity_in_diagnostic() -> None:
    import inspect

    source = inspect.getsource(fetch_passages)
    assert '"expected_identity_type": "chunk"' in source
    assert '"wrong_identity_type"' in source
    assert "finspect passages" in source


class _BorrowedConnection:
    def __init__(self, connection):
        self.connection = connection

    def cursor(self):
        return self.connection.cursor()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def _insert_retained_lineage(connection) -> dict[str, UUID]:
    ids = {
        "run": uuid4(),
        "candidate": uuid4(),
        "attempt": uuid4(),
        "source": uuid4(),
        "snapshot": uuid4(),
        "document": uuid4(),
        "chunk": uuid4(),
        "subject": UUID(int=0),
    }
    now = datetime.now(timezone.utc)
    url = f"https://issue305-review-{ids['run'].hex}.example.test/evidence"
    content = b"retained subject passage must remain authoritative"
    digest = hashlib.sha256(content).hexdigest()
    with connection.cursor() as cursor:
        cursor.execute(
            """INSERT INTO research_runs
               (id,objective,state,execution_mode,external_run_id)
               VALUES(%s,'issue 305 passage review','created','agent_led',%s)""",
            (ids["run"], f"fr_{ids['run'].hex}"),
        )
        cursor.execute(
            """INSERT INTO search_candidates
               (id,run_id,canonical_url,canonical_url_sha256,original_url,
                domain,backend)
               VALUES(%s,%s,%s,%s,%s,'example.test','firecrawl')""",
            (
                ids["candidate"],
                ids["run"],
                url,
                hashlib.sha256(url.encode()).hexdigest(),
                url,
            ),
        )
        cursor.execute(
            """INSERT INTO extraction_attempts
               (id,candidate_id,run_id,attempt_number,method,method_version,
                requested_format,start_time,end_time,exit_status,http_status,
                backend_status,raw_blob_sha256,failure_class,disposition,selected)
               VALUES(%s,%s,%s,1,'firecrawl_main_content','issue305-v1',
                      'markdown',%s,%s,'succeeded',200,'complete',%s,'none',
                      'acceptable',true)""",
            (ids["attempt"], ids["candidate"], ids["run"], now, now, digest),
        )
        cursor.execute(
            """INSERT INTO sources
               (id,canonical_url,registered_domain,source_type)
               VALUES(%s,%s,'example.test','web')""",
            (ids["source"], url),
        )
        cursor.execute(
            """INSERT INTO asset_snapshots
               (id,source_id,extraction_attempt_id,requested_url,final_url,
                retrieved_at,mime_type,content_sha256,raw_blob_uri,
                raw_byte_length,crawl_options)
               VALUES(%s,%s,%s,%s,%s,%s,'text/markdown',%s,%s,%s,'{}')""",
            (
                ids["snapshot"],
                ids["source"],
                ids["attempt"],
                url,
                url,
                now,
                digest,
                f"blob://sha256/{digest}",
                len(content),
            ),
        )
        cursor.execute(
            """INSERT INTO documents
               (id,snapshot_id,extraction_attempt_id,title,parser_name,
                parser_version,normalization_version,document_sha256,metadata)
               VALUES(%s,%s,%s,'retained','markdown','issue305-v1',
                      'issue305-v1',%s,'{}')""",
            (ids["document"], ids["snapshot"], ids["attempt"], digest),
        )
        cursor.execute(
            """INSERT INTO chunks
               (id,document_id,ordinal,text,token_count,content_sha256,
                chunker_name,chunker_version,tokenizer_name,metadata)
               VALUES(%s,%s,0,%s,10,%s,'hierarchical','issue305-v1',
                      'cl100k_base','{}')""",
            (ids["chunk"], ids["document"], content.decode(), digest),
        )
        cursor.execute(
            """INSERT INTO research_run_assets(run_id,snapshot_id,role,metadata)
               VALUES(%s,%s,'completion_evidence','{}')""",
            (ids["run"], ids["snapshot"]),
        )
        cursor.execute(
            """SELECT id FROM run_asset_promotion_subjects
                WHERE run_id=%s AND candidate_id=%s AND snapshot_id=%s""",
            (ids["run"], ids["candidate"], ids["snapshot"]),
        )
        ids["subject"] = UUID(str(cursor.fetchone()[0]))
    return ids


def test_promotion_subject_passages_bind_exact_retained_snapshot_with_multiple_attempts() -> (
    None
):
    migrate(TEST_DSN)
    with connect(TEST_DSN) as connection:
        retained = _insert_retained_lineage(connection)
        second_attempt = uuid4()
        second_snapshot = UUID(int=retained["snapshot"].int - 1)
        second_document = uuid4()
        second_chunk = uuid4()
        now = datetime.now(timezone.utc)
        content = b"unrelated retry snapshot that must not satisfy subject passages"
        digest = hashlib.sha256(content).hexdigest()
        with connection.cursor() as cursor:
            cursor.execute(
                """INSERT INTO extraction_attempts
                   (id,candidate_id,run_id,attempt_number,method,method_version,
                    requested_format,start_time,end_time,exit_status,http_status,
                    backend_status,raw_blob_sha256,failure_class,disposition,selected)
                   VALUES(%s,%s,%s,2,'firecrawl_main_content','issue305-v1',
                          'markdown',%s,%s,'succeeded',200,'complete',%s,'none',
                          'acceptable',false)""",
                (
                    second_attempt,
                    retained["candidate"],
                    retained["run"],
                    now,
                    now,
                    digest,
                ),
            )
            cursor.execute(
                """INSERT INTO asset_snapshots
                   (id,source_id,extraction_attempt_id,requested_url,final_url,
                    retrieved_at,mime_type,content_sha256,raw_blob_uri,
                    raw_byte_length,crawl_options)
                   SELECT %s,%s,%s,canonical_url,canonical_url,%s,
                          'text/markdown',%s,%s,%s,'{}'
                     FROM sources WHERE id=%s""",
                (
                    second_snapshot,
                    retained["source"],
                    second_attempt,
                    now,
                    digest,
                    f"blob://sha256/{digest}",
                    len(content),
                    retained["source"],
                ),
            )
            cursor.execute(
                """INSERT INTO documents
                   (id,snapshot_id,extraction_attempt_id,title,parser_name,
                    parser_version,normalization_version,document_sha256,metadata)
                   VALUES(%s,%s,%s,'retry','markdown','issue305-v1',
                          'issue305-v1',%s,'{}')""",
                (second_document, second_snapshot, second_attempt, digest),
            )
            cursor.execute(
                """INSERT INTO chunks
                   (id,document_id,ordinal,text,token_count,content_sha256,
                    chunker_name,chunker_version,tokenizer_name,metadata)
                   VALUES(%s,%s,0,%s,10,%s,'hierarchical','issue305-v1',
                          'cl100k_base','{}')""",
                (second_chunk, second_document, content.decode(), digest),
            )

        service = object.__new__(InspectionService)
        borrowed = _BorrowedConnection(connection)
        service.connection_factory = lambda: borrowed
        result = service.passages(
            retained["subject"],
            PassageBounds(limit=8, max_chars=20_000, max_tokens=4_000),
        )

        assert result["resolved_asset_id"] == str(retained["snapshot"])
        assert [item["id"] for item in result["items"]] == [str(retained["chunk"])]
        assert str(second_chunk) not in {item["id"] for item in result["items"]}
        connection.rollback()


def test_promotion_subject_pagination_remains_scoped_to_subject() -> None:
    migrate(TEST_DSN)
    with connect(TEST_DSN) as connection:
        retained = _insert_retained_lineage(connection)
        service = object.__new__(InspectionService)
        borrowed = _BorrowedConnection(connection)
        service.connection_factory = lambda: borrowed
        cursor = None
        parts: list[str] = []

        for _ in range(16):
            page = service.passages(
                retained["subject"],
                PassageBounds(
                    limit=1,
                    max_chars=7,
                    max_tokens=100,
                    cursor=cursor,
                ),
            )
            assert page["asset_id"] == str(retained["subject"])
            assert page["resolved_asset_id"] == str(retained["snapshot"])
            parts.append(page["items"][0]["text"])
            cursor = page["next_cursor"]
            if cursor is None:
                break

        assert cursor is None
        assert "".join(parts) == "retained subject passage must remain authoritative"
        connection.rollback()
