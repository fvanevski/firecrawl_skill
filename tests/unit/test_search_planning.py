"""Search query planning and its deterministic policy."""

from __future__ import annotations
from copy import deepcopy
from dataclasses import replace
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5
import pytest
from firecrawl_skill.research_store.budget_policy import conservative_research_spec
from firecrawl_skill.research_store.candidate_selection_policy import (
    CANDIDATE_LABEL_SCHEMA,
    select_candidates,
    validate_candidate_label_payload,
)
from firecrawl_skill.research_store.read_models import CandidateOccurrenceRecord
from firecrawl_skill.research_store.query_policy import (
    QUERY_PROPOSAL_SCHEMA,
    materialize_query_plan,
    parse_query_structure,
    validate_query_proposal_payload,
)
from firecrawl_skill.research_store.semantic_service import validate_structured_payload
from firecrawl_skill.research_store.smart_objective_intent import (
    unbounded_discovery_window,
)
import importlib.util
import json
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import SimpleNamespace
from typing import Any
import hashlib
from typing import cast
from firecrawl_skill.research_domain import serialize_model
from firecrawl_skill.research_store import (
    authorized_semantic as authorized_semantic_module,
)
from firecrawl_skill.research_store import query_policy as query_policy_module
from firecrawl_skill.research_store.execution_policy import ExecutionModeError
from firecrawl_skill.research_store.query_policy import (
    QUERY_PLANNER_SYSTEM_PROMPT,
    semantic_query_proposals,
)
from firecrawl_skill.research_store.semantic_service import SemanticCallService
from firecrawl_skill.research_store.smart_search_application import plan_queries
from firecrawl_skill.research_store.planner_yield_diagnostic import (
    compare_planner_yield,
)


def _spec():
    return conservative_research_spec("deterministic planning evidence", "general")


def _proposal(spec, query: str) -> dict[str, object]:
    return {
        "query": query,
        "facet": "authority",
        "target_question_ids": [str(spec.questions[0].question_id)],
        "target_claim_ids": [],
        "intended_source_class": "primary",
        "expected_organizations": [],
        "expected_contribution": "direct evidence",
    }


@pytest.mark.parametrize(
    "forbidden",
    [
        "freshness_requirement",
        "domain_neutral",
        "priority",
        "query_id",
        "provider_recency",
    ],
)
def test_query_semantic_schema_rejects_application_owned_fields(forbidden: str) -> None:
    spec = _spec()
    payload = {
        "schema_version": "search-query-proposal-v1",
        "queries": [_proposal(spec, "deterministic evidence")],
    }
    payload["queries"][0][forbidden] = True

    assert any(
        f"unexpected field {forbidden}" in error
        for error in validate_structured_payload(payload, QUERY_PROPOSAL_SCHEMA)
    )
    with pytest.raises(ValueError, match="non-semantic fields"):
        validate_query_proposal_payload(payload, spec, max_queries=4)


def test_query_structure_is_parsed_from_actual_site_operators() -> None:
    parsed = parse_query_structure(
        "deterministic evidence site:EPA.GOV -site:example.com"
    )

    assert parsed["domain_restrictions"] == ["epa.gov"]
    assert parsed["negative_terms"] == ["site:example.com"]
    assert parsed["is_domain_scoped"] is True


def test_parenthesized_site_operators_cannot_spoof_domain_neutrality() -> None:
    parsed = parse_query_structure(
        "deterministic evidence (site:EPA.GOV OR site:NOAA.GOV)"
    )

    assert parsed["domain_restrictions"] == ["epa.gov", "noaa.gov"]
    assert parsed["is_domain_scoped"] is True


@pytest.mark.parametrize(
    "operator",
    ["after:2026-01-01", "before:2026-02-01", "qdr:m", "tbs:qdr:m"],
)
def test_query_proposal_rejects_application_owned_temporal_provider_operators(
    operator: str,
) -> None:
    with pytest.raises(ValueError, match="application-owned search operator"):
        parse_query_structure(f"deterministic evidence {operator}")


def test_all_scoped_proposals_receive_real_unscoped_fallback_within_cap() -> None:
    spec = _spec()
    proposals = [
        _proposal(spec, "evidence site:epa.gov"),
        _proposal(spec, "authority site:noaa.gov"),
    ]
    first = materialize_query_plan(
        spec,
        deepcopy(proposals),
        run_id=None,
        discovery_window=unbounded_discovery_window(),
        max_queries=2,
    )
    second = materialize_query_plan(
        spec,
        list(reversed(deepcopy(proposals))),
        run_id=None,
        discovery_window=unbounded_discovery_window(),
        max_queries=2,
    )

    assert first == second
    assert len(first["queries"]) == 2
    assert first["queries"][0]["domain_restrictions"] == ["noaa.gov"]
    fallback = first["queries"][1]
    assert fallback["domain_restrictions"] == []
    assert "site:" not in fallback["query"].casefold()
    assert fallback["facet"] == "unscoped_objective_fallback"


