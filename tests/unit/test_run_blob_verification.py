"""Verification of the stored blobs that a run refers to."""

from __future__ import annotations
import hashlib
from io import BytesIO
from pathlib import Path
from typing import Any, Self
from uuid import UUID, uuid4
import pytest
from firecrawl_skill.research_store.blob import ContentAddressedBlobStore
from firecrawl_skill.research_store.run_service import ResearchRunService
import json
from types import SimpleNamespace
from typing import cast
from firecrawl_skill.research_store import cli as store_cli


RUN_ID = UUID(int=302)


class _Runs:
    def __init__(self, invocations: list[dict[str, Any]] | None = None) -> None:
        self.invocations = invocations or []

    def list_invocations(self, run_id: UUID) -> list[dict[str, Any]]:
        assert run_id == RUN_ID
        return list(self.invocations)


class _SearchResponses:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    def list_search_responses(self, run_id: UUID) -> list[dict[str, Any]]:
        assert run_id == RUN_ID
        return list(self.rows)


class _ExtractionAttempts:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    def count_for_run(self, run_id: UUID) -> int:
        assert run_id == RUN_ID
        return len(self.rows)

    def list_attempts_for_run(
        self,
        run_id: UUID,
        *,
        limit: int,
        offset: int,
    ) -> list[dict[str, Any]]:
        assert run_id == RUN_ID
        return self.rows[offset : offset + limit]


class _Snapshots:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    def list_run_blob_references(
        self,
        run_id: UUID,
        *,
        limit: int,
        offset: int,
    ) -> list[dict[str, Any]]:
        assert run_id == RUN_ID
        return self.rows[offset : offset + limit]


class _ForbiddenChunks:
    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"verifier must not consult chunk hashes: {name}")


class _UnitOfWork:
    def __init__(
        self,
        *,
        searches: list[dict[str, Any]] | None = None,
        attempts: list[dict[str, Any]] | None = None,
        snapshots: list[dict[str, Any]] | None = None,
        invocations: list[dict[str, Any]] | None = None,
    ) -> None:
        self.runs = _Runs(invocations)
        self.search_responses = _SearchResponses(searches or [])
        self.extraction_attempts = _ExtractionAttempts(attempts or [])
        self.snapshots = _Snapshots(snapshots or [])
        self.chunks = _ForbiddenChunks()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


def _service(
    store: Any,
    *,
    searches: list[dict[str, Any]] | None = None,
    attempts: list[dict[str, Any]] | None = None,
    snapshots: list[dict[str, Any]] | None = None,
    invocations: list[dict[str, Any]] | None = None,
) -> ResearchRunService:
    return ResearchRunService(
        lambda: _UnitOfWork(
            searches=searches,
            attempts=attempts,
            snapshots=snapshots,
            invocations=invocations,
        ),
        blob_store=store,
    )


def test_normal_markdown_refs_are_conclusive_and_count_logical_duplicates(
    tmp_path: Path,
) -> None:
    store = ContentAddressedBlobStore(tmp_path)
    search_blob = store.put(BytesIO(b'{"data":[{"url":"https://example.test"}]}'))
    markdown_blob = store.put(BytesIO(b"# retained markdown\n"))

    report = _service(
        store,
        searches=[{"id": uuid4(), "raw_blob_sha256": search_blob.sha256}],
        attempts=[
            {
                "id": uuid4(),
                "raw_blob_sha256": search_blob.sha256,
                "normalized_blob_sha256": markdown_blob.sha256,
            }
        ],
        snapshots=[
            {
                "id": uuid4(),
                "content_sha256": markdown_blob.sha256,
                "raw_blob_uri": f"sha256://{markdown_blob.sha256}",
            }
        ],
    ).verify(RUN_ID)

    assert report["status"] == "passed"
    assert report["total"] == 4
    assert report["unique_blobs"] == 2
    assert report["available"] == 4
    assert report["missing"] == 0
    assert report["hash_mismatch"] == 0
    assert {item["source"] for item in report["artifacts"]} == {
        "search_response",
        "extraction_attempt",
        "asset_snapshot",
    }


def test_missing_and_corrupt_postgres_refs_fail_closed(tmp_path: Path) -> None:
    store = ContentAddressedBlobStore(tmp_path)
    missing = hashlib.sha256(b"missing").hexdigest()
    corrupt = hashlib.sha256(b"expected").hexdigest()
    corrupt_path = store.path_for(corrupt)
    corrupt_path.parent.mkdir(parents=True, exist_ok=True)
    corrupt_path.write_bytes(b"tampered")

    report = _service(
        store,
        searches=[{"id": uuid4(), "raw_blob_sha256": missing}],
        attempts=[
            {
                "id": uuid4(),
                "raw_blob_sha256": corrupt,
                "normalized_blob_sha256": None,
            }
        ],
    ).verify(RUN_ID)

    assert report["status"] == "failed"
    assert report["total"] == 2
    assert report["unique_blobs"] == 2
    assert report["available"] == 0
    assert report["missing"] == 1
    assert report["hash_mismatch"] == 1


