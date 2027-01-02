"""Deterministic materialization for model-assisted research query proposals."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5

from firecrawl_skill.research_domain import serialize_model
from firecrawl_skill.research_domain.models import (
    ResearchSpec,
    TemporalBasis,
    TimeWindow,
)

from .archetype_profiles import archetype_profile
from .authorized_semantic import call_local_structured
from .publication_scope import CODE_HOSTS, publication_scope
from .plan_recency import plan_query_recency_tbs
from .semantic_service import SemanticCallService, allow_only_ids

logger = logging.getLogger(__name__)

QUERY_PROPOSAL_SCHEMA_VERSION = "search-query-proposal-v1"
QUESTIONS_AS_WRITTEN = "questions_as_written"
QUERY_PLANNER_SYSTEM_PROMPT = (
    "Propose semantic web-search formulations only. Return schema-valid JSON. "
    "Use only persisted question/claim IDs supplied in the ResearchSpec. "
    "Do not decide or emit freshness, dates, recency/provider parameters, "
    "domain-neutral truth, deterministic IDs, lifecycle state, scrape "
    "admission, numeric priority, or budget policy. "
    "Never append multi-month date chains like 'December 2026 January 2027' "
    "(recency filtering is handled automatically). "
    "Search craft: write 4-10 crisp keywords without conversational filler; "
    'use exact quotes ("...") for technical identifiers, error codes, or exact titles; '
    "pair an unscoped query with an authoritative site: query when helpful; "
    "use -site: only to exclude known noise; list your highest-priority query first. "
    "You may include literal site:, -site:, filetype:, or intitle: syntax when "
    "semantically useful. Each non-code-host site: or -site: operand must be a "
    "bare domain/hostname only (path, query, and fragment components are prohibited). "
    "For code hosts (github.com, gitlab.com), repository-scoped site:github.com/org/repo "
    "is allowed, while bare site:github.com sweeps are prohibited. "
    "Valid examples: site:python.org, site:github.com/redis/redis, and -site:medium.com. "
    "Use at most one positive site: operator per query; never combine site: operators with "
    "OR (emit separate queries for multiple domains). Application "
    "code parses that syntax and owns its meaning."
)
_MAX_QUERY_LENGTH = 512
_MAX_SITE_OPERATORS = 4
_SITE_FORBIDDEN_URL_SYNTAX = frozenset("/:?#@")
_APP_OWNED_OPERATORS = frozenset(
    {"after", "before", "daterange", "tbs", "qdr", "source", "sort", "when"}
)
_UNSUPPORTED_SEARCH_OPERATORS = frozenset(
    {
        "cache",
        "related",
        "info",
        "link",
        "inurl",
        "allinurl",
        "allintitle",
        "intext",
        "allintext",
        "inanchor",
        "allinanchor",
        "define",
        "stocks",
        "weather",
        "map",
        "movie",
        "book",
        "ext",
    }
)
_ALLOWED_AUXILIARY_OPERATORS = frozenset({"filetype", "intitle"})
_STRIPPABLE_OPERATORS = (
    frozenset({"site"})
    | _APP_OWNED_OPERATORS
    | _UNSUPPORTED_SEARCH_OPERATORS
    | _ALLOWED_AUXILIARY_OPERATORS
)
_APPLICATION_SEMANTIC_FIELDS = frozenset(
    {"intended_source_class", "expected_organizations", "expected_contribution"}
)
_ANY_OPERATOR_RE = re.compile(
    r"(?i)(?P<prefix>^|[\s(\[{])(?P<negative>-?)(?P<name>[a-z][a-z0-9_-]{1,24}):(?P<value>[^\s)\]}]+)"
)

QUERY_PROPOSAL_SCHEMA: dict[str, Any] = {
    "$id": QUERY_PROPOSAL_SCHEMA_VERSION,
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "schema_version": {"const": QUERY_PROPOSAL_SCHEMA_VERSION},
        "queries": {
            "type": "array",
            "minItems": 1,
            "maxItems": 32,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "query": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": _MAX_QUERY_LENGTH,
                    },
                    "facet": {"type": "string", "minLength": 1, "maxLength": 160},
                    "target_question_ids": {
                        "type": "array",
                        "maxItems": 32,
                        "items": {"type": "string", "format": "uuid"},
                    },
                    "target_claim_ids": {
                        "type": "array",
                        "maxItems": 32,
                        "items": {"type": "string", "format": "uuid"},
                    },
                    "intended_source_class": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 160,
                    },
                    "expected_organizations": {
                        "type": "array",
                        "maxItems": 16,
                        "items": {"type": "string", "minLength": 1, "maxLength": 160},
                    },
                    "expected_contribution": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 500,
                    },
                },
                "required": [
                    "query",
                    "facet",
                    "target_question_ids",
                    "target_claim_ids",
                    "intended_source_class",
                    "expected_organizations",
                    "expected_contribution",
                ],
            },
        },
    },
    "required": ["schema_version", "queries"],
}


def _target_fields(schema: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    fields = schema["properties"]["queries"]["items"]["properties"]
    return fields["target_question_ids"], fields["target_claim_ids"]


def query_proposal_schema(
    question_ids: Iterable[object], claim_ids: Iterable[object]
) -> dict[str, Any]:
    """Return the reply schema that accepts only these questions and claims."""
    schema = deepcopy(QUERY_PROPOSAL_SCHEMA)
    questions, claims = _target_fields(schema)
    allow_only_ids(questions, question_ids)
    allow_only_ids(claims, claim_ids)
    return schema


def is_query_proposal_schema(schema: Mapping[str, Any]) -> bool:
    """Whether this is the planner's schema, for whichever IDs it allows."""
    try:
        allowed = [field["items"].get("enum", ()) for field in _target_fields(schema)]
    except (KeyError, TypeError):
        return False
    return schema == query_proposal_schema(*allowed)