def test_application_shorthand_is_bound_before_strict_plan_validation() -> None:
    spec = _spec()
    plan = materialize_query_plan(
        spec,
        [{"query": "deterministic evidence", "facet": "objective"}],
        run_id=uuid4(),
        discovery_window=unbounded_discovery_window(),
        max_queries=1,
    )

    query = plan["queries"][0]
    assert query["target_question_ids"] == [str(spec.questions[0].question_id)]
    assert query["target_claim_ids"] == []
    assert query["intended_source_classes"] == ["unspecified"]
    assert query["expected_organizations"] == []
    assert query["expected_contribution"] == "objective coverage"


def test_partial_application_semantic_metadata_fails_closed() -> None:
    spec = _spec()
    with pytest.raises(ValueError, match="all semantic metadata fields or none"):
        materialize_query_plan(
            spec,
            [
                {
                    "query": "deterministic evidence",
                    "facet": "objective",
                    "expected_organizations": [],
                }
            ],
            run_id=uuid4(),
            discovery_window=unbounded_discovery_window(),
            max_queries=1,
        )


def test_query_duplicate_targets_and_duplicate_normalized_queries_fail_closed() -> None:
    spec = _spec()
    duplicate_target = _proposal(spec, "deterministic evidence")
    question_id = str(spec.questions[0].question_id)
    duplicate_target["target_question_ids"] = [question_id, question_id]
    with pytest.raises(ValueError, match="duplicate value"):
        validate_query_proposal_payload(
            {
                "schema_version": "search-query-proposal-v1",
                "queries": [duplicate_target],
            },
            spec,
            max_queries=2,
        )

    with pytest.raises(ValueError, match="duplicate normalized query"):
        validate_query_proposal_payload(
            {
                "schema_version": "search-query-proposal-v1",
                "queries": [
                    _proposal(spec, "deterministic   evidence"),
                    _proposal(spec, "Deterministic evidence"),
                ],
            },
            spec,
            max_queries=2,
        )


def test_unscoped_fallback_strips_parenthesized_site_syntax_from_spec_text() -> None:
    spec = conservative_research_spec(
        "deterministic evidence (site:epa.gov OR site:noaa.gov)",
        "general",
    )
    plan = materialize_query_plan(
        spec,
        [_proposal(spec, "authority site:epa.gov")],
        run_id=uuid4(),
        discovery_window=unbounded_discovery_window(),
        max_queries=2,
    )

    fallback = plan["queries"][1]
    assert fallback["domain_restrictions"] == []
    assert "site:" not in fallback["query"].casefold()
    assert fallback["query"] == "deterministic evidence"


def test_query_targets_must_exist_in_persisted_research_spec() -> None:
    spec = _spec()
    proposal = _proposal(spec, "deterministic evidence")
    proposal["target_question_ids"] = [str(uuid4())]

    with pytest.raises(ValueError, match="unknown persisted targets"):
        materialize_query_plan(
            spec,
            [proposal],
            run_id=uuid4(),
            discovery_window=unbounded_discovery_window(),
            max_queries=1,
        )


def test_query_materialization_is_repeatable_for_same_run_and_semantics() -> None:
    spec = _spec()
    run_id = uuid4()
    proposals = [_proposal(spec, "deterministic evidence site:epa.gov")]

    first = materialize_query_plan(
        spec,
        deepcopy(proposals),
        run_id=run_id,
        discovery_window=unbounded_discovery_window(),
        max_queries=2,
    )
    second = materialize_query_plan(
        spec,
        deepcopy(proposals),
        run_id=run_id,
        discovery_window=unbounded_discovery_window(),
        max_queries=2,
    )

    assert first == second
    assert [item["priority"] for item in first["queries"]] == [1, 2]


def _assessment(status: str) -> dict[str, object]:
    return {
        "status": status,
        "basis": "publication_window",
        "reason": "fixture",
        "published_at": None,
        "updated_at": None,
        "publication_status": "unknown",
        "update_status": "unknown",
    }


def _candidate_uuid(candidate_id: str) -> UUID:
    return uuid5(NAMESPACE_URL, f"issue311-candidate:{candidate_id}")


def _candidate_id(candidate_id: str) -> str:
    return str(_candidate_uuid(candidate_id))


def _candidate(
    candidate_id: str,
    *,
    url: str,
    rank: int | None = None,
    status: str = "eligible",
) -> CandidateOccurrenceRecord:
    return CandidateOccurrenceRecord(
        occurrence_id=uuid4(),
        candidate_id=_candidate_uuid(candidate_id),
        run_id=uuid4(),
        search_response_id=uuid4(),
        plan_id=None,
        plan_query_id=None,
        rank=rank if rank is not None else 2_147_483_647,
        query_text="fixture",
        canonical_url=url,
        original_url=url,
        source_url=None,
        final_url=None,
        title=None,
        snippet=None,
        raw_item={},
        temporal_assessment=_assessment(status),
    )


