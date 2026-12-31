"""Publication and update dates read from search results and pages."""

from __future__ import annotations
from datetime import datetime, timezone
from uuid import uuid4
from read_model_test_support import candidate_record
import pytest

from firecrawl_skill.research_store.domain import IngestRequest
from firecrawl_skill.research_store.temporal_corpus import TemporalCorpusService
from firecrawl_skill.research_store.temporal_candidate import (
    extract_document_temporal_signals,
)
from firecrawl_skill.research_store.read_models import CandidateRecord


class _Candidates:
    def __init__(self, candidate):
        self.candidate = candidate

    def get_candidate(self, candidate_id):
        assert candidate_id == self.candidate.candidate_id
        return self.candidate


class _Runs:
    """No prior provenance resolution is persisted for these candidates."""

    @staticmethod
    def list_events(*_args, **_kwargs):
        return []

    @staticmethod
    def append_event(*_args, **_kwargs):
        return uuid4()


class _Uow:
    def __init__(self, candidate):
        self.candidates = _Candidates(candidate)
        self.runs = _Runs()

    def commit(self):
        return None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _Delegate:
    def __init__(self):
        self.requests = []

    def prepare_ingest(self, request):
        self.requests.append(request)
        return request


class _BatchDelegate:
    def __init__(self):
        self.batches: list[list] = []
        self.requests: list = []

    def prepare_ingest(self, request):
        self.requests.append(request)
        return request

    def ingest_batch(
        self,
        invocation_id,
        operation,
        requests,
        *,
        research_run_external_id=None,
        metadata=None,
    ):
        self.batches.append(list(requests))
        return {"batch_id": "b2"}

    def bounded_ingest_batch(
        self,
        invocation_id,
        operation,
        requests,
        *,
        research_run_external_id=None,
        metadata=None,
    ):
        self.batches.append(list(requests))
        return {"batch_id": "b1"}


def test_search_publication_and_update_are_carried_without_retrieval_inference() -> (
    None
):
    candidate_id = uuid4()
    published = datetime(2026, 8, 20, 10, tzinfo=timezone.utc)
    candidate = candidate_record(
        candidate_id=candidate_id,
        published_at=published,
        date_signals={"updated_date": "2026-08-21T11:00:00Z"},
    )
    delegate = _Delegate()
    service = TemporalCorpusService(delegate, lambda: _Uow(candidate))
    retrieved = datetime(2026, 8, 22, 12, tzinfo=timezone.utc)
    request = IngestRequest(
        "https://example.test/temporal",
        b"content",
        retrieved_at=retrieved,
        metadata={"direct_scrape": {"candidate_id": str(candidate_id)}},
    )

    prepared = service.prepare_ingest(request)

    assert prepared.published_at == published
    assert prepared.last_modified == "2026-08-21T11:00:00+00:00"
    provenance = prepared.metadata["temporal_provenance"]
    assert provenance["published_at"] == published.isoformat()
    assert provenance["updated_at"] == "2026-08-21T11:00:00+00:00"
    assert provenance["retrieved_at"] == retrieved.isoformat()
    assert provenance["retrieval_is_publication"] is False
    assert provenance["publication_authority"] == "explicit_provider_only"


def test_html_temporal_sidecar_enriches_provenance_without_becoming_corpus_content() -> (
    None
):
    candidate_id = uuid4()
    candidate = candidate_record(candidate_id=candidate_id)
    delegate = _Delegate()
    service = TemporalCorpusService(delegate, lambda: _Uow(candidate))
    html = (
        '<html><head><meta property="article:published_time" '
        'content="2024-04-01T00:00:00Z"></head><body>ignored</body></html>'
    )
    request = IngestRequest(
        "https://example.test/temporal-sidecar",
        b"Last updated on Jun 10, 2026\n\n# Canonical markdown",
        normalized_content=b"Last updated on Jun 10, 2026\n\n# Canonical markdown",
        mime_type="text/markdown",
        retrieved_at=datetime(2026, 9, 11, 12, tzinfo=timezone.utc),
        metadata={
            "candidate_id": str(candidate_id),
            "_temporal_provenance_sidecar": {
                "content": html,
                "mime_type": "text/html",
                "source": "firecrawl_raw_html",
            },
        },
    )

    prepared = service.prepare_ingest(request)

    assert prepared.content == request.content
    assert prepared.normalized_content == request.normalized_content
    assert prepared.published_at == datetime(2024, 4, 1, tzinfo=timezone.utc)
    assert prepared.last_modified == "2026-06-10T00:00:00+00:00"
    assert "_temporal_provenance_sidecar" not in prepared.metadata
    provenance = prepared.metadata["temporal_provenance"]
    assert provenance["publication_authority"] == "explicit_signal_only"
    assert provenance["update_authority"] == "explicit_signal_only"
    assert provenance["retrieval_is_publication"] is False
    assert provenance["retrieval_is_update"] is False
    assert provenance["temporal_sidecar"]["source"] == "firecrawl_raw_html"
    assert provenance["temporal_sidecar"]["byte_length"] == len(html.encode())
    assert provenance["sidecar_publication_status"] == "explicit_provider_valid"
    assert provenance["sidecar_publication_signals"][0]["source"] == "html_meta"


