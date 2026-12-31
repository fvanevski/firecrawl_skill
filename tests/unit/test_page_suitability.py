"""Pages that load but hold no evidence are refused; real pages are kept."""

from __future__ import annotations

import json
from typing import Any

import pytest

from firecrawl_skill.research_store.acquisition.adapters.bounded_firecrawl import (
    BoundedFirecrawlSearchAdapter,
)
from firecrawl_skill.research_store.acquisition.adapters.firecrawl_scrape import (
    FirecrawlDirectScrapeAdapter,
)
from firecrawl_skill.research_store.domain import SearchAdapterResult
from firecrawl_skill.research_store.provider_preflight import (
    CandidatePreflightChecker,
    ProviderCommandResult,
    extract_response_metadata,
    page_fetch_url,
    storable,
)


def _check(markdown: str, title: str = "", status: int = 200) -> Any:
    return CandidatePreflightChecker().check(
        SearchAdapterResult(
            raw_payload=json.dumps(
                {"markdown": markdown, "metadata": {"title": title}}
            ).encode(),
            http_status=status,
        )
    )


@pytest.mark.parametrize(
    ("title", "markdown"),
    [
        (
            "pubmed.ncbi.nlm.nih.gov",
            (
                "Cookies must be enabled\n=======================\n\nEnable cookies for "
                "pubmed.ncbi.nlm.nih.gov and reload this page to continue."
            ),
        ),
        (
            "",
            (
                "You've been blocked by network security.\n\nIf you think you've been "
                "blocked by mistake, file a ticket below and we'll look into it."
            ),
        ),
        (
            "Client Challenge",
            (
                "A required part of this site couldn’t load. This may be due to a "
                "browser extension, network issues, or browser settings."
            ),
        ),
        (
            "Just a moment...",
            (
                "Security check required\n\nWe've detected unusual activity from your "
                "network. To continue, complete the security check below."
            ),
        ),
        (
            "Page restricted",
            (
                "Your browser is outdated\n====\n\nUpdate your browser to view "
                "ScienceDirect correctly."
            ),
        ),
        ("", "Please enable JavaScript and cookies to continue"),
    ],
)
def test_block_and_cookie_pages_are_refused(title: str, markdown: str) -> None:
    outcome = _check(markdown, title)

    assert outcome.classification == "anti_bot"
    assert outcome.terminal


@pytest.mark.parametrize(
    ("title", "markdown"),
    [
        (
            "Reddit - The heart of the internet",
            (
                "Page not found\n==============\n\n![icon](https://i.redd.it/"
                + "x" * 2000
                + ".png)\n\nGet the Reddit app to continue."
            ),
        ),
        ("404 Not Found", "The document has moved or was removed."),
        ("Docs", "# 404\n\nWe could not find that page."),
    ],
)
def test_not_found_pages_sent_with_status_200_are_refused(
    title: str, markdown: str
) -> None:
    outcome = _check(markdown, title)

    assert outcome.classification == "http_error"
    assert outcome.reason_code == "not_found_page"
    assert outcome.terminal


@pytest.mark.parametrize(
    ("title", "markdown"),
    [
        (
            "CAPTCHA - Wikipedia",
            (
                "A CAPTCHA asks users to verify you are human. Cloudflare Turnstile is a "
                "challenge. Sites show 'checking your browser' first. "
            )
            * 40,
        ),
        (
            "429 Too Many Requests",
            "The server asks the client to slow down. Enable cookies if asked. " * 40,
        ),
        ("Redis", "The default port is 6379."),
        ("HTTP errors", "Return 404 when a page is not found, and 403 when refused."),
        ("Cookies", "Cookies store session data. The browser sends them back."),
    ],
)
def test_real_pages_are_kept(title: str, markdown: str) -> None:
    assert _check(markdown, title).classification == "suitable"