def _label(candidate_id: str, *, relevance: str = "high") -> dict[str, object]:
    return {
        "candidate_id": _candidate_id(candidate_id),
        "relevance": relevance,
        "source_suitability": "primary",
        "target_question_ids": [],
        "evidence_role": "direct",
        "rationale": "semantic label only",
    }


@pytest.mark.parametrize(
    "forbidden,value",
    [
        ("freshness", "current"),
        ("temporal_eligibility", "eligible"),
        ("scrape", True),
        ("priority", 100),
        ("numeric_priority", 100),
        ("independence", "independent"),
    ],
)
def test_candidate_semantic_schema_rejects_operational_policy_fields(
    forbidden: str, value: object
) -> None:
    spec = _spec()
    candidates = [_candidate("cand-a", url="https://example.org/a", rank=1)]
    label = _label("cand-a")
    label[forbidden] = value
    payload = {
        "schema_version": "candidate-semantic-labels-v1",
        "labels": [label],
    }

    assert any(
        f"unexpected field {forbidden}" in error
        for error in validate_structured_payload(payload, CANDIDATE_LABEL_SCHEMA)
    )
    with pytest.raises(ValueError, match="non-semantic fields"):
        validate_candidate_label_payload(payload, candidates, spec)


def test_unknown_candidate_label_fails_closed() -> None:
    spec = _spec()
    candidates = [_candidate("cand-a", url="https://example.org/a", rank=1)]
    payload = {
        "schema_version": "candidate-semantic-labels-v1",
        "labels": [_label("cand-unknown")],
    }
    with pytest.raises(ValueError, match="unknown candidate"):
        validate_candidate_label_payload(payload, candidates, spec)


def test_absent_provider_rank_never_makes_input_order_authoritative() -> None:
    candidates = [
        _candidate("cand-b", url="https://b.example/article"),
        _candidate("cand-a", url="https://a.example/article"),
    ]
    labels = [_label("cand-a"), _label("cand-b")]

    first = select_candidates(candidates, labels, max_selected=2)
    second = select_candidates(list(reversed(candidates)), labels, max_selected=2)

    assert first.to_dict() == second.to_dict()
    assert [str(item.candidate_id) for item in first.selected_candidates] == [
        _candidate_id("cand-a"),
        _candidate_id("cand-b"),
    ]


def test_temporal_ineligibility_cannot_be_overridden_by_semantic_labels() -> None:
    candidates = [
        _candidate(
            "cand-ineligible",
            url="https://best.example/a",
            rank=1,
            status="ineligible",
        ),
        _candidate(
            "cand-unknown",
            url="https://other.example/b",
            rank=2,
            status="unknown",
        ),
    ]
    labels = [_label("cand-ineligible"), _label("cand-unknown")]

    selected = select_candidates(candidates, labels, max_selected=2)

    assert [str(item.candidate_id) for item in selected.selected_candidates] == [
        _candidate_id("cand-unknown")
    ]
    ineligible = next(
        item
        for item in selected.decisions
        if item.candidate_id == _candidate_id("cand-ineligible")
    )
    assert ineligible.selected is False
    assert "temporal admission" in ineligible.reason


def test_identical_persisted_inputs_and_labels_select_identically_when_shuffled() -> (
    None
):
    candidates = [
        _candidate("cand-a", url="https://same.example/a", rank=1),
        _candidate("cand-b", url="https://same.example/b", rank=2),
        _candidate("cand-c", url="https://different.example/c", rank=3),
    ]
    labels = [_label("cand-a"), _label("cand-b"), _label("cand-c")]

    first = select_candidates(candidates, labels, max_selected=2)
    second = select_candidates(
        list(reversed(candidates)),
        list(reversed(labels)),
        max_selected=2,
    )

    assert first.to_dict() == second.to_dict()
    assert [str(item.candidate_id) for item in first.selected_candidates] == [
        _candidate_id("cand-a"),
        _candidate_id("cand-c"),
    ]


def test_semantic_unrelated_label_is_a_bounded_exclusion_not_numeric_priority() -> None:
    candidates = [
        _candidate("cand-a", url="https://a.example/a", rank=1),
        _candidate("cand-b", url="https://b.example/b", rank=2),
    ]
    selection = select_candidates(
        candidates,
        [_label("cand-a", relevance="unrelated"), _label("cand-b")],
        max_selected=2,
    )

    assert [str(item.candidate_id) for item in selection.selected_candidates] == [
        _candidate_id("cand-b")
    ]


def test_query_policy_rejects_unsupported_search_operator() -> None:
    with pytest.raises(ValueError, match="unsupported search operator"):
        parse_query_structure("deterministic evidence filetype:pdf")


def test_canonical_duplicate_cannot_consume_second_selection_slot() -> None:
    candidates = [
        _candidate("cand-a", url="https://same.example/article", rank=1),
        _candidate("cand-b", url="https://same.example/article", rank=2),
        _candidate("cand-c", url="https://other.example/article", rank=3),
    ]
    labels = [_label("cand-a"), _label("cand-b"), _label("cand-c")]

    selected = select_candidates(candidates, labels, max_selected=2)

    assert [str(item.candidate_id) for item in selected.selected_candidates] == [
        _candidate_id("cand-a"),
        _candidate_id("cand-c"),
    ]
    duplicate = next(
        item
        for item in selected.decisions
        if item.candidate_id == _candidate_id("cand-b")
    )
    assert duplicate.selected is False
    assert "canonical duplicate" in duplicate.reason


