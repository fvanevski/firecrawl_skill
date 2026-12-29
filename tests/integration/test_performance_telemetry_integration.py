"""PostgreSQL integration tests for run-scoped performance telemetry.

Set RESEARCH_STORE_TEST_DATABASE_URL to a disposable PostgreSQL database whose
name contains a standalone ``test`` segment, and set
RESEARCH_STORE_TEST_ALLOW_RESET to that exact database name.

These tests exercise the full telemetry lifecycle:
- Migration 0036 creates the telemetry tables
- Endpoint usage is recorded from semantic calls
- Cache events are recorded
- Resource samples are collected
- build_summary aggregates all telemetry
- Strict mode rejects empty/missing telemetry
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from firecrawl_skill.research_store.postgres import connect, migrate
from firecrawl_skill.research_store.telemetry_service import PerformanceTelemetryService

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS))

ROOT = SCRIPTS.parent
FIXTURES = ROOT / "tests" / "fixtures" / "research_domain"

TEST_DSN = os.environ.get("RESEARCH_STORE_TEST_DATABASE_URL") or ""
pytestmark = pytest.mark.skipif(
    not TEST_DSN, reason="requires explicit disposable PostgreSQL test DSN"
)


def _now_iso():
    """Return current UTC time as an ISO-8601 string compatible with timestamptz."""
    return datetime.now(timezone.utc).isoformat()


@pytest.fixture(scope="session")
def telemetry_database():
    """Prove migration 0036 creates telemetry tables."""
    from firecrawl_skill.research_store.postgres import (
        require_disposable_database_reset,
    )

    require_disposable_database_reset(
        TEST_DSN, os.environ.get("RESEARCH_STORE_TEST_ALLOW_RESET", "")
    )
    with connect(TEST_DSN) as connection, connection.cursor() as cursor:
        cursor.execute("DROP SCHEMA public CASCADE")
        cursor.execute("CREATE SCHEMA public")
    migration_count = migrate(TEST_DSN)
    assert migration_count >= 36, (
        f"Expected at least migration 36, got {migration_count}"
    )
    # Verify telemetry tables exist.
    with connect(TEST_DSN) as connection, connection.cursor() as cursor:
        cursor.execute(
            "SELECT to_regclass('run_performance_telemetry'), "
            "to_regclass('run_cache_events'), "
            "to_regclass('run_embedding_throughput'), "
            "to_regclass('run_resource_samples'), "
            "to_regclass('endpoint_usage_records')"
        )
        row = cursor.fetchone()
        assert row is not None
        assert row[0] is not None, "run_performance_telemetry table missing"
        assert row[1] is not None, "run_cache_events table missing"
        assert row[2] is not None, "run_embedding_throughput table missing"
        assert row[3] is not None, "run_resource_samples table missing"
        assert row[4] is not None, "endpoint_usage_records table missing"


@pytest.fixture
def telemetry_connection(telemetry_database):
    """Return a fresh connection for each test."""
    conn = connect(TEST_DSN)
    yield conn
    conn.close()


def _old_cache_event(connection, *, run_id, stage, event_type, key_hash, hit):
    """Add a row as older versions wrote it, when there still was a cache."""
    connection.execute(
        "INSERT INTO run_cache_events(run_id,stage,event_type,key_hash,"
        "model_fingerprint,hit,created_at) VALUES(%s,%s,%s,%s,'',%s,0)",
        (run_id, stage, event_type, key_hash, hit),
    )


class TestTelemetryLifecycle:
    """Full telemetry lifecycle: record → aggregate → read."""

    def test_endpoint_usage_and_summary(self, telemetry_connection):
        """Record endpoint usage, build summary, read it back."""
        from uuid import uuid4 as gen_uuid

        run_id = gen_uuid()

        # Create a research run row (required for FK).
        with telemetry_connection.cursor() as cur:
            cur.execute(
                """INSERT INTO research_runs (id, objective, state, execution_mode, external_run_id)
                   VALUES (%s, %s, %s, %s, %s)""",
                (
                    str(run_id),
                    "Test objective",
                    "created",
                    "agent_led",
                    f"test_{gen_uuid().hex[:8]}",
                ),
            )
        telemetry_connection.commit()

        # Record endpoint usage.
        svc = PerformanceTelemetryService(telemetry_connection)
        from firecrawl_skill.research_store.telemetry_service import EndpointUsageRecord

        call_id = gen_uuid()
        record = EndpointUsageRecord(
            run_id=str(run_id),
            call_id=str(call_id),
            endpoint_type="generative",
            provider="openai-compatible",
            model="llama-3.1-8b",
            model_revision="v1",
            prompt_tokens=100,
            completion_tokens=50,
            total_tokens=150,
            source="endpoint",
        )
        svc.record_endpoint_usage(record)

        # Record cache event.
        _old_cache_event(
            telemetry_connection,
            run_id=run_id,
            stage="draft",
            event_type="lookup",
            key_hash="abc123",
            hit=True,
        )

        # Record resource sample.
        from firecrawl_skill.research_domain.models import ResourceSample

        sample = ResourceSample(
            run_id=str(run_id),
            device_type="cpu",
            device_index=0,
            sample_type="cpu_percent",
            value=45.0,
            sample_at="2026-07-28T12:00:00+00:00",
            collector="psutil",
            sample_number=0,
            status="measured",
        )
        svc.record_resource_sample(sample)

        # Build summary.
        summary = svc.build_summary(run_id)
        assert summary.total_tokens == 150
        assert summary.token_source == "endpoint"
        assert summary.semantic_calls == 0  # No semantic_calls row
        assert summary.cache_lookups == 1
        assert summary.cache_hits == 1
        assert summary.cache_misses == 0
        assert summary.cpu_samples == 1
        assert summary.cpu_mean_percent == 45.0
        assert summary.strict_pass is False  # No embedding telemetry

    def test_cache_stats_query(self, telemetry_connection):
        """Cache stats correctly count lookups, hits, and misses."""
        run_id = uuid4()

        # Create a research run row.
        with telemetry_connection.cursor() as cur:
            cur.execute(
                """INSERT INTO research_runs (id, objective, state, execution_mode, external_run_id)
                   VALUES (%s, %s, %s, %s, %s)""",
                (
                    str(run_id),
                    "Test objective",
                    "created",
                    "agent_led",
                    f"test_{uuid4().hex[:8]}",
                ),
            )
        telemetry_connection.commit()

        svc = PerformanceTelemetryService(telemetry_connection)

        # Record 7 hits + 3 misses.
        for i in range(10):
            _old_cache_event(
                telemetry_connection,
                run_id=run_id,
                stage="draft",
                event_type="lookup",
                key_hash=f"hash_{i}",
                hit=(i < 7),
            )

        stats = svc.get_cache_stats(run_id)
        assert stats["lookups"] == 10
        assert stats["hits"] == 7
        assert stats["misses"] == 3

        _old_cache_event(
            telemetry_connection,
            run_id=run_id,
            stage="outline",
            event_type="lookup",
            key_hash="outline_hash",
            hit=True,
        )
        assert svc.get_cache_stats(run_id, stages=("outline",))["lookups"] == 1
        assert svc.get_cache_stats(run_id, stages=("draft", "outline"))["lookups"] == 11


# ---------------------------------------------------------------------------
# Telemetry completeness checks — issue #170 (item C)
# ---------------------------------------------------------------------------
