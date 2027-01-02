"""Connection-bound PostgreSQL corpus query persistence for issue #259.

The repository receives the exact connection owned by ``PostgresUnitOfWork``.
It never opens, commits, rolls back, closes, or creates savepoints on that
connection.  These query methods were the residual corpus/index-read methods
left on the legacy UoW after issues #255-#258.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from typing import Any

from .passage_ranking import distinct_words, score_passages, word_weight

# Only the first words of a very long question are searched for.
MAX_QUESTION_WORDS = 64
# PostgreSQL hands over this many passages to be ranked in full.
RANKED_PASSAGES = 200
# Minimum length for prefix matching (`'word':*`) on the 'simple' GIN index.
_MIN_PREFIX_WORD_LEN = 5

_RAW_STOP_WORDS = (
    "a",
    "an",
    "and",
    "are",
    "as",
    "at",
    "be",
    "by",
    "did",
    "do",
    "does",
    "for",
    "from",
    "has",
    "have",
    "how",
    "in",
    "is",
    "it",
    "its",
    "of",
    "on",
    "or",
    "that",
    "the",
    "their",
    "there",
    "these",
    "they",
    "this",
    "to",
    "was",
    "were",
    "what",
    "when",
    "where",
    "which",
    "who",
    "why",
    "will",
    "with",
)
# Fold stop words through distinct_words() so plural-folded forms like
# "does" -> "doe" and "this" -> "thi" are filtered consistently.
_STOP_WORDS = frozenset(term for raw in _RAW_STOP_WORDS for term in distinct_words(raw))


_JOINED = re.compile(r"\w+(?:[./]\w+)+")


def _word_queries(question: str, words: Sequence[str]) -> dict[str, str]:
    """Match each word, simple plural/singular forms, prefix, and dotted tokens.

    PostgreSQL keeps ``node.js`` and ``3.15.3`` as one word each. A question's
    ``3.15`` also has to find ``3.15.3``, and ``policies`` (folded to
    ``policie``) also has to find ``policy``.
    """
    joined = _JOINED.findall(question.lower())
    result: dict[str, str] = {}
    for word in words:
        forms = [f"'{word}'"]
        if len(word) > 2:
            forms.append(f"'{word}s'")
        if word.endswith("ie") and len(word) > 3:
            forms.append(f"'{word[:-2]}y'")
        if word.endswith("y") and len(word) > 2:
            forms.append(f"'{word[:-1]}ies'")
        if len(word) >= _MIN_PREFIX_WORD_LEN:
            forms.append(f"'{word}':*")
        for whole in dict.fromkeys(joined):
            if word in distinct_words(whole):
                forms.append(f"'{whole}':*")
        result[word] = " | ".join(dict.fromkeys(forms))
    return result


def _matched_doc_terms(query_word: str, doc_terms: set[str]) -> set[str]:
    """Return the passage terms matching ``query_word`` (exact, -ies/-y, or prefix)."""
    hits: set[str] = set()
    if query_word in doc_terms:
        hits.add(query_word)
    if query_word.endswith("ie") and len(query_word) > 3:
        singular = f"{query_word[:-2]}y"
        if singular in doc_terms:
            hits.add(singular)
    if query_word.endswith("y") and len(query_word) > 2:
        plural_stem = f"{query_word[:-1]}ie"
        if plural_stem in doc_terms:
            hits.add(plural_stem)
    if len(query_word) >= _MIN_PREFIX_WORD_LEN:
        for term in doc_terms:
            if term.startswith(query_word):
                hits.add(term)
    return hits


class PostgresCorpusQueryRepository:
    """Canonical corpus inspection, retrieval, and index-read persistence."""

    def __init__(
        self,
        connection: Any,
        *,
        parser_version: str,
        normalization_version: str,
        chunker_version: str,
    ) -> None:
        self.__connection = connection
        self.__parser_version = parser_version
        self.__normalization_version = normalization_version
        self.__chunker_version = chunker_version

    def corpus_overview(self):
        with self.__connection.cursor() as cur:
            cur.execute(
                """SELECT (SELECT count(*) FROM sources),
                (SELECT count(*) FROM asset_snapshots),
                (SELECT count(*) FROM documents), (SELECT count(*) FROM chunks),
                (SELECT min(retrieved_at) FROM asset_snapshots),
                (SELECT max(retrieved_at) FROM asset_snapshots)"""
            )
            row = cur.fetchone()
            cur.execute(
                "SELECT registered_domain,count(*) FROM sources "
                "GROUP BY registered_domain ORDER BY count(*) DESC LIMIT 50"
            )
            overview = {
                "sources": row[0],
                "snapshots": row[1],
                "documents": row[2],
                "chunks": row[3],
                "retrieved_range": [row[4], row[5]],
                "domains": dict(cur.fetchall()),
            }
            cur.execute("SELECT source_type,count(*) FROM sources GROUP BY source_type")
            overview["source_types"] = dict(cur.fetchall())
            cur.execute(
                "SELECT qdrant_collection,model_name,model_revision,dimension,count(*) "
                "FROM embedding_manifests GROUP BY 1,2,3,4"
            )
            overview["indexes"] = [
                {
                    "collection": r[0],
                    "model": r[1],
                    "revision": r[2],
                    "dimension": r[3],
                    "chunks": r[4],
                }
                for r in cur.fetchall()
            ]
            cur.execute("SELECT state,count(*) FROM research_runs GROUP BY state")
            overview["research_runs"] = dict(cur.fetchall())
            return overview

    def search_lexical(self, query: str, limit: int, filters: dict):
        """Return the passages that best match a question, best first.

        Runs a single GIN-indexed PostgreSQL query over the question's content
        words (no N+1 per-word DF subqueries) and ranks the top candidates with
        present-term BM25 so unseen query words cannot suppress real matches.
        """
        words = distinct_words(query)[:MAX_QUESTION_WORDS]
        if not words:
            return []
        content_words = [word for word in words if word not in _STOP_WORDS] or words
        matching = _word_queries(query, content_words)
        or_query = " | ".join(f"({term_query})" for term_query in matching.values())
        domain = filters.get("domain")
        source_type = filters.get("source_type")
        date_from = filters.get("date_from")
        date_to = filters.get("date_to")
        retrieved_since = filters.get("retrieved_since")
        with self.__connection.cursor() as cur:
            cur.execute(
                """WITH q AS (SELECT to_tsquery('simple',%s) AS tsq)
                SELECT c.id,d.title,s.registered_domain,d.published_at,
                c.metadata->'heading_path',c.text,
                ts_rank_cd(c.search_vector,q.tsq) AS fts_rank,
                a.id,s.id,s.canonical_url,a.retrieved_at
                FROM chunks c CROSS JOIN q
                JOIN documents d ON d.id=c.document_id
                JOIN asset_snapshots a ON a.id=d.snapshot_id
                JOIN sources s ON s.id=a.source_id
                WHERE c.search_vector @@ q.tsq
                AND d.parser_version=%s AND d.normalization_version=%s
                AND c.chunker_version=%s
                AND (%s::text IS NULL OR s.registered_domain=%s::text)
                AND (%s::text IS NULL OR s.source_type=%s::text)
                AND (%s::timestamptz IS NULL OR d.published_at >= %s::timestamptz)
                AND (%s::timestamptz IS NULL OR d.published_at <= %s::timestamptz)
                AND (%s::timestamptz IS NULL OR a.retrieved_at >= %s::timestamptz
                     -- An unchanged page keeps its first record when it is read again.
                     OR EXISTS (SELECT 1 FROM research_run_assets again
                        WHERE again.snapshot_id=a.id AND again.role='acquired'
                        AND NULLIF(again.metadata->'temporal_provenance'
                            ->>'retrieved_at','')::timestamptz >= %s::timestamptz))
                ORDER BY fts_rank DESC,c.id LIMIT %s""",
                (
                    or_query,
                    self.__parser_version,
                    self.__normalization_version,
                    self.__chunker_version,
                    domain,
                    domain,
                    source_type,
                    source_type,
                    date_from,
                    date_from,
                    date_to,
                    date_to,
                    retrieved_since,
                    retrieved_since,
                    retrieved_since,
                    max(limit, RANKED_PASSAGES),
                ),
            )
            keys = (
                "candidate_id",
                "title",
                "domain",
                "date",
                "heading_path",
                "excerpt",
                "lexical_score",
                "snapshot_id",
                "source_id",
                "url",
                "retrieved_at",
            )
            rows = [dict(zip(keys, row)) for row in cur.fetchall()]
        if not rows:
            return []

        doc_term_sets = [set(distinct_words(row["excerpt"])) for row in rows]
        matched_counts: list[int] = []
        matched_terms_per_row: list[set[str]] = []
        for doc_terms in doc_term_sets:
            row_hits: set[str] = set()
            word_hits = 0
            for word in content_words:
                hits = _matched_doc_terms(word, doc_terms)
                if hits:
                    word_hits += 1
                    row_hits.update(hits)
            matched_counts.append(word_hits)
            matched_terms_per_row.append(row_hits)

        max_matched = max(matched_counts, default=0)
        if max_matched >= 2:
            kept_indices = [
                idx for idx, count in enumerate(matched_counts) if count >= 2
            ]
        else:
            kept_indices = list(range(len(rows)))

        kept_rows = [rows[idx] for idx in kept_indices]
        doc_freq = Counter(term for idx in kept_indices for term in doc_term_sets[idx])
        present_terms = {
            term for idx in kept_indices for term in matched_terms_per_row[idx]
        }
        n_docs = max(len(kept_rows) + 1, 2)
        weights = {
            term: word_weight(n_docs, doc_freq[term])
            for term in present_terms
            if doc_freq[term] > 0
        }
        scores = score_passages(weights, [row["excerpt"] for row in kept_rows])
        for row, score in zip(kept_rows, scores):
            fts_rank = float(row["lexical_score"] or 0.0)
            row["lexical_score"] = score if score > 0 else fts_rank
            row["excerpt"] = row["excerpt"][:400]
        return sorted(
            kept_rows, key=lambda row: (-row["lexical_score"], str(row["candidate_id"]))
        )[:limit]

    def inspect_asset(self, candidate_id):
        with self.__connection.cursor() as cur:
            cur.execute(
                """SELECT c.id,c.document_id,d.snapshot_id,a.source_id,
                s.canonical_url,a.retrieved_at,d.title,c.ordinal,
                c.metadata->'heading_path',c.token_count,a.content_sha256,
                a.parent_snapshot_id
                FROM chunks c JOIN documents d ON d.id=c.document_id
                JOIN asset_snapshots a ON a.id=d.snapshot_id
                JOIN sources s ON s.id=a.source_id WHERE c.id=%s""",
                (candidate_id,),
            )
            row = cur.fetchone()
            if not row:
                raise KeyError(str(candidate_id))
            keys = (
                "candidate_id",
                "document_id",
                "snapshot_id",
                "source_id",
                "url",
                "retrieved_at",
                "title",
                "ordinal",
                "heading_path",
                "token_count",
                "content_sha256",
                "parent_snapshot_id",
            )
            result = dict(zip(keys, row))
            cur.execute(
                "SELECT ordinal,block_type,heading_path,left(text,160) "
                "FROM document_blocks WHERE document_id=%s ORDER BY ordinal",
                (row[1],),
            )
            result["outline"] = [
                {
                    "ordinal": r[0],
                    "type": r[1],
                    "heading_path": r[2],
                    "preview": r[3],
                }
                for r in cur.fetchall()
            ]
            cur.execute(
                "SELECT id,retrieved_at,content_sha256,parent_snapshot_id "
                "FROM asset_snapshots WHERE source_id=%s ORDER BY retrieved_at",
                (row[3],),
            )
            result["version_history"] = [
                {
                    "snapshot_id": r[0],
                    "retrieved_at": r[1],
                    "content_sha256": r[2],
                    "parent_snapshot_id": r[3],
                }
                for r in cur.fetchall()
            ]
            cur.execute(
                "SELECT id,ordinal,metadata->'heading_path' FROM chunks "
                "WHERE document_id=%s AND ordinal BETWEEN %s AND %s ORDER BY ordinal",
                (row[1], max(0, row[7] - 1), row[7] + 1),
            )
            result["neighboring_candidates"] = [
                {"candidate_id": r[0], "ordinal": r[1], "heading_path": r[2]}
                for r in cur.fetchall()
            ]
            return result

    def fetch_passages(
        self, candidate_ids, max_tokens, max_passages, include_neighbors
    ):
        if not candidate_ids or max_tokens <= 0 or max_passages <= 0:
            return []
        with self.__connection.cursor() as cur:
            cur.execute(
                """SELECT c.id,c.document_id,c.ordinal,c.text,c.token_count,
                c.metadata->'heading_path',d.snapshot_id,a.source_id,
                s.canonical_url,a.retrieved_at
                FROM chunks c JOIN documents d ON d.id=c.document_id
                JOIN asset_snapshots a ON a.id=d.snapshot_id
                JOIN sources s ON s.id=a.source_id
                WHERE c.id=ANY(%s) ORDER BY array_position(%s::uuid[],c.id)""",
                (candidate_ids, candidate_ids),
            )
            passages, used = [], 0
            keys = (
                "chunk_id",
                "document_id",
                "ordinal",
                "text",
                "token_count",
                "heading_path",
                "snapshot_id",
                "source_id",
                "url",
                "retrieved_at",
            )
            for row in cur.fetchall():
                if len(passages) >= max_passages or used + row[4] > max_tokens:
                    break
                passages.append(dict(zip(keys, row)))
                used += row[4]
            return passages

    def fetch_run_passages(self, run_id, chunk_ids, max_tokens, max_passages):
        """Fetch only chunks linked to the exact research run with temporal provenance."""
        if not chunk_ids or max_tokens <= 0 or max_passages <= 0:
            return []
        with self.__connection.cursor() as cur:
            cur.execute(
                """SELECT c.id,c.document_id,c.ordinal,c.text,c.token_count,
                c.metadata->'heading_path',d.snapshot_id,a.source_id,
                s.canonical_url,
                CASE WHEN rra.metadata ? 'temporal_provenance'
                     THEN NULLIF(
                       rra.metadata->'temporal_provenance'->>'retrieved_at',''
                     )::timestamptz
                     ELSE a.retrieved_at END,
                CASE WHEN rra.metadata ? 'temporal_provenance'
                     THEN NULLIF(
                       rra.metadata->'temporal_provenance'->>'published_at',''
                     )::timestamptz
                     ELSE d.published_at END,
                CASE WHEN rra.metadata ? 'temporal_provenance'
                     THEN NULLIF(
                       rra.metadata->'temporal_provenance'->>'updated_at',''
                     )
                     ELSE a.last_modified END,
                CASE WHEN rra.metadata ? 'temporal_provenance'
                     THEN rra.metadata->'temporal_provenance'
                     ELSE d.metadata->'temporal_provenance' END
                FROM chunks c
                JOIN documents d ON d.id=c.document_id
                JOIN asset_snapshots a ON a.id=d.snapshot_id
                JOIN sources s ON s.id=a.source_id
                JOIN LATERAL (
                  SELECT candidate.metadata
                  FROM research_run_assets candidate
                  WHERE candidate.snapshot_id=d.snapshot_id
                    AND candidate.run_id=%s
                  ORDER BY CASE candidate.role
                             WHEN 'acquired' THEN 0
                             WHEN 'retained' THEN 1
                             ELSE 2
                           END,
                           candidate.role,
                           candidate.created_at
                  LIMIT 1
                ) rra ON TRUE
                WHERE c.id=ANY(%s)
                ORDER BY array_position(%s::uuid[],c.id)""",
                (run_id, chunk_ids, chunk_ids),
            )
            passages, used = [], 0
            keys = (
                "chunk_id",
                "document_id",
                "ordinal",
                "text",
                "token_count",
                "heading_path",
                "snapshot_id",
                "source_id",
                "url",
                "retrieved_at",
                "published_at",
                "last_modified",
                "temporal_provenance",
            )
            for row in cur.fetchall():
                if len(passages) >= max_passages or used + row[4] > max_tokens:
                    break
                passages.append(dict(zip(keys, row)))
                used += row[4]
            return passages

    def expand_relationships(self, candidate_ids, hops, max_results):
        with self.__connection.cursor() as cur:
            cur.execute(
                """WITH RECURSIVE walk AS (
                SELECT r.*,1 depth FROM relations r WHERE r.subject_id=ANY(%s)
                UNION ALL SELECT r.*,w.depth+1 FROM relations r
                JOIN walk w ON r.subject_id=w.object_id WHERE w.depth < %s)
                SELECT id,subject_type,subject_id,predicate,object_type,object_id,
                object_literal,relation_class,source_snapshot_id,source_block_id,
                supporting_span,confidence,depth FROM walk LIMIT %s""",
                (candidate_ids, hops, max_results),
            )
            keys = (
                "id",
                "subject_type",
                "subject_id",
                "predicate",
                "object_type",
                "object_id",
                "object_literal",
                "relation_class",
                "source_snapshot_id",
                "source_block_id",
                "supporting_span",
                "confidence",
                "depth",
            )
            return [dict(zip(keys, row)) for row in cur.fetchall()]

    def chunks_for_index(self, chunk_ids=None, manifest_id=None):
        with self.__connection.cursor() as cur:
            cur.execute(
                """SELECT c.id chunk_id,c.text,c.document_id,d.snapshot_id,
                a.source_id,s.registered_domain,s.source_type,s.canonical_url,
                d.title,c.metadata->'heading_path' heading_path,a.retrieved_at,
                d.published_at,d.language,c.content_sha256,s.default_authority_class,
                d.parser_version,d.normalization_version,c.chunker_version
                FROM chunks c JOIN documents d ON d.id=c.document_id
                JOIN asset_snapshots a ON a.id=d.snapshot_id
                JOIN sources s ON s.id=a.source_id
                WHERE (%s::uuid[] IS NULL OR c.id=ANY(%s))
                  AND (%s::uuid IS NULL OR EXISTS(
                    SELECT 1 FROM embedding_manifests em
                    WHERE em.chunk_id=c.id AND em.id=%s::uuid))""",
                (chunk_ids, chunk_ids, manifest_id, manifest_id),
            )
            keys = (
                "chunk_id",
                "text",
                "document_id",
                "snapshot_id",
                "source_id",
                "domain",
                "source_type",
                "url",
                "title",
                "heading_path",
                "retrieved_at",
                "published_at",
                "language",
                "content_sha256",
                "authority_class",
                "parser_version",
                "normalization_version",
                "chunker_version",
            )
            return [dict(zip(keys, row)) for row in cur.fetchall()]
