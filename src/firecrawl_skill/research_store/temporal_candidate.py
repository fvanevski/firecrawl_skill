"""Canonical normalization of candidate and document temporal metadata."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlsplit

_PUBLICATION_KEYS = (
    "published_at",
    "publishedAt",
    "publishedDate",
    "published_date",
    "datePublished",
)
_UPDATE_KEYS = (
    "updated_at",
    "updatedAt",
    "updatedDate",
    "modified_at",
    "modifiedDate",
    "lastModified",
    "last_modified",
    "dateModified",
    "dateUpdated",
)
_JSON_LD_KEYS = ("jsonLd", "jsonld", "json_ld", "structuredData", "structured_data")
_JSON_LD_SCRIPT = re.compile(
    r"<script[^>]+type=[\"']application/ld\+json[\"'][^>]*>(?P<body>.*?)</script>",
    re.IGNORECASE | re.DOTALL,
)
_VISIBLE_UPDATE = re.compile(
    r"\b(?:last\s+updated|updated)\s*(?:on\s+|:\s*|-\s*)?"
    r"(?P<value>(?:\d{4}-\d{2}-\d{2}(?:[T ]\d{1,2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)?"
    r"|(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
    r"\s+\d{1,2},\s+\d{4}(?:\s+(?:at\s+)?\d{1,2}:\d{2}\s*(?:AM|PM))?))",
    re.IGNORECASE,
)
# Generated output can say "last updated" even though only the site was rebuilt.
_BUILD_LABEL = r"(?:documentation|docs?|website|site|page)\s+build"
_BUILD_PREFIX = re.compile(_BUILD_LABEL + r"[\s:–-]*$", re.IGNORECASE)
_BUILD_SUFFIX = re.compile(r"^\s*[(–-]\s*" + _BUILD_LABEL + r"\b", re.IGNORECASE)


_VISIBLE_PUBLICATION = re.compile(
    r"\bpublished\s*(?:on\s+|:\s*|-\s*)?"
    r"(?P<value>(?:\d{4}-\d{2}-\d{2}(?:[T ]\d{1,2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)?"
    r"|(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
    r"\s+\d{1,2},\s+\d{4}(?:\s+(?:at\s+)?\d{1,2}:\d{2}\s*(?:AM|PM))?))",
    re.IGNORECASE,
)
_PUBLICATION_MARKERS = {
    "article:published_time",
    "datepublished",
    "date_published",
    "publication_date",
    "publishdate",
    "pubdate",
}
_UPDATE_MARKERS = {
    "article:modified_time",
    "datemodified",
    "dateupdated",
    "last-modified",
    "last_modified",
    "modified_time",
    "updated_time",
}
_MARKDOWN_PUBLICATION_LINE = re.compile(
    r"^published(?:\s+on\s+|\s*:\s*|\s+-\s+)(?P<value>.{1,80})$",
    re.IGNORECASE,
)
_MARKDOWN_UPDATE_LINE = re.compile(
    r"^(?:last\s+updated|updated)(?:\s+on\s+|\s*:\s*|\s+-\s+)(?P<value>.{1,80})$",
    re.IGNORECASE,
)
_PAGE_LABEL = "page_text_label"
_PAGE_DATE_LINE = re.compile(
    r"^[\W_]*(?:this page was |page |date )?"
    r"(?P<label>last updated|last modified|updated|modified"
    r"|release date|released|published)\b(?: on\b)?\W{0,4}"
    r"(?P<value>\d{4}-\d{2}-\d{2}"
    r"|[a-z]{3,9}\.? \d{1,2},? \d{4}|\d{1,2} [a-z]{3,9}\.?,? \d{4})(?!\d)",
    re.IGNORECASE,
)
_PAGE_HEAD_LINES = 10
_PAGE_DATE_LABEL = re.compile(
    r"^(?:date |last )?(?:updated|modified|published)\W*$", re.I
)
_GITHUB_OPENED_LINE = re.compile(
    r"^(?:(?:\[[^\]\r\n]{1,64}\]\([^\r\n)]{1,256}\)|@?[A-Za-z0-9_.-]{1,64})\s+)?"
    r"opened\s+on\s+(?P<value>.{1,80})$",
    re.IGNORECASE,
)
_GITHUB_OPENED_LINK_LINE = re.compile(
    r"^(?:(?:\[[^\]\r\n]{1,64}\]\([^\r\n)]{1,256}\)|@?[A-Za-z0-9_.-]{1,64})\s+)?"
    r"opened\s+\[on\s+(?P<value>[^\]\r\n]{1,80})\]"
    r"\((?P<href>https://github\.com/[^\r\n)]{1,256})\)$",
    re.IGNORECASE,
)
_GITHUB_ACTOR_LINE = re.compile(
    r"^(?:\[[^\]\r\n]{1,64}\]\(https://github\.com/[A-Za-z0-9-]{1,39}/?\)"
    r"|@?[A-Za-z0-9_.-]{1,64})$",
    re.IGNORECASE,
)
_GITHUB_BODY_ACTION_LINES = frozenset(
    {"issue body actions", "pull request body actions"}
)
_MARKDOWN_RAW_HTML_OPEN = re.compile(
    r"^<(script|pre|style|textarea)(?:\s|>|$)",
    re.IGNORECASE,
)
_GITHUB_ISSUE_OR_PR_PATH = re.compile(
    r"^/[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/"
    r"[A-Za-z0-9_.-]{1,100}/(?:issues|pull)/\d{1,20}/?$",
    re.IGNORECASE,
)
_MAX_STRUCTURED_MAPPINGS = 128
_MAX_STRUCTURED_SEGMENTS = 64
_MAX_MARKDOWN_SIGNAL_LINES = 4096
_MAX_MARKDOWN_SCAN_CHARS = 262_144
_MAX_SOURCE_CONTEXT_URL = 2048


def parse_provider_datetime(value: Any) -> datetime | None:
    if value is None or isinstance(value, (dict, list, tuple)):
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        raw = str(value).strip()
        if not raw:
            return None
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            normalized = re.sub(r"\s+at\s+", " ", raw, flags=re.IGNORECASE)
            parsed = None
            for pattern in (
                "%B %d, %Y %I:%M %p",
                "%b %d, %Y %I:%M %p",
                "%B %d, %Y",
                "%b %d, %Y",
            ):
                try:
                    parsed = datetime.strptime(normalized, pattern).replace(
                        tzinfo=timezone.utc
                    )
                    break
                except ValueError:
                    continue
            if parsed is None:
                try:
                    parsed = parsedate_to_datetime(raw)
                except (TypeError, ValueError, IndexError):
                    return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def temporal_value_precision(value: Any) -> str:
    """Classify an accepted explicit temporal value as day-level or instant-level."""

    if isinstance(value, datetime):
        return "instant"
    raw = str(value).strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        return "day"
    normalized = re.sub(r"\s+at\s+", " ", raw, flags=re.IGNORECASE)
    for pattern in ("%B %d, %Y", "%b %d, %Y"):
        try:
            datetime.strptime(normalized, pattern)
            return "day"
        except ValueError:
            continue
    return "instant"


def resolve_consistent_temporal_values(
    observations: Sequence[tuple[Any, str | None]],
) -> datetime | None:
    """Reconcile compatible mixed-precision explicit observations.

    Day-level observations constrain the calendar day rather than asserting
    midnight.  When they agree with one exact instant, the exact instant wins.
    Distinct exact instants remain a conflict even when they share a day.
    """

    parsed: list[tuple[str, datetime, datetime]] = []
    for value, precision in observations:
        temporal = parse_provider_datetime(value)
        if temporal is None:
            return None
        resolved_precision = (
            precision
            if precision in {"day", "instant"}
            else temporal_value_precision(value)
        )
        parsed.append((resolved_precision, temporal, temporal.astimezone(timezone.utc)))
    if not parsed:
        return None

    exact = [item for item in parsed if item[0] == "instant"]
    coarse = [item for item in parsed if item[0] == "day"]
    if exact:
        exact_instants = {item[2] for item in exact}
        if len(exact_instants) != 1:
            return None
        represented_calendar_dates = {item[1].date() for item in exact}
        if any(item[1].date() not in represented_calendar_dates for item in coarse):
            return None
        return next(iter(exact_instants))

    calendar_dates = {item[1].date() for item in coarse}
    if len(calendar_dates) != 1:
        return None
    return coarse[0][2]


def canonical_temporal_signal_precision(
    entries: Sequence[Mapping[str, Any]],
) -> str | None:
    """Return the precision of one successfully canonicalized signal set."""

    if not entries or any(item.get("status") != "valid" for item in entries):
        return None
    precisions = {
        str(item.get("precision") or temporal_value_precision(item.get("raw")))
        for item in entries
    }
    return "instant" if "instant" in precisions else "day"


def _signal(
    target: list[dict[str, Any]],
    *,
    signal_class: str,
    source: str,
    field: str,
    value: Any,
) -> None:
    if value in (None, ""):
        return
    parsed = parse_provider_datetime(value)
    target.append(
        {
            "signal_class": signal_class,
            "source": source,
            "field": field,
            "raw": str(value),
            "parsed": parsed.isoformat() if parsed is not None else None,
            "status": "valid" if parsed is not None else "invalid",
        }
    )


def _signal_with_context(
    target: list[dict[str, Any]],
    *,
    signal_class: str,
    source: str,
    field: str,
    value: Any,
    context: Mapping[str, Any] | None = None,
) -> None:
    before = len(target)
    _signal(
        target,
        signal_class=signal_class,
        source=source,
        field=field,
        value=value,
    )
    if len(target) != before and context:
        target[-1]["context"] = {
            str(key): str(item)[:_MAX_SOURCE_CONTEXT_URL]
            for key, item in context.items()
            if item not in (None, "")
        }


def _github_issue_or_pr_context(
    source_context: Mapping[str, Any] | None,
) -> dict[str, str] | None:
    if not isinstance(source_context, Mapping):
        return None
    for key in ("final_url", "requested_url", "source_url"):
        value = source_context.get(key)
        if not isinstance(value, str) or not value:
            continue
        if len(value) > _MAX_SOURCE_CONTEXT_URL:
            return None
        try:
            parsed = urlsplit(value)
            hostname = parsed.hostname
            port = parsed.port
        except ValueError:
            return None
        if (
            parsed.scheme.casefold() != "https"
            or hostname != "github.com"
            or port not in (None, 443)
            or parsed.username is not None
            or parsed.password is not None
        ):
            return None
        if _GITHUB_ISSUE_OR_PR_PATH.fullmatch(parsed.path) is None:
            return None
        return {
            "source_kind": "github_issue_or_pr",
            "source_url": value,
        }
    return None


def _github_opened_value(line: str, github_context: Mapping[str, Any]) -> str | None:
    plain_match = _GITHUB_OPENED_LINE.fullmatch(line)
    if plain_match is not None:
        return plain_match.group("value")

    linked_match = _GITHUB_OPENED_LINK_LINE.fullmatch(line)
    if linked_match is None:
        return None
    source_url = github_context.get("source_url")
    if not isinstance(source_url, str):
        return None
    try:
        source = urlsplit(source_url)
        linked = urlsplit(linked_match.group("href"))
        linked_port = linked.port
    except ValueError:
        return None
    if (
        linked.scheme.casefold() != "https"
        or linked.hostname != "github.com"
        or linked_port not in (None, 443)
        or linked.username is not None
        or linked.password is not None
        or linked.path.rstrip("/") != source.path.rstrip("/")
        or linked.query
        or re.fullmatch(r"issue-\d{1,32}", linked.fragment) is None
    ):
        return None
    return linked_match.group("value")


def _normalize_markdown_signal_line(raw_line: str) -> str:
    line = " ".join(raw_line.strip().split())
    if line.startswith(("- ", "* ", "+ ")):
        line = line[2:].strip()
    return line.replace("**", "").replace("__", "").strip()


def _bounded_complete_markdown_lines(text: str) -> list[str]:
    bounded = text[:_MAX_MARKDOWN_SCAN_CHARS]
    if (
        len(text) > _MAX_MARKDOWN_SCAN_CHARS
        and bounded
        and not bounded.endswith(("\n", "\r"))
    ):
        boundary = max(bounded.rfind("\n"), bounded.rfind("\r"))
        bounded = bounded[: boundary + 1] if boundary >= 0 else ""
    return bounded.splitlines()[:_MAX_MARKDOWN_SIGNAL_LINES]


def _markdown_signal_lines(text: str) -> list[tuple[int, str]]:
    result: list[tuple[int, str]] = []
    fenced: tuple[str, int] | None = None
    html_comment = False
    raw_html_tag: str | None = None
    for line_index, raw_line in enumerate(_bounded_complete_markdown_lines(text)):
        stripped = raw_line.lstrip(" ")
        indent = len(raw_line) - len(stripped)
        fence_char = stripped[:1]
        fence_length = 0
        if indent <= 3 and fence_char in {"`", "~"}:
            fence_length = len(stripped) - len(stripped.lstrip(fence_char))
        if fenced is not None:
            if (
                fence_char == fenced[0]
                and fence_length >= fenced[1]
                and stripped[fence_length:].strip() == ""
            ):
                fenced = None
            continue
        if html_comment:
            if "-->" in stripped:
                html_comment = False
            continue
        if raw_html_tag is not None:
            if re.search(
                rf"</{re.escape(raw_html_tag)}\s*>",
                stripped,
                re.IGNORECASE,
            ):
                raw_html_tag = None
            continue
        if fence_length >= 3:
            fenced = (fence_char, fence_length)
            continue
        if raw_line.startswith("\t") or raw_line.startswith("    "):
            continue
        if indent <= 3 and stripped.startswith("<!--"):
            if "-->" not in stripped[4:]:
                html_comment = True
            continue
        raw_html_open = _MARKDOWN_RAW_HTML_OPEN.match(stripped) if indent <= 3 else None
        if raw_html_open is not None:
            tag = raw_html_open.group(1).casefold()
            if re.search(rf"</{re.escape(tag)}\s*>", stripped, re.IGNORECASE) is None:
                raw_html_tag = tag
            continue
        if len(raw_line) > 512:
            continue
        line = _normalize_markdown_signal_line(raw_line)
        if line:
            result.append((line_index, line))
    return result


def _github_header_opened_value(
    lines: Sequence[tuple[int, str]],
    github_context: Mapping[str, Any] | None,
) -> str | None:
    if github_context is None:
        return None
    for position, (_line_index, line) in enumerate(lines):
        if line.casefold() not in _GITHUB_BODY_ACTION_LINES:
            continue
        if position < 2:
            return None
        actor_line = lines[position - 2][1]
        opened_line = lines[position - 1][1]
        if _GITHUB_ACTOR_LINE.fullmatch(actor_line) is None:
            return None
        return _github_opened_value(opened_line, github_context)
    return None


def only_page_labels(signals: Sequence[Mapping[str, Any]]) -> bool:
    """Say whether a labelled line of text is all that dates the page."""
    return bool(signals) and all(item["source"] == _PAGE_LABEL for item in signals)


def _page_date(value: str) -> str | None:
    """Return a written date such as ``Dec. 8, 2026`` in ISO form."""
    words = value.replace(".", "").replace(",", "")
    for pattern in ("%Y-%m-%d", "%B %d %Y", "%b %d %Y", "%d %B %Y", "%d %b %Y"):
        try:
            return datetime.strptime(words, pattern).date().isoformat()
        except ValueError:
            continue
    return None


def _build_marker(text: str, start: int, end: int) -> bool:
    return bool(
        _BUILD_PREFIX.search(text[max(0, start - 64) : start])
        or _BUILD_SUFFIX.search(text[end : end + 64])
    )


def _build_dates(text: str) -> set[str]:
    return {
        stamp.date().isoformat()
        for pattern in (_VISIBLE_UPDATE, _VISIBLE_PUBLICATION)
        for match in pattern.finditer(text)
        if _build_marker(text, match.start(), match.end())
        and (stamp := parse_provider_datetime(match["value"])) is not None
    }


def _collect_page_dates(
    lines: Sequence[tuple[int, str]],
    publications: list[dict[str, Any]],
    updates: list[dict[str, Any]],
) -> None:
    """Read a page's own labelled dates if it gives none in a stricter form."""
    found: dict[str, list[tuple[str, str]]] = {"publication": [], "update": []}
    for index, (_line, text) in enumerate(lines):
        if _PAGE_DATE_LABEL.match(text) and index + 1 < len(lines):
            text = f"{text} {lines[index + 1][1]}"
        match = _PAGE_DATE_LINE.match(text)
        if (
            match
            and not _build_marker(text, match.start("label"), match.end("value"))
            and (value := _page_date(match["value"]))
        ):
            label = match["label"].lower()
            kind = (
                "update" if label.endswith(("updated", "modified")) else "publication"
            )
            # Further down, this is the date of another article or of a product.
            if kind == "publication" and index >= _PAGE_HEAD_LINES:
                continue
            if label.startswith("release") and text.startswith("|"):
                continue
            found[kind].append((label, value))
    for kind, target in (("publication", publications), ("update", updates)):
        if found[kind] and not any(item["status"] == "valid" for item in target):
            target.clear()
            for label, value in dict.fromkeys(found[kind]):
                _signal_with_context(
                    target,
                    signal_class=kind,
                    source=_PAGE_LABEL,
                    field=label,
                    value=value,
                )