def test_open_question_gap_changes_only_deterministic_score() -> None:
    spec = _spec()
    question_id = str(spec.questions[0].question_id)
    candidates = [
        _candidate("cand-targeted", url="https://a.example/article", rank=2),
        _candidate("cand-untargeted", url="https://b.example/article", rank=1),
    ]
    targeted = _label("cand-targeted")
    targeted["target_question_ids"] = [question_id]
    labels = [targeted, _label("cand-untargeted")]

    with_gap = select_candidates(
        candidates,
        labels,
        max_selected=1,
        coverage_gap_question_ids=[question_id],
    )
    without_gap = select_candidates(candidates, labels, max_selected=1)

    with_scores = {
        item.candidate_id: item.deterministic_score for item in with_gap.decisions
    }
    without_scores = {
        item.candidate_id: item.deterministic_score for item in without_gap.decisions
    }
    assert with_scores[_candidate_id("cand-targeted")] == (
        without_scores[_candidate_id("cand-targeted")] + 2
    )
    assert (
        with_scores[_candidate_id("cand-untargeted")]
        == without_scores[_candidate_id("cand-untargeted")]
    )


ROOT = Path(__file__).resolve().parents[2]


RESEARCH_WORKFLOW = ROOT / "scripts" / "research_workflow.py"


def _proposal_review(
    spec, query: str, *, facet: str = "authority"
) -> dict[str, object]:
    return {
        "query": query,
        "facet": facet,
        "target_question_ids": [str(spec.questions[0].question_id)],
        "target_claim_ids": [],
        "intended_source_class": "primary",
        "expected_organizations": [],
        "expected_contribution": "direct evidence",
    }


def _load_script(name: str, path: Path):
    loader = SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_query_priority_and_order_are_invariant_to_proposal_permutation() -> None:
    spec = conservative_research_spec("permutation-stable query policy", "general")
    run_id = uuid4()
    proposals = [
        _proposal_review(spec, "zeta evidence", facet="secondary"),
        _proposal_review(spec, "alpha evidence", facet="primary"),
    ]

    first = materialize_query_plan(
        spec,
        deepcopy(proposals),
        run_id=run_id,
        discovery_window=unbounded_discovery_window(),
        max_queries=2,
    )
    second = materialize_query_plan(
        spec,
        list(reversed(deepcopy(proposals))),
        run_id=run_id,
        discovery_window=unbounded_discovery_window(),
        max_queries=2,
    )

    assert first == second
    assert [item["query"] for item in first["queries"]] == [
        "alpha evidence",
        "zeta evidence",
    ]
    assert [item["priority"] for item in first["queries"]] == [1, 2]


def test_materializer_fails_closed_before_query_cap_can_hide_model_order() -> None:
    spec = conservative_research_spec("bounded query policy", "general")

    with pytest.raises(ValueError, match="contains 2 queries; cap is 1"):
        materialize_query_plan(
            spec,
            [
                _proposal_review(spec, "alpha evidence"),
                _proposal_review(spec, "zeta evidence"),
            ],
            run_id=uuid4(),
            discovery_window=unbounded_discovery_window(),
            max_queries=1,
        )


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("query", 42, "query must be a string"),
        ("facet", 42, "facet must be a string"),
        ("intended_source_class", 42, "intended_source_class must be a string"),
        ("expected_contribution", 42, "expected_contribution must be a string"),
        (
            "expected_organizations",
            [42],
            "expected_organizations values must be strings",
        ),
        ("target_question_ids", [42], "target_question_ids values must be strings"),
    ],
)
def test_manual_validator_does_not_coerce_nonsemantic_types(
    field: str,
    value: object,
    message: str,
) -> None:
    spec = conservative_research_spec("strict query validation", "general")
    proposal = _proposal_review(spec, "strict query validation")
    proposal[field] = value

    with pytest.raises(ValueError, match=message):
        validate_query_proposal_payload(
            {
                "schema_version": "search-query-proposal-v1",
                "queries": [proposal],
            },
            spec,
            max_queries=2,
        )


def test_explicit_research_spec_cannot_silently_disagree_with_topic(
    tmp_path: Path,
) -> None:
    from firecrawl_skill.research_store.research_controller_cli import build_parser

    with pytest.raises(SystemExit):
        build_parser().parse_args(
            ["run", "--research-spec", "manual.json", "different topic"]
        )


