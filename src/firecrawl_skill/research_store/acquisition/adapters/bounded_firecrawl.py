"""Bounded Firecrawl provider adapter for extraction suitability (issue #216).

Search is discovery-only. Candidate extraction is a separate bounded child
operation with one time limit.
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any
from urllib.parse import urlsplit

from ...domain import utcnow
from ...provider_preflight import (
    BoundedSubprocessRunner,
    CandidatePreflightChecker,
    CandidatePreflightResult,
    ExtractionDeadlinePolicy,
    ProviderCommandResult,
    extract_html,
    extract_markdown,
    extract_response_metadata,
    page_fetch_url,
    redact_diagnostic_value,
    redact_error_text,
    validate_candidate_url,
)
from ..models import SearchAdapterResult
from .page_fallback import READ_BY, NoPage, PageFallback, refused_firecrawl

_TRANSIENT_TAGS = ("EAI_AGAIN", "ENOTFOUND", "ECONNRESET", "ETIMEDOUT")
_TWO_PART_PUBLIC_SUFFIXES = frozenset(
    {
        "gc.ca",
        "co.uk",
        "org.uk",
        "gov.uk",
        "ac.uk",
        "com.au",
        "gov.au",
        "edu.au",
        "co.jp",
        "go.jp",
        "co.nz",
        "com.br",
    }
)
MAX_FIRECRAWL_ELAPSED_FOR_FALLBACK_SECONDS = 20.0
COMBINED_FALLBACK_BUDGET_SECONDS = 22.0


def _registrable_domain(url_or_host: str) -> str:
    raw = (url_or_host or "").strip()
    if not raw:
        return ""
    host = (
        ((urlsplit(raw).hostname or "") if "://" in raw else raw).casefold().rstrip(".")
    )
    parts = [p for p in host.split(".") if p]
    if len(parts) <= 2:
        return host
    if ".".join(parts[-2:]) in _TWO_PART_PUBLIC_SUFFIXES and len(parts) >= 3:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


class _DomainScrapeBreaker:
    """Per-run registrable-domain fallback probe gate & transport-error breaker."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._fallback_state: dict[str, str] = {}
        self._probe_locks: dict[str, threading.Lock] = {}
        self._transport_failed_hosts: set[str] = set()

    def is_transport_broken(self, host: str) -> bool:
        if not host:
            return False
        with self._lock:
            return host in self._transport_failed_hosts

    def mark_transport_failed(self, host: str) -> None:
        if not host:
            return
        with self._lock:
            self._transport_failed_hosts.add(host)

    def acquire_fallback_probe(self, domain: str) -> tuple[bool, threading.Lock | None]:
        """Serialize only the first fallback probe per registrable domain.

        Returns ``(allowed, held_probe_lock)``. If the first probe succeeds,
        subsequent URLs on that domain run in parallel; if it fails, all waiting
        and future URLs on that domain skip fallback immediately.
        """
        if not domain:
            return True, None
        with self._lock:
            state = self._fallback_state.get(domain)
            if state == "failed":
                return False, None
            if state == "ok":
                return True, None
            probe_lock = self._probe_locks.setdefault(domain, threading.Lock())
        probe_lock.acquire()
        with self._lock:
            state = self._fallback_state.get(domain)
            if state == "failed":
                probe_lock.release()
                return False, None
            if state == "ok":
                probe_lock.release()
                return True, None
        return True, probe_lock

    def finish_fallback_probe(
        self,
        domain: str,
        probe_lock: threading.Lock | None,
        *,
        succeeded: bool,
    ) -> None:
        if domain:
            with self._lock:
                self._fallback_state[domain] = "ok" if succeeded else "failed"
        if probe_lock is not None:
            probe_lock.release()


