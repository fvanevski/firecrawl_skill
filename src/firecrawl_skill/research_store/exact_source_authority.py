"""Deterministic exact-source identity and bounded insufficiency contracts.

Issue #375 requires an explicitly named canonical resource to remain distinct
from a generic source class.  This module owns only deterministic identity
normalization and the typed gap used when that authority cannot be established;
it does not infer source equivalence from organization, domain, title, or model
judgment.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Collection, Mapping, Sequence
from urllib.parse import urlsplit
from uuid import UUID

from .read_models import (
    CandidateOccurrenceRecord,
    CandidateRecord,
    ExtractedAssetRecord,
)
from .url import canonicalize_url

_IDENTITY_KEYS = (
    "requested_url",
    "canonical_url",
    "final_url",
    "source_url",
    "url",
    "original_url",
)
_URL_TOKEN_RE = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)
_CLAUSE_SPLIT_RE = re.compile(r"[\n;!?(),]|(?::\s+)|(?:\.\s+)")
_NEGATED_URL_RE = re.compile(
    r"(?:^\s*not\s*(?:use|using|from|cite|citing|read|reading|check|checking|fetch|fetching)?\s*$)|"
    r"\b(?:do\s+not|don't|dont|never|without|avoid|avoiding|ignore|ignoring|"
    r"skip|skipping|exclude|excluding|except|instead\s+of|rather\s+than)\b",
    re.IGNORECASE,
)
_MAILING_LIST_HOSTS = frozenset(
    {"mail-archive.com", "www.mail-archive.com", "marc.info", "groups.google.com"}
)
_PREVIEW_HOST_SUFFIXES = (".netlify.app", ".vercel.app", ".pages.dev")
_CODE_HOSTS = frozenset({"github.com", "raw.githubusercontent.com", "gitlab.com"})
_CONFIG_FILE_SUFFIXES = (".conf", ".ini", ".cfg")
_DOC_VERSION_RE = re.compile(
    r"^(?P<prefix>.*?/(?:docs|doc|refman|manual|en)/)(?P<ver>\d+(?:\.\d+)+|\d{1,2})/",
    re.IGNORECASE,
)
_DOC_CURRENT_RE = re.compile(
    r"^(?P<prefix>.*?/(?:docs|doc|refman|manual|en)/)(?:current|latest|stable)/",
    re.IGNORECASE,
)
_REPO_VERSION_RE = re.compile(
    r"^(?P<prefix>/[^/]+/[^/]+/(?:(?:blob|raw)/)?)(?P<ver>v?\d+(?:\.\d+)+)/",
    re.IGNORECASE,
)
_REPO_CURRENT_RE = re.compile(
    r"^(?P<prefix>/[^/]+/[^/]+/(?:(?:blob|raw)/)?)(?:main|master|unstable)/",
    re.IGNORECASE,
)


def is_low_authority_mirror_or_archive(url: str) -> bool:
    """Return whether a URL is a mailing-list archive, deploy preview, or 3rd-party config mirror."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").casefold().removeprefix("www.")
    path = (parsed.path or "").casefold()
    if not host:
        return False
    if (
        host.startswith("lists.")
        or host in _MAILING_LIST_HOSTS
        or "/message-id/" in path
        or "/pipermail/" in path
        or "/archives/list/" in path
        or "/mailing-lists/" in path
    ):
        return True
    if any(host.endswith(suffix) for suffix in _PREVIEW_HOST_SUFFIXES):
        subdomain = host.split(".", 1)[0]
        if "--" in subdomain:
            return True
    if host in _CODE_HOSTS and path.endswith(_CONFIG_FILE_SUFFIXES):
        parts = [part for part in path.split("/") if part]
        if len(parts) >= 2:
            owner, repo = parts[0], parts[1]
            if (
                owner != repo
                and not repo.startswith(f"{owner}-")
                and not owner.startswith(f"{repo}-")
            ):
                return True
    return False


def _doc_version_scope(
    host: str, path: str
) -> tuple[str, tuple[int, ...] | str] | None:
    """Return ``(prefix, version_tuple | 'current')`` for an explicit versioned doc or repo path."""
    if host in _CODE_HOSTS:
        if match := _REPO_CURRENT_RE.match(path):
            return match.group("prefix").casefold(), "current"
        if match := _REPO_VERSION_RE.match(path):
            raw = match.group("ver").lstrip("vV")
            return match.group("prefix").casefold(), tuple(
                int(p) for p in raw.split(".")
            )
        return None
    if match := _DOC_CURRENT_RE.match(path):
        return match.group("prefix").casefold(), "current"
    if match := _DOC_VERSION_RE.match(path):
        return match.group("prefix").casefold(), tuple(
            int(p) for p in match.group("ver").split(".")
        )
    return None