def _normalize_text(value: object, field_name: str, *, max_length: int) -> str:
    if not isinstance(value, str):
        # Structured/domain validation intentionally exposes ValueError uniformly.
        raise ValueError(f"{field_name} must be a string")  # noqa: TRY004
    text = " ".join(value.split())
    if not text:
        raise ValueError(f"{field_name} must be non-empty")
    if len(text) > max_length:
        raise ValueError(f"{field_name} exceeds {max_length} characters")
    return text


_MONTH_NAME_PATTERN = (
    r"(?:january|february|march|april|may|june|july|august|"
    r"september|october|november|december|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)"
)
_CONJUNCTIVE_MONTH_YEAR_CHAIN_RE = re.compile(
    rf"(?i)\b{_MONTH_NAME_PATTERN}\s+(?:19|20)\d{{2}}"
    rf"(?:\s+{_MONTH_NAME_PATTERN}\s+(?:19|20)\d{{2}})+\b"
)
_SINGLE_MONTH_YEAR_RE = re.compile(rf"(?i)\b{_MONTH_NAME_PATTERN}\s+(?:19|20)\d{{2}}\b")


def strip_conjunctive_month_year_chains(query: str) -> str:
    """Remove self-defeating adjacent multi-month chains like 'December 2026 January 2027'.

    Single historical years ('2022 FIFA World Cup'), regulation numbers
    ('Regulation (EU) 2024/1689'), and single month-year dates ('March 2026')
    are preserved untouched.
    """
    cleaned = _CONJUNCTIVE_MONTH_YEAR_CHAIN_RE.sub(" ", query)
    normalized = " ".join(cleaned.split())
    return normalized or " ".join(query.split())


_SITE_TOKEN_RE = re.compile(r"(?i)(?:^|\s)-?site:[^\s]+")
_NEGATED_QUOTED_RE = re.compile(r'-"([^"]*)"')


def relax_empty_query(query: str) -> str | None:
    """Return one deterministic broadened query after a zero-result search, or None.

    Step 1 strips multi-month chains / trailing month-year tokens and unquotes
    positive quoted phrases (e.g. ``site:redis.io "databases 16" "port 6379"``)
    while preserving negated phrases and ensuring keywords remain.
    Step 2 drops ``site:`` restrictions if the query had no quotes/date chains.
    Returns ``None`` if the query is already broad or would collapse to bare
    operators/empty keywords.
    """
    original = " ".join(query.split())
    if not original:
        return None
    step1 = strip_conjunctive_month_year_chains(original)
    step1 = _SINGLE_MONTH_YEAR_RE.sub(" ", step1)
    # Remove negated quoted phrases cleanly instead of leaving a dangling `-`.
    step1 = _NEGATED_QUOTED_RE.sub(" ", step1)
    step1 = step1.replace('"', " ")
    step1 = " ".join(step1.split())
    step1_keywords = " ".join(_SITE_TOKEN_RE.sub(" ", step1).split())
    if step1 and step1_keywords and step1.casefold() != original.casefold():
        return step1
    step2 = " ".join(_SITE_TOKEN_RE.sub(" ", original).split())
    if step2 and step2.casefold() != original.casefold():
        return step2
    return None


def _normalize_query(value: object) -> str:
    return _normalize_text(value, "query", max_length=_MAX_QUERY_LENGTH)


def _normalize_domain(value: str) -> str:
    token = value.strip().strip("\"'()[]{}").rstrip(".,;")
    if any(character in token for character in _SITE_FORBIDDEN_URL_SYNTAX):
        raise ValueError(
            "site: operator must name a bare domain/hostname; URL schemes, ports, "
            "userinfo, paths, queries, and fragments are prohibited"
        )
    try:
        parsed = urlsplit("https://" + token)
    except ValueError as exc:
        raise ValueError(f"invalid site: operator value: {value!r}") from exc
    host = (parsed.hostname or "").lower().strip(".")
    if not host or any(ch.isspace() for ch in host):
        raise ValueError(f"invalid site: operator value: {value!r}")
    return host


