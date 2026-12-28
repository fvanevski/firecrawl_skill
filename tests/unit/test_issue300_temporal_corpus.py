"""Issue #300 temporal provenance propagation into direct-scrape ingestion."""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

from read_model_test_support import candidate_record

from firecrawl_skill.research_store.domain import IngestRequest
from firecrawl_skill.research_store.temporal_corpus import TemporalCorpusService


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
