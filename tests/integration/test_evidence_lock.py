"""Locking a run's evidence, and reading it back, without the vector index."""

from __future__ import annotations

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from asset_promotion_test_support import TEST_DSN, _request, _seed_retained_assets

from firecrawl_skill.research_store.asset_promotion_service import AssetPromotionService
from firecrawl_skill.research_store.config import StoreConfig
from firecrawl_skill.research_store.evidence_lock import lock_evidence
from firecrawl_skill.research_store.postgres import connect
from firecrawl_skill.research_store.reconciliation_scope import _load_run_scope
from firecrawl_skill.research_store.run_integrity_export import build_integrity_report
from firecrawl_skill.research_store.run_service import StaleRunRevisionError

pytest_plugins = ("asset_promotion_test_support",)


def _sql(query: str, *params: object) -> list[tuple]:
    with connect(TEST_DSN) as connection, connection.cursor() as cursor:
        cursor.execute(query, params)
        return cursor.fetchall() if cursor.description else []


def _lock(runs, status):
    return lock_evidence(
        runs,
        AssetPromotionService(runs.uow_factory),
        status.id,
        lifecycle_revision=status.lifecycle_revision,
        actor_type="integration-test",
        actor_identifier="test_evidence_lock",
    )


def _advance(runs, run_id, *states):
    for state in states:
        current = runs.status(run_id=run_id)
        runs.transition(
            run_id,
            state,
            expected_revision=current.lifecycle_revision,
            idempotency_key=f"{state}:{uuid4()}",
            actor_type="integration-test",
        )
    return runs.status(run_id=run_id)


def _seals(run_id):
    return _sql(
        """SELECT seal_revision,status,expected_asset_count
             FROM run_asset_membership_seals WHERE run_id=%s ORDER BY seal_revision""",
        run_id,
    )


@pytest.mark.parametrize("job_status", ["pending", "dead"])
def test_a_lock_does_not_wait_for_the_index(
    promotion_config: StoreConfig, job_status: str
) -> None:
    _corpus, runs, status, _ = _seed_retained_assets(promotion_config, count=2)
    _sql(
        """UPDATE index_jobs SET status=%s WHERE entity_id IN (
             SELECT c.id FROM chunks c JOIN documents d ON d.id=c.document_id
               JOIN research_run_assets a ON a.snapshot_id=d.snapshot_id
              WHERE a.run_id=%s)""",
        job_status,
        status.id,
    )

    seal = _lock(runs, status)

    assert runs.status(run_id=status.id).state == "coverage_review"
    assert _seals(status.id) == [(1, "sealed", 2)]
    # The transition records exactly what was locked.
    assert _sql(
        """SELECT validation_result->'completion'->>'asset_membership_seal_id',
                  validation_result->'completion'->>'asset_membership_sha256'
             FROM research_run_transitions
            WHERE run_id=%s AND next_state='coverage_review'""",
        status.id,
    ) == [(str(seal.id), seal.membership_sha256)]


def test_each_round_replaces_the_lock_and_keeps_the_old_one(
    promotion_config: StoreConfig,
) -> None:
    corpus, runs, status, _ = _seed_retained_assets(promotion_config)
    locks = [_lock(runs, status)]
    for label in ("second", "third"):
        _advance(runs, status.id, "acquiring", "extracting")
        added = corpus.ingest_batch(
            f"fc_{uuid4().hex}",
            "scrape",
            [_request(label)],
            research_run_external_id=status.external_id,
        )
        assert added["failure_count"] == 0
        locks.append(_lock(runs, _advance(runs, status.id, "indexing")))

    assert _seals(status.id) == [
        (1, "reopened", 1),
        (2, "reopened", 2),
        (3, "sealed", 3),
    ]
    first, second, third = (set(lock.chunk_ids) for lock in locks)
    assert first < second < third


def test_an_interruption_between_lock_and_move_reuses_the_lock(
    promotion_config: StoreConfig,
) -> None:
    _corpus, runs, status, _ = _seed_retained_assets(promotion_config)
    made = AssetPromotionService(runs.uow_factory).prepare_for_indexing(
        status.id, lifecycle_revision=status.lifecycle_revision
    )

    assert _lock(runs, status) == made
    assert _seals(status.id) == [(1, "sealed", 1)]
    assert runs.status(run_id=status.id).state == "coverage_review"