def _canonicalize_planner_site_paths(query: str) -> str:
    """Repair only planner-emitted ``site:host/path`` syntax to ``site:host``.

    The public query parser remains strict. This normalization is confined to
    semantic planner output, where application code already owns search syntax.
    Schemes, ports, userinfo, queries, fragments, and unsupported operators are
    deliberately left untouched so normal validation still rejects them.
    """

    text = _normalize_query(query)

    def _replace(match: re.Match[str]) -> str:
        if match.group("name").casefold() != "site":
            return match.group(0)
        value = match.group("value")
        if any(marker in value for marker in (":", "?", "#", "@")):
            return match.group(0)
        host, separator, path = value.partition("/")
        if not separator or not path:
            return match.group(0)
        # Preserve valid repository-scoped code-host syntax (e.g. site:github.com/org/repo).
        if not match.group("negative"):
            scope = publication_scope(value, allow_bare=True)
            if scope is not None and scope.repository:
                return f"{match.group('prefix')}site:{scope.site}"
        try:
            domain = _normalize_domain(host)
        except ValueError:
            return match.group(0)
        return f"{match.group('prefix')}{match.group('negative')}site:{domain}"

    return _ANY_OPERATOR_RE.sub(_replace, text)


def _split_or_site_proposals(
    proposals: Sequence[Mapping[str, Any]], *, max_queries: int
) -> list[dict[str, Any]]:
    """Split planner proposals combining multiple positive ``site:`` operators.

    Combined ``site:a OR site:b`` chains frequently return zero results. Each
    positive domain gets its own single-``site:`` query within ``max_queries``
    while preserving any negative ``-site:`` exclusions.
    """
    expanded: list[dict[str, Any]] = []
    seen: set[str] = set()
    spare = max(0, max_queries - len(proposals))
    for raw in proposals:
        item = dict(raw)
        query = item.get("query")
        if not isinstance(query, str):
            expanded.append(item)
            continue
        try:
            parsed = parse_query_structure(query)
        except ValueError:
            expanded.append(item)
            continue
        positives = parsed["domain_restrictions"]
        has_or_site = bool(re.search(r"(?i)\bsite:[^\s)\]}]+\s+OR\s+site:", query))
        if len(positives) < 2 and not has_or_site:
            key = parsed["query"].casefold()
            if key not in seen:
                seen.add(key)
                expanded.append(item)
            continue
        base = _strip_search_operators(query)
        negatives = " ".join(f"-{term}" for term in parsed["negative_terms"])
        allowed_here = 1 + spare
        emitted = 0
        for domain in positives:
            if emitted >= allowed_here:
                break
            candidate_query = " ".join(
                part for part in (base, f"site:{domain}", negatives) if part
            )
            key = candidate_query.casefold()
            if key in seen:
                continue
            seen.add(key)
            expanded.append({**item, "query": candidate_query})
            emitted += 1
        if emitted > 1:
            spare -= emitted - 1
    return expanded[:max_queries]


def parse_query_structure(
    query: str, *, allow_repository_sites: bool = True
) -> dict[str, Any]:
    """Parse deterministic search structure from query text itself.

    The parser recognizes positive and negative ``site:`` operators (including
    repository-scoped ``site:github.com/org/repo`` / ``site:gitlab.com/org/repo``)
    and allows verified safe operators (``filetype:``, ``intitle:``) plus
    colon-bearing domain identifiers (``arXiv:...``, ``doi:...``, ``RFC:...``,
    ``CVE:...``). Provider recency/time operators and unsupported search
    operators are rejected.
    """

    text = _normalize_query(query)
    positive: list[str] = []
    negative: list[str] = []
    for match in _ANY_OPERATOR_RE.finditer(text):
        name = match.group("name").casefold()
        value = match.group("value")
        if name in {"http", "https"} and value.startswith("//"):
            continue
        if name in _APP_OWNED_OPERATORS:
            raise ValueError(
                f"query contains application-owned search operator {name}:"
            )
        if name in _UNSUPPORTED_SEARCH_OPERATORS:
            raise ValueError(f"query contains unsupported search operator {name}:")
        if name in _ALLOWED_AUXILIARY_OPERATORS:
            continue
        if name != "site":
            # Colon-bearing domain identifiers such as arXiv:2401.12345,
            # doi:10.1000/xyz, RFC:9113, CVE:2024-3094 are literal query terms.
            continue
        scope = (
            publication_scope(value, allow_bare=True)
            if allow_repository_sites and not match.group("negative") and "/" in value
            else None
        )
        if scope and scope.repository and value.casefold().rstrip("/") == scope.site:
            domain = scope.site
        else:
            domain = _normalize_domain(value)
        target = negative if match.group("negative") == "-" else positive
        if domain not in target:
            target.append(domain)
    if len(positive) + len(negative) > _MAX_SITE_OPERATORS:
        raise ValueError(
            f"query contains more than {_MAX_SITE_OPERATORS} site operators"
        )
    return {
        "query": text,
        "domain_restrictions": positive,
        "negative_terms": [f"site:{domain}" for domain in negative],
        "is_domain_scoped": bool(positive),
    }


