"""Scrape retries and rejection of unusable provider responses."""

from __future__ import annotations
import json
import os
import time
from pathlib import Path
from typing import Any
import pytest
from firecrawl_skill.research_store.acquisition.adapters.bounded_firecrawl import (
    BoundedFirecrawlSearchAdapter,
    search_got_no_reply,
)
from firecrawl_skill.research_store.provider_preflight import (
    ExtractionDeadlinePolicy,
)
from firecrawl_skill.research_store.acquisition.models import ScrapeTransportResult
from firecrawl_skill.research_store.acquisition.provider_response import (
    assess_scrape_transport_result,
)
from firecrawl_skill.research_store.provider_preflight import CandidatePreflightChecker


def _firecrawl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> Path:
    """Put a stand-in for the Firecrawl command on the path; return its call log."""
    calls = tmp_path / "calls"
    command = tmp_path / "firecrawl"
    command.write_text(
        "#!/usr/bin/env python3\nimport json, os, sys, time\n"
        f"with open({str(calls)!r}, 'a') as log: log.write(f'{{os.getpid()}}\\n')\n"
        f"number = len(open({str(calls)!r}).readlines())\n"
        "page = {'markdown': '# kept', 'metadata': {'statusCode': 200}}\n" + body
    )
    command.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    return calls


def _read(limit: float) -> Any:
    policy = ExtractionDeadlinePolicy(page_timeout_seconds=limit)
    adapter = BoundedFirecrawlSearchAdapter(deadline_policy=policy)
    return adapter.scrape_url("https://example.test/page").transport_metadata


def test_a_page_that_runs_out_of_time_is_requested_once_and_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _firecrawl(tmp_path, monkeypatch, "time.sleep(20)\n")
    result = _read(1)
    assert result["attempts"] == 1
    assert result["preflight"]["classification"] == "timeout"
    assert "no result within 1 s" in result["preflight"]["reason"]
    (pid,) = calls.read_text().split()
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid), 0)


def test_a_page_may_be_silent_until_its_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _firecrawl(tmp_path, monkeypatch, "time.sleep(1.5); print(json.dumps(page))\n")
    assert _read(10)["preflight"]["classification"] == "suitable"
    assert ExtractionDeadlinePolicy().page_timeout_seconds > 31


def test_retries_share_the_limit_of_the_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    failing = "print('read ECONNRESET', file=sys.stderr); sys.exit(1)\n"
    calls = _firecrawl(tmp_path, monkeypatch, "time.sleep(0.7)\n" + failing)
    started = time.monotonic()
    _read(1)
    assert time.monotonic() - started < 1.9
    assert len(calls.read_text().split()) == 2


def test_a_dropped_connection_is_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    failing = "print('read ECONNRESET', file=sys.stderr); sys.exit(1)\n"
    body = f"if number == 1:\n    {failing}print(json.dumps(page))\n"
    _firecrawl(tmp_path, monkeypatch, body)
    result = _read(10)
    assert (result["attempts"], result["preflight"]["classification"]) == (
        2,
        "suitable",
    )


def test_a_page_without_text_is_not_requested_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = "page['markdown'] = ''; print(json.dumps(page))\n"
    calls = _firecrawl(tmp_path, monkeypatch, body)
    assert _read(10)["preflight"]["classification"] == "empty_content"
    assert len(calls.read_text().split()) == 1


def test_a_search_that_runs_out_of_time_is_run_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _firecrawl(tmp_path, monkeypatch, "time.sleep(20)\n")
    policy = ExtractionDeadlinePolicy(page_timeout_seconds=1)
    result = BoundedFirecrawlSearchAdapter(deadline_policy=policy).search("anything")
    assert search_got_no_reply(result.transport_error or "")
    assert len(calls.read_text().split()) == 1


def _assess(
    payload: object,
    *,
    request_format: str = "markdown",
):
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
    return assess_scrape_transport_result(
        ScrapeTransportResult(raw_payload=raw),
        CandidatePreflightChecker(),
        effective_format=request_format,
    )


def test_zero_exit_observed_406_empty_markdown_is_http_failure() -> None:
    assessment = _assess(
        {
            "markdown": "",
            "metadata": {"statusCode": 406, "error": "Not Acceptable"},
        }
    )

    assert assessment.suitable is False
    assert assessment.classification == "http_error"
    assert assessment.failure_class == "http_error"
    assert assessment.transport.http_status == 406


def test_explicit_provider_error_without_http_failure_is_rejected() -> None:
    assessment = _assess(
        {
            "markdown": "# Provider returned a body",
            "metadata": {"error": "upstream rejected request"},
        }
    )

    assert assessment.suitable is False
    assert assessment.classification == "provider_error"
    assert assessment.reason_code == "provider_transport_error"
    assert assessment.failure_class == "malformed"


def test_provider_content_type_is_normalized_into_shared_preflight() -> None:
    assessment = _assess(
        {
            "markdown": "non-empty payload",
            "metadata": {"statusCode": 200, "contentType": "application/zip"},
        }
    )

    assert assessment.suitable is False
    assert assessment.classification == "unsupported_content_type"
    assert assessment.failure_class == "unsupported_format"


def test_structured_provider_envelope_without_content_is_empty() -> None:
    assessment = _assess({"data": {"web": [{"metadata": {"statusCode": 200}}]}})

    assert assessment.suitable is False
    assert assessment.classification == "empty_content"
    assert assessment.failure_class == "empty_content"


def test_requested_structured_json_remains_usable_content_without_adapter_metadata() -> (
    None
):
    assessment = _assess(
        {"result": {"answer": 42}, "error": "domain field, not provider failure"},
        request_format="json",
    )

    assert assessment.suitable is True
    assert assessment.classification == "suitable"
    assert assessment.failure_class == "none"


def test_json_is_not_reinterpreted_as_structured_content_for_markdown_request() -> None:
    assessment = _assess({"answer": 42})

    assert assessment.suitable is False
    assert assessment.classification == "empty_content"


def test_raw_markdown_still_passes_shared_suitability_policy() -> None:
    assessment = _assess(b"# Useful direct scrape\n\nAuthoritative content.")

    assert assessment.suitable is True
    assert assessment.classification == "suitable"
