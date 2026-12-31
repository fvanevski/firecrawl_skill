"""Drop unused zero-row tables (issue #423 slice 4.2).

Removes nine tables that have zero rows in live operation and no supported
callers:
- budget_override_justifications
- model_endpoints
- research_run_lineage
- semantic_cache
- run_performance_telemetry
- endpoint_usage_records
- run_cache_events
- run_embedding_throughput
- run_resource_samples
"""

from __future__ import annotations

from alembic import op

revision = "0049_drop_unused_tables"
down_revision = "0048_semantic_resolution_action"
branch_labels = None
depends_on = None

_UNUSED_TABLES = (
    "budget_override_justifications",
    "endpoint_usage_records",
    "model_endpoints",
    "research_run_lineage",
    "run_cache_events",
    "run_embedding_throughput",
    "run_performance_telemetry",
    "run_resource_samples",
    "semantic_cache",
)


def upgrade() -> None:
    for table in _UNUSED_TABLES:
        op.execute(f"DROP TABLE IF EXISTS {table} CASCADE")


def downgrade() -> None:
    raise RuntimeError("Research workflow migrations are forward-only")
