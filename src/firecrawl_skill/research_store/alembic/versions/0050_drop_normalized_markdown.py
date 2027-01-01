"""Drop unused duplicate documents.normalized_markdown column (#441 Slice 4.1).

Across all persisted documents, normalized_markdown was written as an exact
duplicate of normalized_text and had zero readers across the codebase.
"""

from __future__ import annotations

from alembic import op

revision = "0050_drop_normalized_markdown"
down_revision = "0049_drop_unused_tables"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE documents DROP COLUMN IF EXISTS normalized_markdown")


def downgrade() -> None:
    raise RuntimeError("Research workflow migrations are forward-only")
