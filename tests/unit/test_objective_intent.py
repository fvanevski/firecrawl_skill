"""Turning an objective into questions, dates and scope."""

from __future__ import annotations
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4
import pytest
from jsonschema import Draft202012Validator
from firecrawl_skill.research_domain import serialize_model
from firecrawl_skill.research_store.fallback_temporal_spec import (
    FallbackTemporalError,
    materialize_smart_fallback_spec,
)
from firecrawl_skill.research_store.plan_recency import plan_query_recency_tbs
from firecrawl_skill.research_store.smart_objective_intent import (
    SMART_OBJECTIVE_INTENT_SCHEMA,
    SmartObjectiveIntentError,
    materialize_smart_objective_intent,
    validate_smart_objective_intent,
)
from firecrawl_skill.research_store.smart_search_application import canonical_plan
from firecrawl_skill.research_store.temporal_policy import passage_temporally_qualifies
import json
from firecrawl_skill.research_store.smart_objective_intent import (
    interpret_smart_objective,
)
from firecrawl_skill.research_domain.models import ExecutionMode
from firecrawl_skill.research_store.plan_recency import TemporalPlanTransportError
from firecrawl_skill.research_store.recency import normalize_recency_window


CLOCK = datetime(2026, 8, 23, 12, 0, tzinfo=timezone.utc)


def _intent(kind: str = "none", **temporal: Any) -> dict[str, Any]:
    return {
        "schema_version": "smart-objective-intent-v3",
        "objective": "Latest reporting about Trump and Iran from the past 5 days",
        "research_questions": [
            "What are the latest material developments involving Trump and Iran?"
        ],
        "entities": ["Donald Trump", "Iran"],
        "jurisdictions": ["United States", "Iran"],
        "user_constraints": [
            "Prioritize serious reporting and primary sources where available."
        ],
        "exact_source_requirements": [],
        "temporal": {
            "kind": kind,
            "start": None,
            "end": None,
            "last_quantity": None,
            "last_unit": None,
            **temporal,
        },
        "assumptions": [],
        "ambiguities": [],
    }


def _read(payload: dict[str, Any], today: datetime = CLOCK) -> Any:
    assert Draft202012Validator(SMART_OBJECTIVE_INTENT_SCHEMA).is_valid(payload)
    return materialize_smart_objective_intent(
        payload, execution_mode="autonomous_local", evaluated_at=today
    )


@pytest.mark.parametrize(
    ("today", "quantity", "unit", "start"),
    [
        ("2026-08-23", 5, "day", "2026-08-18"),
        ("2026-08-23", 2, "week", "2026-08-09"),
        ("2026-08-23", 36, "hour", "2026-08-21"),
        ("2026-08-23", 3, "month", "2026-05-23"),
        ("2026-08-23", 1, "year", "2025-08-23"),
        ("2027-01-15", 3, "month", "2026-10-15"),
        ("2026-05-31", 3, "month", "2026-02-28"),
        ("2028-02-29", 1, "year", "2027-02-28"),
        ("2028-05-31", 3, "month", "2028-02-29"),
    ],
)
def test_a_period_counted_back_is_worked_out_by_the_program(
    today: str, quantity: int, unit: str, start: str
) -> None:
    clock = datetime.fromisoformat(today).replace(tzinfo=timezone.utc)
    payload = _intent("published", last_quantity=quantity, last_unit=unit)
    window = _read(payload, clock).spec.time_window
    assert (window.start, window.end) == (start, today)