def test_legacy_triage_batch_bound_is_invariant_to_candidate_input_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = _load_script("issue311_review_workflow", RESEARCH_WORKFLOW)

    def fake_structured(*args, **kwargs):
        del kwargs
        cards = json.loads(args[3].split("Candidate cards:\n", 1)[1])
        return SimpleNamespace(
            value={
                "schema_version": "candidate-semantic-labels-v1",
                "labels": [
                    {
                        "candidate_id": card["candidate_id"],
                        "relevance": "high",
                        "source_suitability": "primary",
                        "target_question_ids": [],
                        "evidence_role": "direct",
                        "rationale": "semantic-only regression label",
                    }
                    for card in cards
                ],
            },
            provenance={},
            attempts=1,
            error=None,
            semantic_call_id=None,
        )

    monkeypatch.setattr(workflow, "_structured", fake_structured)
    base = [
        {"url": "https://c.example/c", "rank": 3, "title": "C"},
        {"url": "https://a.example/a", "rank": 1, "title": "A"},
        {"url": "https://b.example/b", "rank": 2, "title": "B"},
    ]

    first, _ = workflow.triage_candidates(
        "stable triage",
        workflow.conservative_brief("stable triage"),
        deepcopy(base),
        max_candidates_per_batch=2,
        max_batches=1,
    )
    second, _ = workflow.triage_candidates(
        "stable triage",
        workflow.conservative_brief("stable triage"),
        list(reversed(deepcopy(base))),
        max_candidates_per_batch=2,
        max_batches=1,
    )

    assert [item["url"] for item in first] == [item["url"] for item in second]
    assert {item["url"] for item in first} == {
        "https://a.example/a",
        "https://b.example/b",
    }


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "fsearch_smart"