def test_attempt_blob_evidence_count_mismatch_fails_closed(tmp_path: Path) -> None:
    class _ChangingAttempts(_ExtractionAttempts):
        def count_for_run(self, run_id: UUID) -> int:
            assert run_id == RUN_ID
            return len(self.rows) + 1

    class _ChangingUnitOfWork(_UnitOfWork):
        def __init__(self) -> None:
            super().__init__()
            self.extraction_attempts = _ChangingAttempts(
                [
                    {
                        "id": uuid4(),
                        "raw_blob_sha256": "a" * 64,
                        "normalized_blob_sha256": None,
                    }
                ]
            )

    service = ResearchRunService(
        _ChangingUnitOfWork,
        blob_store=ContentAddressedBlobStore(tmp_path),
    )

    with pytest.raises(ValueError, match="changed during authoritative read"):
        service.verify(RUN_ID)


def test_chunk_content_hashes_are_not_blob_evidence(tmp_path: Path) -> None:
    report = _service(ContentAddressedBlobStore(tmp_path)).verify(RUN_ID)

    assert report["status"] == "inconclusive"
    assert report["total"] == 0
    assert report["unique_blobs"] == 0


def test_legacy_verify_only_blob_store_contract_is_preserved() -> None:
    good_digest = "a" * 64
    bad_digest = "b" * 64

    class _VerifyOnlyBlobStore:
        def verify(self, digest: str) -> bool:
            return digest == good_digest

    report = _service(
        _VerifyOnlyBlobStore(),
        invocations=[
            {
                "id": "legacy-invocation",
                "output": {
                    "results": [
                        {
                            "snapshot": {
                                "path": f"/blob/{good_digest}",
                                "sha256": good_digest,
                            }
                        },
                        {
                            "artifacts": [
                                {
                                    "path": f"/blob/{bad_digest}",
                                    "sha256": bad_digest,
                                }
                            ]
                        },
                    ]
                },
            }
        ],
    ).verify(RUN_ID)

    assert report["status"] == "failed"
    assert report["total"] == 2
    assert report["available"] == 1
    assert report["missing"] == 0
    assert report["hash_mismatch"] == 1


RUN_ID_verifier_inconclusive = UUID(int=219)


INVOCATION_ID = UUID(int=1)


EXTERNAL_RUN_ID = "fr_issue_219_verifier"


class _Runs_verifier_inconclusive:
    def __init__(self, results: list[dict[str, Any]]) -> None:
        self.results = results

    def list_invocations(self, run_id: UUID) -> list[dict[str, Any]]:
        assert run_id == RUN_ID_verifier_inconclusive
        if not self.results:
            return []
        return [
            {
                "id": INVOCATION_ID,
                "output": {"results": self.results},
            }
        ]


class _UnitOfWork_verifier_inconclusive:
    def __init__(self, results: list[dict[str, Any]]) -> None:
        self.runs = _Runs_verifier_inconclusive(results)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


def _service_verifier_inconclusive(
    store: ContentAddressedBlobStore,
    results: list[dict[str, Any]],
) -> ResearchRunService:
    return ResearchRunService(
        lambda: _UnitOfWork_verifier_inconclusive(results),
        blob_store=store,
    )


def _artifact(store: ContentAddressedBlobStore, digest: str) -> dict[str, str]:
    return {
        "path": str(store.path_for(digest)),
        "sha256": digest,
    }


def _assert_partition(report: dict[str, Any]) -> None:
    assert report["total"] == (
        report["available"] + report["missing"] + report["hash_mismatch"]
    )


def test_zero_eligible_objects_are_inconclusive(tmp_path: Path) -> None:
    report = _service_verifier_inconclusive(
        ContentAddressedBlobStore(tmp_path), []
    ).verify(RUN_ID_verifier_inconclusive)

    assert report["status"] == "inconclusive"
    assert report["total"] == 0
    assert report["available"] == 0
    assert report["missing"] == 0
    assert report["hash_mismatch"] == 0
    assert report["file_based_unverified"] == 0
    _assert_partition(report)


def test_all_valid_objects_pass(tmp_path: Path) -> None:
    store = ContentAddressedBlobStore(tmp_path)
    blob = store.put(BytesIO(b"issue-219 valid payload"))
    report = _service_verifier_inconclusive(
        store,
        [{"snapshot": _artifact(store, blob.sha256)}],
    ).verify(RUN_ID_verifier_inconclusive)

    assert report["status"] == "passed"
    assert report["total"] == 1
    assert report["available"] == 1
    assert report["missing"] == 0
    assert report["hash_mismatch"] == 0
    assert report["artifacts"][0]["state"] == "available"
    _assert_partition(report)


