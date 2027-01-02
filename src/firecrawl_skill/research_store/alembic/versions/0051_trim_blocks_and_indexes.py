"""Drop redundant B-tree indexes and backfill-trim recoverable document_blocks (#451 Slice 4.1).

- ``blocks_document_idx(document_id)`` is a redundant prefix of
  ``document_blocks_document_id_ordinal_key(document_id, ordinal)``.
- ``chunks_document_idx(document_id)`` is a redundant prefix of
  ``chunks_derivation_key(document_id, ...)``.
- Backfills lossless 240-char preview truncation on existing ``document_blocks``
  rows whose ``[char_start:char_end]`` slice in ``documents.normalized_text``
  matches ``text`` after stripping trailing line endings.
"""

from __future__ import annotations

from alembic import op

revision = "0051_trim_blocks_and_indexes"
down_revision = "0050_drop_normalized_markdown"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DROP INDEX IF EXISTS blocks_document_idx")
    op.execute("DROP INDEX IF EXISTS chunks_document_idx")
    op.execute(
        """
        UPDATE document_blocks AS db
        SET text = left(db.text, 240)
        FROM documents AS d
        WHERE db.document_id = d.id
          AND char_length(db.text) > 240
          AND db.char_start IS NOT NULL
          AND db.char_end IS NOT NULL
          AND db.char_start >= 0
          AND db.char_end >= db.char_start
          AND db.char_end <= char_length(d.normalized_text)
          AND rtrim(
                substr(
                  d.normalized_text,
                  db.char_start + 1,
                  db.char_end - db.char_start
                ),
                E'\\r\\n'
              ) = db.text
        """
    )


def downgrade() -> None:
    raise RuntimeError("Research workflow migrations are forward-only")