def test_sidecar_reconciles_same_day_coarse_and_exact_publication() -> None:
    candidate_id = uuid4()
    candidate = candidate_record(candidate_id=candidate_id)
    service = TemporalCorpusService(_Delegate(), lambda: _Uow(candidate))
    html = '<meta property="article:published_time" content="2026-09-01T13:30:00Z">'
    request = IngestRequest(
        "https://example.test/mixed-precision",
        b"Published: 2026-09-01\n\n# Canonical markdown",
        mime_type="text/markdown",
        metadata={
            "candidate_id": str(candidate_id),
            "_temporal_provenance_sidecar": {
                "content": html,
                "mime_type": "text/html",
            },
        },
    )

    prepared = service.prepare_ingest(request)

    assert prepared.published_at == datetime(2026, 9, 1, 13, 30, tzinfo=timezone.utc)
    provenance = prepared.metadata["temporal_provenance"]
    assert provenance["publication_status"] == "explicit_valid"
    assert provenance["publication_authority"] == "explicit_signal_only"


def test_sidecar_keeps_distinct_same_day_exact_publications_conflicting() -> None:
    candidate_id = uuid4()
    candidate = candidate_record(candidate_id=candidate_id)
    service = TemporalCorpusService(_Delegate(), lambda: _Uow(candidate))
    html = '<meta property="article:published_time" content="2026-09-01T13:30:00Z">'
    request = IngestRequest(
        "https://example.test/exact-conflict",
        b"Published: 2026-09-01T09:00:00Z\n\n# Canonical markdown",
        mime_type="text/markdown",
        metadata={
            "candidate_id": str(candidate_id),
            "_temporal_provenance_sidecar": {
                "content": html,
                "mime_type": "text/html",
            },
        },
    )

    prepared = service.prepare_ingest(request)

    assert prepared.published_at is None
    provenance = prepared.metadata["temporal_provenance"]
    assert provenance["publication_status"] == "explicit_conflict"
    assert provenance["publication_authority"] == "none"


def test_candidate_without_publication_does_not_promote_retrieval_time() -> None:
    candidate_id = uuid4()
    candidate = candidate_record(candidate_id=candidate_id)
    delegate = _Delegate()
    service = TemporalCorpusService(delegate, lambda: _Uow(candidate))
    request = IngestRequest(
        "https://example.test/retrieval-only",
        b"content",
        retrieved_at=datetime(2026, 8, 22, 12, tzinfo=timezone.utc),
        metadata={"direct_scrape": {"candidate_id": str(candidate_id)}},
    )

    prepared = service.prepare_ingest(request)

    assert prepared.published_at is None
    assert prepared.last_modified is None
    assert prepared.metadata["temporal_provenance"]["published_at"] is None


def test_orchestrator_batch_metadata_carries_provider_provenance() -> None:
    candidate_id = uuid4()
    published = datetime(2026, 8, 20, 10, tzinfo=timezone.utc)
    candidate = candidate_record(
        candidate_id=candidate_id,
        published_at=published,
        date_signals={"updated_date": "2026-08-21T11:00:00Z"},
    )
    delegate = _BatchDelegate()
    service = TemporalCorpusService(delegate, lambda: _Uow(candidate))
    request = IngestRequest(
        "https://example.test/orchestrator",
        b"content",
        retrieved_at=datetime(2026, 8, 22, 12, tzinfo=timezone.utc),
        metadata={"candidate_id": str(candidate_id)},
    )
    failed_item = {"error": "acquisition failed"}
    missing_item = {"request": None, "error": "scrape timeout"}

    service.bounded_ingest_batch(
        "issue300-batch",
        "extraction",
        [request, failed_item, missing_item],
    )

    (batch,) = delegate.batches
    enriched, untouched, still_missing = batch
    assert isinstance(enriched, IngestRequest)
    assert enriched.published_at == published
    assert enriched.last_modified == "2026-08-21T11:00:00+00:00"
    assert enriched.metadata["temporal_provenance"]["publication_authority"] == (
        "explicit_provider_only"
    )
    assert enriched.metadata["temporal_provenance"]["retrieval_is_publication"] is False
    assert untouched is failed_item
    assert still_missing is missing_item


def test_batch_items_without_candidate_provenance_are_forwarded_untouched() -> None:
    delegate = _BatchDelegate()
    service = TemporalCorpusService(delegate, lambda: _Uow({}))
    request = IngestRequest(
        "https://example.test/no-candidate",
        b"content",
        retrieved_at=datetime(2026, 8, 22, 12, tzinfo=timezone.utc),
        metadata={"firecrawl": {"result_index": 0}},
    )

    service.ingest_batch("issue300-plain", "direct_scrape", [request])

    (batch,) = delegate.batches
    assert batch[0] is request


class _Delegate_temporal_provenance_completion:
    def prepare_ingest(self, request):
        return request


