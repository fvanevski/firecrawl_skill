"""Pure temporal qualification policy shared by evidence and terminal gates."""

from __future__ import annotations

import re
from calendar import monthrange
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any

_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_BLOCKING_STATUSES = frozenset(
    {
        "explicit_invalid",
        "explicit_conflict",
        "explicit_provider_invalid",
        "explicit_provider_conflict",
    }
)
_TEMPORAL_BASES = frozenset(
    {
        "none",
        "publication_within",
        "publication_or_update_within",
        "event_within",
        "current_as_of",
        "conjunctive",
    }
)
_DATED_SOURCE_BASES = frozenset(
    {"publication_within", "publication_or_update_within", "conjunctive"}
)


@dataclass(frozen=True)
class TemporalQualification:
    """Obligation-specific temporal qualification for one passage."""

    status: str
    basis: str
    reason: str
    authoritative_time: str | None = None

    def __post_init__(self) -> None:
        if self.status not in {"satisfies", "violates", "unresolved"}:
            raise ValueError("unsupported temporal qualification status")
        if self.basis not in _TEMPORAL_BASES:
            raise ValueError("unsupported temporal qualification basis")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def normalize_temporal(value: Any) -> datetime | None:
    """Normalize ISO/RFC temporal evidence without fabricating a timestamp."""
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
            try:
                parsed = parsedate_to_datetime(raw)
            except (TypeError, ValueError, IndexError):
                return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def parse_bound(value: str, *, end_of_day: bool = False) -> datetime:
    raw = str(value).strip()
    parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    if end_of_day and _DATE_ONLY.fullmatch(raw):
        return parsed + timedelta(days=1)
    return parsed


def answer_date_range(value: str) -> tuple[date, date] | None:
    """Return the inclusive range implied by an answer's date precision."""
    value = value.strip()
    if not re.fullmatch(r"[0-9]{4}(?:-[0-9]{2}){0,2}", value):
        return None
    parts = [int(part) for part in value.split("-")]
    year, month, day = (parts + [1, 1])[:3]
    try:
        first = date(year, month, day)
    except ValueError:
        return None
    if len(parts) == 1:
        return first, date(year, 12, 31)
    if len(parts) == 2:
        return first, date(year, month, monthrange(year, month)[1])
    return first, first


def answer_recency_cutoff(today: date) -> date:
    """Use the same two-year lookback for a dated current claim and comparison."""
    year = max(1, today.year - 2)
    return date(year, today.month, min(today.day, monthrange(year, today.month)[1]))


def current_answer_gap(
    sources: Mapping[str, str],
    publications: Mapping[str, str | None],
    primary_sources: set[str] | None,
    *,
    today: date,
) -> str:
    """Explain when a changing answer has neither recent nor undated primary evidence."""
    cutoff = answer_recency_cutoff(today)
    ranges = {
        pid: answer_date_range(value) or answer_date_range(publications.get(pid) or "")
        for pid, value in sources.items()
    }
    if not ranges or any(
        days[0] <= today and days[1] >= cutoff
        if days
        else primary_sources is None or pid in primary_sources
        for pid, days in ranges.items()
    ):
        return ""
    if all(days and days[1] < cutoff for days in ranges.values()):
        most_recent = max(days[1] for days in ranges.values() if days)
        return f"only old evidence was found for the current answer (through {most_recent.year})"
    return "the available sources do not establish when this answer was current"


def time_window_gap(
    sources: Mapping[str, str],
    publications: Mapping[str, str | None],
    time_window: Mapping[str, Any] | None,
    *,
    temporal_basis: str = "none",
) -> str:
    """Reject dated supporting claims that fall strictly outside spec.time_window.

    Point-in-time ``current_as_of`` questions are skipped because an earlier or
    later source can legitimately report the state that held on the target date.
    """
    if not time_window or temporal_basis in {"as_of", "current_as_of"}:
        return ""
    try:
        start_dt, end_dt = _window_bounds(time_window)
    except ValueError:
        return ""
    start_date = start_dt.date() if start_dt is not None else None
    end_date = (
        (end_dt - timedelta(microseconds=1)).date() if end_dt is not None else None
    )
    if start_date is None and end_date is None:
        return ""
    dated_ranges: list[tuple[date, date, bool]] = []
    for pid, as_of in sources.items():
        as_of_days = answer_date_range(as_of)
        if as_of_days is not None:
            dated_ranges.append((as_of_days[0], as_of_days[1], False))
            continue
        pub_days = answer_date_range(publications.get(pid) or "")
        if pub_days is None:
            return ""
        dated_ranges.append((pub_days[0], pub_days[1], True))
    if not dated_ranges:
        return ""
    for low, high, from_pub in dated_ranges:
        in_start = start_date is None or high >= start_date
        # For event_within, a retrospective page published *after* end_date can
        # still report an event inside [start_date, end_date]; only a page
        # published before start_date cannot report an event in that window.
        in_end = (
            True
            if (from_pub and temporal_basis == "event_within")
            else (end_date is None or low <= end_date)
        )
        if in_start and in_end:
            return ""
    bounds = (
        f"{start_date.isoformat() if start_date else '..'} to "
        f"{end_date.isoformat() if end_date else '..'}"
    )
    latest = max(high for _, high, _ in dated_ranges)
    return (
        f"the cited evidence is dated {latest.isoformat()}, "
        f"outside the requested time window ({bounds})"
    )


