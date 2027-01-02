"""Tests for SearXNG sources/categories routing and search metadata preservation."""

from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from firecrawl_skill.research_store.acquisition.adapters.bounded_firecrawl import (
    BoundedFirecrawlSearchAdapter,
)
from firecrawl_skill.research_store.acquisition.adapters.firecrawl_search import (
    MetadataOnlyFirecrawlSearchAdapter,
)
from firecrawl_skill.research_store.acquisition.authority import (
    AuthoritativeAcquisitionContext,
)
from firecrawl_skill.research_store.acquisition.models import (
    AcquisitionResult,
    SearchAdapterResult,
)
from firecrawl_skill.research_store.acquisition.service import (
    AcquisitionIdempotencyConflictError,
    AcquisitionService,
)
from firecrawl_skill.research_store.acquisition.temporal_acquisition import (
    TemporalAcquisitionService,
)
from firecrawl_skill.research_store.blob import ContentAddressedBlobStore
from firecrawl_skill.research_store.candidate_temporal_policy import (
    assess_candidate_temporal,
)
from firecrawl_skill.research_store.parsing_legacy import extract_search_response_items
from firecrawl_skill.research_store.planned_acquisition import (
    DeterministicPlannedTemporalAcquisitionService,
)
from firecrawl_skill.research_store.read_models import CandidateRecord
from firecrawl_skill.research_store.temporal_candidate import (
    canonical_candidate_temporal,
)


def test_metadata_only_adapter_forwards_categories_and_sources() -> None:
    captured: list[list[str]] = []

    def fake_runner(cmd: list[str], **_kwargs):
        captured.append(list(cmd))
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout=b'{"success":true,"data":{"web":[]}}',
            stderr=b"",
        )

    adapter = MetadataOnlyFirecrawlSearchAdapter(runner=fake_runner)
    adapter.search("transformer attention", limit=10, sources="web")
    adapter.search(
        "transformer attention",
        limit=10,
        sources="web",
        categories="   ",
    )
    adapter.search(
        "transformer attention",
        limit=10,
        sources="web",
        categories=" research ",
    )
    adapter.search(
        "fed rate decision",
        limit=5,
        sources="news",
        tbs="qdr:w",
    )

    assert "--categories" not in captured[0]
    assert "--categories" not in captured[1]
    assert captured[2][captured[2].index("--categories") + 1] == "research"


def test_bounded_adapter_forwards_categories_only_when_set() -> None:
    captured: list[list[str]] = []

    def fake_runner(cmd: list[str], *, timeout: float):
        del timeout
        captured.append(list(cmd))
        return (0, b'{"success":true,"data":{"web":[]}}', "")

    adapter = BoundedFirecrawlSearchAdapter(runner=fake_runner)
    adapter.search("postgres vacuum", limit=10, sources="web")
    adapter.search("postgres vacuum", limit=10, sources="web", categories="  ")
    adapter.search(
        "postgres vacuum",
        limit=10,
        sources="web",
        categories=" research ",
    )

    assert "--categories" not in captured[0]
    assert "--categories" not in captured[1]
    assert captured[2][captured[2].index("--categories") + 1] == "research"


def test_bounded_adapter_optional_search_pacing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import firecrawl_skill.research_store.acquisition.adapters.bounded_firecrawl as bf

    slept: list[float] = []
    clock = [100.0]

    monkeypatch.setattr(bf.time, "time", lambda: clock[0])
    monkeypatch.setattr(bf.time, "monotonic", lambda: clock[0])

    def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(bf.time, "sleep", fake_sleep)
    monkeypatch.setattr(bf, "_LAST_SEARCH_STARTED_AT", 0.0)
    monkeypatch.setenv("FIRECRAWL_SEARCH_MIN_INTERVAL_SECONDS", "2.0")
    monkeypatch.setenv("FIRECRAWL_SEARCH_PACE_LOCK_PATH", str(tmp_path / "pace.lock"))

    bf._pace_search_if_configured()
    assert slept == []
    clock[0] += 0.5
    bf._pace_search_if_configured()
    assert len(slept) == 1
    assert abs(slept[0] - 1.5) < 1e-6

    monkeypatch.setenv("FIRECRAWL_SEARCH_MIN_INTERVAL_SECONDS", "0")
    bf._pace_search_if_configured()
    assert len(slept) == 1