def _strip_search_operators(value: str) -> str:
    text = _normalize_query(value)

    def _replace(match: re.Match[str]) -> str:
        name = match.group("name").casefold()
        raw_value = match.group("value")
        if name in {"http", "https"} and raw_value.startswith("//"):
            return match.group(0)
        if name not in _STRIPPABLE_OPERATORS:
            return match.group(0)
        return match.group("prefix")

    stripped = _ANY_OPERATOR_RE.sub(_replace, text)
    stripped = re.sub(r"\(\s*(?:(?:OR|AND)\s*)*\)", " ", stripped)
    # Strip only uppercase boolean operators so English "and"/"or" survive intact.
    stripped = re.sub(r"(?:^|\s)(?:OR|AND)(?=\s|$)", " ", stripped)
    stripped = " ".join(stripped.replace("(", " ").replace(")", " ").split())
    return stripped.strip(" -") or "research objective"


def _known_targets(spec: ResearchSpec) -> tuple[set[str], set[str]]:
    return (
        {str(item.question_id) for item in spec.questions},
        {str(item.claim_id) for item in spec.claims_to_validate},
    )


def _unique_string_list(value: object, field_name: str) -> list[str]:
    if not isinstance(value, list):
        # Structured payload validation intentionally exposes ValueError uniformly.
        raise ValueError(f"{field_name} must be an array")  # noqa: TRY004
    result: list[str] = []
    for raw in value:
        if not isinstance(raw, str):
            # Structured/domain validation intentionally exposes ValueError uniformly.
            raise ValueError(f"{field_name} values must be strings")  # noqa: TRY004
        item = raw.strip()
        if not item:
            raise ValueError(f"{field_name} contains an empty value")
        if item in result:
            raise ValueError(f"{field_name} contains duplicate value {item!r}")
        result.append(item)
    return result


def validate_query_proposal_payload(
    payload: Mapping[str, Any],
    spec: ResearchSpec,
    *,
    max_queries: int,
) -> None:
    if (
        isinstance(max_queries, bool)
        or not isinstance(max_queries, int)
        or max_queries < 1
    ):
        raise ValueError("max_queries must be a positive integer")
    if payload.get("schema_version") != QUERY_PROPOSAL_SCHEMA_VERSION:
        raise ValueError("unsupported query proposal schema_version")
    queries = payload.get("queries")
    if not isinstance(queries, list) or not queries:
        raise ValueError("query proposal must contain at least one query")
    if len(queries) > max_queries:
        raise ValueError(
            f"query proposal contains {len(queries)} queries; cap is {max_queries}"
        )
    known_questions, known_claims = _known_targets(spec)
    seen_queries: set[str] = set()
    for index, raw in enumerate(queries):
        if not isinstance(raw, Mapping):
            # This validator's public/domain error contract is ValueError.
            raise ValueError(f"query[{index}] must be an object")  # noqa: TRY004
        allowed_fields = {
            "query",
            "facet",
            "target_question_ids",
            "target_claim_ids",
            "intended_source_class",
            "expected_organizations",
            "expected_contribution",
        }
        unexpected = set(raw) - allowed_fields
        if unexpected:
            raise ValueError(
                f"query[{index}] contains non-semantic fields: {sorted(unexpected)}"
            )
        query_value = raw.get("query")
        if not isinstance(query_value, str):
            raise ValueError("query must be a string")  # noqa: TRY004
        parsed = parse_query_structure(query_value)
        normalized = parsed["query"].casefold()
        if normalized in seen_queries:
            raise ValueError("query proposal contains duplicate normalized query text")
        seen_queries.add(normalized)
        _normalize_text(raw.get("facet"), "facet", max_length=160)
        _normalize_text(
            raw.get("intended_source_class"),
            "intended_source_class",
            max_length=160,
        )
        _normalize_text(
            raw.get("expected_contribution"),
            "expected_contribution",
            max_length=500,
        )
        question_ids = _unique_string_list(
            raw.get("target_question_ids"), "target_question_ids"
        )
        claim_ids = _unique_string_list(raw.get("target_claim_ids"), "target_claim_ids")
        if len(question_ids) > 32 or len(claim_ids) > 32:
            raise ValueError("semantic query target IDs exceed deterministic bounds")
        if not question_ids and not claim_ids:
            raise ValueError("semantic query must target a persisted question or claim")
        unknown_questions = set(question_ids) - known_questions
        unknown_claims = set(claim_ids) - known_claims
        if unknown_questions or unknown_claims:
            raise ValueError(
                "semantic query references unknown persisted targets: "
                f"questions={sorted(unknown_questions)}, claims={sorted(unknown_claims)}"
            )
        organizations = _unique_string_list(
            raw.get("expected_organizations"), "expected_organizations"
        )
        if len(organizations) > 16:
            raise ValueError("expected_organizations exceeds deterministic bound")
        for organization in organizations:
            if len(organization) > 160:
                raise ValueError("expected_organizations value exceeds 160 characters")


