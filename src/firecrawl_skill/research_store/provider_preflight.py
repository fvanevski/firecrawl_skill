from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import time
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from .domain import SearchAdapterResult

_TRANSIENT_TAGS = ("EAI_AGAIN", "ENOTFOUND", "ECONNRESET", "ETIMEDOUT")
_TRANSIENT_HTTP_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})
_ALLOWED_CONTENT_TYPES = frozenset(
    {
        "text/html",
        "text/markdown",
        "text/plain",
        "application/xhtml+xml",
        "application/json",
        "application/pdf",
    }
)
_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)\b(api[_-]?key|token|authorization|password|secret|credential)\b"
    r"(\s*[:=]\s*)([^\s,;]+)"
)
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_ANTI_BOT_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE | re.DOTALL)
    for pattern in (
        r"verify\s+you\s+are\s+human",
        r"complete\s+(?:the\s+)?captcha",
        r"checking\s+your\s+browser",
        r"are\s+you\s+a\s+robot",
        r"(?:cloudflare|hcaptcha|recaptcha|turnstile).{0,100}(?:challenge|verification|security\s+check|blocked|ray\s+id)",
        r"(?:challenge|verification|security\s+check|blocked|ray\s+id).{0,100}(?:cloudflare|hcaptcha|recaptcha|turnstile)",
        r"ddos\s+protection.{0,100}(?:checking|challenge|verification)",
        r"access\s+denied.{0,100}(?:bot|automated|security\s+check)",
        r"cookies\s+must\s+be\s+enabled",
        r"enable\s+(?:javascript\s+and\s+)?cookies.{0,100}(?:reload|continue)",
        r"blocked\s+by\s+network\s+security",
        r"detected\s+unusual\s+activity\s+from\s+your",
        r"required\s+part\s+of\s+this\s+site\s+could\s*n.t\s+load",
        r"performing\s+security\s+verification",
        r"your\s+browser\s+is\s+(?:outdated|not\s+supported)",
        r"\A\s*(?:just\s+a\s+moment|client\s+challenge|attention\s+required!)",
    )
)
# A page that only says it could not be shown is short. Longer pages are real
# documents, even when they discuss CAPTCHAs or "not found" errors.
_MAX_INTERSTITIAL_CHARS = 1500
# The longest real page seen has 4.4 million characters.
_MAX_PAGE_CHARS = 10_000_000
_NOT_FOUND_RE = re.compile(
    r"\A[\W_]*(?:(?:error\s+)?404\b|page\s+not\s+found\b|not\s+found\s*(?:\n|\Z))",
    re.IGNORECASE,
)
_MARKDOWN_LINK_TARGET_RE = re.compile(r"\]\([^)]*\)")
_CODE_HOST_FILE_PATHS = (
    ("github.com", re.compile(r"(/[^/]+/[^/]+)/blob(/[^/]+/.+)"), "/raw"),
    ("gitlab.com", re.compile(r"(/.+/-)/blob(/[^/]+/.+)"), "/raw"),
)


def redact_error_text(value: object, *, max_chars: int = 1000) -> str:
    text = str(value)
    text = _BEARER_RE.sub("Bearer [REDACTED]", text)
    text = _SECRET_ASSIGNMENT_RE.sub(
        lambda match: f"{match.group(1)}{match.group(2)}[REDACTED]",
        text,
    )
    return text[:max_chars]


def redact_diagnostic_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_error_text(value)
    if isinstance(value, Mapping):
        return {str(key): redact_diagnostic_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_diagnostic_value(item) for item in value]
    return value


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be numeric") from exc
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


@dataclass(frozen=True)
class ExtractionDeadlinePolicy:
    """How long one page or search may take, with all its retries together.

    Firecrawl opens a page in its browser first and downloads it plainly if that
    has not worked after 30 seconds, so a shorter limit loses readable pages.
    """

    page_timeout_seconds: float = 40.0
    transient_retries: int = 2
    empty_content_retries: int = 0

    def __post_init__(self) -> None:
        if self.page_timeout_seconds <= 0:
            raise ValueError("page timeout must be positive")
        if self.transient_retries < 0 or self.empty_content_retries < 0:
            raise ValueError("retry counts must be non-negative")

    @classmethod
    def from_env(cls) -> ExtractionDeadlinePolicy:
        return cls(
            page_timeout_seconds=_env_float(
                "FIRECRAWL_EXTRACTION_CANDIDATE_TIMEOUT_SECONDS", 40.0
            ),
            transient_retries=_env_int("FIRECRAWL_EXTRACTION_TRANSIENT_RETRIES", 2),
            empty_content_retries=_env_int("FIRECRAWL_EXTRACTION_EMPTY_RETRIES", 0),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "page_timeout_seconds": self.page_timeout_seconds,
            "transient_retries": self.transient_retries,
            "empty_content_retries": self.empty_content_retries,
        }