def test_page_visible_updated_marker_is_retained_as_update_not_publication() -> None:
    html = b"""<html><body><p>Updated August 22, 2026 at 9:30 PM</p><p>Story text.</p></body></html>"""
    signals = extract_document_temporal_signals(html, mime_type="text/html")

    assert signals["published_at"] is None
    assert signals["updated_at"].startswith("2026-08-22T21:30:00")
    assert signals["update_status"] == "explicit_provider_valid"
    assert signals["update_signals"][0]["source"] == "page_text_explicit_marker"


def test_html_meta_publication_and_update_are_distinct() -> None:
    html = b"""<html><head>
    <meta property="article:published_time" content="2026-08-20T10:00:00Z">
    <meta property="article:modified_time" content="2026-08-22T11:00:00Z">
    </head><body>Story</body></html>"""
    signals = extract_document_temporal_signals(html, mime_type="text/html")

    assert signals["published_at"].startswith("2026-08-20T10:00:00")
    assert signals["updated_at"].startswith("2026-08-22T11:00:00")
    assert {item["signal_class"] for item in signals["publication_signals"]} == {
        "publication"
    }
    assert {item["signal_class"] for item in signals["update_signals"]} == {"update"}


def test_nested_live_blog_posts_keep_segment_provenance_and_fail_page_level_closed() -> (
    None
):
    html = b"""<html><head><script type="application/ld+json">
    {"@type":"LiveBlogPosting","headline":"Live coverage","liveBlogUpdate":[
      {"@type":"BlogPosting","headline":"First","datePublished":"2026-08-22T09:00:00Z","dateModified":"2026-08-22T09:30:00Z"},
      {"@type":"BlogPosting","headline":"Second","datePublished":"2026-08-22T10:00:00Z","dateModified":"2026-08-22T10:15:00Z"}
    ]}
    </script></head><body>Live updates</body></html>"""
    signals = extract_document_temporal_signals(html, mime_type="text/html")

    assert signals["published_at"] is None
    assert signals["updated_at"] is None
    assert signals["publication_status"] == "explicit_provider_conflict"
    assert signals["update_status"] == "explicit_provider_conflict"
    segments = signals["structured_temporal_segments"]
    assert [item["headline"] for item in segments] == ["First", "Second"]
    assert all(
        item["publication_status"] == "explicit_provider_valid" for item in segments
    )
    assert all(item["update_status"] == "explicit_provider_valid" for item in segments)


def test_equivalent_offset_candidate_and_document_signals_corroborate() -> None:
    candidate_id = uuid4()
    candidate = candidate_record(
        candidate_id=candidate_id,
        published_at=datetime(2026, 8, 22, 10, tzinfo=timezone.utc),
        date_signals={
            "publication_status": "explicit_provider_valid",
            "update_status": "explicit_provider_valid",
            "updated_date": "2026-08-22T11:00:00Z",
        },
    )
    service = TemporalCorpusService(
        _Delegate_temporal_provenance_completion(), lambda: _Uow(candidate)
    )
    request = IngestRequest(
        "https://example.test/equivalent-offsets",
        b"""<html><head>
        <meta property="article:published_time" content="2026-08-22T06:00:00-04:00">
        <meta property="article:modified_time" content="2026-08-22T07:00:00-04:00">
        </head><body>Story</body></html>""",
        mime_type="text/html",
        retrieved_at=datetime(2026, 8, 23, 12, tzinfo=timezone.utc),
        metadata={"candidate_id": str(candidate_id)},
    )

    prepared = service.prepare_ingest(request)
    provenance = prepared.metadata["temporal_provenance"]

    assert prepared.published_at == datetime(2026, 8, 22, 10, tzinfo=timezone.utc)
    assert prepared.last_modified == "2026-08-22T11:00:00+00:00"
    assert provenance["publication_status"] == "explicit_valid"
    assert provenance["update_status"] == "explicit_valid"
    assert provenance["publication_authority"] == "multiple_consistent_explicit"
    assert provenance["update_authority"] == "multiple_consistent_explicit"


def test_candidate_and_document_update_conflict_fails_closed() -> None:
    candidate_id = uuid4()
    candidate = candidate_record(
        candidate_id=candidate_id,
        published_at=datetime(2026, 8, 20, 10, tzinfo=timezone.utc),
        date_signals={
            "publication_status": "explicit_provider_valid",
            "update_status": "explicit_provider_valid",
            "updated_date": "2026-08-21T11:00:00Z",
        },
    )
    service = TemporalCorpusService(
        _Delegate_temporal_provenance_completion(), lambda: _Uow(candidate)
    )
    request = IngestRequest(
        "https://example.test/conflicting-update",
        b"""<html><head><meta property="article:modified_time" content="2026-08-22T11:00:00Z"></head><body>Story</body></html>""",
        mime_type="text/html",
        retrieved_at=datetime(2026, 8, 23, 12, tzinfo=timezone.utc),
        metadata={"candidate_id": str(candidate_id)},
    )

    prepared = service.prepare_ingest(request)
    provenance = prepared.metadata["temporal_provenance"]

    assert prepared.last_modified is None
    assert provenance["updated_at"] is None
    assert provenance["update_status"] == "explicit_conflict"
    assert provenance["update_authority"] == "none"