def deterministic_unscoped_proposal(spec: ResearchSpec) -> dict[str, Any]:
    question = spec.questions[0]
    words = " ".join((question.text or spec.objective).split())
    query = _strip_search_operators(words[:_MAX_QUERY_LENGTH])
    if parse_query_structure(query)["is_domain_scoped"]:
        raise AssertionError(
            "deterministic fallback unexpectedly retained domain scope"
        )
    return {
        "query": query,
        "facet": "unscoped_objective_fallback",
        "target_question_ids": [str(question.question_id)],
        "target_claim_ids": [],
        "intended_source_class": "unspecified",
        "expected_organizations": [],
        "expected_contribution": "unscoped discovery for the stated objective",
    }


def questions_as_written(spec: ResearchSpec, max_queries: int) -> list[dict[str, Any]]:
    """Return one search per question, using the question's own words."""
    proposals: dict[str, dict[str, Any]] = {}
    for question in spec.questions:
        proposal = deterministic_unscoped_proposal(replace(spec, questions=(question,)))
        proposals.setdefault(proposal["query"].casefold(), proposal)
    return list(proposals.values())[:max_queries]


def _normalize_application_proposal(
    proposal: Mapping[str, Any],
    spec: ResearchSpec,
) -> dict[str, Any]:
    """Bind deterministic application shorthand before strict plan validation.

    Semantic model/host output is validated against ``QUERY_PROPOSAL_SCHEMA``
    before this function is reached. This normalization therefore supports only
    application-generated shorthand without weakening the semantic schema.
    """

    result = dict(proposal)
    has_questions = "target_question_ids" in result
    has_claims = "target_claim_ids" in result
    if not has_questions and not has_claims:
        result["target_question_ids"] = [str(spec.questions[0].question_id)]
        result["target_claim_ids"] = []
    elif has_questions != has_claims:
        raise ValueError("query proposal must provide both target ID arrays")

    present_metadata = _APPLICATION_SEMANTIC_FIELDS & set(result)
    if not present_metadata:
        result.update(
            {
                "intended_source_class": "unspecified",
                "expected_organizations": [],
                "expected_contribution": "objective coverage",
            }
        )
    elif present_metadata != _APPLICATION_SEMANTIC_FIELDS:
        missing = sorted(_APPLICATION_SEMANTIC_FIELDS - present_metadata)
        raise ValueError(
            "application query proposal must provide all semantic metadata fields "
            f"or none; missing={missing}"
        )
    return result


def _canonical_semantic_proposal(proposal: Mapping[str, Any]) -> dict[str, Any]:
    query_value = proposal.get("query")
    if not isinstance(query_value, str):
        raise ValueError("query must be a string")  # noqa: TRY004
    parsed = parse_query_structure(query_value)
    return {
        "query": parsed["query"],
        "facet": _normalize_text(proposal.get("facet"), "facet", max_length=160),
        "target_question_ids": sorted(
            _unique_string_list(
                proposal.get("target_question_ids"), "target_question_ids"
            )
        ),
        "target_claim_ids": sorted(
            _unique_string_list(proposal.get("target_claim_ids"), "target_claim_ids")
        ),
        "intended_source_class": _normalize_text(
            proposal.get("intended_source_class"),
            "intended_source_class",
            max_length=160,
        ),
        "expected_organizations": sorted(
            _unique_string_list(
                proposal.get("expected_organizations"), "expected_organizations"
            ),
            key=str.casefold,
        ),
        "expected_contribution": _normalize_text(
            proposal.get("expected_contribution"),
            "expected_contribution",
            max_length=500,
        ),
    }


def _proposal_sort_key(proposal: Mapping[str, Any]) -> tuple[Any, ...]:
    return (
        str(proposal["query"]).casefold(),
        str(proposal["facet"]).casefold(),
        tuple(proposal["target_question_ids"]),
        tuple(proposal["target_claim_ids"]),
        str(proposal["intended_source_class"]).casefold(),
        tuple(str(value).casefold() for value in proposal["expected_organizations"]),
        str(proposal["expected_contribution"]).casefold(),
    )


def _resolved_temporal_basis(spec: ResearchSpec) -> TemporalBasis:
    """Use explicit basis when present, with a compatibility fallback for old specs."""

    if spec.temporal_basis is not TemporalBasis.NONE:
        return spec.temporal_basis
    has_window = bool(spec.time_window.start or spec.time_window.end)
    has_freshness = any(
        requirement.max_age_days is not None
        for requirement in spec.freshness_requirements
    )
    if has_window and has_freshness:
        return TemporalBasis.CONJUNCTIVE
    if has_window:
        return TemporalBasis.PUBLICATION_WITHIN
    if has_freshness:
        return TemporalBasis.PUBLICATION_OR_UPDATE_WITHIN
    return TemporalBasis.NONE


