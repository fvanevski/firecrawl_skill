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
    SmartObjectiveAmbiguityError,
    SmartObjectiveIntentError,
    SmartObjectiveUnsupportedError,
    materialize_resolved_smart_objective_intent,
    materialize_smart_objective_intent,
    validate_smart_objective_intent,
    validate_smart_objective_intent_proposal,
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


def _intent(kind: str, **temporal):
    basis_by_kind = {
        "none": "none",
        "relative_freshness": "publication_or_update_within",
        "relative_publication_window": "publication_within",
        "absolute_publication_window": "publication_within",
        "event_window": "event_within",
        "current_as_of": "current_as_of",
        "conjunctive": "conjunctive",
    }
    defaults = {
        "relative_quantity": None,
        "relative_unit": None,
        "freshness_basis": None,
        "temporal_basis": basis_by_kind[kind],
        "publication_start": None,
        "publication_end": None,
        "event_start": None,
        "event_end": None,
        "as_of": None,
        "uncertainty": "none",
        "rationale": "test",
    }
    defaults.update(temporal)
    return {
        "schema_version": "smart-objective-intent-v2",
        "objective": "Latest reporting about Trump and Iran from the past 5 days",
        "research_questions": [
            "What are the latest material developments involving Trump and Iran?"
        ],
        "entities": ["Donald Trump", "Iran"],
        "jurisdictions": ["United States", "Iran"],
        "user_constraints": [
            "Prioritize serious reporting and primary sources where available."
        ],
        "temporal": {"kind": kind, **defaults},
        "assumptions": [],
        "ambiguities": [],
    }