def test_candidate_conflict_is_not_masked_by_valid_document_publication() -> None:
    candidate_id = uuid4()
    candidate = candidate_record(
        candidate_id=candidate_id,
        published_at=None,
        date_signals={
            "publication_status": "explicit_provider_conflict",
            "update_status": "unknown",
        },
    )
    service = TemporalCorpusService(
        _Delegate_temporal_provenance_completion(), lambda: _Uow(candidate)
    )
    request = IngestRequest(
        "https://example.test/conflicting-publication",
        b"""<html><head><meta property="article:published_time" content="2026-08-22T11:00:00Z"></head><body>Story</body></html>""",
        mime_type="text/html",
        metadata={"candidate_id": str(candidate_id)},
    )

    prepared = service.prepare_ingest(request)

    assert prepared.published_at is None
    assert prepared.metadata["temporal_provenance"]["publication_status"] == (
        "explicit_conflict"
    )


class _Runs_markdown_temporal_provenance:
    @staticmethod
    def list_events(*_args, **_kwargs):
        return []

    @staticmethod
    def append_event(*_args, **_kwargs):
        return uuid4()


class _Uow_markdown_temporal_provenance:
    def __init__(self, candidate):
        self.candidates = _Candidates(candidate)
        self.runs = _Runs_markdown_temporal_provenance()

    def commit(self):
        return None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _Delegate_markdown_temporal_provenance:
    def prepare_ingest(self, request):
        return request


def _service(candidate):
    return TemporalCorpusService(
        _Delegate_markdown_temporal_provenance(),
        lambda: _Uow_markdown_temporal_provenance(candidate),
    )


def _candidate(
    candidate_id,
    *,
    published_at=None,
    date_signals=None,
    first_seen_at=None,
):
    observed = first_seen_at or datetime(2026, 9, 7, tzinfo=timezone.utc)
    return CandidateRecord(
        candidate_id=candidate_id,
        run_id=uuid4(),
        canonical_url="https://example.test/candidate",
        canonical_url_sha256="a" * 64,
        original_url="https://example.test/candidate",
        title=None,
        snippet=None,
        domain="example.test",
        backend="firecrawl",
        published_at=published_at,
        date_signals=dict(date_signals or {}),
        backend_metadata={},
        recurrence_count=1,
        duplicate_group_id=None,
        first_seen_at=observed,
        last_seen_at=observed,
        created_at=observed,
        independence_assessment=None,
    )


def test_markdown_explicit_publication_marker_is_authoritative() -> None:
    signals = extract_document_temporal_signals(
        b"# Story\n\nPublished on September 5, 2026\n",
        mime_type="text/markdown",
    )

    assert signals["publication_status"] == "explicit_provider_valid"
    assert signals["published_at"] == "2026-09-05T00:00:00+00:00"
    assert signals["update_status"] == "unknown"
    assert signals["publication_signals"] == [
        {
            "signal_class": "publication",
            "source": "markdown_explicit_marker",
            "field": "published",
            "raw": "September 5, 2026",
            "parsed": "2026-09-05T00:00:00+00:00",
            "status": "valid",
        }
    ]


def test_markdown_explicit_update_is_not_promoted_to_publication() -> None:
    signals = extract_document_temporal_signals(
        b"# Story\n\nLast updated: September 6, 2026\n",
        mime_type="text/markdown",
    )

    assert signals["publication_status"] == "unknown"
    assert signals["published_at"] is None
    assert signals["update_status"] == "explicit_provider_valid"
    assert signals["updated_at"] == "2026-09-06T00:00:00+00:00"
    assert signals["update_signals"][0]["source"] == "markdown_explicit_marker"


def test_github_opened_marker_requires_issue_or_pr_source_context() -> None:
    source_url = "https://github.com/fvanevski/firecrawl_skill/issues/367"
    signals = extract_document_temporal_signals(
        (
            "[fvanevski](https://github.com/fvanevski)\n"
            "fvanevski opened on September 7, 2026\n"
            "Issue body actions\n"
        ).encode(),
        mime_type="text/markdown",
        source_context={"final_url": source_url},
    )

    assert signals["publication_status"] == "explicit_provider_valid"
    assert signals["published_at"] == "2026-09-07T00:00:00+00:00"
    signal = signals["publication_signals"][0]
    assert signal["source"] == "github_issue_pr_opened_marker"
    assert signal["field"] == "opened_on"
    assert signal["context"] == {
        "source_kind": "github_issue_or_pr",
        "source_url": source_url,
    }


def test_github_link_wrapped_opened_marker_matches_canonical_issue_anchor() -> None:
    source_url = "https://github.com/vllm-project/vllm/issues/45273"
    signals = extract_document_temporal_signals(
        (
            "[vllm-user](https://github.com/vllm-user)\n"
            "opened [on Jun 11, 2026]"
            "(https://github.com/vllm-project/vllm/issues/45273#issue-4640307152)\n"
            "Issue body actions\n"
        ).encode(),
        mime_type="text/markdown",
        source_context={"final_url": source_url},
    )

    assert signals["publication_status"] == "explicit_provider_valid"
    assert signals["published_at"] == "2026-06-11T00:00:00+00:00"
    signal = signals["publication_signals"][0]
    assert signal["source"] == "github_issue_pr_opened_marker"
    assert signal["field"] == "opened_on"
    assert signal["raw"] == "Jun 11, 2026"
    assert signal["context"]["source_url"] == source_url