_FUTURE_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2}|2100)\b")
_FUTURE_PAST_OUTCOME_RE = re.compile(
    r"\b(?:won|winner(?:\s+of)?|was\s+elected|were\s+elected|happened|"
    r"released|died|scored|defeated|beat|medal\s+standings|final\s+score|"
    r"certified\s+results|changed\s+in)\b",
    re.IGNORECASE,
)
_FUTURE_SCHEDULED_CUE_RE = re.compile(
    r"\b(?:will|scheduled?|planned|expected|forecast|predict(?:ed|ion)?|"
    r"candidates?|host(?:ing)?|roadmap|upcoming|odds|polls?|qualified|"
    r"codename|target(?:ed)?|slated|bid|draft|budget|rules?|selection|"
    r"announced?)\b",
    re.IGNORECASE,
)


def is_unanswerable_future_outcome(objective: str, *, today: date) -> str | None:
    """Return a reason when objective asks for a past-tense outcome of a future year."""
    if not objective or _FUTURE_SCHEDULED_CUE_RE.search(objective):
        return None
    years = [int(match.group(1)) for match in _FUTURE_YEAR_RE.finditer(objective)]
    if not years or any(year <= today.year for year in years):
        return None
    if not _FUTURE_PAST_OUTCOME_RE.search(objective):
        return None
    future_year = min(years)
    return (
        f"asks for the outcome of a future year ({future_year}) "
        f"before it has occurred (today is {today.isoformat()})"
    )


def resolved_temporal_basis(spec: Mapping[str, Any]) -> str:
    """Resolve explicit v1 ResearchSpec basis with a compatibility fallback."""

    raw_basis = spec.get("temporal_basis")
    if hasattr(raw_basis, "value"):
        raw_basis = raw_basis.value
    basis = str(raw_basis or "none")
    if basis != "none":
        if basis not in _TEMPORAL_BASES:
            raise ValueError(f"unsupported temporal basis: {basis}")
        return basis

    window = spec.get("time_window") or {}
    has_window = isinstance(window, Mapping) and bool(
        window.get("start") or window.get("end")
    )
    has_freshness = any(
        item.get("max_age_days") is not None
        for item in spec.get("freshness_requirements", ())
        if isinstance(item, Mapping)
    )
    if has_window and has_freshness:
        return "conjunctive"
    if has_window:
        return "publication_within"
    if has_freshness:
        return "publication_or_update_within"
    return "none"


def has_temporal_obligations(spec: Mapping[str, Any]) -> bool:
    """Say whether the question limits the dates of its sources.

    An event or an "as of" date is part of what is asked. A page of any date can
    answer it, so the answer is judged by what the page says.
    """
    return resolved_temporal_basis(spec) in _DATED_SOURCE_BASES


def _reference(now: datetime | None) -> datetime:
    reference = now or datetime.now(timezone.utc)
    return (
        reference
        if reference.tzinfo is not None
        else reference.replace(tzinfo=timezone.utc)
    )


def _window_bounds(
    time_window: Mapping[str, Any] | None,
) -> tuple[datetime | None, datetime | None]:
    window = time_window or {}
    start_raw = window.get("start")
    end_raw = window.get("end")
    return (
        parse_bound(str(start_raw)) if start_raw else None,
        parse_bound(str(end_raw), end_of_day=True) if end_raw else None,
    )


def _in_window(
    value: datetime,
    time_window: Mapping[str, Any] | None,
    *,
    now: datetime | None = None,
) -> bool:
    start, end = _window_bounds(time_window)
    reference = _reference(now)
    return (
        value <= reference
        and (start is None or value >= start)
        and (end is None or value < end)
    )


def _provenance(passage: Mapping[str, Any]) -> Mapping[str, Any]:
    value = passage.get("temporal_provenance")
    return value if isinstance(value, Mapping) else {}


def _field_status(
    passage: Mapping[str, Any], provenance: Mapping[str, Any], name: str
) -> str:
    value = provenance.get(f"{name}_status")
    if value is None:
        value = passage.get(f"{name}_status")
    return str(value or "unknown")


def _qualification_for_publication(
    passage: Mapping[str, Any], spec: Mapping[str, Any], *, now: datetime | None
) -> TemporalQualification:
    provenance = _provenance(passage)
    status = _field_status(passage, provenance, "publication")
    publication = normalize_temporal(passage.get("published_at"))
    if publication is None or status in _BLOCKING_STATUSES:
        reason = (
            "explicit_publication_authority_invalid_or_conflicting"
            if status in _BLOCKING_STATUSES
            else "missing_publication_authority"
        )
        return TemporalQualification("unresolved", "publication_within", reason)
    if not _in_window(publication, spec.get("time_window"), now=now):
        return TemporalQualification(
            "violates",
            "publication_within",
            "explicit_publication_out_of_window",
            publication.isoformat(),
        )
    return TemporalQualification(
        "satisfies",
        "publication_within",
        "authoritative_publication_in_window",
        publication.isoformat(),
    )