# What the Firecrawl command prints when it gets no usable reply from Firecrawl.
# A page that cannot be reached is reported in other words, by Firecrawl itself.
# With 401, 402 and 429 Firecrawl refuses us: wrong key, no credit, too many requests.
_UNREACHABLE = re.compile(
    r"connect E[A-Z]+|getaddrinfo E[A-Z_]+|failed with status code 4(?:01|02|29)"
)
# Firecrawl was reached but gave up. A single page can cause this too.
_NO_REPLY = re.compile(r"socket hang up|read ECONNRESET|status code 50[234]")


def firecrawl_is_unreachable(error: str | None) -> bool:
    return bool(error and _UNREACHABLE.search(error))


def firecrawl_gave_no_reply(error: str | None) -> bool:
    return bool(error and _NO_REPLY.search(error))


def search_got_no_reply(error: str) -> bool:
    """A page may be slow by itself; a search that runs out of time is Firecrawl's."""
    return (
        firecrawl_is_unreachable(error)
        or firecrawl_gave_no_reply(error)
        or "ETIMEDOUT: no result within" in error
    )


class BoundedFirecrawlSearchAdapter:
    """Firecrawl adapter with discovery/extraction separation and hard deadlines."""

    def __init__(
        self,
        runner: Callable[..., tuple[int, bytes, str] | ProviderCommandResult]
        | BoundedSubprocessRunner
        | None = None,
        *,
        deadline_policy: ExtractionDeadlinePolicy | None = None,
        preflight_checker: CandidatePreflightChecker | None = None,
        page_fallback: PageFallback | None = None,
    ) -> None:
        self.runner = runner or BoundedSubprocessRunner()
        self.deadline_policy = deadline_policy or ExtractionDeadlinePolicy.from_env()
        self.preflight_checker = preflight_checker or CandidatePreflightChecker()
        self.page_fallback = page_fallback or PageFallback.from_env()
        self._breaker = _DomainScrapeBreaker()
        self._failed_fallback_hosts: set[str] = set()
        self._fallback_lock = threading.Lock()

    def search(
        self,
        query_text: str,
        *,
        backend: str = "firecrawl",
        limit: int = 20,
        sources: str = "web",
        tbs: str | None = None,
        retries: int = 2,
        **_kwargs: Any,
    ) -> SearchAdapterResult:
        if not query_text.strip():
            raise ValueError("query_text must be non-empty")
        if backend == "firecrawl_scrape":
            return self.scrape_url(query_text, transient_retries=retries)

        cmd = [
            "firecrawl",
            "search",
            query_text,
            "--limit",
            str(limit),
            "--sources",
            sources,
            "--ignore-invalid-urls",
            "--json",
        ]
        if tbs:
            cmd.extend(["--tbs", tbs])

        requested_at = utcnow()
        started = time.monotonic()
        max_retries = min(max(0, retries), self.deadline_policy.transient_retries)
        command_result: ProviderCommandResult | None = None
        attempt = 0
        for attempt in range(max_retries + 1):
            command_result = self._run_command(cmd, self._time_left(started))
            if command_result.returncode == 0 and command_result.stdout:
                responded_at = utcnow()
                return SearchAdapterResult(
                    raw_payload=command_result.stdout,
                    http_status=200,
                    provider_request_id=None,
                    transport_error=None,
                    transport_metadata={
                        "attempt": attempt + 1,
                        "attempts": attempt + 1,
                        "operation": "search_discovery",
                        "exit_code": command_result.returncode,
                        "provider_operation_seconds": command_result.elapsed_seconds,
                        "elapsed_seconds": (
                            responded_at - requested_at
                        ).total_seconds(),
                        "timeout_reason": command_result.timeout_reason,
                        "cancelled": command_result.cancelled,
                        "deadline_policy": self.deadline_policy.to_dict(),
                    },
                    requested_at=requested_at,
                    responded_at=responded_at,
                )
            if not self._is_transient_command_failure(
                command_result
            ) or not self._time_left(started):
                break

        assert command_result is not None
        responded_at = utcnow()
        error = self._command_error("Firecrawl search", command_result)
        return SearchAdapterResult(
            raw_payload=json.dumps({"success": False, "error": error}).encode(),
            http_status=500,
            provider_request_id=None,
            transport_error=error,
            transport_metadata={
                "attempts": attempt + 1,
                "operation": "search_discovery",
                "exit_code": command_result.returncode,
                "stderr": redact_error_text(command_result.stderr, max_chars=500),
                "provider_operation_seconds": command_result.elapsed_seconds,
                "elapsed_seconds": (responded_at - requested_at).total_seconds(),
                "timeout_reason": command_result.timeout_reason,
                "cancelled": command_result.cancelled,
                "deadline_policy": self.deadline_policy.to_dict(),
            },
            requested_at=requested_at,
            responded_at=responded_at,
        )

    def scrape_url(
        self,
        url: str,
        *,
        transient_retries: int | None = None,
        include_temporal_sidecar: bool = False,
    ) -> SearchAdapterResult:
        """Read a page. If the site refuses Firecrawl, try the other service once."""
        host = (urlsplit(url).hostname or "").casefold().rstrip(".")
        if host and self._breaker.is_transport_broken(host):
            now = utcnow()
            outcome = CandidatePreflightResult(
                classification="provider_error",
                reason_code="provider_transport_error",
                reason=f"skipped {host} after prior provider transport failure in this run",
                failure_stage="provider_transport",
                elapsed_seconds=0.0,
                provider_operation_seconds=0.0,
                cancelled=False,
                terminal=True,
            )
            return SearchAdapterResult(
                raw_payload=b"{}",
                http_status=None,
                provider_request_id=None,
                transport_error=outcome.reason,
                transport_metadata={
                    "operation": "candidate_scrape",
                    "elapsed_seconds": 0.0,
                    "preflight": outcome.to_metadata(),
                },
                requested_at=now,
                responded_at=now,
            )

        result = self._firecrawl_page(
            url,
            transient_retries=transient_retries,
            include_temporal_sidecar=include_temporal_sidecar,
        )
        outcome = CandidatePreflightResult.from_metadata(
            result.transport_metadata["preflight"]
        )
        if (
            host
            and outcome.reason_code == "provider_transport_error"
            and not firecrawl_is_unreachable(result.transport_error)
        ):
            self._breaker.mark_transport_failed(host)

        fallback = self.page_fallback
        if fallback is None or not refused_firecrawl(outcome):
            return result
        if not fallback.allows(url):
            return result

        firecrawl_elapsed = float(
            result.transport_metadata.get("elapsed_seconds") or 0.0
        )
        if firecrawl_elapsed >= MAX_FIRECRAWL_ELAPSED_FOR_FALLBACK_SECONDS:
            return result

        domain = _registrable_domain(host)
        allowed, probe_lock = self._breaker.acquire_fallback_probe(domain)
        if not allowed:
            return result
        remaining_budget = min(
            fallback.timeout_seconds,
            max(3.0, COMBINED_FALLBACK_BUDGET_SECONDS - firecrawl_elapsed),
        )
        succeeded = False
        try:
            fallback_result = self._other_page(
                url, fallback, result, timeout_seconds=remaining_budget
            )
            succeeded = True
            return fallback_result
        except Exception as exc:  # noqa: BLE001
            # What a page or the service sends must never stop the run.
            if host:
                with self._fallback_lock:
                    self._failed_fallback_hosts.add(host)
            why = exc if isinstance(exc, NoPage) else type(exc).__name__
            noted = replace(
                outcome, reason=f"{outcome.reason}; the other service failed too: {why}"
            )
            return replace(
                result,
                responded_at=utcnow(),
                transport_metadata={
                    **result.transport_metadata,
                    "preflight": noted.to_metadata(),
                },
            )
        finally:
            self._breaker.finish_fallback_probe(domain, probe_lock, succeeded=succeeded)

    def _other_page(
        self,
        url: str,
        fallback: PageFallback,
        refused: SearchAdapterResult,
        *,
        timeout_seconds: float | None = None,
    ) -> SearchAdapterResult:
        """Return the page from the other service, judged like any other page."""
        started = time.monotonic()
        page = fallback.read(
            page_fetch_url(url),
            self._run_command,
            timeout_seconds=timeout_seconds,
        )
        metadata = extract_response_metadata(page)
        if page_fetch_url(url) != url:
            metadata = {**metadata, "url": url, "sourceURL": url}
        result = SearchAdapterResult(
            raw_payload=self._wrapped_scrape_payload(url, page, metadata),
            http_status=self._status_code(metadata),
            provider_request_id=self._request_id(metadata),
            transport_error=None,
            transport_metadata={
                "operation": "candidate_scrape",
                "read_by": READ_BY,
                "firecrawl_refusal": refused.transport_metadata["preflight"],
                "elapsed_seconds": time.monotonic() - started,
                "content_type": self._content_type(metadata),
            },
            requested_at=refused.requested_at,
            responded_at=utcnow(),
        )
        outcome = self.preflight_checker.check(result)
        if outcome.classification != "suitable":
            raise NoPage(outcome.reason)
        return replace(
            result,
            transport_metadata={
                **result.transport_metadata,
                "preflight": outcome.to_metadata(),
            },
        )

    def _firecrawl_page(
        self,
        url: str,
        *,
        transient_retries: int | None,
        include_temporal_sidecar: bool,
    ) -> SearchAdapterResult:
        requested_at = utcnow()
        started = time.monotonic()
        url_rejection = validate_candidate_url(url)
        if url_rejection is not None:
            return self._terminal_result(
                url=url,
                requested_at=requested_at,
                started=started,
                outcome=url_rejection,
                raw_payload=b"{}",
                http_status=None,
                provider_request_id=None,
                command_result=None,
                metadata={},
            )

        requested_formats = (
            "markdown,rawHtml" if include_temporal_sidecar else "markdown"
        )
        fetch_url = page_fetch_url(url)
        cmd = [
            "firecrawl",
            "scrape",
            fetch_url,
            "--format",
            requested_formats,
            "--only-main-content",
            "--json",
        ]
        max_transient_retries = (
            self.deadline_policy.transient_retries
            if transient_retries is None
            else min(max(0, transient_retries), self.deadline_policy.transient_retries)
        )
        transient_failures = 0
        empty_failures = 0
        attempt = 0
        provider_sub_attempts: list[dict[str, Any]] = []

        while True:
            attempt += 1
            command_result = self._run_command(cmd, self._time_left(started))
            responded_at = utcnow()
            total_elapsed = time.monotonic() - started

            if command_result.returncode == 0 and command_result.stdout:
                try:
                    provider_data = json.loads(command_result.stdout)
                except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                    outcome = CandidatePreflightResult(
                        classification="malformed",
                        reason_code="invalid_provider_response",
                        reason=f"invalid Firecrawl scrape JSON: {type(exc).__name__}",
                        failure_stage="provider_response",
                        elapsed_seconds=total_elapsed,
                        provider_operation_seconds=command_result.elapsed_seconds,
                        cancelled=False,
                        terminal=True,
                    )
                    provider_sub_attempts.append(
                        self._sub_attempt(attempt, command_result, outcome)
                    )
                    return self._terminal_result(
                        url=url,
                        requested_at=requested_at,
                        started=started,
                        outcome=outcome,
                        raw_payload=command_result.stdout,
                        http_status=None,
                        provider_request_id=None,
                        command_result=command_result,
                        metadata={},
                        attempts=attempt,
                        provider_sub_attempts=provider_sub_attempts,
                    )

                metadata = extract_response_metadata(provider_data)
                if fetch_url != url:
                    # Cite the page the reader can open, not the raw link.
                    metadata = {
                        **metadata,
                        "url": url,
                        "sourceURL": url,
                        "fetchedURL": metadata.get("url") or fetch_url,
                    }
                status = self._status_code(metadata)
                content_type = self._content_type(metadata)
                wrapped = self._wrapped_scrape_payload(url, provider_data, metadata)
                candidate_result = SearchAdapterResult(
                    raw_payload=wrapped,
                    http_status=status,
                    provider_request_id=self._request_id(metadata),
                    transport_error=None,
                    transport_metadata={
                        "attempt": attempt,
                        "attempts": attempt,
                        "operation": "candidate_scrape",
                        "exit_code": command_result.returncode,
                        "provider_operation_seconds": command_result.elapsed_seconds,
                        "elapsed_seconds": total_elapsed,
                        "timeout_reason": command_result.timeout_reason,
                        "cancelled": command_result.cancelled,
                        "content_type": content_type,
                        "deadline_policy": self.deadline_policy.to_dict(),
                    },
                    requested_at=requested_at,
                    responded_at=responded_at,
                )
                outcome = self.preflight_checker.check(candidate_result)
            else:
                error = self._command_error("Firecrawl scrape", command_result)
                candidate_result = SearchAdapterResult(
                    raw_payload=json.dumps({"success": False, "error": error}).encode(),
                    http_status=None,
                    provider_request_id=None,
                    transport_error=error,
                    transport_metadata={
                        "attempt": attempt,
                        "attempts": attempt,
                        "operation": "candidate_scrape",
                        "exit_code": command_result.returncode,
                        "stderr": redact_error_text(
                            command_result.stderr, max_chars=500
                        ),
                        "provider_operation_seconds": command_result.elapsed_seconds,
                        "elapsed_seconds": total_elapsed,
                        "timeout_reason": command_result.timeout_reason,
                        "cancelled": command_result.cancelled,
                        "deadline_policy": self.deadline_policy.to_dict(),
                    },
                    requested_at=requested_at,
                    responded_at=responded_at,
                )
                outcome = self.preflight_checker.check(candidate_result)

            provider_sub_attempts.append(
                self._sub_attempt(attempt, command_result, outcome)
            )
            candidate_result = replace(
                candidate_result,
                transport_metadata={
                    **candidate_result.transport_metadata,
                    "attempts": attempt,
                    "provider_sub_attempts": list(provider_sub_attempts),
                },
            )

            if outcome.classification == "suitable":
                return replace(
                    candidate_result,
                    transport_metadata={
                        **candidate_result.transport_metadata,
                        "preflight": outcome.to_metadata(),
                    },
                )

            if outcome.classification == "empty_content":
                if empty_failures < self.deadline_policy.empty_content_retries:
                    empty_failures += 1
                    continue
                return replace(
                    candidate_result,
                    transport_metadata={
                        **candidate_result.transport_metadata,
                        "preflight": outcome.to_metadata(),
                    },
                )

            if outcome.retryable:
                if transient_failures < max_transient_retries and self._time_left(
                    started
                ):
                    transient_failures += 1
                    continue
                outcome = outcome.with_retry_exhausted()

            return replace(
                candidate_result,
                transport_metadata={
                    **candidate_result.transport_metadata,
                    "preflight": outcome.to_metadata(),
                },
            )

    @staticmethod
    def _sub_attempt(
        attempt: int,
        command_result: ProviderCommandResult,
        outcome: CandidatePreflightResult,
    ) -> dict[str, Any]:
        return {
            "attempt": attempt,
            "classification": outcome.classification,
            "reason_code": outcome.reason_code,
            "exit_code": command_result.returncode,
            "elapsed_seconds": command_result.elapsed_seconds,
            "timeout_reason": command_result.timeout_reason,
            "cancelled": command_result.cancelled,
        }

    def _terminal_result(
        self,
        *,
        url: str,
        requested_at,
        started: float,
        outcome: CandidatePreflightResult,
        raw_payload: bytes,
        http_status: int | None,
        provider_request_id: str | None,
        command_result: ProviderCommandResult | None,
        metadata: dict[str, Any],
        attempts: int = 0,
        provider_sub_attempts: list[dict[str, Any]] | None = None,
    ) -> SearchAdapterResult:
        responded_at = utcnow()
        total_elapsed = time.monotonic() - started
        normalized = replace(
            outcome,
            elapsed_seconds=(
                outcome.elapsed_seconds
                if outcome.elapsed_seconds is not None
                else total_elapsed
            ),
        )
        transport = {
            "attempts": attempts,
            "operation": "candidate_scrape",
            "deadline_policy": self.deadline_policy.to_dict(),
            "provider_sub_attempts": list(provider_sub_attempts or ()),
            "content_type": self._content_type(metadata),
            "elapsed_seconds": total_elapsed,
            "preflight": normalized.to_metadata(),
        }
        if command_result is not None:
            transport.update(
                {
                    "exit_code": command_result.returncode,
                    "provider_operation_seconds": command_result.elapsed_seconds,
                    "timeout_reason": command_result.timeout_reason,
                    "cancelled": command_result.cancelled,
                    "stderr": redact_error_text(command_result.stderr, max_chars=500),
                }
            )
        return SearchAdapterResult(
            raw_payload=raw_payload,
            http_status=http_status,
            provider_request_id=provider_request_id,
            transport_error=None,
            transport_metadata=transport,
            requested_at=requested_at,
            responded_at=responded_at,
        )

    def _time_left(self, started: float) -> float:
        limit = self.deadline_policy.page_timeout_seconds
        return max(0.0, limit - (time.monotonic() - started))

    def _run_command(
        self, cmd: list[str], timeout_seconds: float
    ) -> ProviderCommandResult:
        run = getattr(self.runner, "run", None)
        if callable(run):
            return run(cmd, timeout_seconds=timeout_seconds)
        started = time.monotonic()
        raw_result = self.runner(cmd, timeout=timeout_seconds)  # type: ignore[misc,operator]
        if isinstance(raw_result, ProviderCommandResult):
            return raw_result
        code, stdout, stderr = raw_result
        return ProviderCommandResult(
            returncode=int(code),
            stdout=bytes(stdout),
            stderr=str(stderr),
            elapsed_seconds=time.monotonic() - started,
        )

    @staticmethod
    def _is_transient_command_failure(result: ProviderCommandResult) -> bool:
        return any(tag in result.stderr for tag in _TRANSIENT_TAGS)

    @staticmethod
    def _command_error(label: str, result: ProviderCommandResult) -> str:
        diagnostic = redact_error_text(result.stderr.strip(), max_chars=300)
        if diagnostic:
            return f"{label} failed (exit {result.returncode}): {diagnostic}"
        return f"{label} failed with exit code {result.returncode}"

    @staticmethod
    def _status_code(metadata: dict[str, Any]) -> int | None:
        value = metadata.get("statusCode") or metadata.get("status_code")
        try:
            return int(value) if value is not None else 200
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _content_type(metadata: dict[str, Any]) -> str | None:
        for key in ("contentType", "content_type", "mimeType", "mime_type"):
            value = metadata.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    @staticmethod
    def _request_id(metadata: dict[str, Any]) -> str | None:
        for key in ("scrapeId", "scrape_id", "requestId", "request_id"):
            value = metadata.get(key)
            if value is not None:
                return str(value)
        return None

    @staticmethod
    def _wrapped_scrape_payload(
        url: str, provider_data: Any, metadata: dict[str, Any]
    ) -> bytes:
        markdown = extract_markdown(provider_data)
        html = extract_html(provider_data)
        payload = {
            "success": True,
            "data": {
                "web": [
                    {
                        "url": metadata.get("url") or metadata.get("sourceURL") or url,
                        "title": metadata.get("title") or url.rsplit("/", 1)[-1],
                        "description": metadata.get("description") or "",
                        "markdown": markdown,
                        "rawHtml": html,
                        "metadata": redact_diagnostic_value(metadata),
                    }
                ]
            },
        }
        return json.dumps(payload).encode("utf-8")


__all__ = ["BoundedFirecrawlSearchAdapter"]
