"""Read a page that refuses Firecrawl through another browser service.

The service speaks the FlareSolverr API: it opens a page in a real browser, waits
for a check such as "are you human" to pass, and returns the page's HTML. Firecrawl
then converts that HTML to text, so the text looks like that of any other page.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from html import escape
from http.client import HTTPException
from typing import Any
from urllib.parse import urljoin, urlsplit

from ...provider_preflight import (
    CandidatePreflightResult,
    ProviderCommandResult,
    _env_float,
    extract_markdown,
    is_short_page,
    redact_error_text,
    validate_candidate_url,
)

READ_BY = "page_fallback"
DEFAULT_FALLBACK_TIMEOUT_SECONDS = 12.0
DEFAULT_EXCLUDED_HOSTS = frozenset(
    {
        "stackoverflow.com",
        "serverfault.com",
        "superuser.com",
        "stackexchange.com",
        "quora.com",
    }
)
_HEAD = re.compile(r"<head(?:\s[^>]*)?>", re.IGNORECASE)
_BASE = re.compile(r"""<base\s[^>]*?href\s*=\s*["']?([^"'\s>]+)""", re.IGNORECASE)
# The service is on this machine or nearby; a proxy for the web must not be used.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class NoPage(Exception):
    """The other service did not return the page. The text says why."""


def refused_firecrawl(outcome: CandidatePreflightResult) -> bool:
    """Return whether the site turned Firecrawl away, so another browser may help."""
    return (
        outcome.classification == "anti_bot"
        or (outcome.classification == "http_error" and outcome.http_status == 403)
        or (
            outcome.classification == "provider_error"
            and "scraping engines failed" in outcome.reason
        )
    )


@dataclass(frozen=True)
class PageFallback:
    """One attempt at one page, with its own time limit."""

    url: str
    timeout_seconds: float = DEFAULT_FALLBACK_TIMEOUT_SECONDS
    excluded: frozenset[str] = DEFAULT_EXCLUDED_HOSTS

    @classmethod
    def from_env(cls) -> PageFallback | None:
        url = os.environ.get("PAGE_FALLBACK_URL", "").strip()
        if not url:
            return None
        if validate_candidate_url(url) is not None:
            raise ValueError("PAGE_FALLBACK_URL must be an absolute HTTP(S) address")
        excluded = os.environ.get("PAGE_FALLBACK_EXCLUDE", "").lower().split(",")
        env_excluded = frozenset(
            site.strip(" .") for site in excluded if site.strip(" .")
        )
        return cls(
            url=url,
            timeout_seconds=_env_float(
                "PAGE_FALLBACK_TIMEOUT_SECONDS", DEFAULT_FALLBACK_TIMEOUT_SECONDS
            ),
            excluded=DEFAULT_EXCLUDED_HOSTS | env_excluded,
        )

    def allows(self, page: str) -> bool:
        """An excluded site covers the hosts below it."""
        host = (urlsplit(page).hostname or "").lower().rstrip(".")
        return not any(
            host == site or host.endswith(f".{site}") for site in self.excluded
        )

    def read(
        self,
        page: str,
        convert: Callable[[list[str], float], ProviderCommandResult],
        *,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Return the page as Firecrawl would have, or raise ``NoPage``."""
        effective_timeout = (
            min(self.timeout_seconds, max(0.5, float(timeout_seconds)))
            if timeout_seconds is not None
            else self.timeout_seconds
        )
        deadline = time.monotonic() + effective_timeout
        solution = self._open(page, deadline, timeout_seconds=effective_timeout)
        status = solution.get("status")
        if isinstance(status, int) and not isinstance(status, bool) and status >= 400:
            raise NoPage(f"HTTP status {status}")
        html, address = solution.get("response"), solution.get("url") or page
        if not isinstance(html, str) or not html.strip():
            raise NoPage("it returned an empty page")
        if "resource://pdf.js/" in html:
            raise NoPage("it showed a PDF, which it cannot read")
        if not isinstance(address, str) or validate_candidate_url(address):
            raise NoPage("it ended at an address that is not a web page")
        if not self.allows(address):
            raise NoPage("it ended at a site that is not to be read this way")
        with tempfile.NamedTemporaryFile("w", suffix=".html", encoding="utf-8") as file:
            file.write(_with_base(html, address))
            file.flush()
            done = convert(
                [
                    "firecrawl",
                    "parse",
                    file.name,
                    "--format",
                    "markdown,rawHtml",
                    "--only-main-content",
                    "--json",
                ],
                max(0.1, deadline - time.monotonic()),
            )
        try:
            converted = json.loads(done.stdout) if done.returncode == 0 else None
        except ValueError:
            converted = None
        if not isinstance(converted, dict):
            raise NoPage("its page could not be converted to text")
        # A site that refuses often says so with a normal status and its own words.
        if is_short_page(extract_markdown(converted) or ""):
            raise NoPage("it returned only a short notice")
        found = converted.get("metadata")
        # The converter only saw a file, so its address and status mean nothing.
        converted["metadata"] = {
            **(found if isinstance(found, dict) else {}),
            "url": address,
            "sourceURL": page,
            "statusCode": solution.get("status"),
            "readBy": READ_BY,
        }
        return converted

    def _open(
        self, page: str, deadline: float, *, timeout_seconds: float | None = None
    ) -> Mapping[str, Any]:
        effective = self.timeout_seconds if timeout_seconds is None else timeout_seconds
        body = {
            "cmd": "request.get",
            "url": page,
            # The service gives up a little earlier, so that it can say why.
            "maxTimeout": int(effective * 1000 * 0.85),
        }
        request = urllib.request.Request(
            self.url, json.dumps(body).encode(), {"Content-Type": "application/json"}
        )
        data = b""
        try:
            with _OPENER.open(request, timeout=effective) as reply:
                while chunk := reply.read1(1 << 16):
                    data += chunk
                    if time.monotonic() > deadline:
                        raise TimeoutError("timed out")
            answer = json.loads(data)
        except urllib.error.HTTPError as exc:
            said = redact_error_text(exc.read(300).decode("utf-8", "replace"))
            raise NoPage(f"HTTP status {exc.code}: {said}") from exc
        except (OSError, ValueError, HTTPException) as exc:
            raise NoPage(redact_error_text(exc, max_chars=200)) from exc
        solution = answer.get("solution") if isinstance(answer, dict) else None
        if not isinstance(solution, dict) or answer.get("status") != "ok":
            raise NoPage("it did not return a page")
        return solution


def _with_base(html: str, address: str) -> str:
    """Tell the converter where the page came from, so its links stay right."""
    own = _BASE.search(html)
    base = f'<base href="{escape(urljoin(address, own[1]) if own else address)}">'
    head = _HEAD.search(html)
    if head is None:
        return base + html
    return html[: head.end()] + base + html[head.end() :]


__all__ = ["READ_BY", "NoPage", "PageFallback", "refused_firecrawl"]
