"""Preparing content for ingestion."""

from __future__ import annotations


from firecrawl_skill.research_store import corpus_service
from firecrawl_skill.research_store.domain import IngestRequest


def test_prepared_ingest_preserves_parser_and_chunker_provenance_contract() -> None:
    request = IngestRequest(
        requested_url="https://example.test/",
        final_url="https://example.test/",
        content=b"body",
        normalized_content=b"body",
        mime_type="text/plain",
    )
    blob = object()
    blocks = (object(),)
    chunks = (object(),)
    prepared = corpus_service.PreparedIngest(
        request=request,
        canonical_url="https://example.test/",
        blob=blob,
        normalized_text="body",
        blocks=blocks,
        chunks=chunks,
        parser_name="pkg.Parser",
        parser_version="parser-contract-v3",
        parser_implementation_version="impl-7",
        chunker_version="chunker-v4",
        normalization_version="normalization-v2",
        chunker_name="hierarchical",
    )

    assert prepared.persist_args() == (
        request,
        "https://example.test/",
        blob,
        "body",
        blocks,
        chunks,
        "parser-contract-v3",
        "chunker-v4",
        "normalization-v2",
        "hierarchical",
        "pkg.Parser@impl-7",
    )