def is_superseded_doc_url(other_url: str, cited_urls: Collection[str]) -> bool:
    """Return whether ``other_url`` is deterministically superseded by ``cited_urls``.

    True when ``other_url`` is a low-authority archive/mirror and at least one
    cited URL is not, or when ``other_url`` is an older versioned doc under the
    same host and path prefix as a cited ``current``/``latest`` or newer-versioned doc.
    """
    if not cited_urls:
        return False
    if is_low_authority_mirror_or_archive(other_url):
        return any(not is_low_authority_mirror_or_archive(u) for u in cited_urls)
    try:
        other_parsed = urlsplit(other_url)
    except ValueError:
        return False
    other_host = (other_parsed.hostname or "").casefold().removeprefix("www.")
    other_scope = _doc_version_scope(other_host, other_parsed.path or "")
    if not other_host or other_scope is None:
        return False
    other_prefix, other_ver = other_scope
    if not isinstance(other_ver, tuple):
        return False
    for cited_url in cited_urls:
        try:
            cited_parsed = urlsplit(cited_url)
        except ValueError:
            continue
        cited_host = (cited_parsed.hostname or "").casefold().removeprefix("www.")
        if cited_host != other_host:
            continue
        cited_scope = _doc_version_scope(cited_host, cited_parsed.path or "")
        if cited_scope is None or cited_scope[0] != other_prefix:
            continue
        cited_ver = cited_scope[1]
        if cited_ver == "current" or (
            isinstance(cited_ver, tuple) and cited_ver > other_ver
        ):
            return True
    return False


def _strip_url_delimiters(raw: str) -> str:
    """Trim trailing sentence punctuation, markdown delimiters, and unmatched brackets."""

    text = raw.strip()
    while text:
        last = text[-1]
        if last in ".,;:!?'\"`*":
            text = text[:-1]
            continue
        if last == ")" and text.count(")") > text.count("("):
            text = text[:-1]
            continue
        if last == "]" and text.count("]") > text.count("["):
            text = text[:-1]
            continue
        if last == "}" and text.count("}") > text.count("{"):
            text = text[:-1]
            continue
        break
    return text


def _is_negated_url_context(prefix: str) -> bool:
    """Return whether the local clause immediately before a URL excludes it."""

    clause = _CLAUSE_SPLIT_RE.split(prefix)[-1]
    return bool(_NEGATED_URL_RE.search(clause))


def extract_directive_urls(text: str) -> tuple[str, ...]:
    """Deterministically extract canonical HTTP(S) URLs named in an objective.

    Skips bare hostnames without an explicit scheme and URLs governed by an
    immediate exclusion/negation clause (e.g. 'do not use <url>' or 'instead of <url>').
    """

    if not isinstance(text, str) or not text:
        return ()
    urls: list[str] = []
    seen: set[str] = set()
    for match in _URL_TOKEN_RE.finditer(text):
        cleaned = _strip_url_delimiters(match.group(0))
        identity = canonical_source_identity(cleaned)
        if identity is None:
            continue
        if _is_negated_url_context(text[: match.start()]):
            continue
        if identity not in seen:
            seen.add(identity)
            urls.append(identity)
    return tuple(urls)


def canonical_source_identity(value: Any) -> str | None:
    """Return the repository canonical identity for one absolute HTTP(S) URL."""

    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return canonicalize_url(value)
    except (TypeError, ValueError):
        return None


def source_identity_aliases(
    value: Mapping[str, Any]
    | CandidateRecord
    | CandidateOccurrenceRecord
    | ExtractedAssetRecord,
) -> frozenset[str]:
    """Return bounded URL aliases explicitly carried by one workflow record.

    Typed repository reads expose their URLs explicitly.  Mapping lookup is
    retained only for passage payloads, which are a separate corpus projection.
    """

    if isinstance(
        value, (CandidateRecord, CandidateOccurrenceRecord, ExtractedAssetRecord)
    ):
        candidates = value.identity_urls
    else:
        candidates = tuple(value.get(key) for key in _IDENTITY_KEYS)
    return frozenset(
        identity
        for raw in candidates
        if (identity := canonical_source_identity(raw)) is not None
    )