def test_temporal_acquisition_default_key_distinguishes_categories() -> None:
    run_id = uuid4()
    key_default = TemporalAcquisitionService._default_key(
        run_id,
        "attention mechanism",
        plan_query_id=None,
        limit=10,
        sources="web",
        tbs=None,
    )
    key_none = TemporalAcquisitionService._default_key(
        run_id,
        "attention mechanism",
        plan_query_id=None,
        limit=10,
        sources="web",
        tbs=None,
        categories=None,
    )
    key_blank = TemporalAcquisitionService._default_key(
        run_id,
        "attention mechanism",
        plan_query_id=None,
        limit=10,
        sources="web",
        tbs=None,
        categories="   ",
    )
    key_research = TemporalAcquisitionService._default_key(
        run_id,
        "attention mechanism",
        plan_query_id=None,
        limit=10,
        sources="web",
        tbs=None,
        categories="research",
    )
    key_research_padded = TemporalAcquisitionService._default_key(
        run_id,
        "attention mechanism",
        plan_query_id=None,
        limit=10,
        sources="web",
        tbs=None,
        categories=" research ",
    )
    assert key_default == key_none == key_blank
    assert key_research == key_research_padded
    assert key_research != key_default


def test_temporal_and_planned_services_forward_categories_only_when_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = uuid4()
    now = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
    calls: list[dict[str, Any]] = []

    class _FakeDelegate:
        def __init__(self) -> None:
            self.uow_factory = _noop_uow

        def execute_search(self, _run_id, _query_text, **kwargs: Any):
            calls.append(dict(kwargs))
            return AcquisitionResult(
                search_response_id=uuid4(),
                run_id=run_id,
                query_text="attention mechanism",
                backend="firecrawl",
                status="empty",
                candidate_count=0,
                candidates=[],
                postgres_committed=True,
                search_response={"responded_at": now},
                replayed=False,
            )

    def _noop_uow():
        raise AssertionError("uow_factory should not be called in stubbed test")

    for service_cls in (
        TemporalAcquisitionService,
        DeterministicPlannedTemporalAcquisitionService,
    ):
        svc = service_cls(_FakeDelegate())
        monkeypatch.setattr(svc, "_persisted_plan_recency", lambda *_a, **_kw: None)
        monkeypatch.setattr(
            svc, "_assert_exact_replay_semantics", lambda *_a, **_kw: None
        )
        monkeypatch.setattr(
            svc,
            "_temporally_admitted_occurrences",
            lambda _r, _sr, cands, **_kw: (cands, None),
        )
        monkeypatch.setattr(
            svc,
            "_deterministically_selected_occurrences",
            lambda _r, _sr, cands, **_kw: (cands, None),
        )

        calls.clear()
        svc.execute_search(run_id, "attention mechanism", categories=None)
        svc.execute_search(run_id, "attention mechanism", categories="   ")
        svc.execute_search(run_id, "attention mechanism", categories=" research ")

        assert "categories" not in calls[0]
        assert "categories" not in calls[1]
        assert calls[2]["categories"] == "research"