def test_github_link_wrapped_opened_marker_rejects_mismatched_anchor() -> None:
    source_url = "https://github.com/vllm-project/vllm/issues/45273"
    signals = extract_document_temporal_signals(
        (
            "[vllm-user](https://github.com/vllm-user)\n"
            "opened [on Jun 11, 2026]"
            "(https://github.com/vllm-project/vllm/issues/45274#issue-4640307152)\n"
            "Issue body actions\n"
        ).encode(),
        mime_type="text/markdown",
        source_context={"final_url": source_url},
    )

    assert signals["publication_status"] == "unknown"
    assert signals["published_at"] is None
    assert signals["publication_signals"] == []


def test_github_user_authored_opened_marker_after_body_boundary_is_not_authority() -> (
    None
):
    source_url = "https://github.com/vllm-project/vllm/issues/45273"
    signals = extract_document_temporal_signals(
        (
            "[vllm-user](https://github.com/vllm-user)\n"
            "Issue body actions\n"
            "[attacker](https://github.com/attacker)\n"
            "opened [on Sep 1, 2026]"
            "(https://github.com/vllm-project/vllm/issues/45273#issue-4640307152)\n"
            "Issue body actions\n"
        ).encode(),
        mime_type="text/markdown",
        source_context={"final_url": source_url},
    )

    assert signals["publication_status"] == "unknown"
    assert signals["published_at"] is None
    assert signals["publication_signals"] == []


def test_github_user_authored_generic_markers_are_not_authority() -> None:
    source_url = "https://github.com/vllm-project/vllm/issues/45273"
    signals = extract_document_temporal_signals(
        (
            "[vllm-user](https://github.com/vllm-user)\n"
            "Issue body actions\n"
            "Published on September 1, 2026\n"
            "Last updated: September 2, 2026\n"
        ).encode(),
        mime_type="text/markdown",
        source_context={"final_url": source_url},
    )

    assert signals["publication_status"] == "unknown"
    assert signals["update_status"] == "unknown"
    assert signals["publication_signals"] == []
    assert signals["update_signals"] == []


def test_markdown_temporal_markers_inside_fenced_code_are_not_authority() -> None:
    signals = extract_document_temporal_signals(
        b"```text\nPublished on September 5, 2026\nLast updated: September 6, 2026\n```\n",
        mime_type="text/markdown",
    )

    assert signals["publication_status"] == "unknown"
    assert signals["update_status"] == "unknown"
    assert signals["publication_signals"] == []
    assert signals["update_signals"] == []


def test_markdown_temporal_markers_inside_hidden_html_are_not_authority() -> None:
    contents = (
        "<!--\nPublished on September 5, 2026\n-->\n",
        "<pre>\nPublished on September 5, 2026\n</pre>\n",
        "<script>\nLast updated: September 6, 2026\n</script>\n",
    )
    for content in contents:
        signals = extract_document_temporal_signals(
            content.encode(),
            mime_type="text/markdown",
        )

        assert signals["publication_status"] == "unknown"
        assert signals["update_status"] == "unknown"
        assert signals["publication_signals"] == []
        assert signals["update_signals"] == []


def test_markdown_truncated_final_line_is_not_temporal_authority() -> None:
    marker = "Published on September 7, 2026"
    padding = "x" * (262_144 - len(marker) - 1)
    content = (padding + "\n" + marker + " garbage\n").encode()

    signals = extract_document_temporal_signals(content, mime_type="text/markdown")

    assert signals["publication_status"] == "unknown"
    assert signals["published_at"] is None
    assert signals["publication_signals"] == []


def test_github_opened_phrase_in_general_markdown_is_not_authority() -> None:
    contexts = (
        {"final_url": "https://example.test/article"},
        {"final_url": "https://github.com/fvanevski/firecrawl_skill"},
        {
            "final_url": "https://example.test/redirected",
            "requested_url": "https://github.com/fvanevski/firecrawl_skill/issues/367",
        },
        {
            "final_url": "https://[malformed",
            "requested_url": "https://github.com/fvanevski/firecrawl_skill/issues/367",
        },
    )
    for source_context in contexts:
        signals = extract_document_temporal_signals(
            (
                "[fvanevski](https://github.com/fvanevski)\n"
                "fvanevski opened on September 7, 2026\n"
                "Issue body actions\n"
            ).encode(),
            mime_type="text/markdown",
            source_context=source_context,
        )

        assert signals["publication_status"] == "unknown"
        assert signals["published_at"] is None
        assert signals["publication_signals"] == []