def candidate_identity_map(
    assets: Sequence[
        CandidateRecord | CandidateOccurrenceRecord | ExtractedAssetRecord
    ],
    *,
    passages: list[dict[str, Any]] | None = None,
    chunk_to_candidate: Mapping[UUID, UUID] | None = None,
) -> dict[UUID, frozenset[str]]:
    """Build exact candidate -> proven canonical URL aliases."""

    aliases: dict[UUID, set[str]] = {}
    for asset in assets:
        aliases.setdefault(asset.candidate_id, set()).update(
            source_identity_aliases(asset)
        )

    if passages and chunk_to_candidate:
        for passage in passages:
            chunk_id = UUID(str(passage["chunk_id"]))
            candidate_id = chunk_to_candidate.get(chunk_id)
            if candidate_id is None:
                continue
            aliases.setdefault(candidate_id, set()).update(
                source_identity_aliases(passage)
            )

    return {candidate_id: frozenset(values) for candidate_id, values in aliases.items()}


# A claim is a paraphrase of its own passage. If that passage contradicts it, the
# paraphrase is wrong and answers nothing. "No, it is not" is a supported claim.
# The check may call an answer with a reservation either way round.
ANSWERING_STATUSES = frozenset({"supported", "qualified"})
_ANSWERING_RELATIONSHIPS = frozenset({"supports", "qualifies"})


def exact_source_binding_is_authoritative(
    semantic_status: object,
    relationship: object,
) -> bool:
    """Return whether a final binding can discharge exact-source authority."""

    status_value = getattr(semantic_status, "value", semantic_status)
    relationship_value = getattr(relationship, "value", relationship)
    return (
        status_value in ANSWERING_STATUSES
        and relationship_value in _ANSWERING_RELATIONSHIPS
    )


def requirement_candidate_groups(
    requirements: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    identities: Mapping[UUID, frozenset[str]],
) -> dict[str, frozenset[UUID]]:
    """Resolve each structured requirement to candidates proving that identity."""

    groups: dict[str, frozenset[UUID]] = {}
    for requirement in requirements:
        requirement_id = str(requirement["requirement_id"])
        expected = canonical_source_identity(requirement.get("canonical_url"))
        if expected is None:
            raise ValueError(
                f"exact-source requirement {requirement_id} has invalid canonical_url"
            )
        groups[requirement_id] = frozenset(
            candidate_id
            for candidate_id, aliases in identities.items()
            if expected in aliases
        )
    return groups


@dataclass(frozen=True)
class ExactSourceRequirementState:
    """Bounded state for one exact-source obligation at the evidence boundary."""

    requirement_id: str
    canonical_url: str
    candidate_ids: tuple[str, ...] = ()
    acquired: bool = False
    selected: bool = False
    satisfied: bool = False
    passage_ids: tuple[str, ...] = ()
    reason: str = "unresolved"

    def to_dict(self) -> dict[str, Any]:
        return {
            "requirement_id": self.requirement_id,
            "canonical_url": self.canonical_url,
            "candidate_ids": list(self.candidate_ids),
            "acquired": self.acquired,
            "selected": self.selected,
            "satisfied": self.satisfied,
            "passage_ids": list(self.passage_ids),
            "reason": self.reason,
        }


class ExactSourceCoverageUnsatisfied(RuntimeError):
    """An explicit exact-source authority obligation remains unsatisfied."""

    def __init__(self, states: tuple[ExactSourceRequirementState, ...]) -> None:
        if not states:
            raise ValueError("exact-source coverage gap requires at least one state")
        self.states = states
        reasons = ", ".join(sorted({state.reason for state in states}))
        super().__init__(f"exact canonical-source authority unsatisfied: {reasons}")

    def to_gap(self, *, coverage_revision: int | None) -> dict[str, Any]:
        return {
            "kind": "exact_source_coverage_gap",
            "status": "unsatisfied",
            "recoverable": True,
            "automatic_scope_relaxation": False,
            "coverage_revision": coverage_revision,
            "required_resolution": "acquire_or_bind_required_exact_source",
            "requirements": [state.to_dict() for state in self.states],
        }


__all__ = [
    "ANSWERING_STATUSES",
    "ExactSourceCoverageUnsatisfied",
    "ExactSourceRequirementState",
    "candidate_identity_map",
    "canonical_source_identity",
    "exact_source_binding_is_authoritative",
    "extract_directive_urls",
    "is_low_authority_mirror_or_archive",
    "is_superseded_doc_url",
    "requirement_candidate_groups",
    "source_identity_aliases",
]