@pytest.mark.parametrize(
    ("url", "fetched"),
    [
        (
            "https://github.com/redis/redis/blob/unstable/redis.conf",
            "https://github.com/redis/redis/raw/unstable/redis.conf",
        ),
        (
            "https://github.com/o/r/blob/feature/x/a%20b.md?plain=1#L10-L20",
            "https://github.com/o/r/raw/feature/x/a%20b.md",
        ),
        (
            "https://gitlab.com/group/sub/repo/-/blob/main/README.md",
            "https://gitlab.com/group/sub/repo/-/raw/main/README.md",
        ),
    ],
)
def test_code_host_file_pages_are_fetched_as_raw_files(url: str, fetched: str) -> None:
    assert page_fetch_url(url) == fetched


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/redis/redis",
        "https://github.com/redis/redis/issues/1",
        "https://github.com/redis/redis/tree/unstable/src",
        "https://github.com/redis/redis/blob/unstable",
        "https://example.com/a/b/blob/main/file.txt",
        "https://github.com.evil.test/a/b/blob/main/file.txt",
        "https://user:secret@github.com/a/b/blob/main/file.txt",
        "https://docs.python.org/3/library/pathlib.html",
    ],
)
def test_other_pages_are_fetched_as_given(url: str) -> None:
    assert page_fetch_url(url) == url


def test_a_raw_fetch_keeps_the_page_people_can_open_as_the_source() -> None:
    page = "https://github.com/redis/redis/blob/unstable/redis.conf"
    raw = "https://raw.githubusercontent.com/redis/redis/unstable/redis.conf"
    commands: list[list[str]] = []

    class Runner:
        def run(self, cmd: list[str], **_: Any) -> ProviderCommandResult:
            commands.append(cmd)
            return ProviderCommandResult(
                returncode=0,
                stdout=json.dumps(
                    {
                        "markdown": "# maxmemory-policy noeviction",
                        "metadata": {"statusCode": 200, "url": raw, "sourceURL": raw},
                    }
                ).encode(),
                stderr="",
                elapsed_seconds=0.1,
            )

    result = BoundedFirecrawlSearchAdapter(runner=Runner()).scrape_url(page)

    assert commands[0][2] == "https://github.com/redis/redis/raw/unstable/redis.conf"
    metadata = extract_response_metadata(json.loads(result.raw_payload))
    assert metadata["url"] == metadata["sourceURL"] == page
    assert metadata["fetchedURL"] == raw


@pytest.mark.parametrize(
    ("format", "expected"), [("markdown", "/raw/"), ("html", "/blob/")]
)
def test_a_direct_scrape_reads_the_raw_file_only_for_markdown(
    format: str, expected: str
) -> None:
    commands: list[list[str]] = []

    def runner(command: list[str], **_: Any) -> Any:
        commands.append(command)
        raise OSError("not run")

    FirecrawlDirectScrapeAdapter(runner=runner).scrape(
        "https://github.com/redis/redis/blob/unstable/redis.conf", format=format
    )

    assert expected in commands[0][2]


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ("half \ud83d", "half \ufffd"),
        ("other half \udca9.", "other half \ufffd."),
        ("nul \x00.", "nul \ufffd."),
        ("a whole one \U0001f4a9", "a whole one \U0001f4a9"),
        (r"written out: \u0000 and \ud83d", r"written out: \u0000 and \ud83d"),
        ('"\\\x00', '"\\\ufffd'),
    ],
)
def test_only_characters_that_cannot_be_stored_are_replaced(
    text: str, kept: str
) -> None:
    assert json.loads(storable(json.dumps({"t": text}).encode())) == {"t": kept}


def test_a_page_too_long_to_process_is_refused() -> None:
    assert _check("word " * 1_000_000).classification == "suitable"
    result = _check("x" * 10_000_001)
    assert result.is_terminal
    assert (
        result.reason == "the page has 10,000,001 characters; the limit is 10,000,000"
    )