def _collect_markdown_signals(
    text: str,
    *,
    source_context: Mapping[str, Any] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], set[str]]:
    publications: list[dict[str, Any]] = []
    updates: list[dict[str, Any]] = []
    build_dates: set[str] = set()
    github_context = _github_issue_or_pr_context(source_context)
    signal_lines = _markdown_signal_lines(text)
    if github_context is None:
        for index, (_line_index, line) in enumerate(signal_lines):
            update_match = _MARKDOWN_UPDATE_LINE.fullmatch(line)
            line_builds = _build_dates(line)
            build_dates.update(line_builds)
            if update_match is not None and not line_builds:
                _signal_with_context(
                    updates,
                    signal_class="update",
                    source="markdown_explicit_marker",
                    field="updated",
                    value=update_match.group("value"),
                )
            publication_match = _MARKDOWN_PUBLICATION_LINE.fullmatch(line)
            if (
                publication_match is not None
                and index < _PAGE_HEAD_LINES
                and not line_builds
            ):
                _signal_with_context(
                    publications,
                    signal_class="publication",
                    source="markdown_explicit_marker",
                    field="published",
                    value=publication_match.group("value"),
                )
        _collect_page_dates(signal_lines, publications, updates)
    opened_value = _github_header_opened_value(signal_lines, github_context)
    if opened_value is not None:
        _signal_with_context(
            publications,
            signal_class="publication",
            source="github_issue_pr_opened_marker",
            field="opened_on",
            value=opened_value,
            context=github_context,
        )
    return publications, updates, build_dates