def _load_script_preview_surface() -> Any:
    loader = SourceFileLoader("issue311_fsearch_smart", str(SCRIPT))
    spec = importlib.util.spec_from_loader("issue311_fsearch_smart", loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_limited_preview_uses_explicit_spec_semantics_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = _load_script_preview_surface()
    observed: dict[str, Any] = {}

    def fake_execv(path: str, argv: list[str]) -> None:
        observed["path"] = path
        observed["argv"] = list(argv)
        raise RuntimeError("exec intercepted")

    monkeypatch.setattr(script.os, "execv", fake_execv)
    with pytest.raises(RuntimeError, match="exec intercepted"):
        script.main(["--retained-only", "bounded objective"])
    target = Path(observed["path"])
    assert target.name == "fresearch"
    assert observed["argv"] == [
        str(target),
        "run",
        "--retained-only",
        "bounded objective",
    ]


def test_cli_dry_run_raw_objective_is_explicitly_non_predictive(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from firecrawl_skill.research_store.research_controller_cli import build_parser

    parser = build_parser()
    for argv in (
        ["run", "--dry-run", "objective"],
        ["run", "--spec-skeleton", "objective"],
        ["run", "--research-run-id", "fr_" + "a" * 32, "objective"],
    ):
        with pytest.raises(SystemExit):
            parser.parse_args(argv)


def _semantic_service() -> SemanticCallService:
    return cast(
        SemanticCallService,
        SimpleNamespace(host_artifact_supplier=None),
    )


def test_semantic_query_prompt_contract_matches_hostname_validator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = _spec()
    payload: dict[str, Any] = {
        "schema_version": "search-query-proposal-v1",
        "queries": [_proposal(spec, "evidence site:dialpad.com -site:example.com")],
    }
    captured: dict[str, str] = {}

    def fake_call_local_structured(**kwargs: Any) -> SimpleNamespace:
        captured["system_prompt"] = kwargs["system_prompt"]
        kwargs["post_validate"](payload)
        return SimpleNamespace(
            value=payload,
            error=None,
            provenance={},
            semantic_call_id=None,
            artifact_ids=(),
        )

    monkeypatch.setattr(
        query_policy_module,
        "call_local_structured",
        fake_call_local_structured,
    )

    queries, provenance = semantic_query_proposals(
        topic=spec.objective,
        max_queries=1,
        semantic_service=_semantic_service(),
        semantic_context={},
        spec=spec,
    )

    prompt = captured["system_prompt"]
    assert "bare domain/hostname only" in prompt
    assert "path, query, and fragment components are prohibited" in prompt
    assert "Valid examples: site:github.com and -site:example.com." in prompt
    assert "Invalid example: site:github.com/org/repo." in prompt
    assert queries == payload["queries"]
    assert provenance["status"] == "succeeded"

    positive = parse_query_structure("evidence site:github.com")
    negative = parse_query_structure("evidence -site:example.com")
    assert positive["domain_restrictions"] == ["github.com"]
    assert negative["negative_terms"] == ["site:example.com"]


def test_query_planning_bypasses_agent_led_host_supplier_for_local_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = _spec()
    payload: dict[str, Any] = {
        "schema_version": "search-query-proposal-v1",
        "queries": [_proposal(spec, "local planner evidence")],
    }
    host_calls: list[dict[str, Any]] = []
    gateway_calls: list[dict[str, Any]] = []
    persisted_calls: list[dict[str, Any]] = []

    class _HostSupplier:
        def supply(self, **kwargs: Any) -> None:
            host_calls.append(kwargs)
            raise AssertionError("query planning must not delegate to host authority")

    class _SemanticCalls:
        def record_semantic_call(self, *args: Any, **kwargs: Any):
            persisted_calls.append({"args": args, "kwargs": kwargs})
            return uuid4()

    class _AgentLedUow:
        runs = SimpleNamespace(
            get_run_status=lambda *, run_id: {
                "execution_mode": "agent_led",
                "lifecycle_revision": 1,
            }
        )
        semantic_calls = _SemanticCalls()

        def __enter__(self):
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

    service = SemanticCallService(
        lambda: _AgentLedUow(),
        host_artifact_supplier=_HostSupplier(),
    )

    def fake_gateway_call(**kwargs: Any) -> SimpleNamespace:
        gateway_calls.append(kwargs)
        call_id = kwargs["semantic_persistence"].start_model_call(
            kwargs["semantic_context"],
            provider=kwargs["provider"],
            requested_model="chat",
            model_revision="",
            endpoint_alias="local",
            prompt_version=kwargs["prompt_version"],
            prompt_hash="test-prompt-hash",
            schema=kwargs["schema"],
            input_token_estimate=1,
            system_prompt_hash=hashlib.sha256(
                kwargs["system_prompt"].encode("utf-8")
            ).hexdigest(),
        )
        kwargs["post_validate"](payload)
        return SimpleNamespace(
            value=payload,
            error=None,
            provenance={"provider": "local"},
            semantic_call_id=call_id,
            artifact_ids=(),
            attempts=(),
        )

    monkeypatch.setattr(
        authorized_semantic_module.model_gateway,
        "call_structured",
        fake_gateway_call,
    )

    queries, provenance = semantic_query_proposals(
        topic=spec.objective,
        max_queries=1,
        semantic_service=service,
        semantic_context={
            "run_id": str(uuid4()),
            "run_revision": 1,
            "stage": "planning",
            "schema_name": "search-query-proposal-v1",
            "schema_version": 1,
            "artifact_type": "search_query_proposal",
            "idempotency_key": "agent-led-local-planner-regression",
        },
        spec=spec,
    )

    assert queries == payload["queries"]
    assert provenance["status"] == "succeeded"
    assert gateway_calls
    assert gateway_calls[0]["provider"] == "local"
    assert gateway_calls[0]["semantic_context"]["semantic_stage_authority"] == (
        "local-query-planner-v1"
    )
    assert persisted_calls
    assert persisted_calls[0]["kwargs"]["expected_execution_mode"] == "agent_led"
    assert persisted_calls[0]["args"][5]["semantic_stage_authority"] == (
        "local-query-planner-v1"
    )
    assert host_calls == []


def test_agent_led_generic_model_persistence_cannot_forge_planner_context() -> None:
    class _SemanticCalls:
        def record_semantic_call(self, *_args: Any, **_kwargs: Any):
            raise AssertionError("forged generic call must not persist")

    class _AgentLedUow:
        runs = SimpleNamespace(
            get_run_status=lambda *, run_id: {
                "execution_mode": "agent_led",
                "lifecycle_revision": 1,
            }
        )
        semantic_calls = _SemanticCalls()

        def __enter__(self):
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

    service = SemanticCallService(lambda: _AgentLedUow())
    with pytest.raises(ExecutionModeError):
        service.start_model_call(
            {
                "run_id": str(uuid4()),
                "run_revision": 1,
                "stage": "planning",
                "schema_name": "search-query-proposal-v1",
                "schema_version": 1,
                "artifact_type": "search_query_proposal",
                "semantic_stage_authority": "local-query-planner-v1",
                "idempotency_key": "forged-planner-context",
            },
            provider="local",
            requested_model="chat",
            model_revision="",
            endpoint_alias="local",
            prompt_version="search-query-proposal-v1",
            prompt_hash="forged",
            schema=QUERY_PROPOSAL_SCHEMA,
            input_token_estimate=1,
        )


@pytest.mark.parametrize("forgery", ["schema", "ids", "prompt"])
def test_agent_led_planner_persistence_rejects_incomplete_capability_contract(
    forgery: str,
) -> None:
    class _SemanticCalls:
        def record_semantic_call(self, *_args: Any, **_kwargs: Any):
            raise AssertionError("forged planner capability must not persist")

    class _AgentLedUow:
        runs = SimpleNamespace(
            get_run_status=lambda *, run_id: {
                "execution_mode": "agent_led",
                "lifecycle_revision": 1,
            }
        )
        semantic_calls = _SemanticCalls()

        def __enter__(self):
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

    service = SemanticCallService(lambda: _AgentLedUow())
    schema = deepcopy(QUERY_PROPOSAL_SCHEMA)
    system_prompt_hash = hashlib.sha256(
        QUERY_PLANNER_SYSTEM_PROMPT.encode("utf-8")
    ).hexdigest()
    if forgery == "schema":
        schema["properties"]["queries"].pop("items")
    elif forgery == "ids":
        fields = schema["properties"]["queries"]["items"]["properties"]
        fields["target_claim_ids"]["maxItems"] = 99
    else:
        system_prompt_hash = "0" * 64

    with pytest.raises(ExecutionModeError, match="planner persistence contract"):
        service.start_local_query_planner_call(
            {
                "run_id": str(uuid4()),
                "run_revision": 1,
                "stage": "planning",
                "schema_name": "search-query-proposal-v1",
                "schema_version": 1,
                "artifact_type": "search_query_proposal",
                "semantic_stage_authority": "local-query-planner-v1",
                "idempotency_key": f"forged-planner-{forgery}",
            },
            provider="local",
            requested_model="chat",
            model_revision="",
            endpoint_alias="local",
            prompt_version="search-query-proposal-v1",
            prompt_hash="dynamic-input-hash",
            schema=schema,
            input_token_estimate=1,
            system_prompt_hash=system_prompt_hash,
        )


def test_local_query_planner_rejects_nonlocal_provider_before_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Uow:
        runs = SimpleNamespace(
            get_run_status=lambda *, run_id: {
                "execution_mode": "agent_led",
                "lifecycle_revision": 1,
            }
        )

        def __enter__(self):
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

    service = SemanticCallService(lambda: _Uow())
    monkeypatch.setattr(
        authorized_semantic_module.model_gateway,
        "call_structured",
        lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("nonlocal planner call reached the gateway")
        ),
    )

    with pytest.raises(ExecutionModeError, match="provider='local'"):
        authorized_semantic_module.call_local_structured(
            semantic_service=service,
            semantic_context={
                "run_id": str(uuid4()),
                "run_revision": 1,
                "stage": "planning",
                "schema_name": "search-query-proposal-v1",
                "schema_version": 1,
                "artifact_type": "search_query_proposal",
                "idempotency_key": "nonlocal-planner-provider",
            },
            deterministic_fixture={
                "schema_version": "search-query-proposal-v1",
                "queries": [],
            },
            actor_identifier="test",
            provider="openai",
            model="gpt-test",
            schema=QUERY_PROPOSAL_SCHEMA,
            system_prompt="test",
            user_prompt="test",
            prompt_version="search-query-proposal-v1",
        )


@pytest.mark.parametrize(
    "operand",
    [
        "site:github.com/",
        "site:https://github.com",
        "site:github.com:443",
        "site:user@github.com",
        "site:github.com/org/repo",
        "site:github.com?tab=readme",
        "site:github.com#readme",
    ],
)
def test_non_bare_site_operands_fail_closed(operand: str) -> None:
    with pytest.raises(ValueError, match="bare domain/hostname"):
        parse_query_structure(f"evidence {operand}")


def test_planner_canonicalizes_path_bearing_site_operand_before_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = _spec()
    payload: dict[str, Any] = {
        "schema_version": "search-query-proposal-v1",
        "queries": [_proposal(spec, "evidence site:dialpad.com/download")],
    }

    def fake_call_local_structured(**kwargs: Any) -> SimpleNamespace:
        kwargs["post_validate"](payload)
        return SimpleNamespace(
            value=payload,
            error=None,
            provenance={},
            semantic_call_id=None,
            artifact_ids=(),
        )

    monkeypatch.setattr(
        query_policy_module,
        "call_local_structured",
        fake_call_local_structured,
    )

    queries, provenance = semantic_query_proposals(
        topic=spec.objective,
        max_queries=1,
        semantic_service=_semantic_service(),
        semantic_context={},
        spec=spec,
    )

    assert queries[0]["query"] == "evidence site:dialpad.com"
    assert provenance["status"] == "succeeded"
    assert parse_query_structure(queries[0]["query"])["domain_restrictions"] == [
        "dialpad.com"
    ]


def _planner_reply(monkeypatch: pytest.MonkeyPatch, **result: Any) -> dict[str, Any]:
    call: dict[str, Any] = {}

    def fake_call_local_structured(**kwargs: Any) -> SimpleNamespace:
        call.update(kwargs)
        return SimpleNamespace(
            value=None,
            provenance={},
            semantic_call_id=None,
            artifact_ids=(),
            **result,
        )

    monkeypatch.setattr(
        query_policy_module, "call_local_structured", fake_call_local_structured
    )
    return call


def _spec_asking(*texts: str):
    spec = _spec()
    return replace(
        spec,
        questions=tuple(
            replace(spec.questions[0], question_id=uuid4(), text=text) for text in texts
        ),
    )


def test_initial_planner_drops_bare_code_host_site_sweeps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = _spec_asking("Who was the CEO of GitHub as of January 2020?")
    payload: dict[str, Any] = {
        "schema_version": "search-query-proposal-v1",
        "queries": [
            _proposal(spec, "site:github.com blog CEO announcement 2020"),
            _proposal(spec, "GitHub CEO January 2020 official announcement"),
        ],
    }

    def fake_call_local_structured(**kwargs: Any) -> SimpleNamespace:
        kwargs["post_validate"](payload)
        return SimpleNamespace(
            value=payload,
            error=None,
            provenance={},
            semantic_call_id=None,
            artifact_ids=(),
        )

    monkeypatch.setattr(
        query_policy_module, "call_local_structured", fake_call_local_structured
    )

    queries, provenance = semantic_query_proposals(
        topic=spec.objective,
        max_queries=2,
        semantic_service=_semantic_service(),
        semantic_context={},
        spec=spec,
    )

    assert [item["query"] for item in queries] == [
        "GitHub CEO January 2020 official announcement"
    ]
    assert provenance["status"] == "succeeded"


def test_initial_plan_falls_back_to_questions_as_written_when_every_query_is_a_code_host_sweep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = _spec_asking("Who was the CEO of GitHub as of January 2020?")
    payload: dict[str, Any] = {
        "schema_version": "search-query-proposal-v1",
        "queries": [_proposal(spec, "site:github.com CEO announcement 2020")],
    }

    def fake_call_local_structured(**kwargs: Any) -> SimpleNamespace:
        kwargs["post_validate"](payload)
        return SimpleNamespace(
            value=payload,
            error=None,
            provenance={},
            semantic_call_id=None,
            artifact_ids=(),
        )

    monkeypatch.setattr(
        query_policy_module, "call_local_structured", fake_call_local_structured
    )

    queries, provenance = semantic_query_proposals(
        topic=spec.objective,
        max_queries=2,
        semantic_service=_semantic_service(),
        semantic_context={},
        spec=spec,
    )

    assert provenance["status"] == "questions_as_written"
    assert [item["query"] for item in queries] == [
        "Who was the CEO of GitHub as of January 2020?"
    ]


def test_unusable_plans_are_replaced_by_the_questions_as_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    long_question = "which ports " + "and which protocols " * 60
    spec = _spec_asking("Which port? site:example.com", "which PORT?", long_question)
    _planner_reply(monkeypatch, error="unusable", attempts=[{"http_status": 200}])

    queries, provenance = plan_queries(
        spec.objective,
        3,
        _semantic_service(),
        {"research_spec": serialize_model(spec)},
    )

    assert provenance["status"] == "questions_as_written"
    # The same words are searched once, and the plan's own rules still hold.
    assert [item["target_question_ids"] for item in queries] == [
        [str(spec.questions[0].question_id)],
        [str(spec.questions[2].question_id)],
    ]
    validate_query_proposal_payload(
        {"schema_version": "search-query-proposal-v1", "queries": queries},
        spec,
        max_queries=3,
    )


def test_no_searches_are_planned_when_the_model_cannot_be_reached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = _spec()
    _planner_reply(
        monkeypatch, error="refused", attempts=[{"http_status": 200}, {"error": "x"}]
    )
    with pytest.raises(ValueError, match="produced no authorized queries: refused"):
        plan_queries(
            spec.objective,
            1,
            _semantic_service(),
            {"research_spec": serialize_model(spec)},
        )


def test_the_planner_may_only_return_ids_of_open_questions_and_claims(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = _spec_asking("first", "second")
    call = _planner_reply(monkeypatch, error="unusable", attempts=[])
    semantic_query_proposals(
        topic=spec.objective,
        max_queries=1,
        semantic_service=_semantic_service(),
        semantic_context={},
        spec=spec,
    )

    def errors(**targets: list[str]) -> list[str]:
        payload = {
            "schema_version": "search-query-proposal-v1",
            "queries": [{**_proposal(spec, "evidence"), **targets}],
        }
        return validate_structured_payload(payload, call["schema"])

    criterion = str(spec.completion_criteria[0].criterion_id)
    assert not errors(target_question_ids=[str(spec.questions[1].question_id)])
    assert errors(target_question_ids=[criterion])
    assert errors(target_claim_ids=[criterion])


def test_offline_harness_captures_zero_scoped_vs_nonzero_unscoped_yield() -> None:
    payload = compare_planner_yield(
        scoped_query="example event site:example.test",
        unscoped_query="example event",
        scoped_candidate_count=0,
        unscoped_candidate_count=7,
        planner_provenance={"planner": "fixture", "revision": 2},
    )
    assert payload["comparison"]["observation"] == "scoped_zero_unscoped_nonzero"
    assert payload["scoped"]["query_shape"]["site_scoped"] is True
    assert payload["unscoped"]["query_shape"]["site_scoped"] is False
    assert payload["planner_provenance"]["revision"] == 2
    assert payload["production_planner_change_authorized"] is False


def test_harness_rejects_invalid_scope_pair() -> None:
    with pytest.raises(ValueError, match="scoped_query"):
        compare_planner_yield(
            scoped_query="example event",
            unscoped_query="example event",
            scoped_candidate_count=0,
            unscoped_candidate_count=0,
            planner_provenance={},
        )


def test_harness_contains_no_provider_specific_domain_policy() -> None:
    import inspect

    from firecrawl_skill.research_store import planner_yield_diagnostic

    source = inspect.getsource(planner_yield_diagnostic).casefold()
    assert "reuters" not in source
    assert "associated press" not in source
    assert "apnews" not in source