def test_acquisition_service_envelope_and_replay_conflict_on_categories(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = uuid4()
    now = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
    stored_envelopes: dict[str, dict[str, Any]] = {}
    adapter_calls: list[dict[str, Any]] = []

    class _FakeAdapter:
        def search(self, query_text: str, **kwargs: Any) -> SearchAdapterResult:
            adapter_calls.append({"query_text": query_text, **kwargs})
            return SearchAdapterResult(
                raw_payload=b'{"success":true,"data":{"web":[]}}',
                http_status=200,
                provider_request_id=None,
                transport_error=None,
                transport_metadata={"attempts": 1},
                requested_at=now,
                responded_at=now,
            )

    class _FakeCursor:
        def __init__(self) -> None:
            self._last_sql = ""

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def execute(self, sql: str = "", *_a, **_kw):
            self._last_sql = sql

        def fetchone(self):
            if "pg_try_advisory_lock" in self._last_sql:
                return (True,)
            return (uuid4(), 1, "resolved")

    class _FakeSearchResponses:
        def record_search_response(
            self,
            _run_id,
            _query_text,
            _backend,
            _raw_payload,
            idempotency_key: str,
            _store,
            **kwargs: Any,
        ):
            stored_envelopes[idempotency_key] = dict(kwargs["request_envelope"])
            return {
                "id": uuid4(),
                "status": "empty",
                "result_count": 0,
                "responded_at": now,
            }

    class _FakeCandidates:
        def record_response_candidates(self, *_a, **_kw):
            return []

    class _FakeEvents:
        def append_event(self, *_a, **_kw):
            return uuid4()

    class _FakeUow:
        def __init__(self) -> None:
            self.connection = type(
                "Conn",
                (),
                {
                    "cursor": lambda _self: _FakeCursor(),
                    "commit": lambda _self: None,
                    "rollback": lambda _self: None,
                },
            )()
            self.search_responses = _FakeSearchResponses()
            self.candidates = _FakeCandidates()
            self.runs = _FakeEvents()

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def commit(self) -> None:
            return None

    svc = AcquisitionService(
        uow_factory=_FakeUow,
        blob_store=ContentAddressedBlobStore(tmp_path / "blobs"),
        search_adapter=_FakeAdapter(),
    )
    authority = AuthoritativeAcquisitionContext(
        database_url="postgresql://test",
        blob_root=tmp_path / "blobs",
        schema_heads=frozenset({"head"}),
        run_id=run_id,
        run_state="planning",
        lifecycle_revision=1,
        dry_run=False,
    )

    monkeypatch.setattr(svc, "_begin_provider_attempt", lambda *_a, **_kw: uuid4())
    monkeypatch.setattr(svc, "_revalidate_authority", lambda *_a, **_kw: None)

    def _fake_load_existing(
        _uow,
        _run_id,
        idempotency_key: str,
        request_envelope: dict[str, Any],
        _authority,
    ):
        existing = stored_envelopes.get(idempotency_key)
        if existing is None:
            return None
        if existing != dict(request_envelope):
            raise AcquisitionIdempotencyConflictError(
                "search idempotency key was used for another request"
            )
        return None

    monkeypatch.setattr(svc, "_load_existing_search", _fake_load_existing)

    svc.execute_search(
        run_id,
        "attention mechanism",
        idempotency_key="k-web",
        authority_context=authority,
        replay_existing=False,
    )
    assert "categories" not in stored_envelopes["k-web"]
    assert "categories" not in adapter_calls[-1]

    svc.execute_search(
        run_id,
        "attention mechanism",
        idempotency_key="k-research",
        categories=" research ",
        authority_context=authority,
        replay_existing=False,
    )
    assert stored_envelopes["k-research"]["categories"] == "research"
    assert adapter_calls[-1]["categories"] == "research"

    with pytest.raises(AcquisitionIdempotencyConflictError):
        svc.execute_search(
            run_id,
            "attention mechanism",
            idempotency_key="k-web",
            categories="research",
            authority_context=authority,
            replay_existing=True,
        )


def test_extract_items_and_temporal_policy_use_searxng_published_date() -> None:
    payload = {
        "success": True,
        "data": {
            "web": [
                {
                    "url": "https://arxiv.org/abs/2612.00001",
                    "title": "Recent Paper",
                    "description": "Abstract",
                    "publishedDate": "2026-12-20T00:00:00",
                    "engines": ["arxiv", "semantic scholar"],
                    "score": 2.5,
                    "category": "research",
                }
            ],
            "news": [
                {
                    "url": "https://money.usnews.com/investing/news/articles/2026-12-31/fed",
                    "title": "Fed News",
                    "snippet": "Rate decision",
                    "date": "2026-12-31T18:23:00",
                    "publishedDate": "2026-12-31T18:23:00",
                    "engines": ["qwant news"],
                    "score": 1.0,
                }
            ],
        },
    }

    items = extract_search_response_items(payload)
    assert len(items) == 2
    assert items[0]["engines"] == ["arxiv", "semantic scholar"]
    assert items[0]["score"] == 2.5
    assert items[1]["engines"] == ["qwant news"]

    now = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
    spec = {
        "temporal_scope": {
            "kind": "recent",
            "anchor_date": "2027-01-01",
            "start_date": "2026-12-01",
            "end_date": "2027-01-01",
        }
    }

    for item in items:
        published_at, signals = canonical_candidate_temporal(item)
        assert published_at is not None
        assert signals["publication_status"] == "explicit_provider_valid"
        candidate = CandidateRecord(
            candidate_id=uuid4(),
            run_id=uuid4(),
            canonical_url=item["url"],
            canonical_url_sha256="0" * 64,
            original_url=item["url"],
            title=item["title"],
            snippet=item.get("description") or item.get("snippet") or "",
            domain="example.org",
            backend="firecrawl",
            published_at=published_at,
            date_signals=signals,
            backend_metadata={
                "engines": item["engines"],
                "score": item["score"],
            },
            recurrence_count=1,
            duplicate_group_id=None,
            first_seen_at=now,
            last_seen_at=now,
            created_at=now,
            independence_assessment=None,
        )
        assessment = assess_candidate_temporal(candidate, spec, now=now)
        assert assessment.status == "eligible"
        assert assessment.publication_status == "explicit_provider_valid"


def test_url_locale_language_and_foreign_locale_detection() -> None:
    from firecrawl_skill.research_store.domain_authority import (
        is_foreign_locale_url,
        url_locale_language,
    )

    assert (
        url_locale_language("http://nginx.org/ru/docs/http/ngx_http_core_module.html")
        == "ru"
    )
    assert (
        url_locale_language(
            "https://learn.microsoft.com/cs-cz/azure/postgresql/parameters"
        )
        == "cs"
    )
    assert (
        url_locale_language(
            "https://eur-lex.europa.eu/CS/legal-content/summary/ai.html"
        )
        == "cs"
    )
    assert url_locale_language("https://www.regulation-ai.eu/cs/changes") == "cs"
    assert (
        url_locale_language("https://nginx.org/en/docs/http/ngx_http_core_module.html")
        == "en"
    )
    assert url_locale_language("https://docs.python.org/3/library/os.html") is None
    # Ambiguous country/REST segments (/uk/, /uk/en/, /uk-en/, /id/) are not foreign.
    assert url_locale_language("https://www.theguardian.com/uk/technology") is None
    assert url_locale_language("https://www.deloitte.com/uk/en/services.html") == "en"
    assert url_locale_language("https://www.ibm.com/uk-en/cloud") == "en"
    assert url_locale_language("https://example.org/id/12345") is None
    assert url_locale_language("https://example.org/uk-ua/docs") == "uk"
    assert url_locale_language("https://example.org/id-id/docs") == "id"

    assert is_foreign_locale_url(
        "http://nginx.org/ru/docs/http/ngx_http_core_module.html"
    )
    assert is_foreign_locale_url("https://learn.microsoft.com/cs-cz/azure/postgresql")
    assert is_foreign_locale_url("https://example.org/uk-ua/docs")
    assert not is_foreign_locale_url("https://www.theguardian.com/uk/technology")
    assert not is_foreign_locale_url("https://www.deloitte.com/uk/en/services.html")
    assert not is_foreign_locale_url("https://www.ibm.com/uk-en/cloud")
    assert not is_foreign_locale_url("https://example.org/id/12345")
    assert not is_foreign_locale_url(
        "https://nginx.org/en/docs/http/ngx_http_core_module.html"
    )
    assert not is_foreign_locale_url("https://docs.python.org/3/library/os.html")


def test_cross_process_search_pacer_enforces_lock_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    from firecrawl_skill.research_store.acquisition.adapters.bounded_firecrawl import (
        _pace_search_if_configured,
    )

    lock_file = tmp_path / "pace.lock"
    monkeypatch.setenv("FIRECRAWL_SEARCH_MIN_INTERVAL_SECONDS", "0.15")
    monkeypatch.setenv("FIRECRAWL_SEARCH_PACE_LOCK_PATH", str(lock_file))

    t0 = time.monotonic()
    _pace_search_if_configured()
    _pace_search_if_configured()
    elapsed = time.monotonic() - t0
    assert elapsed >= 0.14
    assert lock_file.exists() and float(lock_file.read_text().strip()) > 0


def test_conjunctive_month_year_chain_stripping_and_empty_query_relaxation() -> None:
    from firecrawl_skill.research_store.query_policy import (
        relax_empty_query,
        strip_conjunctive_month_year_chains,
    )

    # Conjunctive multi-month chains are stripped.
    assert (
        strip_conjunctive_month_year_chains(
            "major AI regulation court ruling December 2026 January 2027"
        )
        == "major AI regulation court ruling"
    )
    # Historical years, regulation IDs, and single month-year dates stay intact.
    assert (
        strip_conjunctive_month_year_chains("2022 FIFA World Cup final score")
        == "2022 FIFA World Cup final score"
    )
    assert (
        strip_conjunctive_month_year_chains(
            '"Regulation (EU) 2024/1689" Article 5 prohibited practices'
        )
        == '"Regulation (EU) 2024/1689" Article 5 prohibited practices'
    )
    assert (
        strip_conjunctive_month_year_chains("IAU Saturn moons announcement March 2026")
        == "IAU Saturn moons announcement March 2026"
    )

    # Empty-search relaxation: Step 1 unquotes & strips month-year suffixes.
    assert (
        relax_empty_query(
            'site:redis.io "databases 16" "port 6379" redis.conf defaults'
        )
        == "site:redis.io databases 16 port 6379 redis.conf defaults"
    )
    # Step 2 drops site: when no quotes/dates remain.
    assert (
        relax_empty_query("site:reuters.com AI copyright ruling")
        == "AI copyright ruling"
    )
    # Already-broad queries return None so unanswerable queries do not retry.
    assert relax_empty_query("Redis release codename 2031 roadmap") is None
    assert relax_empty_query("Regulation (EU) 2024/1689 Article 5") is None
    assert relax_empty_query("site:reuters.com") is None
    assert relax_empty_query('site:redis.io "March 2026"') != "site:redis.io"
    assert relax_empty_query('redis defaults -"spam phrase"') == "redis defaults"


def test_planned_acquisition_empty_relaxation_omits_plan_ids_and_defer_selection() -> (
    None
):
    """Verify relaxed empty-search retry clears plan IDs, omits defer_selection when non-batch, and ignores failed attempts."""
    from types import SimpleNamespace

    from firecrawl_skill.research_store.planned_acquisition import (
        _maybe_retry_relaxed_empty_search,
    )

    calls: list[dict[str, Any]] = []

    class _NonBatchAcquisitionStub:
        def __init__(self, status: str, count: int) -> None:
            self._status = status
            self._count = count

        def execute_search(
            self,
            run_id: Any,
            query_text: str,
            *,
            backend: str,
            plan_id: Any,
            plan_query_id: Any,
            idempotency_key: str,
            limit: int,
            selection_limit: int,
            **kwargs: Any,
        ) -> Any:
            assert "defer_selection" not in kwargs
            calls.append(
                {
                    "query_text": query_text,
                    "plan_id": plan_id,
                    "plan_query_id": plan_query_id,
                    "idempotency_key": idempotency_key,
                    "kwargs": kwargs,
                }
            )
            return SimpleNamespace(status=self._status, candidate_count=self._count)

    initial = SimpleNamespace(status="empty", candidate_count=0)
    executed: set[str] = {'site:redis.io "databases 16" "port 6379"'}
    out = _maybe_retry_relaxed_empty_search(
        acquisition_service=_NonBatchAcquisitionStub("succeeded", 5),
        run_id=uuid4(),
        query_text='site:redis.io "databases 16" "port 6379"',
        initial_result=initial,  # type: ignore[arg-type]
        idempotency_key="acquire:k1",
        limit=10,
        selection_limit=10,
        batch_selection=False,
        extra_search_kwargs={"sources": "web,news"},
        executed_queries=executed,
    )
    assert out.status == "succeeded" and out.candidate_count == 5
    assert len(calls) == 1
    assert calls[0]["query_text"] == "site:redis.io databases 16 port 6379"
    assert calls[0]["plan_id"] is None
    assert calls[0]["plan_query_id"] is None
    assert calls[0]["idempotency_key"] == "acquire:k1:relaxed"
    assert "site:redis.io databases 16 port 6379" in executed

    # Failed transport attempt must NOT consume an executed_queries slot.
    executed_fail: set[str] = {"site:reuters.com AI copyright ruling"}
    out_fail = _maybe_retry_relaxed_empty_search(
        acquisition_service=_NonBatchAcquisitionStub("failed", 0),
        run_id=uuid4(),
        query_text="site:reuters.com AI copyright ruling",
        initial_result=initial,  # type: ignore[arg-type]
        idempotency_key="acquire:k2",
        limit=10,
        selection_limit=10,
        batch_selection=False,
        extra_search_kwargs={},
        executed_queries=executed_fail,
    )
    assert out_fail is initial
    assert "AI copyright ruling" not in executed_fail