def test_audited_latest_past_five_days_is_freshness_not_publication_window() -> None:
    payload = _intent(
        "relative_freshness",
        relative_quantity=5,
        relative_unit="day",
        freshness_basis="publication_or_update",
    )
    materialized = materialize_smart_objective_intent(
        payload, execution_mode="autonomous_local", evaluated_at=CLOCK
    )
    spec = serialize_model(materialized.spec)

    assert spec["time_window"]["start"] is None
    assert spec["time_window"]["end"] is None
    assert spec["freshness_requirements"][0]["max_age_days"] == 5
    assert (
        materialized.discovery_window.start == (CLOCK - timedelta(days=5)).isoformat()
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
        "relative_freshness",
        relative_quantity=5,
        relative_unit="day",
        freshness_basis="publication_or_update",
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
        "absolute_publication_window",
        publication_start="2026-08-18",
        publication_end="2026-08-23",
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


def test_conjunctive_intent_materializes_both_obligations() -> None:
    payload = _intent(
        "conjunctive",
        relative_quantity=2,
        relative_unit="day",
        freshness_basis="publication_or_update",
        publication_start="2026-08-18",
        publication_end="2026-08-23",
    )
    materialized = materialize_smart_objective_intent(
        payload, execution_mode="autonomous_local", evaluated_at=CLOCK
    )
    spec = serialize_model(materialized.spec)
    assert spec["time_window"]["start"] == "2026-08-18"
    assert spec["freshness_requirements"][0]["max_age_days"] == 2


def test_schema_rejects_host_observed_non_temporal_cross_field_mismatch() -> None:
    validator = Draft202012Validator(SMART_OBJECTIVE_INTENT_SCHEMA)
    payload = _intent("none")
    payload["objective"] = (
        "Research methodological naturalism in cosmology and apply no publication-date restriction"
    )
    payload["research_questions"] = [payload["objective"]]

    assert validator.is_valid(payload)

    payload["temporal"]["freshness_basis"] = "publication"
    errors = list(validator.iter_errors(payload))
    assert errors
    assert any(error.validator == "oneOf" for error in errors)


def test_schema_temporal_variants_preserve_required_and_forbidden_fields() -> None:
    validator = Draft202012Validator(SMART_OBJECTIVE_INTENT_SCHEMA)

    relative = _intent(
        "relative_freshness",
        relative_quantity=5,
        relative_unit="day",
        freshness_basis="publication_or_update",
    )
    assert validator.is_valid(relative)
    relative["temporal"]["publication_start"] = "2026-08-18"
    assert not validator.is_valid(relative)

    absolute = _intent(
        "absolute_publication_window",
        publication_start="2026-08-18",
        publication_end="2026-08-23",
    )
    assert validator.is_valid(absolute)
    absolute["temporal"]["relative_quantity"] = 5
    assert not validator.is_valid(absolute)


def test_temporal_oneof_variants_are_standalone_guided_output_contracts() -> None:
    temporal_schema = SMART_OBJECTIVE_INTENT_SCHEMA["properties"]["temporal"]
    variants = temporal_schema["oneOf"]
    required = {
        "kind",
        "relative_quantity",
        "relative_unit",
        "freshness_basis",
        "temporal_basis",
        "publication_start",
        "publication_end",
        "event_start",
        "event_end",
        "as_of",
        "uncertainty",
        "rationale",
    }

    assert temporal_schema["type"] == "object"
    assert temporal_schema["additionalProperties"] is False
    assert set(temporal_schema["properties"]) == required
    assert set(temporal_schema["required"]) == required
    assert len(variants) == 7
    for variant in variants:
        assert variant["type"] == "object"
        assert variant["additionalProperties"] is False
        assert set(variant["properties"]) == required
        assert set(variant["required"]) == required
        Draft202012Validator.check_schema(variant)


def test_schema_post_validation_rejects_changed_objective_and_ambiguity() -> None:
    payload = _intent("none")
    with pytest.raises(SmartObjectiveIntentError, match="exact raw objective"):
        validate_smart_objective_intent(payload, objective="different")

    payload["ambiguities"] = ["latest has no explicit duration"]
    payload["temporal"]["uncertainty"] = "ambiguous"
    validate_smart_objective_intent_proposal(payload, objective=payload["objective"])
    with pytest.raises(SmartObjectiveAmbiguityError, match="explicit human resolution"):
        validate_smart_objective_intent(payload, objective=payload["objective"])

    resolved = materialize_resolved_smart_objective_intent(
        payload,
        execution_mode="autonomous_local",
        evaluated_at=CLOCK,
    )
    assert resolved.spec.ambiguities == ()
    assert resolved.intent["ambiguities"] == []
    assert resolved.intent["temporal"]["uncertainty"] == "none"

    unsupported = _intent("none")
    unsupported["temporal"]["uncertainty"] = "unsupported"
    with pytest.raises(SmartObjectiveUnsupportedError, match="unsupported"):
        validate_smart_objective_intent_proposal(
            unsupported, objective=unsupported["objective"]
        )


def test_semantic_dimension_validation_rejects_missing_or_duplicate_questions() -> None:
    payload = _intent("none")
    payload["research_questions"] = []
    with pytest.raises(
        SmartObjectiveIntentError, match="at least one research question"
    ):
        validate_smart_objective_intent(payload, objective=payload["objective"])

    payload["research_questions"] = ["What changed?", "  what   changed? "]
    with pytest.raises(SmartObjectiveIntentError, match="duplicate"):
        validate_smart_objective_intent(payload, objective=payload["objective"])


def test_search_plan_discovery_window_is_independent_from_evidence_window() -> None:
    payload = _intent(
        "relative_freshness",
        relative_quantity=5,
        relative_unit="day",
        freshness_basis="publication_or_update",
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
    controller.operator_actions = cast(
        Any,
        SimpleNamespace(semantic_resolution_for_run=lambda _status: None),
    )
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
        "schema_version": "smart-objective-intent-v2",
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
        "temporal": {
            "kind": "relative_freshness",
            "relative_quantity": 5,
            "relative_unit": "day",
            "freshness_basis": "publication_or_update",
            "temporal_basis": "publication_or_update_within",
            "publication_start": None,
            "publication_end": None,
            "event_start": None,
            "event_end": None,
            "as_of": None,
            "uncertainty": "none",
            "rationale": "latest plus past five days expresses rolling freshness",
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
        materialized.discovery_window.start == (CLOCK - timedelta(days=5)).isoformat()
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
        "schema_version": "smart-objective-intent-v2",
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
        "temporal": {
            "kind": "relative_freshness",
            "relative_quantity": 5,
            "relative_unit": "day",
            "freshness_basis": "publication_or_update",
            "temporal_basis": "publication_or_update_within",
            "publication_start": None,
            "publication_end": None,
            "event_start": None,
            "event_end": None,
            "as_of": None,
            "uncertainty": "none",
            "rationale": "latest plus past five days expresses rolling freshness",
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
    assert observed["user_prompt"] == {"objective": AUDITED_OBJECTIVE}
    assert observed["schema"]["additionalProperties"] is False
    assert observed["semantic_context"]["stage"] == "smart_objective_intent"
    assert serialized["objective"] == AUDITED_OBJECTIVE
    assert serialized["time_window"]["start"] is None
    assert serialized["time_window"]["end"] is None
    assert serialized["freshness_requirements"][0]["max_age_days"] == 5
    assert (
        materialized.discovery_window.start == (CLOCK - timedelta(days=5)).isoformat()
    )
    assert materialized.discovery_window.end == CLOCK.isoformat()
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