def _non_narrowing_branch_index(canonical: Sequence[Mapping[str, Any]]) -> int:
    """Prefer an authoritative/source-targeted proposal for the reserved branch."""

    return min(
        range(len(canonical)),
        key=lambda index: (
            str(canonical[index].get("intended_source_class") or "").casefold()
            in {"", "unspecified", "unclassified"},
            not bool(canonical[index].get("expected_organizations")),
            not parse_query_structure(str(canonical[index]["query"]))[
                "is_domain_scoped"
            ],
            _proposal_sort_key(canonical[index]),
        ),
    )


def _fallback_replacement_index(canonical: Sequence[Mapping[str, Any]]) -> int:
    """Pick the lowest-priority duplicate-target query to replace with fallback."""
    target_counts: dict[tuple[str, str], int] = {}
    for item in canonical:
        for qid in item.get("target_question_ids", ()):
            key = ("q", str(qid))
            target_counts[key] = target_counts.get(key, 0) + 1
        for cid in item.get("target_claim_ids", ()):
            key = ("c", str(cid))
            target_counts[key] = target_counts.get(key, 0) + 1
    for index in range(len(canonical) - 1, -1, -1):
        targets = [
            *(
                ("q", str(qid))
                for qid in canonical[index].get("target_question_ids", ())
            ),
            *(("c", str(cid)) for cid in canonical[index].get("target_claim_ids", ())),
        ]
        if targets and all(target_counts.get(target, 0) > 1 for target in targets):
            return index
    return len(canonical) - 1


def materialize_query_plan(
    spec: ResearchSpec,
    proposals: Sequence[Mapping[str, Any]],
    *,
    run_id: UUID | None,
    discovery_window: TimeWindow,
    max_queries: int,
) -> dict[str, Any]:
    """Materialize semantic query proposals into authoritative SearchPlan data.

    The complete bounded semantic set is validated and canonicalized while
    preserving the planner's emitted priority order.
    """

    if (
        isinstance(max_queries, bool)
        or not isinstance(max_queries, int)
        or max_queries < 1
    ):
        raise ValueError("max_queries must be a positive integer")
    normalized = [_normalize_application_proposal(item, spec) for item in proposals]
    if not normalized:
        normalized = [deterministic_unscoped_proposal(spec)]
    payload = {
        "schema_version": QUERY_PROPOSAL_SCHEMA_VERSION,
        "queries": normalized,
    }
    validate_query_proposal_payload(payload, spec, max_queries=max_queries)
    canonical = [_canonical_semantic_proposal(item) for item in normalized]

    # A model flag cannot make a query "neutral". If every actual query is
    # positively domain-scoped, reserve one bounded branch for a real unscoped
    # fallback derived from the persisted ResearchSpec without dropping unique
    # question coverage when a duplicate-question scoped query can be replaced.
    if all(
        parse_query_structure(str(item["query"]))["is_domain_scoped"]
        for item in canonical
    ):
        fallback = _canonical_semantic_proposal(deterministic_unscoped_proposal(spec))
        if len(canonical) < max_queries:
            canonical.append(fallback)
        else:
            canonical[_fallback_replacement_index(canonical)] = fallback

    freshness = asdict(discovery_window)
    unbounded = asdict(
        TimeWindow(
            start=None,
            end=None,
            description="non-narrowing discovery; local temporal authority remains decisive",
            uncertainty="none",
        )
    )
    basis = _resolved_temporal_basis(spec)
    reserved_non_narrowing = (
        _non_narrowing_branch_index(canonical)
        if basis
        in {
            TemporalBasis.PUBLICATION_OR_UPDATE_WITHIN,
            TemporalBasis.CONJUNCTIVE,
        }
        else None
    )
    queries: list[dict[str, Any]] = []
    for branch_index, (priority, item) in enumerate(enumerate(canonical, 1)):
        if basis in {TemporalBasis.EVENT_WITHIN, TemporalBasis.CURRENT_AS_OF}:
            discovery_mode = "non_narrowing"
            discovery_reason = (
                "provider publication recency is not the evidentiary temporal dimension"
            )
        elif basis is TemporalBasis.NONE or not (
            discovery_window.start or discovery_window.end
        ):
            discovery_mode = "non_narrowing"
            discovery_reason = (
                "no provider publication-recency constraint is authoritative"
            )
        elif branch_index == reserved_non_narrowing:
            discovery_mode = "non_narrowing"
            discovery_reason = "reserved authoritative/source-targeted branch for update-time semantics"
        else:
            discovery_mode = "recency_constrained"
            discovery_reason = (
                "bounded provider recency is a discovery optimization only"
            )
        query_freshness = unbounded if discovery_mode == "non_narrowing" else freshness
        cleaned_raw = strip_conjunctive_month_year_chains(str(item["query"]))
        parsed = parse_query_structure(cleaned_raw)
        normalized_text = parsed["query"]
        question_ids = list(item["target_question_ids"])
        claim_ids = list(item["target_claim_ids"])
        identity = {
            "run_id": str(run_id) if run_id is not None else None,
            "research_spec_id": str(spec.research_spec_id),
            "query": normalized_text,
            "facet": str(item["facet"]),
            "target_question_ids": question_ids,
            "target_claim_ids": claim_ids,
        }
        namespace_value = "|".join(
            [
                str(identity["run_id"]),
                str(identity["research_spec_id"]),
                normalized_text,
                str(identity["facet"]),
                ",".join(question_ids),
                ",".join(claim_ids),
            ]
        )
        queries.append(
            {
                "query_id": str(uuid5(NAMESPACE_URL, namespace_value)),
                "query": normalized_text,
                "facet": str(item["facet"]),
                "target_question_ids": question_ids,
                "target_claim_ids": claim_ids,
                "intended_source_classes": [str(item["intended_source_class"])],
                "expected_organizations": list(item["expected_organizations"]),
                "freshness_requirement": query_freshness,
                "expected_contribution": str(item["expected_contribution"]),
                "domain_restrictions": list(parsed["domain_restrictions"]),
                "negative_terms": list(parsed["negative_terms"]),
                "priority": priority,
                "temporal_discovery_mode": discovery_mode,
                "temporal_discovery_reason": discovery_reason,
            }
        )
    if not queries:
        raise ValueError("deterministic query materialization produced no queries")
    return {
        "schema_version": "search-plan-v1",
        "research_spec_id": str(spec.research_spec_id),
        "revision": 1,
        "queries": queries,
    }