@pytest.mark.parametrize(
    ("kind", "dates", "basis", "window", "max_age"),
    [
        ("none", {}, "none", (None, None), None),
        ("as_of", {}, "current_as_of", ("2026-08-23", "2026-08-23"), None),
        (
            "as_of",
            {"end": "2021-03-01"},
            "current_as_of",
            ("2021-03-01", "2021-03-01"),
            None,
        ),
        ("event", {}, "none", (None, None), None),
        (
            "event",
            {"start": "2022-01-01", "end": "2022-12-31"},
            "event_within",
            ("2022-01-01", "2022-12-31"),
            None,
        ),
        (
            "published",
            {"start": "2026-08-18", "end": "2026-08-23"},
            "publication_within",
            ("2026-08-18", "2026-08-23"),
            None,
        ),
        (
            "published",
            {"end": "2020-01-01"},
            "publication_within",
            (None, "2020-01-01"),
            None,
        ),
        (
            "published_or_updated",
            {"start": "2026-08-01"},
            "publication_or_update_within",
            ("2026-08-01", None),
            None,
        ),
        (
            "published_or_updated",
            {"last_quantity": 3, "last_unit": "week"},
            "publication_or_update_within",
            (None, None),
            21,
        ),
        (
            "published_or_updated",
            {"start": "2026-03-01", "end": "2026-03-31"},
            "publication_or_update_within",
            ("2026-03-01", "2026-03-31"),
            None,
        ),
        (
            "published",
            {"start": "2026-01-01", "last_quantity": 1, "last_unit": "day"},
            "publication_within",
            ("2026-01-01", None),
            None,
        ),
    ],
)
def test_each_kind_of_date_becomes_its_own_requirement(
    kind: str, dates: dict[str, Any], basis: str, window: Any, max_age: int | None
) -> None:
    spec = _read(_intent(kind, **dates)).spec
    assert spec.temporal_basis == basis
    assert (spec.time_window.start, spec.time_window.end) == window
    demanded = [item.max_age_days for item in spec.freshness_requirements]
    assert demanded == ([max_age] if kind.startswith("published") else [])


@pytest.mark.parametrize(
    ("kind", "dates"),
    [
        ("published", {}),
        ("published_or_updated", {}),
        ("published", {"start": "2026-02-30"}),
        ("event", {"start": "2026-08-20", "end": "2026-08-01"}),
        ("published", {"last_quantity": 3}),
        ("published", {"last_unit": "day"}),
        ("published", {"last_quantity": 99999, "last_unit": "year"}),
        ("someday", {}),
    ],
)
def test_dates_that_make_no_sense_are_refused(kind: str, dates: dict[str, Any]) -> None:
    payload = _intent(kind, **dates)
    with pytest.raises(SmartObjectiveIntentError):
        validate_smart_objective_intent(
            payload, objective=payload["objective"], today=CLOCK.date()
        )


def test_unclear_wording_is_kept_as_a_remark() -> None:
    payload = _intent()
    payload["ambiguities"] = ["Zeddb may be a database or a band"]
    payload["assumptions"] = ["the database is meant"]
    spec = _read(payload).spec
    assert spec.ambiguities == tuple(payload["ambiguities"])
    assert spec.assumptions == tuple(payload["assumptions"])


def test_audited_latest_past_five_days_is_freshness_not_publication_window() -> None:
    payload = _intent(
        "published_or_updated",
        last_quantity=5,
        last_unit="day",
    )
    materialized = materialize_smart_objective_intent(
        payload, execution_mode="autonomous_local", evaluated_at=CLOCK
    )
    spec = serialize_model(materialized.spec)

    assert spec["time_window"]["start"] is None
    assert spec["time_window"]["end"] is None
    assert spec["freshness_requirements"][0]["max_age_days"] == 5
    assert (
        materialized.discovery_window.start
        == (CLOCK - timedelta(days=5)).date().isoformat()
    )
    assert passage_temporally_qualifies(
        {
            "published_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-08-22T00:00:00Z",
        },
        spec,
        now=CLOCK,
    )


def test_semantic_dimensions_materialize_into_research_spec() -> None:
    payload = _intent(
        "published_or_updated",
        last_quantity=5,
        last_unit="day",
    )
    payload["research_questions"] = [
        "What changed in the last five days?",
        "Which claims are supported by primary or independent reporting?",
    ]
    payload["entities"] = ["Donald Trump", "Iran", "United States"]
    payload["jurisdictions"] = ["United States", "Iran"]
    payload["user_constraints"] = [
        "Prioritize primary sources.",
        "Separate confirmed developments from speculation.",
    ]

    materialized = materialize_smart_objective_intent(
        payload, execution_mode="autonomous_local", evaluated_at=CLOCK
    )
    spec = serialize_model(materialized.spec)

    assert [item["text"] for item in spec["questions"]] == payload["research_questions"]
    assert spec["entities"] == payload["entities"]
    assert spec["jurisdictions"] == payload["jurisdictions"]
    assert spec["user_constraints"] == payload["user_constraints"]
    assert len({item["question_id"] for item in spec["questions"]}) == 2


