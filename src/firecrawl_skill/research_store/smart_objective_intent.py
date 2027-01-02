"""Structured smart-objective interpretation and deterministic materialization.

The local model may interpret natural-language semantics, but it never owns time
arithmetic, provider parameters, ResearchSpec construction, or temporal evidence
qualification. The structured semantic artifact is persisted through the
existing SemanticCallService before this module deterministically materializes
its consequences.
"""

from __future__ import annotations

import calendar
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from firecrawl_skill.research_domain.models import (
    ExactSourceRequirement,
    ExecutionMode,
    FreshnessRequirement,
    ResearchQuestion,
    ResearchSpec,
    TemporalBasis,
    TimeWindow,
)

from .archetype_profiles import RESEARCH_ARCHETYPES, normalize_archetype
from .authorized_semantic import call_authorized_structured
from .budget_policy import conservative_research_spec
from .exact_source_authority import canonical_source_identity, extract_directive_urls
from .fallback_temporal_spec import materialize_smart_fallback_spec
from .temporal_policy import parse_bound

_SCHEMA_PATH = (
    Path(__file__).resolve().parents[3]
    / "schemas"
    / "research-workflow"
    / "smart-objective-intent-v3.json"
)
SMART_OBJECTIVE_INTENT_SCHEMA = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
SMART_OBJECTIVE_INTENT_PROMPT_VERSION = "smart-objective-intent-v15"
_DISJUNCTIVE_OR_RE = re.compile(r"\bor\b", re.IGNORECASE)
_CONJUNCTIVE_AND_RE = re.compile(r"\band\b", re.IGNORECASE)
_LIST_MARKER_RE = re.compile(r"(?:^|\s)(?:\(\d+\)|\d+\.|;)")
_COMPARE_CUE_RE = re.compile(r"\b(?:compare[ds]?|versus|vs\.?|which)\b", re.IGNORECASE)
_MULTI_SENTENCE_RE = re.compile(r"[.?!]\s+\S")
_WORD_RE = re.compile(r"[A-Za-z0-9]{3,}")
_INTENT_STOPWORDS = frozenset(
    {
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "how",
        "the",
        "for",
        "from",
        "with",
        "was",
        "were",
        "are",
        "that",
        "this",
        "last",
        "past",
        "days",
    }
)


def _preserve_disjunctive_single_question(
    payload: dict[str, Any], objective: str
) -> None:
    """Keep a single disjunctive 'X or Y' question from being split into two AND items."""
    questions = payload.get("research_questions")
    if not isinstance(questions, list) or len(questions) != 2:
        return
    clean_obj = " ".join(objective.split())
    if (
        clean_obj.count("?") > 1
        or _MULTI_SENTENCE_RE.search(clean_obj)
        or not _DISJUNCTIVE_OR_RE.search(clean_obj)
        or _CONJUNCTIVE_AND_RE.search(clean_obj)
        or _LIST_MARKER_RE.search(clean_obj)
        or _COMPARE_CUE_RE.search(clean_obj)
    ):
        return
    obj_terms = {
        w.casefold()
        for w in _WORD_RE.findall(clean_obj)
        if w.casefold() not in _INTENT_STOPWORDS
    }
    if len(obj_terms) < 2:
        return
    for q in questions:
        if not isinstance(q, str) or _DISJUNCTIVE_OR_RE.search(q):
            return
        q_terms = {
            w.casefold()
            for w in _WORD_RE.findall(q)
            if w.casefold() not in _INTENT_STOPWORDS
        }
        if len(q_terms & obj_terms) < 2:
            return
    payload["research_questions"] = [clean_obj]


_MAX_EXACT_SOURCE_REQUIREMENTS = 16
_KINDS = frozenset({"none", "published", "published_or_updated", "event", "as_of"})
_SCHEMA_VERSION = "smart-objective-intent-v3"
_NO_DATES: dict[str, Any] = {
    "kind": "none",
    "start": None,
    "end": None,
    "last_quantity": None,
    "last_unit": None,
}


class SmartObjectiveIntentError(ValueError):
    """A semantic intent artifact cannot be deterministically materialized."""


@dataclass(frozen=True)
class SmartObjectiveMaterialization:
    spec: ResearchSpec
    discovery_window: TimeWindow
    intent: dict[str, Any]