def _proposal_fixture(spec: ResearchSpec) -> dict[str, Any]:
    return {
        "schema_version": QUERY_PROPOSAL_SCHEMA_VERSION,
        "queries": [deterministic_unscoped_proposal(spec)],
    }


def _drop_code_host_sweep_queries(
    queries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Drop planner queries that sweep a bare code host such as site:github.com.

    A bare code-host sweep returns topic pages and unrelated user repositories
    instead of the official document. Repository-scoped official queries reach
    Round 2 through the binding hint path instead. Mirrors the adaptive-planner
    filter in the orchestrator.
    """
    kept: list[dict[str, Any]] = []
    for item in queries:
        query = item.get("query")
        if isinstance(query, str):
            parsed = parse_query_structure(query)
            hosts = {
                site.removeprefix("www.") for site in parsed["domain_restrictions"]
            }
            if CODE_HOSTS & hosts:
                continue
        kept.append(item)
    return kept


def semantic_query_proposals(
    *,
    topic: str,
    max_queries: int,
    semantic_service: SemanticCallService,
    semantic_context: dict[str, Any],
    spec: ResearchSpec,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Obtain bounded semantic query labels; operational policy stays outside."""

    if (
        isinstance(max_queries, bool)
        or not isinstance(max_queries, int)
        or max_queries < 1
    ):
        raise ValueError("max_queries must be a positive integer")

    def post_validate(payload: Mapping[str, Any]) -> None:
        queries = payload.get("queries")
        if isinstance(queries, list):
            for proposal in queries:
                if isinstance(proposal, dict) and isinstance(
                    proposal.get("query"), str
                ):
                    proposal["query"] = _canonicalize_planner_site_paths(
                        proposal["query"]
                    )
            if isinstance(payload, dict):
                payload["queries"] = _split_or_site_proposals(
                    queries, max_queries=max_queries
                )
        validate_query_proposal_payload(payload, spec, max_queries=max_queries)

    profile = archetype_profile(spec.research_archetype)
    guidance_line = (
        f"Domain guidance: {profile.planner_guidance}\n"
        if profile.planner_guidance
        else ""
    )
    result = call_local_structured(
        semantic_service=semantic_service,
        semantic_context=semantic_context,
        deterministic_fixture=_proposal_fixture(spec),
        actor_identifier="deterministic-query-planner",
        schema=query_proposal_schema(
            (item.question_id for item in spec.questions),
            (item.claim_id for item in spec.claims_to_validate),
        ),
        provider="local",
        model=None,
        max_output_tokens=4096,
        prompt_version=QUERY_PROPOSAL_SCHEMA_VERSION,
        post_validate=post_validate,
        system_prompt=QUERY_PLANNER_SYSTEM_PROMPT,
        user_prompt=(
            f"Create at most {max_queries} complementary semantic queries. "
            "Together they must cover every question and claim in the ResearchSpec.\n"
            f"{guidance_line}"
            f"Objective: {topic}\n"
            "ResearchSpec: "
            + json.dumps(serialize_model(spec), sort_keys=True, default=str)
        ),
    )
    provenance = {
        **dict(result.provenance),
        "schema_version": QUERY_PROPOSAL_SCHEMA_VERSION,
        "semantic_call_id": (
            str(result.semantic_call_id)
            if result.semantic_call_id is not None
            else None
        ),
        "artifact_ids": [str(value) for value in result.artifact_ids],
        "error": result.error or "",
    }
    if not result.value or result.error:
        if result.attempts and "http_status" in result.attempts[-1]:
            # The model answered every time, but never with a usable plan.
            logger.warning("searching for the questions as written: %s", result.error)
            return questions_as_written(spec, max_queries), {
                "status": QUESTIONS_AS_WRITTEN,
                **provenance,
            }
        return [], {"status": "failed", **provenance}
    post_validate(result.value)
    queries = _drop_code_host_sweep_queries(list(result.value["queries"]))
    if not queries:
        # Every proposed query swept a bare code host; search the questions
        # as written instead of scraping topic pages and unrelated repos.
        logger.warning(
            "initial plan contained only bare code-host sweeps: %s",
            [item.get("query") for item in result.value["queries"]],
        )
        return questions_as_written(spec, max_queries), {
            "status": QUESTIONS_AS_WRITTEN,
            **provenance,
        }
    return queries, {"status": "succeeded", **provenance}


def materialize_followup_queries(
    spec: ResearchSpec,
    proposals: Sequence[Mapping[str, Any]],
    *,
    discovery_window: TimeWindow | None = None,
    evaluated_at: datetime | None = None,
) -> list[dict[str, Any]]:
    """Attach Round-1-equivalent temporal/coverage metadata to Round-2 queries.

    Round-2 adaptive and official follow-up queries run with ``plan_query_id=None``,
    so without explicit ``freshness_requirement``, ``tbs``, and plural
    ``intended_source_classes``, they silently drop recency windows and lose
    source/freshness coverage linkage.
    """
    if discovery_window is not None:
        effective_window = discovery_window
    else:
        from .smart_objective_intent import discovery_window_from_spec

        effective_window = discovery_window_from_spec(
            spec,
            evaluated_at=evaluated_at or datetime.now(timezone.utc),
        )
    basis = _resolved_temporal_basis(spec)
    unbounded = asdict(
        TimeWindow(
            start=None,
            end=None,
            description="non-narrowing discovery; local temporal authority remains decisive",
            uncertainty="none",
        )
    )
    use_bounded = (
        basis
        in {
            TemporalBasis.PUBLICATION_WITHIN,
            TemporalBasis.PUBLICATION_OR_UPDATE_WITHIN,
            TemporalBasis.CONJUNCTIVE,
        }
        and effective_window is not None
        and bool(effective_window.start or effective_window.end)
    )
    query_freshness = asdict(effective_window) if use_bounded else unbounded
    tbs = (
        plan_query_recency_tbs({"freshness_requirement": query_freshness})
        if use_bounded
        else None
    )

    profile = archetype_profile(spec.research_archetype)
    research_category_assigned = False
    materialized: list[dict[str, Any]] = []
    for raw in proposals:
        item = dict(raw)
        query_text = strip_conjunctive_month_year_chains(
            str(item.get("query") or "").strip()
        )
        if not query_text:
            continue
        parsed = parse_query_structure(query_text, allow_repository_sites=True)
        classes = item.get("intended_source_classes")
        if isinstance(classes, list) and classes:
            intended_classes = [str(c).strip() for c in classes if str(c).strip()]
        else:
            single = str(item.get("intended_source_class") or "").strip()
            intended_classes = [single] if single else []
        followup_categories: str | None = None
        if (
            profile.search_categories
            and not parsed["is_domain_scoped"]
            and not research_category_assigned
        ):
            followup_categories = profile.search_categories
            research_category_assigned = True
        item.update(
            {
                "query": parsed["query"],
                "domain_restrictions": parsed["domain_restrictions"],
                "negative_terms": parsed["negative_terms"],
                "is_domain_scoped": parsed["is_domain_scoped"],
                "intended_source_classes": intended_classes,
                "freshness_requirement": query_freshness,
                "tbs": tbs,
                "sources": item.get("sources") or profile.search_sources,
            }
        )
        if followup_categories and not item.get("categories"):
            item["categories"] = followup_categories
        materialized.append(item)
    return materialized


__all__ = [
    "QUERY_PLANNER_SYSTEM_PROMPT",
    "relax_empty_query",
    "strip_conjunctive_month_year_chains",
    "QUERY_PROPOSAL_SCHEMA",
    "QUERY_PROPOSAL_SCHEMA_VERSION",
    "deterministic_unscoped_proposal",
    "is_query_proposal_schema",
    "materialize_followup_queries",
    "materialize_query_plan",
    "parse_query_structure",
    "semantic_query_proposals",
    "validate_query_proposal_payload",
]