def test_explicit_publication_window_remains_publication_only() -> None:
    payload = _intent(
        "published",
        start="2026-08-18",
        end="2026-08-23",
    )
    materialized = materialize_smart_objective_intent(
        payload, execution_mode="autonomous_local", evaluated_at=CLOCK
    )
    spec = serialize_model(materialized.spec)

    assert spec["time_window"]["start"] == "2026-08-18"
    assert not passage_temporally_qualifies(
        {
            "published_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-08-22T00:00:00Z",
        },
        spec,
        now=CLOCK,
    )


def test_an_answer_about_another_objective_is_refused() -> None:
    with pytest.raises(SmartObjectiveIntentError, match="exact raw objective"):
        validate_smart_objective_intent(
            _intent(), objective="different", today=CLOCK.date()
        )


def test_semantic_dimension_validation_rejects_missing_or_duplicate_questions() -> None:
    payload = _intent("none")
    payload["research_questions"] = []
    with pytest.raises(
        SmartObjectiveIntentError, match="at least one research question"
    ):
        validate_smart_objective_intent(
            payload, objective=payload["objective"], today=CLOCK.date()
        )

    payload["research_questions"] = ["What changed?", "  what   changed? "]
    with pytest.raises(SmartObjectiveIntentError, match="duplicate"):
        validate_smart_objective_intent(
            payload, objective=payload["objective"], today=CLOCK.date()
        )


def test_search_plan_discovery_window_is_independent_from_evidence_window() -> None:
    payload = _intent(
        "published_or_updated",
        last_quantity=5,
        last_unit="day",
    )
    materialized = materialize_smart_objective_intent(
        payload, execution_mode="autonomous_local", evaluated_at=CLOCK
    )
    plan = canonical_plan(
        materialized.spec,
        [{"query": "Trump Iran latest", "facet": "news"}],
        discovery_window=materialized.discovery_window,
    )
    query = plan["queries"][0]
    assert query["temporal_discovery_mode"] == "non_narrowing"
    assert query["freshness_requirement"]["start"] is None
    requested = plan_query_recency_tbs(query, evaluated_at=CLOCK)
    assert requested is None


def test_unrepresentable_provider_recency_degrades_to_unbounded_discovery() -> None:
    query = {
        "freshness_requirement": {
            "start": (CLOCK - timedelta(days=500)).isoformat(),
            "end": CLOCK.isoformat(),
        }
    }
    assert plan_query_recency_tbs(query, evaluated_at=CLOCK) is None


def test_degraded_fallback_tolerates_redundant_latest_but_keeps_freshness_only() -> (
    None
):
    spec = materialize_smart_fallback_spec(
        "Latest reporting about Trump and Iran from the past 5 days",
        execution_mode="autonomous_local",
        evaluated_at=CLOCK,
    )
    assert spec.time_window.start is None
    assert spec.time_window.end is None
    assert spec.freshness_requirements[0].max_age_days == 5


def test_degraded_fallback_remains_narrow_for_unsupported_temporal_language() -> None:
    with pytest.raises(FallbackTemporalError):
        materialize_smart_fallback_spec(
            "Latest reporting since last Tuesday",
            execution_mode="autonomous_local",
            evaluated_at=CLOCK,
        )


def _status(execution_mode: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4(),
        lifecycle_revision=1,
        state="created",
        execution_mode=execution_mode,
    )