def test_invalid_explicit_markdown_time_fails_closed() -> None:
    signals = extract_document_temporal_signals(
        b"Published on definitely-not-a-date\n",
        mime_type="text/markdown",
    )

    assert signals["publication_status"] == "explicit_provider_invalid"
    assert signals["published_at"] is None
    assert signals["publication_signals"][0]["status"] == "invalid"
    assert signals["publication_signals"][0]["raw"] == "definitely-not-a-date"


def test_markdown_candidate_document_conflict_remains_fail_closed() -> None:
    candidate_id = uuid4()
    candidate = _candidate(
        candidate_id,
        published_at=datetime(2026, 9, 6, tzinfo=timezone.utc),
        date_signals={
            "publication_status": "explicit_provider_valid",
            "update_status": "unknown",
        },
    )
    request = IngestRequest(
        "https://example.test/story",
        b"Published on September 7, 2026\n",
        mime_type="text/markdown",
        metadata={"candidate_id": str(candidate_id)},
    )

    prepared = _service(candidate).prepare_ingest(request)
    provenance = prepared.metadata["temporal_provenance"]

    assert prepared.published_at is None
    assert provenance["publication_status"] == "explicit_conflict"
    assert provenance["document_publication_status"] == "explicit_provider_valid"
    assert provenance["publication_authority"] == "none"


def test_temporal_corpus_supplies_github_source_context_from_request() -> None:
    candidate_id = uuid4()
    source_url = "https://github.com/fvanevski/firecrawl_skill/issues/367"
    candidate = _candidate(
        candidate_id,
        date_signals={
            "publication_status": "unknown",
            "update_status": "unknown",
        },
    )
    request = IngestRequest(
        source_url,
        (
            "[fvanevski](https://github.com/fvanevski)\n"
            "opened [on September 7, 2026]"
            "(https://github.com/fvanevski/firecrawl_skill/issues/367#issue-9999999999)\n"
            "Issue body actions\n"
        ).encode(),
        final_url=source_url,
        mime_type="text/markdown",
        metadata={
            "candidate_id": str(candidate_id),
            "firecrawl": {"source_url": source_url},
        },
    )

    prepared = _service(candidate).prepare_ingest(request)
    provenance = prepared.metadata["temporal_provenance"]

    assert prepared.published_at == datetime(2026, 9, 7, tzinfo=timezone.utc)
    assert provenance["publication_status"] == "explicit_valid"
    assert provenance["publication_authority"] == "explicit_signal_only"
    assert provenance["document_publication_status"] == "explicit_provider_valid"
    assert provenance["document_publication_signals"][0]["context"]["source_url"] == (
        source_url
    )


def test_provider_date_retrieval_and_first_seen_remain_non_authoritative() -> None:
    candidate_id = uuid4()
    candidate = _candidate(
        candidate_id,
        first_seen_at=datetime(2026, 9, 7, 8, tzinfo=timezone.utc),
        date_signals={
            "publication_status": "unknown",
            "update_status": "unknown",
            "provider_date": "2026-09-07T08:00:00Z",
        },
    )
    request = IngestRequest(
        "https://example.test/undated",
        b"# Undated source\n",
        mime_type="text/markdown",
        retrieved_at=datetime(2026, 9, 7, 9, tzinfo=timezone.utc),
        metadata={"candidate_id": str(candidate_id)},
    )

    prepared = _service(candidate).prepare_ingest(request)
    provenance = prepared.metadata["temporal_provenance"]

    assert prepared.published_at is None
    assert provenance["publication_status"] == "unknown"
    assert provenance["document_publication_status"] == "unknown"
    assert provenance["candidate_publication_signals"] == []
    assert provenance["retrieved_at"] == "2026-09-07T09:00:00+00:00"
    assert provenance["retrieval_is_publication"] is False


@pytest.mark.parametrize(
    ("text", "published", "updated"),
    [
        ("**Release date:** Dec. 8, 2026", "2026-12-08", None),
        ("_Published on 26 March 2026_", "2026-03-26", None),
        ("Released Mar 12, 2025 • 4:15 PM EDT", "2025-03-12", None),
        (
            "Last modified December 02, 2026 at 5:32 PM PST: [a commit](x)",
            None,
            "2026-12-02",
        ),
        (
            "This page was last modified on Jun 22, 2026 by [people](x)",
            None,
            "2026-06-22",
        ),
        ("Last Updated : 20 Nov, 2026", None, "2026-11-20"),
        ("📅 Last updated on 20 December 2026", None, "2026-12-20"),
        ("Date modified:\n2026-12-15", None, "2026-12-15"),
        ("Python 3.15 was released on 9 October 2026.", None, None),
        # Facts about a product, not about the page.
        ("| Released | October 5, 2021 |", None, None),
        ("| Release date | October 5, 2021 |", None, None),
        ("Some text.\n\n" * 12 + "Release date: October 5, 2021", None, None),
        ("Redis sensor 1.1.50 is released on 18 August 2025.", None, None),
        (
            "# Guide\n\n" + "Some text.\n\n" * 12 + "Published: 3 May 2026",
            None,
            None,
        ),
        (
            "# Guide\n\n"
            + "Some text.\n\n" * 12
            + "Related\n\nPublished on 3 May 2026",
            None,
            None,
        ),
        ("Change Date: December 30, 2023", None, None),
        ("Released versions 10 11 2026", None, None),
        ("Updated Foo 12, 2026", None, None),
        ("```\nLast updated: 2026-01-01\n```", None, None),
        ("Released 2026-01-01\n\nReleased 2026-02-01", None, None),
        ("Published: 2026-01-05\n\nReleased 2026-02-01", "2026-01-05", None),
        ("# Manual\n\nLast updated: 2026-12-08 (documentation build)", None, None),
    ],
)
def test_a_labelled_date_on_a_page_is_read(
    text: str, published: str | None, updated: str | None
) -> None:
    signals = extract_document_temporal_signals(
        text.encode(), mime_type="text/markdown"
    )
    found = [
        str(signals[name] or "")[:10] or None for name in ("published_at", "updated_at")
    ]
    assert found == [published, updated]