def _clock(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise SmartObjectiveIntentError(
            "smart-objective evaluation clock must be timezone-aware"
        )
    return value.astimezone(timezone.utc)


def _counted_back(today: date, quantity: int, unit: str) -> date:
    """Return the first day of the last ``quantity`` units before ``today``."""
    if unit in {"month", "year"}:
        months = today.year * 12 + today.month - 1
        months -= quantity * (12 if unit == "year" else 1)
        year, month = divmod(months, 12)
        last_day = calendar.monthrange(year, month + 1)[1]
        return date(year, month + 1, min(today.day, last_day))
    hours = {"hour": 1, "day": 24, "week": 168}[unit] * quantity
    return today - timedelta(days=-(-hours // 24))


def _window(described: str, start: date | None, end: date | None) -> TimeWindow:
    first, last = (value.isoformat() if value else None for value in (start, end))
    period = " ".join(
        part for part in (first and f"from {first}", last and f"to {last}") if part
    )
    return TimeWindow(first, last, f"{described} {period}", "none")


def _freshness_id(spec: ResearchSpec, description: str):
    namespace = uuid5(NAMESPACE_URL, str(spec.research_spec_id))
    return uuid5(namespace, f"smart-objective-intent\0{description}")


def _semantic_id(spec: ResearchSpec, kind: str, index: int, value: str):
    namespace = uuid5(NAMESPACE_URL, str(spec.research_spec_id))
    return uuid5(namespace, f"smart-objective-intent\0{kind}\0{index}\0{value}")


def unbounded_discovery_window() -> TimeWindow:
    """Return the canonical provider-neutral unbounded discovery requirement."""

    return TimeWindow(None, None, "no bounded discovery recency", "none")


def _period(
    temporal: Mapping[str, Any], *, today: date
) -> tuple[date | None, date | None]:
    """Work out the period, counting back from today where the question does."""
    start, end = (
        date.fromisoformat(temporal[name]) if temporal[name] else None
        for name in ("start", "end")
    )
    if start is None and end is None and temporal["last_quantity"]:
        quantity, unit = temporal["last_quantity"], temporal["last_unit"]
        return _counted_back(today, quantity, unit), today
    return start, end


def _validate_temporal(temporal: Any, *, today: date) -> None:
    if not isinstance(temporal, Mapping) or set(temporal) != set(_NO_DATES):
        raise SmartObjectiveIntentError("semantic intent is missing temporal structure")
    kind = temporal["kind"]
    if kind not in _KINDS:
        raise SmartObjectiveIntentError(f"unsupported temporal kind: {kind!r}")
    if bool(temporal["last_quantity"]) != bool(temporal["last_unit"]):
        raise SmartObjectiveIntentError("last_quantity and last_unit go together")
    try:
        start, end = _period(temporal, today=today)
    except (KeyError, OverflowError, TypeError, ValueError) as exc:
        raise SmartObjectiveIntentError(
            "start and end must be real dates written YYYY-MM-DD"
        ) from exc
    if start and end and start > end:
        raise SmartObjectiveIntentError("start must not be after end")
    if kind in {"published", "published_or_updated"} and not (start or end):
        raise SmartObjectiveIntentError(f"{kind} needs a period")


def _text_list(
    payload: Mapping[str, Any],
    name: str,
    *,
    require_one: bool = False,
) -> tuple[str, ...]:
    values = payload.get(name)
    if not isinstance(values, list):
        raise SmartObjectiveIntentError(f"semantic intent {name} must be an array")
    if require_one and not values:
        raise SmartObjectiveIntentError(
            "semantic intent requires at least one research question"
        )
    normalized: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            raise SmartObjectiveIntentError(
                f"semantic intent {name} must contain strings"
            )
        text = " ".join(value.split())
        if not text:
            raise SmartObjectiveIntentError(
                f"semantic intent {name} must not contain blank values"
            )
        key = text.casefold()
        if key in seen:
            raise SmartObjectiveIntentError(
                f"semantic intent {name} must not contain duplicate values"
            )
        seen.add(key)
        normalized.append(text)
    return tuple(normalized)


def _exact_source_urls(payload: Mapping[str, Any]) -> tuple[str, ...]:
    values = payload.get("exact_source_requirements", [])
    if not isinstance(values, list):
        raise SmartObjectiveIntentError(
            "semantic intent exact_source_requirements must be an array"
        )
    if len(values) > _MAX_EXACT_SOURCE_REQUIREMENTS:
        raise SmartObjectiveIntentError(
            "semantic intent exact_source_requirements exceeds deterministic bound "
            f"of {_MAX_EXACT_SOURCE_REQUIREMENTS}"
        )
    normalized: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, Mapping) or set(value) != {"canonical_url"}:
            raise SmartObjectiveIntentError(
                "each exact source requirement must contain only canonical_url"
            )
        identity = canonical_source_identity(value.get("canonical_url"))
        if identity is None:
            raise SmartObjectiveIntentError(
                "exact source requirement canonical_url must be absolute HTTP(S)"
            )
        if identity in seen:
            raise SmartObjectiveIntentError(
                "semantic intent exact_source_requirements must not contain duplicates"
            )
        seen.add(identity)
        normalized.append(identity)
    return tuple(normalized)


def _merge_exact_source_requirements(payload: dict[str, Any], objective: str) -> None:
    """Deterministically merge explicit directive URLs into exact_source_requirements."""

    existing = list(_exact_source_urls(payload))
    seen = set(existing)
    for url in extract_directive_urls(objective):
        if len(existing) >= _MAX_EXACT_SOURCE_REQUIREMENTS:
            break
        if url not in seen:
            seen.add(url)
            existing.append(url)
    payload["exact_source_requirements"] = [{"canonical_url": url} for url in existing]


def validate_smart_objective_intent(
    payload: Mapping[str, Any], *, objective: str, today: date
) -> None:
    """Check what the JSON schema cannot express."""

    if payload.get("schema_version") != _SCHEMA_VERSION:
        raise SmartObjectiveIntentError(
            "unsupported smart objective intent schema version"
        )
    if payload.get("objective") != objective:
        raise SmartObjectiveIntentError(
            "semantic intent must preserve the exact raw objective"
        )
    _text_list(payload, "research_questions", require_one=True)
    _text_list(payload, "entities")
    _text_list(payload, "jurisdictions")
    _text_list(payload, "user_constraints")
    if "research_archetype" in payload and payload["research_archetype"] is not None:
        raw_archetype = payload["research_archetype"]
        if (
            not isinstance(raw_archetype, str)
            or raw_archetype not in RESEARCH_ARCHETYPES
        ):
            raise SmartObjectiveIntentError(
                f"invalid research_archetype: {raw_archetype!r}"
            )
    _exact_source_urls(payload)
    _validate_temporal(payload.get("temporal"), today=today)


def materialize_smart_objective_intent(
    payload: Mapping[str, Any],
    *,
    execution_mode: ExecutionMode | str,
    evaluated_at: datetime,
) -> SmartObjectiveMaterialization:
    """Materialize semantic meaning without delegating deterministic authority."""

    objective = str(payload.get("objective") or "")
    clock = _clock(evaluated_at)
    today = clock.date()
    validate_smart_objective_intent(payload, objective=objective, today=today)
    mode = (
        execution_mode
        if isinstance(execution_mode, ExecutionMode)
        else ExecutionMode(str(execution_mode))
    )
    base = conservative_research_spec(objective, "general")
    archetype = normalize_archetype(payload.get("research_archetype"))
    questions = _text_list(payload, "research_questions", require_one=True)
    entities = _text_list(payload, "entities")
    jurisdictions = _text_list(payload, "jurisdictions")
    user_constraints = _text_list(payload, "user_constraints")
    exact_source_urls = _exact_source_urls(payload)
    temporal = payload["temporal"]
    kind = str(temporal["kind"])
    start, end = _period(temporal, today=today)
    evidence_window = base.time_window
    freshness = base.freshness_requirements
    discovery = unbounded_discovery_window()
    basis = TemporalBasis.NONE

    if kind == "as_of":
        basis = TemporalBasis.CURRENT_AS_OF
        day = (end or start or today).isoformat()
        evidence_window = TimeWindow(day, day, f"state as of {day}", "none")
    elif kind == "event" and (start or end):
        basis = TemporalBasis.EVENT_WITHIN
        evidence_window = _window("happened", start, end)
    elif kind in {"published", "published_or_updated"}:
        described = kind.replace("_", " ")
        discovery = _window(described, start, end)
        if kind == "published_or_updated" and not (
            temporal["start"] or temporal["end"]
        ):
            basis = TemporalBasis.PUBLICATION_OR_UPDATE_WITHIN
            max_age = (today - start).days if start else None
        else:
            basis = (
                TemporalBasis.PUBLICATION_WITHIN
                if kind == "published"
                else TemporalBasis.PUBLICATION_OR_UPDATE_WITHIN
            )
            max_age = None
            evidence_window = discovery
        freshness = (
            FreshnessRequirement(
                _freshness_id(base, discovery.description),
                f"sources {discovery.description}",
                max_age,
            ),
        )

    spec = replace(
        base,
        research_archetype=archetype,
        execution_mode=mode,
        questions=tuple(
            ResearchQuestion(_semantic_id(base, "question", index, question), question)
            for index, question in enumerate(questions)
        ),
        entities=entities,
        jurisdictions=jurisdictions,
        user_constraints=user_constraints,
        time_window=evidence_window,
        freshness_requirements=freshness,
        ambiguities=tuple(str(item) for item in payload.get("ambiguities", ())),
        assumptions=tuple(str(item) for item in payload.get("assumptions", ())),
        temporal_basis=basis,
        exact_source_requirements=tuple(
            ExactSourceRequirement(
                _semantic_id(base, "exact_source", index, canonical_url),
                canonical_url,
            )
            for index, canonical_url in enumerate(exact_source_urls)
        ),
    )
    return SmartObjectiveMaterialization(spec, discovery, dict(payload))


def discovery_window_from_spec(
    spec: ResearchSpec, *, evaluated_at: datetime
) -> TimeWindow:
    """Derive a non-narrowing discovery window for an explicit ResearchSpec."""

    clock = _clock(evaluated_at)
    if spec.temporal_basis in {TemporalBasis.EVENT_WITHIN, TemporalBasis.CURRENT_AS_OF}:
        return unbounded_discovery_window()
    starts: list[datetime] = []
    if spec.time_window.start:
        starts.append(parse_bound(spec.time_window.start))
    ages = [
        item.max_age_days
        for item in spec.freshness_requirements
        if item.max_age_days is not None
    ]
    if ages:
        starts.append(clock - timedelta(days=max(int(value) for value in ages)))
    if not starts:
        return unbounded_discovery_window()
    start = min(starts)
    return TimeWindow(
        start.isoformat(),
        clock.isoformat(),
        "non-narrowing discovery window derived from explicit ResearchSpec",
        "none",
    )


def degraded_intent_fixture(
    objective: str,
    *,
    execution_mode: ExecutionMode | str,
    evaluated_at: datetime,
) -> dict[str, Any]:
    """Express the narrow deterministic grammar as the same versioned contract."""

    spec = materialize_smart_fallback_spec(
        objective,
        execution_mode=execution_mode,
        evaluated_at=evaluated_at,
    )
    ages = [
        item.max_age_days
        for item in spec.freshness_requirements
        if item.max_age_days is not None
    ]
    temporal = dict(_NO_DATES)
    if ages:
        temporal.update(
            kind="published_or_updated", last_quantity=max(ages), last_unit="day"
        )
    elif spec.time_window.start or spec.time_window.end:
        temporal.update(
            kind="published", start=spec.time_window.start, end=spec.time_window.end
        )
    return {
        "schema_version": _SCHEMA_VERSION,
        "objective": objective,
        "research_archetype": "general",
        "research_questions": [objective],
        "entities": [],
        "jurisdictions": [],
        "user_constraints": [],
        "exact_source_requirements": [
            {"canonical_url": url}
            for url in extract_directive_urls(objective)[
                :_MAX_EXACT_SOURCE_REQUIREMENTS
            ]
        ],
        "temporal": temporal,
        "assumptions": [
            "semantic interpreter unavailable; deterministic degraded fallback used"
        ],
        "ambiguities": [],
    }


def interpret_smart_objective(
    *,
    semantic_service: Any,
    status: Any,
    objective: str,
    invocation_id: str,
    evaluated_at: datetime,
) -> Any:
    """Persist one strict semantic interpretation of the raw user objective."""

    mode = str(getattr(status.execution_mode, "value", status.execution_mode))
    if mode == "deterministic_debug":
        fixture = degraded_intent_fixture(
            objective,
            execution_mode=mode,
            evaluated_at=evaluated_at,
        )
    else:
        fixture = {
            "schema_version": _SCHEMA_VERSION,
            "objective": objective,
            "research_archetype": "general",
            "research_questions": [objective],
            "entities": [],
            "jurisdictions": [],
            "user_constraints": [],
            "exact_source_requirements": [
                {"canonical_url": url}
                for url in extract_directive_urls(objective)[
                    :_MAX_EXACT_SOURCE_REQUIREMENTS
                ]
            ],
            "temporal": dict(_NO_DATES),
            "assumptions": [],
            "ambiguities": [],
        }

    today = _clock(evaluated_at).date()

    def post_validate(payload: dict[str, Any]) -> None:
        payload["objective"] = objective
        _merge_exact_source_requirements(payload, objective)
        _preserve_disjunctive_single_question(payload, objective)
        validate_smart_objective_intent(payload, objective=objective, today=today)

    return call_authorized_structured(
        semantic_service=semantic_service,
        semantic_context={
            "run_id": str(status.id),
            "run_revision": status.lifecycle_revision,
            "stage": "smart_objective_intent",
            "schema_name": _SCHEMA_VERSION,
            "schema_version": 3,
            "artifact_type": "smart_objective_intent",
            "idempotency_key": f"smart:objective-intent:{status.id}:r1",
            "invocation_id": invocation_id,
        },
        deterministic_fixture=fixture,
        actor_identifier="fsearch_smart_objective_interpreter",
        host_artifact_supplier=getattr(
            semantic_service, "host_artifact_supplier", None
        ),
        provider="local",
        model=None,
        schema=SMART_OBJECTIVE_INTENT_SCHEMA,
        system_prompt=(
            "Interpret the raw research objective into the strict schema without answering it. "
            "Set objective to the literal placeholder '__BOUND_BY_CONTROLLER__'; deterministic "
            "controller code binds the exact raw objective before validation. Do not reproduce or "
            "normalize the raw objective in that field. Classify research_archetype as one of: "
            "technical_docs (software/API/protocol/hardware specs, configs, RFCs, developer docs), "
            "breaking_news (recent/ongoing current events, breaking announcements, or recent market/political developments — NOT historical events from prior years), "
            "academic_science (scientific, biomedical, clinical, ML/CS research papers, arXiv/preprints, or scholarly studies), "
            "legislative_gov (laws, regulations, statutes, court rulings, government policies, or official census/government statistics), "
            "or general (historical facts, sports, trivia, or everything else). Decompose the objective into explicit research_questions, "
            "named entities, jurisdictions, and user_constraints without inventing information. "
            "These semantic fields become deterministic ResearchSpec inputs and downstream search "
            "planning context; do not emit IDs or provider parameters. Whenever the objective "
            "explicitly names one or more exact HTTP(S) URLs to read, check, or compare (for example, "
            "'using https://example.com/a and https://example.com/b' or 'use exactly https://example.com/canonical'), "
            "emit each non-excluded absolute URL in exact_source_requirements. Do not infer exact-source "
            "requirements from bare domain names, same-domain preferences, source-class requests, or negated URLs, "
            "and do not decide URL equivalence. "
            "Classify the dates in the objective in temporal. The input gives today's date. Use kind=none "
            "unless the objective itself states a date or period, or says 'current', 'latest', 'now' or "
            "'today'. published: sources must be published in a period. published_or_updated: sources must "
            "be updated, or published or updated, in a period. event: something that happened, was released, "
            "decided or measured in a period. as_of: the state now, or on a stated date. "
            "For a period counted back from today, such as 'in the last 3 months' or 'past year', copy its "
            "number and unit into last_quantity and last_unit and leave start and end null; do not work out "
            "the dates. For any other period, such as 'in March 2026', 'this year', 'last month', "
            "'yesterday', 'before 2020' or 'since May', give start and end as dates (YYYY-MM-DD) and leave "
            "last_quantity and last_unit null; use null for a side the objective leaves open. For as_of give "
            "a stated date in end, otherwise null. Never add a date or period that the objective does not "
            "state. If wording has more than one meaning, choose the most likely one and state your choice "
            "in assumptions. In research_questions, list only what the objective itself asks, "
            "one question per separate thing asked, each understandable without the others. "
            "Do not split a single disjunctive 'X or Y' question (such as 'What release or "
            "security fix...' or 'What maximum string or BLOB size...') into separate "
            "mandatory sub-questions; keep it as one question. Copy names, "
            "versions, numbers and dates into them exactly as the objective writes them, even if they "
            "look wrong or do not exist. Do not add "
            "questions about sources, dates, methods or verification that the objective does not ask for. "
            "A condition on the sources, such as when they were published or which ones to use, belongs in "
            "user_constraints only; never ask whether the sources meet it."
        ),
        user_prompt=json.dumps(
            {"objective": objective, "today": today.isoformat()}, ensure_ascii=False
        ),
        prompt_version=SMART_OBJECTIVE_INTENT_PROMPT_VERSION,
        post_validate=post_validate,
    )


__all__ = [
    "SMART_OBJECTIVE_INTENT_SCHEMA",
    "SmartObjectiveIntentError",
    "SmartObjectiveMaterialization",
    "degraded_intent_fixture",
    "discovery_window_from_spec",
    "interpret_smart_objective",
    "materialize_smart_objective_intent",
    "unbounded_discovery_window",
    "validate_smart_objective_intent",
]