def test_simultaneous_locks_leave_one_lock_and_one_move(
    promotion_config: StoreConfig,
) -> None:
    _corpus, runs, status, _ = _seed_retained_assets(promotion_config, count=2)
    barrier = Barrier(4)

    def attempt(_ordinal: int) -> str:
        barrier.wait(timeout=10)
        try:
            return str(_lock(runs, status).id)
        except Exception as exc:  # noqa: BLE001
            return type(exc).__name__

    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(attempt, range(4)))

    assert len(_seals(status.id)) == 1, results
    assert runs.status(run_id=status.id).lifecycle_revision == (
        status.lifecycle_revision + 1
    )
    refused = {"AssetPromotionError", StaleRunRevisionError.__name__}
    assert len({r for r in results if r not in refused}) == 1, results


def test_reports_read_a_lock_whose_index_work_is_unfinished(
    promotion_config: StoreConfig,
) -> None:
    _corpus, runs, status, _ = _seed_retained_assets(promotion_config)
    seal = _lock(runs, status)

    scope = _load_run_scope(promotion_config, status.external_id)
    assert scope.expected_ids == tuple(sorted(seal.chunk_ids, key=str))
    assert (scope.seal_id, scope.checkpoint_id) == (seal.id, None)

    def indexing() -> tuple[str, str]:
        report = build_integrity_report(
            promotion_config, status.external_id, "integrity-v1"
        )
        assert report["index_job_census"]["expected"] == len(seal.chunk_ids)
        domain = report["diagnostics"]["domains"]["indexing"]
        return domain["status"], domain["reason_code"]

    assert indexing() == ("inconclusive", "index_work_pending")
    _sql(
        """UPDATE index_jobs SET status='dead',error='refused'
            WHERE entity_id=ANY(%s)""",
        list(seal.chunk_ids),
    )
    assert indexing() == ("failure", "index_membership_incomplete")


def test_a_run_stopped_by_the_previous_version_can_go_on(
    promotion_config: StoreConfig,
) -> None:
    """It holds a lock and an unfinished index checkpoint from the same revision."""
    corpus, runs, status, _ = _seed_retained_assets(promotion_config)
    old = AssetPromotionService(runs.uow_factory).prepare_for_indexing(
        status.id, lifecycle_revision=status.lifecycle_revision
    )
    chunk_ids = list(old.chunk_ids)
    digest = hashlib.sha256("\n".join(sorted(map(str, chunk_ids))).encode())
    _sql(
        """INSERT INTO indexing_checkpoints(
               run_id,lifecycle_revision,fingerprint,entity_ids,
               expected_membership_sha256,expected_count,complete_count,
               manifest_count,census_counts,status,idempotency_key,
               asset_membership_seal_id,asset_membership_sha256,
               asset_expected_count,asset_expected_chunk_count)
             SELECT %s,%s,d.fingerprint,%s,%s,%s,0,%s,%s::jsonb,'active',%s,%s,%s,1,%s
               FROM index_definitions d JOIN embedding_manifests m
                 ON m.index_definition_id=d.id WHERE m.chunk_id=%s LIMIT 1""",
        status.id,
        status.lifecycle_revision,
        chunk_ids,
        digest.hexdigest(),
        len(chunk_ids),
        len(chunk_ids),
        json.dumps({"claimable": len(chunk_ids)}),
        f"old:{uuid4()}",
        old.id,
        old.membership_sha256,
        len(chunk_ids),
        chunk_ids[0],
    )

    assert _lock(runs, status).id == old.id
    _advance(runs, status.id, "acquiring", "extracting")
    corpus.ingest_batch(
        f"fc_{uuid4().hex}",
        "scrape",
        [_request("later")],
        research_run_external_id=status.external_id,
    )
    new = _lock(runs, _advance(runs, status.id, "indexing"))

    assert _load_run_scope(promotion_config, status.id).seal_id == new.id
    assert _sql(
        "SELECT status,invalidation_reason FROM indexing_checkpoints WHERE run_id=%s",
        status.id,
    ) == [("invalidated", "asset_membership_reopened")]