def _mapping_signals(
    mapping: Mapping[str, Any], *, source: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    publications: list[dict[str, Any]] = []
    updates: list[dict[str, Any]] = []
    for key in _PUBLICATION_KEYS:
        _signal(
            publications,
            signal_class="publication",
            source=source,
            field=key,
            value=mapping.get(key),
        )
    for key in _UPDATE_KEYS:
        _signal(
            updates,
            signal_class="update",
            source=source,
            field=key,
            value=mapping.get(key),
        )
    return publications, updates


def _structured_values(value: Any) -> list[Mapping[str, Any]]:
    """Return a bounded recursive census of mappings in structured metadata."""

    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return []
    result: list[Mapping[str, Any]] = []
    stack: list[Any] = [value]
    seen: set[int] = set()
    while stack and len(result) < _MAX_STRUCTURED_MAPPINGS:
        current = stack.pop()
        if isinstance(current, Mapping):
            identity = id(current)
            if identity in seen:
                continue
            seen.add(identity)
            result.append(current)
            children = list(current.values())
            stack.extend(reversed(children))
        elif isinstance(current, Sequence) and not isinstance(current, (str, bytes)):
            stack.extend(reversed(list(current)))
    return result


def _collect_raw_signals(
    raw: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    publications, updates = _mapping_signals(raw, source="provider_item")
    metadata = raw.get("metadata")
    if isinstance(metadata, Mapping):
        pub, upd = _mapping_signals(metadata, source="provider_metadata")
        publications.extend(pub)
        updates.extend(upd)

    containers = [raw]
    if isinstance(metadata, Mapping):
        containers.append(metadata)
    for container in containers:
        for key in _JSON_LD_KEYS:
            for index, structured in enumerate(_structured_values(container.get(key))):
                pub, upd = _mapping_signals(structured, source=f"json_ld:{key}:{index}")
                publications.extend(pub)
                updates.extend(upd)
    return publications, updates


def _canonical_signal(
    entries: Sequence[Mapping[str, Any]],
) -> tuple[datetime | None, str]:
    if not entries:
        return None, "unknown"
    if any(item.get("status") != "valid" for item in entries):
        return None, "explicit_provider_invalid"
    observations: list[tuple[Any, str | None]] = []
    for item in entries:
        raw = item.get("raw")
        parsed = parse_provider_datetime(raw)
        if parsed is None:
            return None, "explicit_provider_invalid"
        observations.append((raw, item.get("precision")))
    resolved = resolve_consistent_temporal_values(observations)
    if resolved is None:
        return None, "explicit_provider_conflict"
    return resolved, "explicit_provider_valid"


class _TemporalHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.publications: list[dict[str, Any]] = []
        self.updates: list[dict[str, Any]] = []
        self.text_parts: list[str] = []

    @staticmethod
    def _attrs(attrs: list[tuple[str, str | None]]) -> dict[str, str]:
        return {str(key).casefold(): str(value or "") for key, value in attrs}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = self._attrs(attrs)
        lowered = tag.casefold()
        marker = (
            values.get("property") or values.get("itemprop") or values.get("name") or ""
        ).casefold()
        if lowered == "meta":
            content = values.get("content")
            if marker in _PUBLICATION_MARKERS:
                _signal(
                    self.publications,
                    signal_class="publication",
                    source="html_meta",
                    field=marker,
                    value=content,
                )
            elif marker in _UPDATE_MARKERS:
                _signal(
                    self.updates,
                    signal_class="update",
                    source="html_meta",
                    field=marker,
                    value=content,
                )
        elif lowered == "time":
            temporal = values.get("datetime")
            if marker in _PUBLICATION_MARKERS:
                _signal(
                    self.publications,
                    signal_class="publication",
                    source="html_time",
                    field=marker,
                    value=temporal,
                )
            elif marker in _UPDATE_MARKERS:
                _signal(
                    self.updates,
                    signal_class="update",
                    source="html_time",
                    field=marker,
                    value=temporal,
                )

    def handle_data(self, data: str) -> None:
        text = " ".join(data.split())
        if text:
            self.text_parts.append(text)


def _segment_payload(
    structured: Mapping[str, Any], *, source: str
) -> dict[str, Any] | None:
    publications, updates = _mapping_signals(structured, source=source)
    if not publications and not updates:
        return None
    publication, publication_status = _canonical_signal(publications)
    update, update_status = _canonical_signal(updates)
    segment_type = structured.get("@type")
    if isinstance(segment_type, Sequence) and not isinstance(
        segment_type, (str, bytes)
    ):
        segment_type = ",".join(str(value) for value in segment_type)
    return {
        "source": source,
        "type": str(segment_type or ""),
        "headline": str(structured.get("headline") or structured.get("name") or ""),
        "url": str(structured.get("url") or ""),
        "published_at": publication.isoformat() if publication is not None else None,
        "updated_at": update.isoformat() if update is not None else None,
        "publication_status": publication_status,
        "update_status": update_status,
        "publication_signals": publications,
        "update_signals": updates,
    }


def canonical_candidate_temporal(
    raw: Mapping[str, Any],
    *,
    stored_publication: Any = None,
    stored_signals: Mapping[str, Any] | None = None,
) -> tuple[datetime | None, dict[str, Any]]:
    """Separate explicit publication/update signals from ambiguous provider dates.

    Generic provider ``date`` never becomes publication. Invalid or conflicting
    explicit signals fail closed to unknown while retaining bounded provenance.
    """

    previous = dict(stored_signals or {})
    signals = dict(previous)
    for key in (
        "published_date",
        "updated_date",
        "provider_date",
        "publication_raw",
        "publication_status",
        "update_status",
        "publication_signals",
        "update_signals",
    ):
        signals.pop(key, None)

    publications, updates = _collect_raw_signals(raw)
    publication, publication_status = _canonical_signal(publications)
    update, update_status = _canonical_signal(updates)

    if not publications and stored_publication is not None:
        publication = parse_provider_datetime(stored_publication)
        publication_status = (
            "previous_explicit_provider" if publication is not None else "unknown"
        )
    if not updates and previous.get("updated_date") not in (None, ""):
        previous_update = parse_provider_datetime(previous.get("updated_date"))
        previous_status = previous.get("update_status")
        if previous_update is not None and previous_status in {
            "explicit_provider_valid",
            "previous_explicit_provider",
        }:
            update = previous_update
            update_status = "previous_explicit_provider"

    signals["publication_status"] = publication_status
    signals["update_status"] = update_status
    signals["publication_signals"] = [dict(item) for item in publications]
    signals["update_signals"] = [dict(item) for item in updates]
    if publications:
        signals["publication_raw"] = str(publications[0]["raw"])
    if publication is not None:
        signals["published_date"] = publication.isoformat()
    if update is not None:
        single_raw = updates[0]["raw"] if len(updates) == 1 else update.isoformat()
        signals["updated_date"] = str(single_raw)
    provider_date = raw.get("date")
    if provider_date in (None, ""):
        provider_date = previous.get("provider_date")
    if provider_date not in (None, ""):
        signals["provider_date"] = str(provider_date)
    return publication, signals


def extract_document_temporal_signals(
    content: bytes,
    *,
    mime_type: str,
    transport_metadata: Mapping[str, Any] | None = None,
    source_context: Mapping[str, Any] | None = None,
    known_build_dates: Sequence[str] = (),
) -> dict[str, Any]:
    """Extract bounded explicit document publication/update provenance."""

    publications: list[dict[str, Any]] = []
    updates: list[dict[str, Any]] = []
    build_dates: set[str] = set()
    structured_segments: list[dict[str, Any]] = []
    text = content.decode("utf-8", errors="replace")
    base_type = mime_type.split(";", 1)[0].strip().lower()

    if base_type in {"text/html", "application/xhtml+xml"}:
        parser = _TemporalHTMLParser()
        parser.feed(text)
        publications.extend(parser.publications)
        updates.extend(parser.updates)
        for script_index, match in enumerate(_JSON_LD_SCRIPT.finditer(text)):
            for structured_index, structured in enumerate(
                _structured_values(match.group("body"))
            ):
                source = f"document_json_ld:{script_index}:{structured_index}"
                pub, upd = _mapping_signals(structured, source=source)
                publications.extend(pub)
                updates.extend(upd)
                if len(structured_segments) < _MAX_STRUCTURED_SEGMENTS:
                    segment = _segment_payload(structured, source=source)
                    if segment is not None:
                        structured_segments.append(segment)
        visible = " ".join(parser.text_parts)
        build_dates = _build_dates(visible)
        if not updates:
            match = next(
                (
                    m
                    for m in _VISIBLE_UPDATE.finditer(visible)
                    if not _build_marker(visible, m.start(), m.end())
                ),
                None,
            )
            if match is not None:
                _signal(
                    updates,
                    signal_class="update",
                    source="page_text_explicit_marker",
                    field="updated",
                    value=match.group("value"),
                )
        if not publications:
            match = next(
                (
                    m
                    for m in _VISIBLE_PUBLICATION.finditer(visible)
                    if not _build_marker(visible, m.start(), m.end())
                ),
                None,
            )
            if match is not None:
                _signal(
                    publications,
                    signal_class="publication",
                    source="page_text_explicit_marker",
                    field="published",
                    value=match.group("value"),
                )
    elif base_type == "text/markdown":
        markdown_publications, markdown_updates, build_dates = (
            _collect_markdown_signals(
                text,
                source_context=source_context,
            )
        )
        publications.extend(markdown_publications)
        updates.extend(markdown_updates)
    elif base_type == "application/json":
        for structured_index, structured in enumerate(_structured_values(text)):
            source = f"document_json:{structured_index}"
            pub, upd = _mapping_signals(structured, source=source)
            publications.extend(pub)
            updates.extend(upd)
            if len(structured_segments) < _MAX_STRUCTURED_SEGMENTS:
                segment = _segment_payload(structured, source=source)
                if segment is not None:
                    structured_segments.append(segment)

    build_dates.update(known_build_dates)

    metadata = transport_metadata or {}
    headers = metadata.get("headers")
    if isinstance(headers, Mapping):
        for key, value in headers.items():
            if str(key).casefold() == "last-modified":
                _signal(
                    updates,
                    signal_class="update",
                    source="http_header",
                    field="Last-Modified",
                    value=value,
                )

    publications = [
        item
        for item in publications
        if str(item.get("parsed") or "")[:10] not in build_dates
    ]
    updates = [
        item
        for item in updates
        if str(item.get("parsed") or "")[:10] not in build_dates
    ]
    if not only_page_labels(updates):
        updates = [item for item in updates if item["source"] != _PAGE_LABEL]
    publication, publication_status = _canonical_signal(publications)
    update, update_status = _canonical_signal(updates)
    source_semantics = _github_issue_or_pr_context(source_context)
    return {
        "publication_status": publication_status,
        "update_status": update_status,
        "published_at": publication.isoformat() if publication is not None else None,
        "updated_at": update.isoformat() if update is not None else None,
        "build_dates": sorted(build_dates),
        "publication_signals": publications,
        "update_signals": updates,
        "structured_temporal_segments": structured_segments,
        "source_semantics": dict(source_semantics or {"source_kind": "generic"}),
    }


def ranking_safe_raw_item(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Prevent ranking compatibility code from treating generic date as publication."""
    result = dict(raw)
    result.pop("date", None)
    return result


__all__ = [
    "canonical_candidate_temporal",
    "canonical_temporal_signal_precision",
    "extract_document_temporal_signals",
    "only_page_labels",
    "parse_provider_datetime",
    "ranking_safe_raw_item",
    "resolve_consistent_temporal_values",
    "temporal_value_precision",
]
