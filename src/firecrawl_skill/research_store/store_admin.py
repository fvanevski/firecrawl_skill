from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any
from uuid import uuid4


from .blob import ContentAddressedBlobStore
from .domain import IngestRequest
from .store_runtime import database


def schema_state(config) -> dict[str, Any]:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    ini = Path(__file__).parents[3] / "alembic.ini"
    head = ScriptDirectory.from_config(Config(str(ini))).get_current_head()
    with database(config) as conn, conn.cursor() as cur:
        cur.execute("SELECT version_num FROM alembic_version")
        row = cur.fetchone()
        current = row[0] if row else None
    return {"current": current, "head": head, "at_head": current == head}


def migrate(config) -> dict[str, Any]:
    config.require_database()
    try:
        from alembic import command
        from alembic.config import Config
    except ImportError as exc:
        raise RuntimeError(
            "migrations require dependencies from requirements-research-store.txt"
        ) from exc
    ini = Path(__file__).parents[3] / "alembic.ini"
    command.upgrade(Config(str(ini)), "head")
    return schema_state(config)


def status(config) -> tuple[dict[str, Any], int]:
    schema = schema_state(config)
    with database(config) as conn, conn.cursor() as cur:
        cur.execute("SELECT status,count(*) FROM index_jobs GROUP BY status")
        jobs = dict(cur.fetchall())
        if schema["at_head"]:
            cur.execute("SELECT status,count(*) FROM ingestion_batches GROUP BY status")
            batches = dict(cur.fetchall())
        else:
            batches = {"available": False, "reason": "migration required"}
    return {"schema": schema, "index_jobs": jobs, "batches": batches}, (
        0 if schema["at_head"] else 1
    )


def ingest_ready(config) -> dict[str, Any]:
    schema = schema_state(config)
    if not schema["at_head"]:
        raise SystemExit(
            f"research store migration required: {schema['current']} != {schema['head']}"
        )
    if not config.blob_root.is_dir():
        raise SystemExit(f"blob root is not writable: {config.blob_root}")
    with database(config) as conn, conn.cursor() as cur:
        required_privileges = {
            "sources": ("SELECT", "INSERT", "UPDATE"),
            "asset_snapshots": ("SELECT", "INSERT"),
            "documents": ("SELECT", "INSERT"),
            "document_blocks": ("SELECT", "INSERT"),
            "chunks": ("SELECT", "INSERT"),
            "embedding_manifests": ("SELECT", "INSERT", "UPDATE"),
            "index_definitions": ("SELECT", "INSERT", "UPDATE"),
            "index_jobs": ("SELECT", "INSERT", "UPDATE"),
            "ingestion_batches": ("SELECT", "INSERT", "UPDATE"),
            "ingestion_batch_assets": ("SELECT", "INSERT", "UPDATE", "DELETE"),
            "research_runs": ("SELECT", "INSERT", "UPDATE"),
            "research_run_assets": ("SELECT", "INSERT", "UPDATE"),
            "retrieval_events": ("SELECT", "INSERT"),
        }
        missing = []
        for table, privileges in required_privileges.items():
            for privilege in privileges:
                cur.execute(
                    "SELECT has_table_privilege(current_user,%s,%s)",
                    (f"public.{table}", privilege),
                )
                priv_row = cur.fetchone()
                if not priv_row or not priv_row[0]:
                    missing.append(f"{table}:{privilege}")
        if missing:
            raise SystemExit(
                "database role lacks corpus privileges: " + ", ".join(missing)
            )
        probe_url = f"https://ingest-ready.invalid/{uuid4()}"
        cur.execute(
            """INSERT INTO sources(canonical_url,metadata)
            VALUES(%s,%s) ON CONFLICT(canonical_url) DO UPDATE
            SET metadata=sources.metadata || excluded.metadata""",
            (probe_url, json.dumps({"ingest_ready_probe": True})),
        )
        conn.rollback()

    probe_path = renamed_path = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=config.blob_root,
            prefix=".firecrawl-ingest-ready-",
            delete=False,
        ) as probe:
            probe.write(b"research-store-ingest-ready")
            probe.flush()
            os.fsync(probe.fileno())
            probe_path = Path(probe.name)
        renamed_path = probe_path.with_suffix(".verified")
        os.replace(probe_path, renamed_path)
        probe_path = None
    except OSError as exc:
        raise SystemExit(f"blob root write probe failed: {exc}") from exc
    finally:
        for path in (probe_path, renamed_path):
            if path is not None:
                path.unlink(missing_ok=True)
    return {"ready": True, "schema": schema, "blob_root": config.blob_root}


def parser_info(config) -> dict[str, Any]:
    from .parsing import get_registry

    registry = get_registry()
    return {
        "parser_registry_version": config.parser_registry_version,
        "parser_version": config.parser_version,
        "normalization_version": config.normalization_version,
        "chunker_version": config.chunker_version,
        "registered_parsers": registry.list_registered(),
    }


def ingest_result(config, args, build_service):
    path = Path(args.file)
    return (
        build_service(config)
        .ingest(
            IngestRequest(
                requested_url=args.url,
                content=path.read_bytes(),
                mime_type="application/json"
                if path.suffix == ".json"
                else "text/markdown",
                title=args.title,
                metadata=json.loads(args.metadata_json),
            )
        )
        .__dict__
    )


def blob_health(config, *, database_fn=database) -> dict[str, Any]:
    """Check every stored file that a record refers to, and list the others.

    A file is saved just before its record, so a run that is working, or was killed
    at that moment, can have one that is not referred to yet.
    """
    store = ContentAddressedBlobStore(config.blob_root)
    disk_hashes = {
        path.name
        for path in config.blob_root.rglob("*")
        if path.is_file()
        and len(path.name) == 64
        and all(character in "0123456789abcdef" for character in path.name)
    }
    with database_fn(config) as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT 'asset_snapshots',id,content_sha256 FROM asset_snapshots
            UNION ALL SELECT 'search_responses',id,raw_blob_sha256
            FROM search_responses
            UNION ALL SELECT 'extraction_attempts',id,raw_blob_sha256
            FROM extraction_attempts WHERE raw_blob_sha256 IS NOT NULL
            UNION ALL SELECT 'extraction_attempts',id,normalized_blob_sha256
            FROM extraction_attempts WHERE normalized_blob_sha256 IS NOT NULL"""
        )
        references = {
            digest: (table, row_id) for table, row_id, digest in cur.fetchall()
        }
    missing = [
        {"table": table, "id": row_id, "sha256": digest}
        for digest, (table, row_id) in references.items()
        if not store.verify(digest)
    ]
    unreferenced = sorted(disk_hashes - references.keys())
    return {
        "integrity": "pass" if not missing else "failure",
        "referenced": len(references),
        "missing_or_corrupt": missing,
        "unreferenced_inventory": unreferenced,
        "orphan_count": len(unreferenced),
    }