@dataclass(frozen=True)
class ProviderCommandResult:
    returncode: int
    stdout: bytes
    stderr: str
    elapsed_seconds: float
    timeout_reason: str | None = None
    cancelled: bool = False


# A NUL, or half of a character that JSON writes as two halves.
_UNSTORABLE = re.compile(
    rb"(\\u[dD][89abAB]..\\u[dD][c-fC-F]..|\\[^u])|\\u(?:0000|[dD][89a-fA-F]..)"
)


def storable(reply: bytes) -> bytes:
    """Replace the characters in a JSON reply that no database text can hold."""
    return _UNSTORABLE.sub(lambda found: found[1] or b"\\ufffd", reply)


class BoundedSubprocessRunner:
    """Run one Firecrawl command and stop it when its time is up."""

    def run(self, cmd: list[str], *, timeout_seconds: float) -> ProviderCommandResult:
        started = time.monotonic()
        try:
            process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except Exception as exc:  # noqa: BLE001
            return ProviderCommandResult(
                returncode=-1,
                stdout=b"",
                stderr=f"Transport error: {type(exc).__name__}: {exc}",
                elapsed_seconds=time.monotonic() - started,
            )
        timed_out = False
        try:
            stdout, stderr = process.communicate(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            stdout, stderr = process.communicate()
        message = stderr.decode("utf-8", errors="replace")
        if timed_out:
            marker = f"ETIMEDOUT: no result within {timeout_seconds:.0f} s"
            message = f"{marker}; {message}" if message else marker
        return ProviderCommandResult(
            returncode=process.returncode,
            stdout=storable(stdout),
            stderr=message,
            elapsed_seconds=time.monotonic() - started,
            timeout_reason="page_timeout" if timed_out else None,
            cancelled=timed_out,
        )


@dataclass(frozen=True)
class CandidatePreflightResult:
    classification: str
    reason_code: str
    reason: str
    failure_stage: str
    http_status: int | None = None
    content_type: str | None = None
    elapsed_seconds: float | None = None
    provider_operation_seconds: float | None = None
    cancelled: bool = False
    retryable: bool = False
    terminal: bool = True

    @property
    def is_hard_rejection(self) -> bool:
        return self.classification in {
            "unsuitable_url",
            "empty_content",
            "anti_bot",
            "unsupported_content_type",
            "http_error",
            "timeout",
            "provider_error",
            "malformed",
        }

    @property
    def is_terminal(self) -> bool:
        return self.terminal

    def with_retry_exhausted(self) -> CandidatePreflightResult:
        if not self.retryable:
            return self
        return CandidatePreflightResult(
            classification=self.classification,
            reason_code="transient_retries_exhausted",
            reason=(
                f"transient provider retries exhausted after bounded attempts; "
                f"last_reason={self.reason_code}: {self.reason}"
            ),
            failure_stage=self.failure_stage,
            http_status=self.http_status,
            content_type=self.content_type,
            elapsed_seconds=self.elapsed_seconds,
            provider_operation_seconds=self.provider_operation_seconds,
            cancelled=False,
            retryable=False,
            terminal=True,
        )

    def to_metadata(self) -> dict[str, Any]:
        return {
            "classification": self.classification,
            "reason_code": self.reason_code,
            "reason": redact_error_text(self.reason),
            "failure_stage": self.failure_stage,
            "http_status": self.http_status,
            "content_type": self.content_type,
            "elapsed_seconds": self.elapsed_seconds,
            "provider_operation_seconds": self.provider_operation_seconds,
            "cancelled": self.cancelled,
            "retryable": self.retryable,
            "terminal": self.terminal,
        }

    @classmethod
    def from_metadata(cls, value: Mapping[str, Any]) -> CandidatePreflightResult:
        return cls(
            classification=str(value["classification"]),
            reason_code=str(value.get("reason_code") or "preflight_unknown"),
            reason=redact_error_text(value.get("reason") or "preflight outcome"),
            failure_stage=str(value.get("failure_stage") or "candidate_preflight"),
            http_status=_optional_int(value.get("http_status")),
            content_type=_optional_str(value.get("content_type")),
            elapsed_seconds=_optional_float(value.get("elapsed_seconds")),
            provider_operation_seconds=_optional_float(
                value.get("provider_operation_seconds")
            ),
            cancelled=bool(value.get("cancelled", False)),
            retryable=bool(value.get("retryable", False)),
            terminal=bool(value.get("terminal", True)),
        )


class CandidatePreflightChecker:
    """Classify one candidate extraction result without inventing provenance."""

    def __init__(
        self,
        *,
        min_markdown_length: int = 1,
        anti_bot_patterns: tuple[re.Pattern[str], ...]
        | list[re.Pattern[str]]
        | None = None,
    ) -> None:
        if min_markdown_length < 0:
            raise ValueError("min_markdown_length must be non-negative")
        self.min_markdown_length = min_markdown_length
        self._anti_bot_patterns = tuple(anti_bot_patterns or _ANTI_BOT_PATTERNS)

    def check(
        self,
        result: SearchAdapterResult,
        raw_payload_bytes: bytes | None = None,
    ) -> CandidatePreflightResult:
        transport_metadata = result.transport_metadata or {}
        metadata = transport_metadata.get("preflight")
        if isinstance(metadata, Mapping):
            return CandidatePreflightResult.from_metadata(metadata)

        elapsed = _optional_float(
            getattr(result, "elapsed_seconds", None)
            or transport_metadata.get("elapsed_seconds")
        )
        operation = (
            _optional_float(transport_metadata.get("provider_operation_seconds"))
            or elapsed
        )
        content_type = _optional_str(transport_metadata.get("content_type"))
        if transport_metadata.get("timeout_reason"):
            return CandidatePreflightResult(
                classification="timeout",
                reason_code="page_timeout",
                reason=redact_error_text(result.transport_error, max_chars=300),
                failure_stage="provider_operation",
                http_status=result.http_status,
                content_type=content_type,
                elapsed_seconds=elapsed,
                provider_operation_seconds=operation,
                cancelled=True,
                retryable=False,
                terminal=True,
            )

        if result.transport_error:
            safe_error = redact_error_text(result.transport_error, max_chars=300)
            is_transient = any(tag in result.transport_error for tag in _TRANSIENT_TAGS)
            return CandidatePreflightResult(
                classification="transient" if is_transient else "provider_error",
                reason_code=(
                    "transient_transport_error"
                    if is_transient
                    else "provider_transport_error"
                ),
                reason=safe_error,
                failure_stage="provider_transport",
                http_status=result.http_status,
                content_type=content_type,
                elapsed_seconds=elapsed,
                provider_operation_seconds=operation,
                cancelled=False,
                retryable=is_transient,
                terminal=not is_transient,
            )

        status = result.http_status
        if status is not None and status >= 400:
            if status in _TRANSIENT_HTTP_STATUSES:
                return CandidatePreflightResult(
                    classification="transient",
                    reason_code="transient_http_status",
                    reason=f"transient HTTP status {status}",
                    failure_stage="response_status",
                    http_status=status,
                    content_type=content_type,
                    elapsed_seconds=elapsed,
                    provider_operation_seconds=operation,
                    retryable=True,
                    terminal=False,
                )
            return CandidatePreflightResult(
                classification="http_error",
                reason_code="http_error",
                reason=f"HTTP status {status} is not extraction-suitable",
                failure_stage="response_status",
                http_status=status,
                content_type=content_type,
                elapsed_seconds=elapsed,
                provider_operation_seconds=operation,
                cancelled=True,
                terminal=True,
            )

        content_type = _normalize_content_type(content_type)
        if content_type is not None and not _is_supported_content_type(content_type):
            return CandidatePreflightResult(
                classification="unsupported_content_type",
                reason_code="unsupported_content_type",
                reason=f"unsupported content type: {content_type}",
                failure_stage="content_type",
                http_status=status,
                content_type=content_type,
                elapsed_seconds=elapsed,
                provider_operation_seconds=operation,
                cancelled=True,
                terminal=True,
            )

        payload = (
            raw_payload_bytes if raw_payload_bytes is not None else result.raw_payload
        )
        data = _parse_json(payload)
        markdown = extract_markdown(data)
        if markdown is None:
            snippet = extract_text_snippet(data, payload)
            if self._detect_anti_bot(snippet):
                return CandidatePreflightResult(
                    classification="anti_bot",
                    reason_code="anti_bot_interstitial",
                    reason="challenge/interstitial signatures detected without usable content",
                    failure_stage="content_suitability",
                    http_status=status,
                    content_type=content_type,
                    elapsed_seconds=elapsed,
                    provider_operation_seconds=operation,
                    cancelled=True,
                    terminal=True,
                )
            return CandidatePreflightResult(
                classification="empty_content",
                reason_code="missing_usable_content",
                reason="provider response contains no usable markdown/text",
                failure_stage="content_suitability",
                http_status=status,
                content_type=content_type,
                elapsed_seconds=elapsed,
                provider_operation_seconds=operation,
                cancelled=True,
                terminal=True,
            )

        if len(markdown) > _MAX_PAGE_CHARS:
            return CandidatePreflightResult(
                classification="unsupported_content_type",
                reason_code="page_too_long",
                reason=(
                    f"the page has {len(markdown):,} characters; "
                    f"the limit is {_MAX_PAGE_CHARS:,}"
                ),
                failure_stage="content_suitability",
                http_status=status,
                content_type=content_type,
                elapsed_seconds=elapsed,
                provider_operation_seconds=operation,
                cancelled=True,
                terminal=True,
            )

        stripped = markdown.strip()
        if not stripped or len(stripped) < self.min_markdown_length:
            reason_code = "empty_markdown" if not stripped else "content_too_short"
            return CandidatePreflightResult(
                classification="empty_content",
                reason_code=reason_code,
                reason=(
                    "markdown is empty after stripping"
                    if not stripped
                    else (
                        f"markdown length {len(stripped)} is below minimum "
                        f"{self.min_markdown_length}"
                    )
                ),
                failure_stage="content_suitability",
                http_status=status,
                content_type=content_type,
                elapsed_seconds=elapsed,
                provider_operation_seconds=operation,
                cancelled=True,
                terminal=True,
            )

        title = str(extract_response_metadata(data).get("title") or "").strip()
        visible = _visible_text(stripped)
        short_page = is_short_page(stripped)
        if short_page and (_NOT_FOUND_RE.match(visible) or _NOT_FOUND_RE.match(title)):
            return CandidatePreflightResult(
                classification="http_error",
                reason_code="not_found_page",
                reason="the page only says that its content was not found",
                failure_stage="content_suitability",
                http_status=status,
                content_type=content_type,
                elapsed_seconds=elapsed,
                provider_operation_seconds=operation,
                cancelled=True,
                terminal=True,
            )

        if short_page and (
            self._detect_anti_bot(visible) or self._detect_anti_bot(title)
        ):
            return CandidatePreflightResult(
                classification="anti_bot",
                reason_code="anti_bot_interstitial",
                reason="challenge/interstitial signatures detected in extracted content",
                failure_stage="content_suitability",
                http_status=status,
                content_type=content_type,
                elapsed_seconds=elapsed,
                provider_operation_seconds=operation,
                cancelled=True,
                terminal=True,
            )

        return CandidatePreflightResult(
            classification="suitable",
            reason_code="suitable",
            reason="candidate passed bounded extraction suitability checks",
            failure_stage="content_suitability",
            http_status=status,
            content_type=content_type,
            elapsed_seconds=elapsed,
            provider_operation_seconds=operation,
            cancelled=False,
            retryable=False,
            terminal=False,
        )

    def _detect_anti_bot(self, text: str) -> bool:
        return any(pattern.search(text) for pattern in self._anti_bot_patterns)


def _visible_text(markdown: str) -> str:
    return _MARKDOWN_LINK_TARGET_RE.sub("]", markdown.strip())


def is_short_page(markdown: str) -> bool:
    """Return whether a page is short enough to be only a notice."""
    return len(_visible_text(markdown)) <= _MAX_INTERSTITIAL_CHARS


def validate_candidate_url(url: str) -> CandidatePreflightResult | None:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return CandidatePreflightResult(
            classification="unsuitable_url",
            reason_code="unsupported_candidate_url",
            reason="candidate URL must be absolute HTTP(S)",
            failure_stage="url_suitability",
            cancelled=True,
            terminal=True,
        )
    return None


def page_fetch_url(url: str) -> str:
    """Return the address that holds a page's full text.

    GitHub and GitLab load large files into the page with scripts, so a file
    page can arrive without the file. Their raw links always return it.
    """

    parsed = urlsplit(url)
    for host, path_pattern, raw_segment in _CODE_HOST_FILE_PATHS:
        match = path_pattern.fullmatch(parsed.path)
        if parsed.scheme == "https" and parsed.netloc == host and match:
            return f"https://{host}{match[1]}{raw_segment}{match[2]}"
    return url


def iter_search_items(payload: bytes) -> list[dict[str, Any]]:
    data = _parse_json(payload)
    if not isinstance(data, dict):
        return []
    items = data.get("data")
    if isinstance(items, list):
        return [item for item in items if isinstance(item, dict)]
    if isinstance(items, dict):
        collected: list[dict[str, Any]] = []
        for value in items.values():
            if isinstance(value, list):
                collected.extend(item for item in value if isinstance(item, dict))
        return collected
    return []


def extract_markdown(data: Any) -> str | None:
    if not isinstance(data, dict):
        return None
    markdown = data.get("markdown")
    if isinstance(markdown, str):
        return markdown
    nested = data.get("data")
    if isinstance(nested, dict):
        web = nested.get("web")
        if isinstance(web, list) and web and isinstance(web[0], dict):
            markdown = web[0].get("markdown")
            if isinstance(markdown, str):
                return markdown
    return None


def extract_html(data: Any) -> str | None:
    """Return provider HTML without promoting it to semantic evidence text."""
    if not isinstance(data, dict):
        return None
    html = data.get("rawHtml")
    if not isinstance(html, str):
        html = data.get("html")
    if isinstance(html, str):
        return html
    nested = data.get("data")
    if isinstance(nested, dict):
        web = nested.get("web")
        if isinstance(web, list) and web and isinstance(web[0], dict):
            html = web[0].get("rawHtml")
            if not isinstance(html, str):
                html = web[0].get("html")
            if isinstance(html, str):
                return html
    return None


def extract_response_metadata(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    metadata = data.get("metadata")
    if isinstance(metadata, dict):
        return dict(metadata)
    nested = data.get("data")
    if isinstance(nested, dict):
        web = nested.get("web")
        if isinstance(web, list) and web and isinstance(web[0], dict):
            metadata = web[0].get("metadata")
            if isinstance(metadata, dict):
                return dict(metadata)
    return {}


def extract_text_snippet(data: Any, raw: bytes) -> str:
    if isinstance(data, dict):
        snippets: list[str] = []
        for key in ("title", "description", "snippet", "text", "content"):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                snippets.append(value.strip())
        nested = data.get("data")
        if isinstance(nested, dict):
            web = nested.get("web")
            if isinstance(web, list) and web and isinstance(web[0], dict):
                for key in ("title", "description", "snippet", "text", "content"):
                    value = web[0].get(key)
                    if isinstance(value, str) and value.strip():
                        snippets.append(value.strip())
        if snippets:
            return " ".join(snippets)[:1000]
    return raw.decode("utf-8", errors="replace")[:1000] if raw else ""


def _parse_json(payload: bytes | str | Any) -> Any:
    if isinstance(payload, bytes):
        try:
            return json.loads(payload)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {}
    if isinstance(payload, str):
        try:
            return json.loads(payload)
        except json.JSONDecodeError:
            return {}
    return payload


def _normalize_content_type(value: str | None) -> str | None:
    if not value:
        return None
    return value.split(";", 1)[0].strip().lower() or None


def _is_supported_content_type(value: str) -> bool:
    return value in _ALLOWED_CONTENT_TYPES or value.startswith("text/")


def _optional_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _optional_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _optional_str(value: Any) -> str | None:
    return str(value) if value is not None else None


__all__ = [
    "BoundedSubprocessRunner",
    "CandidatePreflightChecker",
    "CandidatePreflightResult",
    "ExtractionDeadlinePolicy",
    "ProviderCommandResult",
    "extract_html",
    "extract_markdown",
    "extract_response_metadata",
    "iter_search_items",
    "redact_diagnostic_value",
    "redact_error_text",
    "validate_candidate_url",
]