def test_referenced_absent_object_is_missing_and_failed(tmp_path: Path) -> None:
    store = ContentAddressedBlobStore(tmp_path)
    missing_digest = hashlib.sha256(b"issue-219 absent payload").hexdigest()
    assert not store.exists(missing_digest)

    report = _service_verifier_inconclusive(
        store,
        [{"snapshot": _artifact(store, missing_digest)}],
    ).verify(RUN_ID_verifier_inconclusive)

    assert report["status"] == "failed"
    assert report["total"] == 1
    assert report["available"] == 0
    assert report["missing"] == 1
    assert report["hash_mismatch"] == 0
    assert report["artifacts"][0]["state"] == "missing"
    _assert_partition(report)


def test_present_corrupt_object_is_hash_mismatch_and_failed(tmp_path: Path) -> None:
    store = ContentAddressedBlobStore(tmp_path)
    expected_digest = hashlib.sha256(b"issue-219 expected payload").hexdigest()
    target = store.path_for(expected_digest)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"issue-219 tampered payload")
    assert store.exists(expected_digest)
    assert not store.verify(expected_digest)

    report = _service_verifier_inconclusive(
        store,
        [{"snapshot": _artifact(store, expected_digest)}],
    ).verify(RUN_ID_verifier_inconclusive)

    assert report["status"] == "failed"
    assert report["total"] == 1
    assert report["available"] == 0
    assert report["missing"] == 0
    assert report["hash_mismatch"] == 1
    assert report["artifacts"][0]["state"] == "hash_mismatch"
    _assert_partition(report)


def test_mixed_objects_preserve_disjoint_totals(tmp_path: Path) -> None:
    store = ContentAddressedBlobStore(tmp_path)
    valid = store.put(BytesIO(b"issue-219 mixed valid"))
    missing_digest = hashlib.sha256(b"issue-219 mixed missing").hexdigest()
    corrupt_digest = hashlib.sha256(b"issue-219 mixed expected").hexdigest()
    corrupt_path = store.path_for(corrupt_digest)
    corrupt_path.parent.mkdir(parents=True, exist_ok=True)
    corrupt_path.write_bytes(b"issue-219 mixed corrupt")

    report = _service_verifier_inconclusive(
        store,
        [
            {"snapshot": _artifact(store, valid.sha256)},
            {
                "artifacts": [
                    _artifact(store, missing_digest),
                    _artifact(store, corrupt_digest),
                ]
            },
        ],
    ).verify(RUN_ID_verifier_inconclusive)

    assert report["status"] == "failed"
    assert report["total"] == 3
    assert report["available"] == 1
    assert report["missing"] == 1
    assert report["hash_mismatch"] == 1
    assert [artifact["state"] for artifact in report["artifacts"]] == [
        "available",
        "missing",
        "hash_mismatch",
    ]
    _assert_partition(report)


def test_file_only_reference_does_not_create_integrity_proof(tmp_path: Path) -> None:
    store = ContentAddressedBlobStore(tmp_path)
    report = _service_verifier_inconclusive(
        store,
        [{"snapshot": {"path": "/legacy/snapshot.json"}}],
    ).verify(RUN_ID_verifier_inconclusive)

    assert report["status"] == "inconclusive"
    assert report["total"] == 0
    assert report["file_based_unverified"] == 1
    assert report["artifacts"][0]["state"] == "file_based_unverified"
    _assert_partition(report)


class _CliRunService:
    def __init__(self, report: dict[str, Any]) -> None:
        self.report = report

    def status(self, *, external_id: str) -> SimpleNamespace:
        assert external_id == EXTERNAL_RUN_ID
        return SimpleNamespace(id=RUN_ID_verifier_inconclusive)

    def verify(self, run_id: UUID) -> dict[str, Any]:
        assert run_id == RUN_ID_verifier_inconclusive
        return dict(self.report)


def test_cli_exit_codes_are_stable_and_json_status_is_authoritative(
    monkeypatch,
    capsys,
) -> None:
    def run(report_status: str, *extra: str) -> tuple[int, dict[str, Any]]:
        report = {
            "target": str(RUN_ID_verifier_inconclusive),
            "verified_at": "2026-08-08T00:00:00+00:00",
            "status": report_status,
            "total": 0 if report_status == "inconclusive" else 1,
            "available": 1 if report_status == "passed" else 0,
            "missing": 1 if report_status == "failed" else 0,
            "hash_mismatch": 0,
            "file_based_unverified": 0,
            "artifacts": [],
        }
        monkeypatch.setattr(
            store_cli,
            "build_run_service",
            lambda _config: _CliRunService(report),
        )
        return_code = store_cli.main(["run-verify", EXTERNAL_RUN_ID, *extra])
        payload = json.loads(capsys.readouterr().out)
        return cast(int, return_code), cast(dict[str, Any], payload)

    return_code, payload = run("inconclusive")
    assert return_code == 1
    assert payload["status"] == "inconclusive"

    return_code, payload = run("inconclusive", "--allow-empty")
    assert return_code == 0
    assert payload["status"] == "inconclusive"

    return_code, payload = run("passed")
    assert return_code == 0
    assert payload["status"] == "passed"

    return_code, payload = run("failed")
    assert return_code == 0
    assert payload["status"] == "failed"