def test_autonomous_semantic_failure_stops_cli_before_orchestrator_execution(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from firecrawl_skill.research_store import (
        research_controller as controller_module,
    )
    from firecrawl_skill.research_store.research_controller import (
        ControllerPolicy,
        ResearchWorkflowController,
    )
    from firecrawl_skill.research_store.research_controller_contract import (
        ControllerBlockedError,
    )

    controller = ResearchWorkflowController.__new__(ResearchWorkflowController)
    controller.semantic_service = cast(Any, object())
    status = SimpleNamespace(
        id=uuid4(),
        objective="Review changes during August 2026",
        execution_mode="autonomous_local",
    )
    policy = ControllerPolicy(retained_only=False, evaluated_at=CLOCK)
    invocation = SimpleNamespace(id=uuid4(), external_invocation_id=f"fc_{uuid4().hex}")
    planner = pytest.fail
    monkeypatch.setattr(
        controller_module,
        "interpret_smart_objective",
        lambda **_kwargs: SimpleNamespace(
            value=None,
            error="local semantic provider unavailable",
            provenance={},
            semantic_call_id=None,
            artifact_ids=(),
        ),
    )
    monkeypatch.setattr(controller_module, "initialize_planning_bundle", planner)
    with pytest.raises(
        ControllerBlockedError, match="semantic objective interpretation failed"
    ):
        controller._persist_planning(
            cast(Any, status),
            policy,
            cast(Any, invocation),
        )


def test_deterministic_debug_still_degrades_when_semantic_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from firecrawl_skill.research_store import (
        smart_objective_intent as intent_module,
    )

    def fixture_transport(**kwargs: Any) -> SimpleNamespace:
        fixture = kwargs["deterministic_fixture"]
        kwargs["post_validate"](fixture)
        return SimpleNamespace(
            value=fixture,
            error=None,
            provenance={"authority": "deterministic_debug_fixture"},
            semantic_call_id=None,
            artifact_ids=(),
        )

    monkeypatch.setattr(intent_module, "call_authorized_structured", fixture_transport)
    objective = "Explain PostgreSQL advisory locks and electric current transformers"
    interpreted = intent_module.interpret_smart_objective(
        semantic_service=SimpleNamespace(host_artifact_supplier=None),
        status=_status("deterministic_debug"),
        objective=objective,
        invocation_id="issue307-deterministic-debug",
        evaluated_at=CLOCK,
    )
    assert interpreted.error is None
    assert interpreted.provenance["authority"] == "deterministic_debug_fixture"


def test_deterministic_debug_accepts_sanctioned_redundant_freshness_writing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from firecrawl_skill.research_store import (
        smart_objective_intent as intent_module,
    )

    def fixture_transport(**kwargs: Any) -> SimpleNamespace:
        fixture = kwargs["deterministic_fixture"]
        kwargs["post_validate"](fixture)
        return SimpleNamespace(
            value=fixture,
            error=None,
            provenance={"authority": "deterministic_debug_fixture"},
            semantic_call_id=None,
            artifact_ids=(),
        )

    monkeypatch.setattr(intent_module, "call_authorized_structured", fixture_transport)
    status = _status("deterministic_debug")
    objective = "Latest reporting about Trump and Iran from the past 5 days"
    interpreted = intent_module.interpret_smart_objective(
        semantic_service=SimpleNamespace(host_artifact_supplier=None),
        status=status,
        objective=objective,
        invocation_id="issue307-deterministic-debug-redundant",
        evaluated_at=CLOCK,
    )
    materialized = materialize_smart_objective_intent(
        interpreted.value,
        execution_mode=status.execution_mode,
        evaluated_at=CLOCK,
    )
    assert materialized.spec.time_window.start is None
    assert materialized.spec.time_window.end is None
    assert materialized.spec.freshness_requirements[0].max_age_days == 5


OBJECTIVE = (
    "Latest serious news and reporting within the past 5 days about Donald Trump "
    "and Iran, prioritizing primary sources and independent corroboration."
)


def test_exact_audited_language_materializes_freshness_and_semantic_scope() -> None:
    payload = {
        "schema_version": "smart-objective-intent-v3",
        "objective": OBJECTIVE,
        "research_questions": [
            "What material developments involving Donald Trump and Iran occurred or were authoritatively updated within the past five days?",
            "Which developments are corroborated by primary or independent authoritative sources?",
        ],
        "entities": ["Donald Trump", "Iran"],
        "jurisdictions": ["United States", "Iran"],
        "user_constraints": [
            "Prioritize primary sources and independent corroboration.",
            "Use serious news and reporting.",
        ],
        "exact_source_requirements": [],
        "temporal": {
            "kind": "published_or_updated",
            "start": None,
            "end": None,
            "last_quantity": 5,
            "last_unit": "day",
        },
        "assumptions": [],
        "ambiguities": [],
    }

    materialized = materialize_smart_objective_intent(
        payload,
        execution_mode="autonomous_local",
        evaluated_at=CLOCK,
    )
    spec = serialize_model(materialized.spec)

    assert spec["objective"] == OBJECTIVE
    assert spec["time_window"]["start"] is None
    assert spec["time_window"]["end"] is None
    assert spec["freshness_requirements"][0]["max_age_days"] == 5
    assert (
        materialized.discovery_window.start
        == (CLOCK - timedelta(days=5)).date().isoformat()
    )
    assert [question["text"] for question in spec["questions"]] == payload[
        "research_questions"
    ]
    assert spec["entities"] == ["Donald Trump", "Iran"]
    assert spec["jurisdictions"] == ["United States", "Iran"]
    assert spec["user_constraints"] == payload["user_constraints"]


AUDITED_OBJECTIVE = (
    "Latest serious news and reporting within the past 5 days about Donald Trump "
    "and Iran, prioritizing primary sources and independent corroboration."
)


def test_exact_audited_objective_uses_production_structured_interpreter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from firecrawl_skill.research_store import smart_objective_intent as intent_module

    semantic_call_id = uuid4()
    artifact_id = uuid4()
    observed: dict[str, Any] = {}
    payload = {
        "schema_version": "smart-objective-intent-v3",
        "objective": AUDITED_OBJECTIVE,
        "research_questions": [
            "What material developments involving Donald Trump and Iran occurred or were authoritatively updated within the past five days?",
            "Which developments are corroborated by primary or independent authoritative sources?",
        ],
        "entities": ["Donald Trump", "Iran"],
        "jurisdictions": ["United States", "Iran"],
        "user_constraints": [
            "Prioritize primary sources and independent corroboration.",
            "Use serious news and reporting.",
        ],
        "exact_source_requirements": [],
        "temporal": {
            "kind": "published_or_updated",
            "start": None,
            "end": None,
            "last_quantity": 5,
            "last_unit": "day",
        },
        "assumptions": [],
        "ambiguities": [],
    }

    semantic_service = SimpleNamespace(host_artifact_supplier=None)

    def fake_authorized_structured(**kwargs: Any) -> SimpleNamespace:
        observed["semantic_service"] = kwargs["semantic_service"]
        observed["user_prompt"] = json.loads(kwargs["user_prompt"])
        observed["schema"] = kwargs["schema"]
        observed["semantic_context"] = kwargs["semantic_context"]
        kwargs["post_validate"](payload)
        return SimpleNamespace(
            value=payload,
            error=None,
            provenance={"provider": "local-test"},
            semantic_call_id=semantic_call_id,
            artifact_ids=(artifact_id,),
        )

    monkeypatch.setattr(
        intent_module,
        "call_authorized_structured",
        fake_authorized_structured,
    )

    status = SimpleNamespace(
        id=uuid4(),
        lifecycle_revision=0,
        state="created",
        execution_mode="autonomous_local",
    )
    interpreted = interpret_smart_objective(
        semantic_service=semantic_service,
        status=status,
        objective=AUDITED_OBJECTIVE,
        invocation_id="issue307-review-production-semantic-path",
        evaluated_at=CLOCK,
    )
    materialized = materialize_smart_objective_intent(
        interpreted.value,
        execution_mode=status.execution_mode,
        evaluated_at=CLOCK,
    )
    serialized = serialize_model(materialized.spec)

    assert observed["semantic_service"] is semantic_service
    assert observed["user_prompt"] == {
        "objective": AUDITED_OBJECTIVE,
        "today": CLOCK.date().isoformat(),
    }
    assert observed["schema"]["additionalProperties"] is False
    assert observed["semantic_context"]["stage"] == "smart_objective_intent"
    assert serialized["objective"] == AUDITED_OBJECTIVE
    assert serialized["time_window"]["start"] is None
    assert serialized["time_window"]["end"] is None
    assert serialized["freshness_requirements"][0]["max_age_days"] == 5
    assert (
        materialized.discovery_window.start
        == (CLOCK - timedelta(days=5)).date().isoformat()
    )
    assert materialized.discovery_window.end == CLOCK.date().isoformat()
    assert interpreted.provenance["provider"] == "local-test"
    assert interpreted.semantic_call_id == semantic_call_id
    assert list(interpreted.artifact_ids) == [artifact_id]


CLOCK_fallback_temporal = datetime(2026, 8, 22, 12, 0, tzinfo=timezone.utc)


def test_explicit_iso_range_is_materialized_and_mode_aligned() -> None:
    spec = materialize_smart_fallback_spec(
        "Review changes from 2026-08-17 through 2026-08-22",
        execution_mode=ExecutionMode.AUTONOMOUS_LOCAL,
        evaluated_at=CLOCK_fallback_temporal,
    )

    assert spec.execution_mode is ExecutionMode.AUTONOMOUS_LOCAL
    assert spec.time_window.start == "2026-08-17"
    assert spec.time_window.end == "2026-08-22"
    assert spec.time_window.uncertainty == "none"
    assert len(spec.freshness_requirements) == 1
    assert spec.freshness_requirements[0].max_age_days is None


def test_past_five_days_is_freshness_only() -> None:
    spec = materialize_smart_fallback_spec(
        "Summarize developments in the past 5 days",
        execution_mode="autonomous_local",
        evaluated_at=CLOCK_fallback_temporal,
    )

    assert spec.time_window.start is None
    assert spec.time_window.end is None
    assert spec.freshness_requirements[0].max_age_days == 5


def test_non_temporal_fallback_stays_unbounded_but_mode_is_not_agent_led() -> None:
    spec = materialize_smart_fallback_spec(
        "Explain PostgreSQL advisory locks and electric current transformers",
        execution_mode="deterministic_debug",
        evaluated_at=CLOCK_fallback_temporal,
    )

    assert spec.execution_mode is ExecutionMode.DETERMINISTIC_DEBUG
    assert spec.time_window.start is None
    assert spec.time_window.end is None


@pytest.mark.parametrize(
    "objective",
    (
        "Summarize events since last Tuesday",
        "Compare 2026-08-17 with the latest available material",
        "Summarize the past 5 days from 2026-08-17 through 2026-08-22",
        "Summarize changes in the last 5 days",
        "Review changes during August 2026",
        "Review changes from August 17 to August 22, 2026",
        "Summarize the past 5 days and material before 2020",
    ),
)
def test_unsupported_or_ambiguous_temporal_intent_fails_actionably(
    objective: str,
) -> None:
    with pytest.raises(FallbackTemporalError, match="--research-spec"):
        materialize_smart_fallback_spec(
            objective,
            execution_mode="autonomous_local",
            evaluated_at=CLOCK_fallback_temporal,
        )


def test_degraded_fallback_does_not_reject_long_freshness_for_provider_limits() -> None:
    spec = materialize_smart_fallback_spec(
        "Summarize the past 500 days",
        execution_mode="autonomous_local",
        evaluated_at=CLOCK_fallback_temporal,
    )
    assert spec.time_window.start is None
    assert spec.freshness_requirements[0].max_age_days == 500


def test_plan_window_becomes_non_null_provider_recency_request() -> None:
    query = {
        "freshness_requirement": {
            "start": (CLOCK_fallback_temporal - timedelta(days=5)).isoformat(),
            "end": CLOCK_fallback_temporal.isoformat(),
        }
    }

    requested = plan_query_recency_tbs(query, evaluated_at=CLOCK_fallback_temporal)
    assert requested == "qdr:5d"
    normalized = normalize_recency_window(requested)
    assert normalized is not None
    assert normalized.provider_tbs == "qdr:w"


def test_unbounded_plan_remains_unbounded() -> None:
    assert (
        plan_query_recency_tbs(
            {"freshness_requirement": {"start": None, "end": None}},
            evaluated_at=CLOCK_fallback_temporal,
        )
        is None
    )


def test_provider_unrepresentable_plan_degrades_to_unbounded_discovery() -> None:
    assert (
        plan_query_recency_tbs(
            {
                "freshness_requirement": {
                    "start": (
                        CLOCK_fallback_temporal - timedelta(days=400)
                    ).isoformat(),
                    "end": CLOCK_fallback_temporal.isoformat(),
                }
            },
            evaluated_at=CLOCK_fallback_temporal,
        )
        is None
    )


def test_future_start_still_fails_instead_of_becoming_past_recency() -> None:
    with pytest.raises(TemporalPlanTransportError, match="future"):
        plan_query_recency_tbs(
            {
                "freshness_requirement": {
                    "start": (CLOCK_fallback_temporal + timedelta(days=2)).isoformat(),
                    "end": (CLOCK_fallback_temporal + timedelta(days=3)).isoformat(),
                }
            },
            evaluated_at=CLOCK_fallback_temporal,
        )


def test_materialized_range_activates_publication_authority() -> None:
    spec = materialize_smart_fallback_spec(
        "Review changes from 2026-08-17 through 2026-08-22",
        execution_mode="autonomous_local",
        evaluated_at=CLOCK_fallback_temporal,
    )
    payload = serialize_model(spec)

    assert passage_temporally_qualifies(
        {"published_at": "2026-08-20T10:00:00Z"}, payload, now=CLOCK_fallback_temporal
    )
    assert not passage_temporally_qualifies(
        {"published_at": "2026-08-16T23:59:59Z"}, payload, now=CLOCK_fallback_temporal
    )
    assert not passage_temporally_qualifies(
        {"published_at": None, "retrieved_at": "2026-08-20T10:00:00Z"},
        payload,
        now=CLOCK_fallback_temporal,
    )
    assert not passage_temporally_qualifies(
        {"published_at": "2026-08-23T00:00:00Z"}, payload, now=CLOCK_fallback_temporal
    )


NOW = datetime(2026, 8, 23, 19, 0, tzinfo=timezone.utc)


def _spec(objective: str):
    return materialize_smart_fallback_spec(
        objective,
        execution_mode="autonomous_local",
        evaluated_at=NOW,
    )


def test_compact_named_month_range_materializes_exact_dates() -> None:
    spec = _spec("Iran news August 18-23, 2026")
    assert spec.time_window.start == "2026-08-18"
    assert spec.time_window.end == "2026-08-23"
    assert spec.time_window.uncertainty == "none"


def test_existing_iso_range_is_preserved() -> None:
    spec = _spec("Iran news from 2026-08-18 through 2026-08-23")
    assert spec.time_window.start == "2026-08-18"
    assert spec.time_window.end == "2026-08-23"


def test_relative_past_days_is_freshness_only() -> None:
    spec = _spec("Iran news past 5 days")
    assert spec.time_window.start is None
    assert spec.time_window.end is None
    assert spec.freshness_requirements[0].max_age_days == 5


@pytest.mark.parametrize(
    "objective",
    [
        "Iran news last Tuesday",
        "Iran news August 31-32, 2026",
        "Iran news August 23-18, 2026",
        "Iran news from August 18 to August 23, 2026",
    ],
)
def test_unsupported_named_temporal_forms_fail_closed(objective: str) -> None:
    with pytest.raises(FallbackTemporalError) as exc_info:
        _spec(objective)
    message = str(exc_info.value)
    assert "schemas/research-workflow/research-spec-v1.json" in message
    assert "or use the normal semantic smart-objective interpreter" in message


def test_a_page_of_the_first_day_of_a_stated_period_counts() -> None:
    spec = serialize_model(
        _read(_intent("published_or_updated", start="2026-08-01")).spec
    )
    for updated, counts in (("2026-08-01", True), ("2026-07-31", False)):
        passage = {"published_at": "2020-01-01", "updated_at": updated}
        assert passage_temporally_qualifies(passage, spec, now=CLOCK) is counts
