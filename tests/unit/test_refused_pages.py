"""Pages that refuse Firecrawl and are read through another browser service."""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from firecrawl_skill.research_store.acquisition.adapters.bounded_firecrawl import (
    BoundedFirecrawlSearchAdapter,
)
from firecrawl_skill.research_store.provider_preflight import extract_markdown

PAGE = "https://www.example.test/docs/page"
LONG = "<p>" + "One more sentence of a real page. " * 60 + "</p>"
REFUSED = "print(json.dumps({'markdown': 'No', 'metadata': {'statusCode': 403}}))"


class Service:
    def __init__(self) -> None:
        self.asked: list[dict[str, Any]] = []
        self.status = 200
        self.wait = 0.0
        self.raw: bytes | None = None
        self.reply: Any = _solved(
            "<head><title>T</title></head><p>The text.</p>" + LONG
        )


def _solved(html: str, status: int = 200, url: str = PAGE) -> dict[str, Any]:
    return {
        "status": "ok",
        "solution": {"status": status, "url": url, "response": html},
    }


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> Iterator[Service]:
    state = Service()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            size = int(self.headers["Content-Length"])
            state.asked.append(json.loads(self.rfile.read(size)))
            time.sleep(state.wait)
            if state.raw is not None:
                self.wfile.write(state.raw)
                return
            data = json.dumps(state.reply).encode()
            self.send_response(state.status)
            self.end_headers()
            try:
                self.wfile.write(data)
            except OSError:
                pass

        def log_message(self, *_args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("PAGE_FALLBACK_URL", f"http://127.0.0.1:{server.server_port}/v1")
    monkeypatch.delenv("PAGE_FALLBACK_EXCLUDE", raising=False)
    yield state
    server.shutdown()
    server.server_close()


@pytest.fixture
def firecrawl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A Firecrawl that answers a page read with ``body`` and can convert HTML."""

    def install(body: str) -> None:
        command = tmp_path / "firecrawl"
        command.write_text(
            "#!/usr/bin/env python3\nimport json, sys\n"
            "if sys.argv[1] == 'parse':\n"
            "    html = open(sys.argv[2]).read()\n"
            "    title = html.partition('<title>')[2].partition('</title>')[0]\n"
            "    print(json.dumps({'markdown': html, 'rawHtml': html, 'metadata':"
            " {'title': title, 'url': 'https://parser.test/x', 'statusCode': 200}}))\n"
            f"else:\n    {body}\n"
        )
        command.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")

    return install


def _read(url: str = PAGE) -> tuple[dict[str, Any], dict[str, Any], str]:
    result = BoundedFirecrawlSearchAdapter().scrape_url(
        url, include_temporal_sidecar=True
    )
    metadata = dict(result.transport_metadata)
    data = json.loads(result.raw_payload)
    return metadata, metadata["preflight"], extract_markdown(data) or ""


@pytest.mark.parametrize(
    "body",
    [
        REFUSED,
        "print(json.dumps({'markdown': 'Just a moment', 'metadata': {}}))",
        "sys.exit('Error: All scraping engines failed to retrieve content')",
    ],
    ids=["403", "challenge", "no engine worked"],
)
def test_a_refused_page_is_read_by_the_other_service(
    service: Service, firecrawl: Any, body: str
) -> None:
    firecrawl(body)
    metadata, outcome, text = _read()
    assert outcome["classification"] == "suitable"
    assert metadata["read_by"] == "page_fallback"
    assert "The text." in text
    (asked,) = service.asked
    assert (asked["cmd"], asked["url"]) == ("request.get", PAGE)


@pytest.mark.parametrize(
    "body",
    [
        "print(json.dumps({'markdown': 'Text', 'metadata': {'statusCode': 200}}))",
        "print(json.dumps({'markdown': 'No', 'metadata': {'statusCode': 404}}))",
        "sys.exit('Error: Request failed with status code 502')",
        "sys.exit('Error: connect ECONNREFUSED 127.0.0.1:3002')",
    ],
    ids=["readable", "missing", "no reply", "Firecrawl down"],
)
def test_other_pages_are_not_sent_there(
    service: Service, firecrawl: Any, body: str
) -> None:
    firecrawl(body)
    metadata, _, _ = _read()
    assert service.asked == []
    assert "read_by" not in metadata


def test_the_page_keeps_its_own_address(service: Service, firecrawl: Any) -> None:
    firecrawl(REFUSED)
    service.reply = _solved(
        "<HEAD lang='en'></HEAD>" + LONG, url="https://example.test/new"
    )
    result = BoundedFirecrawlSearchAdapter().scrape_url(PAGE)
    (page,) = json.loads(result.raw_payload)["data"]["web"]
    assert page["url"] == page["metadata"]["url"] == "https://example.test/new"
    assert page["metadata"]["sourceURL"] == PAGE
    # Without this, links on the page would point at the converter.
    assert (
        "<HEAD lang='en'><base href=\"https://example.test/new\">" in page["markdown"]
    )


def test_a_base_address_set_by_the_page_is_kept(
    service: Service, firecrawl: Any
) -> None:
    firecrawl(REFUSED)
    service.reply = _solved("<head><base href='/other/'></head>" + LONG)
    _, _, text = _read()
    assert '<base href="https://www.example.test/other/">' in text


@pytest.mark.parametrize(
    ("reply", "status"),
    [
        (_solved("<title>Client Challenge</title>"), 200),
        (_solved("Verify you are human"), 200),
        (_solved(LONG, status=403), 200),
        (_solved("", status=200), 200),
        (_solved(LONG, url="file:///etc/passwd"), 200),
        (_solved("<h1>Page Unavailable</h1>Call our support team."), 200),
        (_solved("<script src='resource://pdf.js/build/pdf.mjs'>" + LONG), 200),
        ({"detail": "Timed out while solving the challenge"}, 408),
        ({"status": "error", "message": "no"}, 200),
        (["odd"], 200),
        ({"status": "ok", "solution": "odd"}, 200),
        ({"status": "ok", "solution": {"status": "x", "url": 5, "response": 7}}, 200),
    ],
)
def test_what_is_not_the_page_is_refused(
    service: Service, firecrawl: Any, reply: Any, status: int
) -> None:
    firecrawl(REFUSED)
    service.reply, service.status = reply, status
    metadata, outcome, text = _read()
    assert outcome["classification"] == "http_error"
    assert outcome["http_status"] == 403
    assert outcome["reason"].startswith("HTTP status 403 is not extraction-suitable")
    assert "other service" in outcome["reason"]
    assert "read_by" not in metadata
    assert text == "No"
    assert len(service.asked) == 1


@pytest.mark.parametrize(
    "raw",
    [
        b"this is not HTTP\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nff\r\n{",
        b"HTTP/1.1 200 OK\r\nContent-Length: 90\r\n\r\n{",
        b"",
    ],
)
def test_a_broken_reply_leaves_the_page_unread(
    service: Service, firecrawl: Any, raw: bytes
) -> None:
    firecrawl(REFUSED)
    service.raw = raw
    metadata, outcome, _ = _read()
    assert outcome["http_status"] == 403
    assert "other service" in outcome["reason"]
    assert "read_by" not in metadata


def test_it_stops_at_its_time_limit(
    service: Service, firecrawl: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    firecrawl(REFUSED)
    monkeypatch.setenv("PAGE_FALLBACK_TIMEOUT_SECONDS", "1")
    service.wait = 5
    result = BoundedFirecrawlSearchAdapter().scrape_url(PAGE)
    # The record covers the whole wait.
    assert 1 <= (result.responded_at - result.requested_at).total_seconds() < 3
    assert result.transport_metadata["preflight"]["http_status"] == 403
    assert len(service.asked) == 1
    assert service.asked[0]["maxTimeout"] <= 1000


def test_a_service_that_is_down_changes_nothing(
    firecrawl: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    firecrawl(REFUSED)
    monkeypatch.setenv("PAGE_FALLBACK_URL", "http://127.0.0.1:9/v1")
    _, outcome, _ = _read()
    assert (outcome["classification"], outcome["http_status"]) == ("http_error", 403)
    assert outcome["terminal"] is True


@pytest.mark.parametrize(
    ("excluded", "asked"),
    [
        ("example.test", 0),
        ("other.test, WWW.Example.Test", 0),
        ("ample.test", 1),
        ("docs.example.test", 1),
        ("example.test.", 0),
        (" , ", 1),
    ],
)
def test_sites_can_be_excluded(
    service: Service,
    firecrawl: Any,
    monkeypatch: pytest.MonkeyPatch,
    excluded: str,
    asked: int,
) -> None:
    firecrawl(REFUSED)
    monkeypatch.setenv("PAGE_FALLBACK_EXCLUDE", excluded)
    _read()
    assert len(service.asked) == asked


def test_a_page_that_leads_to_an_excluded_site_is_not_used(
    service: Service, firecrawl: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    firecrawl(REFUSED)
    service.reply = _solved(f"<p>The text.</p>{LONG}", url="https://a.other.test./x")
    monkeypatch.setenv("PAGE_FALLBACK_EXCLUDE", "other.test")
    metadata, outcome, _ = _read()
    assert outcome["http_status"] == 403
    assert "read_by" not in metadata


def test_page_fallback_aborts_immediately_on_4xx_without_parsing(
    service: Service, firecrawl: Any
) -> None:
    """When the fallback browser itself gets HTTP 403/404, skip firecrawl parse."""
    parse_called = False

    def fail_parse(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal parse_called
        parse_called = True
        raise AssertionError("firecrawl parse should not be called on 4xx")

    service.reply = _solved("Forbidden", status=403)
    firecrawl(REFUSED)
    adapter = BoundedFirecrawlSearchAdapter()
    assert adapter.page_fallback is not None
    with pytest.raises(Exception, match="HTTP status 403"):
        adapter.page_fallback.read(PAGE, fail_parse)
    assert not parse_called


@pytest.mark.parametrize("status_code", [401, 404, 410])
def test_terminal_4xx_fails_in_single_attempt_without_fallback(
    service: Service, firecrawl: Any, status_code: int
) -> None:
    """Terminal 401/404/410 never retry and never invoke the fallback browser."""
    firecrawl(
        f"print(json.dumps({{'markdown': 'Error', 'metadata': {{'statusCode': {status_code}}}}}))"
    )
    adapter = BoundedFirecrawlSearchAdapter()
    result = adapter.scrape_url(PAGE)

    assert not service.asked
    assert result.http_status == status_code
    assert result.transport_metadata["attempts"] == 1
    preflight = result.transport_metadata["preflight"]
    assert preflight["classification"] == "http_error"
    assert preflight["terminal"] is True
    assert str(status_code) in preflight["reason"]


def test_default_fallback_excludes_hard_403_forums_and_uses_12s_timeout(
    service: Service, firecrawl: Any
) -> None:
    firecrawl(REFUSED)
    adapter = BoundedFirecrawlSearchAdapter()
    assert adapter.page_fallback is not None
    assert adapter.page_fallback.timeout_seconds == 12.0
    assert not adapter.page_fallback.allows("https://stackoverflow.com/questions/1")
    assert not adapter.page_fallback.allows("https://unix.stackexchange.com/q/1")
    assert adapter.page_fallback.allows("https://docs.python.org/3/")

    adapter.scrape_url("https://stackoverflow.com/questions/1")
    assert len(service.asked) == 0


def test_fallback_circuit_breaker_skips_repeat_attempts_on_same_host(
    service: Service, firecrawl: Any
) -> None:
    service.reply = _solved("Forbidden", status=403)
    firecrawl(REFUSED)
    adapter = BoundedFirecrawlSearchAdapter()

    adapter.scrape_url("https://blocked.example/page-1")
    adapter.scrape_url("https://blocked.example/page-2")
    adapter.scrape_url("https://other.example/page-1")

    assert [req["url"] for req in service.asked] == [
        "https://blocked.example/page-1",
        "https://other.example/page-1",
    ]


def test_concurrent_fallback_probe_serializes_per_registrable_domain(
    service: Service, firecrawl: Any
) -> None:
    """4 concurrent threads on sibling subdomains trigger at most 1 failing fallback."""
    from concurrent.futures import ThreadPoolExecutor

    from firecrawl_skill.research_store.acquisition.adapters.bounded_firecrawl import (
        _registrable_domain,
    )

    assert _registrable_domain("https://www150.statcan.gc.ca/a") == "statcan.gc.ca"
    assert _registrable_domain("https://www12.statcan.gc.ca/b") == "statcan.gc.ca"
    assert _registrable_domain("https://www.olympics.com/x") == "olympics.com"

    service.reply = _solved("Forbidden", status=403)
    firecrawl(REFUSED)
    adapter = BoundedFirecrawlSearchAdapter()

    urls = [
        "https://www150.statcan.gc.ca/page-1",
        "https://www12.statcan.gc.ca/page-2",
        "https://www.statcan.gc.ca/page-3",
        "https://data.statcan.gc.ca/page-4",
    ]
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(adapter.scrape_url, urls))

    assert len(service.asked) == 1


@pytest.mark.parametrize("status", [403, 429])
def test_concurrent_siblings_make_only_one_firecrawl_attempt_after_refusal(
    service: Service, status: int
) -> None:
    service.reply = _solved("Forbidden", status=403)
    urls = [f"https://{host}.blocked.example/page" for host in ("www", "kids", "docs")]
    start = threading.Barrier(len(urls))
    sibling_called = threading.Event()
    calls: list[str] = []
    reply = json.dumps({"markdown": "No", "metadata": {"statusCode": status}}).encode()

    def run_command(cmd: list[str], *, timeout: float) -> tuple[int, bytes, str]:
        calls.append(cmd[2])
        if len(calls) > 1:
            sibling_called.set()
        sibling_called.wait(0.5)
        return 0, reply, ""

    adapter = BoundedFirecrawlSearchAdapter(runner=run_command)

    def scrape(url: str) -> None:
        start.wait(5)
        adapter.scrape_url(url)

    with ThreadPoolExecutor(max_workers=len(urls)) as pool:
        list(pool.map(scrape, urls))

    assert len(calls) == 1
    assert len(service.asked) == (1 if status == 403 else 0)

    skipped = adapter.scrape_url("https://www.blocked.example/later")
    assert (
        skipped.transport_metadata["preflight"]["reason_code"]
        == "domain_scrape_blocked"
    )
    assert skipped.http_status is None
    assert len(calls) == 1


def test_required_exact_source_is_read_after_a_sibling_refusal(
    service: Service, firecrawl: Any
) -> None:
    service.reply = _solved("Forbidden", status=403)
    firecrawl(
        "status = 200 if sys.argv[2].endswith('/exact') else 403\n"
        "    print(json.dumps({'markdown': 'Evidence ' * 200, 'metadata': {'statusCode': status}}))"
    )
    adapter = BoundedFirecrawlSearchAdapter()
    adapter.scrape_url("https://www.example.test/discovered")

    result = adapter.scrape_url("https://docs.example.test/exact", exact_source=True)

    assert result.http_status == 200
    assert result.transport_metadata["preflight"]["classification"] == "suitable"


@pytest.mark.parametrize("suffix", ["github.io", "gov.uk"])
def test_a_hard_refusal_does_not_block_other_tenants(
    service: Service, firecrawl: Any, suffix: str
) -> None:
    service.reply = _solved("Forbidden", status=403)
    firecrawl(
        "status = 403 if 'alpha.' in sys.argv[2] else 200\n"
        "    print(json.dumps({'markdown': 'Evidence ' * 200, 'metadata': {'statusCode': status}}))"
    )
    adapter = BoundedFirecrawlSearchAdapter()
    assert adapter.scrape_url(f"https://alpha.{suffix}/one").http_status == 403
    sibling = adapter.scrape_url(f"https://docs.alpha.{suffix}/two")
    assert (
        sibling.transport_metadata["preflight"]["reason_code"]
        == "domain_scrape_blocked"
    )
    assert adapter.scrape_url(f"https://beta.{suffix}/three").http_status == 200


def test_healthy_domain_runs_sibling_scrapes_in_parallel() -> None:
    siblings = threading.Barrier(2)
    reply = json.dumps(
        {"markdown": "Evidence " * 200, "metadata": {"statusCode": 200}}
    ).encode()

    def run_command(cmd: list[str], *, timeout: float) -> tuple[int, bytes, str]:
        if not cmd[2].endswith("/probe"):
            siblings.wait(5)
        return 0, reply, ""

    adapter = BoundedFirecrawlSearchAdapter(runner=run_command)
    assert adapter.scrape_url("https://www.example.test/probe").http_status == 200
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                adapter.scrape_url,
                ["https://www.example.test/one", "https://docs.example.test/two"],
            )
        )

    assert [result.http_status for result in results] == [200, 200]


def test_siblings_do_not_serialize_after_the_provider_stops_replying() -> None:
    siblings = threading.Barrier(2)

    def run_command(cmd: list[str], *, timeout: float) -> tuple[int, bytes, str]:
        if not cmd[2].endswith("/probe"):
            siblings.wait(2)
        return 1, b"", "Request failed with status code 503"

    adapter = BoundedFirecrawlSearchAdapter(runner=run_command)
    adapter.scrape_url("https://www.example.test/probe")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                adapter.scrape_url,
                ["https://www.example.test/a", "https://docs.example.test/b"],
            )
        )
    assert all(
        "status code 503" in (result.transport_error or "") for result in results
    )


def test_fallback_skipped_when_firecrawl_already_burned_budget(
    service: Service, firecrawl: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from firecrawl_skill.research_store.acquisition.adapters import (
        bounded_firecrawl as bf,
    )

    service.reply = _solved(f"<p>Recovered</p>{LONG}")
    firecrawl(REFUSED)
    adapter = BoundedFirecrawlSearchAdapter()

    orig = adapter._firecrawl_page

    def slow_firecrawl(*args: Any, **kwargs: Any) -> Any:
        res = orig(*args, **kwargs)
        return type(res)(
            raw_payload=res.raw_payload,
            http_status=res.http_status,
            provider_request_id=res.provider_request_id,
            transport_error=res.transport_error,
            transport_metadata={
                **res.transport_metadata,
                "elapsed_seconds": bf.MAX_FIRECRAWL_ELAPSED_FOR_FALLBACK_SECONDS + 1.0,
            },
            requested_at=res.requested_at,
            responded_at=res.responded_at,
        )

    monkeypatch.setattr(adapter, "_firecrawl_page", slow_firecrawl)
    adapter.scrape_url("https://slow403.example/page")
    assert len(service.asked) == 0


def test_fallback_timeout_is_clamped_by_remaining_combined_budget(
    service: Service, firecrawl: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    service.reply = _solved(f"<p>Recovered</p>{LONG}")
    firecrawl(REFUSED)
    adapter = BoundedFirecrawlSearchAdapter()
    orig = adapter._firecrawl_page

    def mid_firecrawl(*args: Any, **kwargs: Any) -> Any:
        res = orig(*args, **kwargs)
        return type(res)(
            raw_payload=res.raw_payload,
            http_status=res.http_status,
            provider_request_id=res.provider_request_id,
            transport_error=res.transport_error,
            transport_metadata={**res.transport_metadata, "elapsed_seconds": 17.0},
            requested_at=res.requested_at,
            responded_at=res.responded_at,
        )

    monkeypatch.setattr(adapter, "_firecrawl_page", mid_firecrawl)
    adapter.scrape_url("https://mid403.example/page")
    # 22.0 - 17.0 = 5.0s clamped budget -> maxTimeout = int(5.0 * 1000 * 0.85) = 4250ms.
    assert len(service.asked) == 1
    assert service.asked[0]["maxTimeout"] == 4250


def test_transport_breaker_excludes_outage_no_reply_and_refused_firecrawl(
    service: Service, firecrawl: Any
) -> None:
    # A subsequent failure after a working fallback must not suppress the next page.
    firecrawl(
        "import sys; sys.stderr.write('All scraping engines failed'); sys.exit(1)"
    )
    adapter = BoundedFirecrawlSearchAdapter()
    for index, status in enumerate([200, 403, 200]):
        url = f"https://engines.example/p{index}"
        service.reply = _solved(f"<p>Recovered</p>{LONG}", status=status, url=url)
        result = adapter.scrape_url(url)
        assert (result.transport_metadata.get("read_by") == "page_fallback") == (
            status == 200
        )
    assert len(service.asked) == 3


@pytest.mark.parametrize("status", [429, 503])
def test_service_error_does_not_block_a_later_scrape(status: int) -> None:
    from firecrawl_skill.research_store.acquisition.adapters.bounded_firecrawl import (
        firecrawl_gave_no_reply,
        firecrawl_is_unreachable,
    )

    def run_command(cmd: list[str], *, timeout: float) -> tuple[int, bytes, str]:
        return 1, b"", f"Request failed with status code {status}"

    adapter = BoundedFirecrawlSearchAdapter(runner=run_command)
    detect_error = (
        firecrawl_is_unreachable if status == 429 else firecrawl_gave_no_reply
    )
    assert detect_error(
        adapter.scrape_url("https://gateway.example/p1").transport_error
    )
    assert detect_error(
        adapter.scrape_url("https://gateway.example/p2").transport_error
    )