@pytest.mark.parametrize(
    ("text", "mime_type"),
    [
        (
            "<article><h1>Guide</h1><p>Read about Zeddb.</p>"
            "<aside>Related article. Published on 2026-12-08</aside></article>",
            "text/html",
        ),
        (
            "<main><article>Guide</article><section><h2>Related articles</h2>"
            "<p>Published on 2026-12-08</p></section></main>",
            "text/html",
        ),
        (
            "<main><h2>Related articles</h2><p>Published on 2026-12-08</p></main>",
            "text/html",
        ),
        (
            "<section><h2>Related articles</h2>"
            '<time itemprop="datePublished" datetime="2026-12-08">December 8</time>'
            '<script type="application/ld+json">{"dateModified": "2026-12-08"}</script>'
            "</section>",
            "text/html",
        ),
        (
            "<section><h2>Related articles</h2>"
            "<article><p>Published on 2026-12-07</p></article>"
            "<article><p>Published on 2026-12-08</p></article></section>",
            "text/html",
        ),
        ("# Guide\n\nRelated articles\n\nPublished on 2026-12-08", "text/markdown"),
    ],
)
def test_related_articles_do_not_date_the_page(text: str, mime_type: str) -> None:
    signals = extract_document_temporal_signals(text.encode(), mime_type=mime_type)
    assert signals["published_at"] is None
    assert signals["updated_at"] is None


def test_page_date_after_related_section_is_still_read() -> None:
    html = (
        "<main><section><h2>Related articles</h2>"
        "<article><p>Published on 2026-12-07</p></article>"
        "<article><h2>Another post</h2><p>Published on 2026-12-08</p></article>"
        "</section><p>Last updated: 2026-12-09</p></main>"
    )
    signals = extract_document_temporal_signals(html.encode(), mime_type="text/html")
    assert signals["published_at"] is None
    assert str(signals["updated_at"] or "")[:10] == "2026-12-09"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "Dec. 24, 2026 · The Rust Release Team\n\nThe Rust team announces 1.101.0.",
            "2026-12-24",
        ),
        ("2026-12-24 — Release Announcement\n\nDetails follow.", "2026-12-24"),
        ("24 Dec 2026 by Jane Doe\n\nSummary.", "2026-12-24"),
        (
            "November 19, 2026: [PostgreSQL 19 Released!](https://www.postgresql.org/)",
            None,
        ),
        (
            "# Guide\n\n## Related articles\n\nDec. 24, 2026 · The Rust Release Team",
            None,
        ),
        (
            "\n".join(f"Line {i}" for i in range(12))
            + "\nDec. 24, 2026 · The Rust Release Team",
            None,
        ),
        ("| Dec. 24, 2026 | Rust 1.101.0 |", None),
    ],
)
def test_header_byline_publication_dates(text: str, expected: str | None) -> None:
    signals = extract_document_temporal_signals(
        text.encode(), mime_type="text/markdown"
    )
    found = str(signals["published_at"] or "")[:10] or None
    assert found == expected


@pytest.mark.parametrize(
    ("url", "body", "expected"),
    [
        (
            "https://blog.rust-lang.org/2026/12/24/Rust-1.101.0",
            "# Announcing Rust 1.101.0\n\nHighlights.",
            "2026-12-24",
        ),
        (
            "https://blog.rust-lang.org/2026/12/24/Rust-1.101.0",
            "Published: 2026-12-25\n\nHighlights.",
            "2026-12-25",
        ),
        (
            "https://web.archive.org/web/2026/12/24/https://example.org/old",
            "# Old Page",
            None,
        ),
        (
            "https://example.org/2026/02/30/invalid-date",
            "# Invalid Date",
            None,
        ),
    ],
)
def test_url_path_publication_date_fallback(
    url: str, body: str, expected: str | None
) -> None:
    signals = extract_document_temporal_signals(
        body.encode(),
        mime_type="text/markdown",
        source_context={"final_url": url},
    )
    found = str(signals["published_at"] or "")[:10] or None
    assert found == expected