def _freshness_max_age(spec: Mapping[str, Any]) -> int | None:
    ages = [
        int(item["max_age_days"])
        for item in spec.get("freshness_requirements", ())
        if isinstance(item, Mapping) and item.get("max_age_days") is not None
    ]
    return min(ages) if ages else None


def _qualification_for_publication_or_update(
    passage: Mapping[str, Any], spec: Mapping[str, Any], *, now: datetime | None
) -> TemporalQualification:
    provenance = _provenance(passage)
    publication_status = _field_status(passage, provenance, "publication")
    update_status = _field_status(passage, provenance, "update")
    publication = normalize_temporal(passage.get("published_at"))
    update = normalize_temporal(
        passage.get("updated_at") or passage.get("last_modified")
    )
    publication_blocked = publication_status in _BLOCKING_STATUSES
    update_blocked = update_status in _BLOCKING_STATUSES
    publication_authority = None if publication_blocked else publication
    update_authority = None if update_blocked else update

    max_age = _freshness_max_age(spec)
    if max_age is not None:
        reference = _reference(now)
        # Pages mostly give a day without a time, so the first day counts whole.
        cutoff = (reference - timedelta(days=max_age)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        qualifying = [
            value
            for value in (publication_authority, update_authority)
            if value is not None and cutoff <= value <= reference
        ]
        if qualifying:
            value = max(qualifying)
            return TemporalQualification(
                "satisfies",
                "publication_or_update_within",
                "authoritative_publication_or_update_is_fresh",
                value.isoformat(),
            )
        if publication_authority is not None and update_authority is not None:
            return TemporalQualification(
                "violates",
                "publication_or_update_within",
                "authoritative_publication_and_update_are_stale_or_future",
            )
        if publication_blocked or update_blocked:
            return TemporalQualification(
                "unresolved",
                "publication_or_update_within",
                "explicit_publication_or_update_authority_invalid_or_conflicting",
            )
        missing = (
            "missing_publication_authority"
            if publication_authority is None and update_authority is not None
            else "missing_update_authority"
            if update_authority is None and publication_authority is not None
            else "missing_publication_or_update_authority"
        )
        return TemporalQualification(
            "unresolved", "publication_or_update_within", missing
        )

    window = spec.get("time_window")
    values = [
        value
        for value in (publication_authority, update_authority)
        if value is not None
    ]
    qualifying = [value for value in values if _in_window(value, window, now=now)]
    if qualifying:
        value = max(qualifying)
        return TemporalQualification(
            "satisfies",
            "publication_or_update_within",
            "authoritative_publication_or_update_in_window",
            value.isoformat(),
        )
    if publication_authority is not None and update_authority is not None:
        return TemporalQualification(
            "violates",
            "publication_or_update_within",
            "authoritative_publication_and_update_out_of_window",
        )
    if publication_blocked or update_blocked:
        return TemporalQualification(
            "unresolved",
            "publication_or_update_within",
            "explicit_publication_or_update_authority_invalid_or_conflicting",
        )
    return TemporalQualification(
        "unresolved",
        "publication_or_update_within",
        "missing_publication_or_update_authority",
    )


def passage_temporal_qualification(
    passage: Mapping[str, Any],
    spec: Mapping[str, Any],
    *,
    now: datetime | None = None,
) -> TemporalQualification:
    """Return satisfies/violates/unresolved for this passage and obligation."""

    basis = resolved_temporal_basis(spec)
    if basis not in _DATED_SOURCE_BASES:
        return TemporalQualification("satisfies", basis, "no_temporal_obligation")
    if basis == "publication_within":
        return _qualification_for_publication(passage, spec, now=now)
    if basis == "publication_or_update_within":
        return _qualification_for_publication_or_update(passage, spec, now=now)
    if basis == "conjunctive":
        publication = _qualification_for_publication(passage, spec, now=now)
        if publication.status != "satisfies":
            return TemporalQualification(
                publication.status,
                "conjunctive",
                publication.reason,
                publication.authoritative_time,
            )
        freshness = _qualification_for_publication_or_update(passage, spec, now=now)
        return TemporalQualification(
            freshness.status,
            "conjunctive",
            freshness.reason,
            freshness.authoritative_time,
        )
    raise ValueError(f"unsupported temporal basis: {basis}")


def passage_temporally_qualifies(
    passage: Mapping[str, Any],
    spec: Mapping[str, Any],
    *,
    now: datetime | None = None,
) -> bool:
    """Compatibility wrapper around typed temporal qualification."""

    return passage_temporal_qualification(passage, spec, now=now).status == "satisfies"


__all__ = [
    "TemporalQualification",
    "has_temporal_obligations",
    "is_unanswerable_future_outcome",
    "normalize_temporal",
    "parse_bound",
    "passage_temporal_qualification",
    "passage_temporally_qualifies",
    "resolved_temporal_basis",
    "time_window_gap",
]