@pytest.mark.parametrize(
    ("text", "mime_type"),
    [
        (
            "Last updated: 2026-12-08 (generated by the documentation build)",
            "text/markdown",
        ),
        (
            '<meta property="article:modified_time" content="2026-12-08">'
            "<p>Documentation built on 2026-12-08.</p>",
            "text/html",
        ),
        (
            '<meta property="article:modified_time" content="2026-12-08">'
            "<footer>Documentation built on December 8, 2026.</footer>",
            "text/html",
        ),
        (
            '<meta property="article:modified_time" content="2026-12-08">'
            "<aside>Documentation build last updated: 2026-12-08</aside>",
            "text/html",
        ),
        (
            "# Guide\n\nLast updated: 2026-12-08\n\n## See also\n\nAttachment\n\n"
            "Documentation build last updated: 2026-12-08",
            "text/markdown",
        ),
    ],
)
def test_generated_build_labels_do_not_date_the_content(
    text: str, mime_type: str
) -> None:
    signals = extract_document_temporal_signals(text.encode(), mime_type=mime_type)
    assert signals["updated_at"] is None
    assert signals["build_dates"] == ["2026-12-08"]


@pytest.mark.parametrize(
    "text,mime_type",
    [
        ("<p>Documentation build published on 2026-12-08</p>", "text/html"),
        ("Published: 2026-12-08 (documentation build)", "text/markdown"),
    ],
)
def test_a_build_announcement_does_not_date_the_content(
    text: str, mime_type: str
) -> None:
    signals = extract_document_temporal_signals(text.encode(), mime_type=mime_type)
    assert signals["published_at"] is None
    assert signals["build_dates"] == ["2026-12-08"]


@pytest.mark.parametrize(
    ("html", "header", "updated"),
    [
        ("<p>Documentation build last updated: 2026-12-08</p>", None, "2026-11-20"),
        (
            '<meta property="article:modified_time" content="2026-12-07">',
            None,
            "2026-12-07",
        ),
        (
            "<p>Documentation build last updated: 2026-12-08</p>",
            "Tue, 08 Dec 2026 10:00:00 GMT",
            "2026-11-20",
        ),
        ("<p>No date</p>", "Mon, 07 Dec 2026 10:00:00 GMT", "2026-12-07"),
        ("<p>No date</p>", None, "2026-11-20"),
    ],
)
def test_a_labelled_date_gives_way_to_any_other_date(
    html: str, header: str | None, updated: str
) -> None:
    candidate_id = uuid4()
    candidate = candidate_record(candidate_id=candidate_id)
    service = TemporalCorpusService(_Delegate(), lambda: _Uow(candidate))
    metadata: dict = {
        "candidate_id": str(candidate_id),
        "_temporal_provenance_sidecar": {"content": html, "mime_type": "text/html"},
    }
    if header:
        metadata["direct_scrape"] = {
            "transport": {"headers": {"Last-Modified": header}}
        }
    prepared = service.prepare_ingest(
        IngestRequest(
            "https://example.test/labelled",
            b"Updated Nov 20, 2026 by the team\n\n# Text",
            mime_type="text/markdown",
            metadata=metadata,
        )
    )
    assert prepared.metadata["temporal_provenance"]["updated_at"][:10] == updated


def test_url_path_date_yields_to_html_meta_and_page_label_without_conflict() -> None:
    """URL-path fallback dates never conflict with structured meta or byline dates."""
    url = "https://blog.rust-lang.org/2026/12/24/Rust-1.101.0"

    # Case 1: undated markdown + structured HTML meta 1 day later (UTC offset)
    cid1 = uuid4()
    service1 = TemporalCorpusService(
        _Delegate(),
        lambda: _Uow(candidate_record(candidate_id=cid1, canonical_url=url)),
    )
    prepared1 = service1.prepare_ingest(
        IngestRequest(
            url,
            b"# Announcing Rust 1.101.0\n\nRelease notes without an inline date.",
            mime_type="text/markdown",
            metadata={
                "candidate_id": str(cid1),
                "_temporal_provenance_sidecar": {
                    "content": (
                        '<html><head><meta property="article:published_time" '
                        'content="2026-12-25T00:30:00Z"></head><body>Hi</body></html>'
                    ),
                    "mime_type": "text/html",
                },
            },
        )
    )
    prov1 = prepared1.metadata["temporal_provenance"]
    assert prov1["publication_status"] == "explicit_valid"
    assert prov1["published_at"].startswith("2026-12-25T00:30:00")

    # Case 2: markdown Published: 2026-12-25 + undated HTML sidecar
    cid2 = uuid4()
    service2 = TemporalCorpusService(
        _Delegate(),
        lambda: _Uow(candidate_record(candidate_id=cid2, canonical_url=url)),
    )
    prepared2 = service2.prepare_ingest(
        IngestRequest(
            url,
            b"Published: 2026-12-25\n\n# Announcing Rust 1.101.0",
            mime_type="text/markdown",
            metadata={
                "candidate_id": str(cid2),
                "_temporal_provenance_sidecar": {
                    "content": "<html><head></head><body>No meta date</body></html>",
                    "mime_type": "text/html",
                },
            },
        )
    )
    prov2 = prepared2.metadata["temporal_provenance"]
    assert prov2["publication_status"] == "explicit_valid"
    assert prov2["published_at"].startswith("2026-12-25")
