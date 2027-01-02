"""Planned searches share the page limit, and follow-ups keep room to work."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import pytest

from firecrawl_skill.research_domain import serialize_model
from firecrawl_skill.research_store import orchestrator as orchestrator_module
from firecrawl_skill.research_store import smart_search_application
from firecrawl_skill.research_store.acquisition.candidate_ranking import (
    CandidateBudget,
)
from firecrawl_skill.research_store.read_models import CandidateOccurrenceRecord
from firecrawl_skill.research_store.orchestrator import CoverageReviewStage
from firecrawl_skill.research_store.planned_acquisition import (
    DeterministicPlannedAcquisitionStage,
    DeterministicPlannedTemporalAcquisitionService,
)
from firecrawl_skill.research_store.run_budget_authority import (
    bind_planned_acquisition_budget_authority,
)
from firecrawl_skill.research_store.budget_policy import (
    DEFAULT_POLICY,
    conservative_research_spec,
)
from firecrawl_skill.research_store.stages import ContextKeys, StageOutcome


class _Uow:
    def __init__(self, service: _RunService) -> None:
        self.search_responses = SimpleNamespace(
            queries_before_this_round=lambda _run: list(service.executed),
            failed_searches=lambda _run: [],
        )
        attempts = [
            {"candidate_id": page, "exit_status": "succeeded"} for page in service.read
        ]
        self.extraction_attempts = SimpleNamespace(
            count_for_run=lambda _run: len(attempts),
            list_attempts_for_run=lambda _run, limit, offset: attempts,
        )
        self.snapshots = SimpleNamespace(resume_assets_for_run=lambda _run: [])

    def __enter__(self) -> _Uow:
        return self

    def __exit__(self, *_: object) -> None:
        return None


class _RunService:
    def __init__(self) -> None:
        self.executed: list[str] = []
        self.read: list[UUID] = []

    def uow_factory(self) -> _Uow:
        return _Uow(self)

    def transition(self, *_: Any, **__: Any) -> None:
        return None


class _Search(DeterministicPlannedTemporalAcquisitionService):
    """Return each query's canned URLs, cut to the limit the stage asked for."""

    def __init__(self, urls: dict[str, list[str]]) -> None:
        self.urls = urls
        self.calls: list[str] = []

    def execute_search(self, run_id: UUID, query_text: str, **kwargs: Any) -> Any:
        self.calls.append(query_text)
        response_id = uuid4()
        found = [
            CandidateOccurrenceRecord(
                occurrence_id=uuid4(),
                candidate_id=uuid5(NAMESPACE_URL, url),
                run_id=run_id,
                search_response_id=response_id,
                plan_id=None,
                plan_query_id=None,
                rank=rank,
                query_text=query_text,
                canonical_url=url,
                original_url=url,
                source_url=None,
                final_url=None,
                title=None,
                snippet=None,
                raw_item={},
            )
            for rank, url in enumerate(self.urls[query_text], 1)
        ][: kwargs["selection_limit"]]
        return SimpleNamespace(
            status="succeeded",
            search_response_id=response_id,
            candidate_count=len(found),
            candidates=found,
            search_response={},
        )


class _Policy:
    def __init__(self) -> None:
        self.rankings: list[dict[str, Any]] = []
        self.selected: list[UUID] = []

    def settled_selection(self, *_: Any) -> None:
        return None

    def evaluate_pre_extraction(
        self, _run: UUID, _inv: Any, rankings: Any, selected: Any, *_: Any, **__: Any
    ) -> Any:
        self.rankings = rankings
        self.selected = list(selected)
        return SimpleNamespace(
            check_id=uuid4(),
            content_sha256="f" * 64,
            accepted=True,
            result=SimpleNamespace(violations=()),
        )


def _pages(name: str, count: int = 20) -> list[str]:
    return [f"https://{name}{index}.test/evidence/page" for index in range(count)]


class _Run:
    """One run whose stage can be executed for several rounds."""

    def __init__(
        self, urls: dict[str, list[str]], planned: list[str], **caps: int
    ) -> None:
        spec = conservative_research_spec("search sharing", "general")
        self.questions = [str(uuid4()) for _ in planned]
        self.items = [str(uuid4()) for _ in planned]
        snapshot = DEFAULT_POLICY.evaluate(
            spec, spec_revision=1, run_revision=0
        ).to_dict()
        snapshot["effective_caps"].update(
            {
                "max_search_branches": 3,
                "results_per_branch": 25,
                "max_extraction_attempts": 18,
                "max_successful_extractions": 12,
                **caps,
            }
        )
        self.context: dict[str, Any] = {
            "spec": {"exact_source_requirements": []},
            "search_plan_id": str(uuid4()),
            "authoritative_budget": bind_planned_acquisition_budget_authority(
                snapshot, CandidateBudget()
            ),
            "search_plan": {
                "queries": [
                    {
                        "query_id": str(uuid4()),
                        "query": text,
                        "priority": index,
                        "target_question_ids": [self.questions[index]],
                    }
                    for index, text in enumerate(planned)
                ]
            },
            "coverage_items": [
                {"coverage_item_id": item, "item_type": "question", "subject_id": q}
                for item, q in zip(self.items, self.questions, strict=True)
            ],
        }
        self.service = _RunService()
        self.urls = {
            uuid5(NAMESPACE_URL, url): url for found in urls.values() for url in found
        }
        self.search = _Search(urls)
        self.policy = _Policy()
        self.stage = DeterministicPlannedAcquisitionStage(
            self.service,
            self.search,
            SimpleNamespace(),
            object(),
            SimpleNamespace(),
            candidate_policy_service=self.policy,
        )

    def round(self) -> list[str]:
        self.policy.selected = []
        result = self.stage.execute(
            uuid4(),
            run_revision=3,
            coverage_revision=None,
            run_state="acquiring",
            context=self.context,
        )
        assert result.outcome is StageOutcome.CONTINUE
        return [self.urls[page] for page in self.policy.selected]

    def finish_reading(self) -> None:
        self.service.executed = list(self.search.calls)
        self.service.read += self.policy.selected

    def follow_up(self, *queries: str) -> None:
        self.context["authorized_queries"] = [
            {"proposed_queries": [{"query": text} for text in queries]}
        ]


def test_every_planned_search_runs_and_gets_a_share_of_the_pages() -> None:
    run = _Run(
        {"port": _pages("a"), "databases": _pages("b"), "policy": _pages("c")},
        ["port", "databases", "policy"],
    )

    urls = run.round()

    assert run.search.calls == ["port", "databases", "policy"]
    assert len(urls) == 10
    shares = [sum(f"//{name}" in url for url in urls) for name in "abc"]
    assert sorted(shares) == [3, 3, 4]


def test_a_page_found_by_two_searches_is_read_once_for_both_questions() -> None:
    shared = "https://shared.test/evidence/page"
    run = _Run(
        {"port": [shared], "databases": [shared, *_pages("b", 2)]},
        ["port", "databases"],
    )

    urls = run.round()

    assert urls.count(shared) == 1
    assert len(urls) == 3
    row = next(
        row
        for row in run.policy.rankings
        if row["candidate_id"] == str(uuid5(NAMESPACE_URL, shared))
    )
    assert set(row["coverage_item_ids"]) == set(run.items)


def test_a_follow_up_can_still_search_after_the_planned_pages_were_read() -> None:
    first = _pages("a")
    run = _Run(
        {"port": first, "databases": _pages("b"), "missing": [*first, *_pages("m")]},
        ["port", "databases"],
    )
    read = run.round()
    assert len(read) == 7
    run.finish_reading()
    run.follow_up("missing")

    urls = run.round()

    assert run.search.calls[-1] == "missing"
    assert len(urls) == 3
    assert not set(urls) & set(read)
    assert run.context["extraction_attempt_count"] == 10


def test_only_one_follow_up_runs_when_one_search_is_left() -> None:
    run = _Run(
        {name: _pages(name) for name in ("port", "databases", "first", "second")},
        ["port", "databases"],
    )
    run.round()
    run.finish_reading()
    run.follow_up("first", "second")

    run.round()

    assert run.search.calls == ["port", "databases", "first"]


def test_nothing_is_held_back_when_no_follow_up_search_is_left() -> None:
    run = _Run({"port": _pages("a")}, ["port"], max_search_branches=1)

    assert len(run.round()) == 10


def test_follow_ups_never_read_past_the_successful_page_limit() -> None:
    run = _Run(
        {"port": _pages("a"), "missing": _pages("m")},
        ["port"],
        max_extraction_attempts=8,
        max_successful_extractions=6,
    )
    read = run.round()
    run.finish_reading()
    run.follow_up("missing")

    more = run.round()

    assert more
    assert len(read) + len(more) <= 6


@pytest.mark.parametrize("page_cap", [4, 12])
def test_comparative_discovery_keeps_an_extraction_slot_for_the_official_wave(
    page_cap: int,
) -> None:
    run = _Run(
        {
            name: _pages(name)
            for name in ("port", "databases", "policy", "missing", "official")
        },
        ["port", "databases", "policy"],
        max_search_branches=5,
        max_extraction_attempts=page_cap,
        max_successful_extractions=page_cap,
    )
    spec = serialize_model(conservative_research_spec("compare defaults", "general"))
    spec["entities"] = ["Redis", "Valkey"]
    spec["questions"] = [
        {**spec["questions"][0], "question_id": qid, "text": topic}
        for qid, topic in zip(
            run.questions, ("port", "databases", "policy"), strict=True
        )
    ]
    run.context.update(spec=spec, _max_adaptive_cycles=3)
    initial = run.round()
    run.finish_reading()

    run.context[ContextKeys.WAVE_COUNT] = 1
    run.follow_up("missing")
    discovery = run.round()
    run.finish_reading()

    run.context[ContextKeys.WAVE_COUNT] = 2
    run.follow_up("missing", "official")
    official = run.round()

    assert initial and discovery
    assert run.search.calls == ["port", "databases", "policy", "missing", "official"]
    assert len(official) == 1
    assert official[0].startswith("https://official")


def test_searches_together_stay_within_the_candidate_limit() -> None:
    run = _Run(
        {name: _pages(name, 25) for name in "abc"},
        ["a", "b", "c"],
    )
    run.context["spec"]["exact_source_requirements"] = [
        {"requirement_id": str(uuid4()), "canonical_url": "https://never.test/found"}
    ]

    run.round()

    assert len(run.policy.rankings) <= 40


@pytest.mark.parametrize(("allowed", "planned"), [(1, 1), (2, 1), (3, 2), (5, 4)])
def test_the_plan_leaves_one_search_for_a_follow_up(allowed: int, planned: int) -> None:
    assert smart_search_application.planned_search_limit(allowed) == planned


PORT, DATABASES = str(uuid4()), str(uuid4())
LICENSE = str(uuid4())


def _follow_up(
    monkeypatch: pytest.MonkeyPatch,
    proposals: list[dict[str, Any]],
    executed: set[str],
    missing: tuple[str, ...] = (DATABASES,),
    *,
    later_wave_available: bool = False,
    missing_primary_hints: tuple[dict[str, Any], ...] = (),
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    spec = serialize_model(conservative_research_spec("Redis defaults", "general"))
    spec["questions"] = [
        {**spec["questions"][0], "question_id": PORT, "text": "Which port?"},
        {
            **spec["questions"][0],
            "question_id": DATABASES,
            "text": "How many databases?",
        },
    ]
    if later_wave_available:
        spec["entities"] = ["Redis", "Valkey"]
        spec["questions"].append(
            {**spec["questions"][0], "question_id": LICENSE, "text": "Which license?"}
        )
    seen: dict[str, Any] = {}

    def propose(**kwargs: Any) -> Any:
        seen.update(kwargs)
        return proposals, {"status": "succeeded"}

    monkeypatch.setattr(orchestrator_module, "semantic_query_proposals", propose)
    stage = CoverageReviewStage(
        SimpleNamespace(uow_factory=None), object(), object(), SimpleNamespace()
    )
    queries = stage._generate_adaptive_queries(
        run_id=uuid4(),
        run_revision=1,
        coverage_revision=1,
        spec=spec,
        unresolved_items=[
            SimpleNamespace(item_type="question", subject_id=subject)
            for subject in missing
        ],
        executed_queries=executed,
        max_search_branches=3,
        later_wave_available=later_wave_available,
        missing_primary_hints=missing_primary_hints,
    )
    return queries, seen


def _proposal(query: str, *targets: str) -> dict[str, Any]:
    return {
        "query": query,
        "facet": "f",
        "target_question_ids": list(targets),
        "target_claim_ids": [],
        "intended_source_class": "unspecified",
        "expected_organizations": [],
        "expected_contribution": "c",
    }


def test_the_follow_up_planner_sees_only_what_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queries, seen = _follow_up(
        monkeypatch,
        [_proposal("redis database count", DATABASES)],
        {"redis port"},
    )

    assert [str(q.question_id) for q in seen["spec"].questions] == [DATABASES]
    assert "How many databases?" in seen["topic"]
    assert "redis port" in seen["topic"]
    assert queries[0]["target_question_ids"] == [DATABASES]


def test_a_repeated_follow_up_is_replaced_by_the_missing_question(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queries, _ = _follow_up(
        monkeypatch, [_proposal("Redis  Defaults", DATABASES)], {"redis defaults"}
    )

    assert [q["query"] for q in queries] == ["How many databases?"]
    assert queries[0]["target_question_ids"] == [DATABASES]


@pytest.mark.parametrize(("executed", "asked"), [({"a"}, 2), ({"a", "b"}, 1)])
def test_follow_ups_are_limited_to_the_searches_left(
    monkeypatch: pytest.MonkeyPatch, executed: set[str], asked: int
) -> None:
    _, seen = _follow_up(
        monkeypatch,
        [_proposal("redis defaults", PORT, DATABASES)],
        executed,
        missing=(PORT, DATABASES),
    )

    assert seen["max_queries"] == asked


def test_exhausted_search_budget_does_not_call_the_adaptive_planner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queries, seen = _follow_up(
        monkeypatch, [_proposal("redis", DATABASES)], {"a", "b", "c"}
    )
    assert queries == []
    assert seen == {}


def test_question_fallback_stays_within_the_last_branch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queries, _ = _follow_up(
        monkeypatch,
        [_proposal("a", PORT, DATABASES)],
        {"a", "b"},
        missing=(PORT, DATABASES),
    )
    assert [query["query"] for query in queries] == ["Which port?"]


def test_a_generic_comparison_follow_up_leaves_one_search_for_the_next_wave(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queries, seen = _follow_up(
        monkeypatch,
        [_proposal("redis port", PORT)],
        {"redis defaults"},
        missing=(PORT, DATABASES),
        later_wave_available=True,
    )
    assert seen["max_queries"] == 1
    assert len(queries) == 1


def test_an_unrelated_official_hint_does_not_take_the_discovery_branch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queries, seen = _follow_up(
        monkeypatch,
        [_proposal("redis port", PORT), _proposal("redis database count", DATABASES)],
        {"redis defaults"},
        missing=(PORT, DATABASES),
        later_wave_available=True,
        missing_primary_hints=(
            {
                "question_id": LICENSE,
                "question": "Which license?",
                "sites": ["redis.io"],
            },
        ),
    )
    assert seen["max_queries"] == 1
    assert [q["query"] for q in queries] == ["redis port"]


def test_direct_exact_source_is_scheduled_before_any_web_search() -> None:
    from firecrawl_skill.research_store.read_models import CandidateRecord
    from firecrawl_skill.research_store.selected_pages import (
        DIRECT_EXACT_SOURCE_REASON,
        page_request,
        restore_selection,
    )
    from firecrawl_skill.research_store.provider_preflight import (
        CandidatePreflightChecker,
    )

    run = _Run({"a": _pages("a", 5)}, ["a"])
    req_id = str(uuid4())
    req_cov_id = str(uuid4())
    exact_url = "https://docs.example.test/exact-page"
    run.context["spec"]["exact_source_requirements"] = [
        {"requirement_id": req_id, "canonical_url": exact_url}
    ]
    run.context["coverage_items"].append(
        {
            "coverage_item_id": req_cov_id,
            "item_type": "exact_source_requirement",
            "subject_id": req_id,
        }
    )

    registered: dict[UUID, CandidateRecord] = {}

    class _DirectCandidates:
        def list_candidates(self, _run_id: UUID) -> list[CandidateRecord]:
            return list(registered.values())

        def register_direct_candidate(
            self,
            run_id: UUID,
            url: str,
            *,
            backend: str = "direct_scrape",
            title: str | None = None,
            snippet: str | None = None,
            backend_metadata: dict[str, Any] | None = None,
        ) -> CandidateRecord:
            cand = CandidateRecord(
                candidate_id=uuid4(),
                run_id=run_id,
                canonical_url=url,
                canonical_url_sha256="a" * 64,
                original_url=url,
                title=title,
                snippet=snippet,
                domain="docs.example.test",
                backend=backend,
                published_at=None,
                date_signals={},
                backend_metadata=dict(backend_metadata or {}),
                recurrence_count=1,
                duplicate_group_id=None,
                first_seen_at=None,
                last_seen_at=None,
                created_at=None,
                independence_assessment=None,
            )
            registered[cand.candidate_id] = cand
            run.urls[cand.candidate_id] = url
            return cand

    orig_uow_factory = run.service.uow_factory

    def _uow_with_candidates() -> Any:
        uow = orig_uow_factory()
        uow.candidates = _DirectCandidates()
        uow.commit = lambda: None
        return uow

    run.service.uow_factory = _uow_with_candidates
    run.service.get_candidate_record = lambda cid, run_id=None: registered[cid]

    selected = run.round()

    assert run.search.calls == []
    assert len(selected) == 1
    (cand_id,) = run.policy.selected
    assert registered[cand_id].canonical_url == exact_url
    row = run.policy.rankings[0]
    assert row["decision_reason"] == DIRECT_EXACT_SOURCE_REASON
    assert req_cov_id in row["coverage_item_ids"]
    assert run.items[0] in row["coverage_item_ids"]

    scope = {
        "ranked_candidates": run.policy.rankings,
        "selected_candidate_ids": [str(cand_id)],
    }
    restored = restore_selection(run.service, uuid4(), scope)
    assert len(restored.occurrences) == 1
    req = page_request(restored.occurrences[0], CandidatePreflightChecker())
    assert req["exact_source"] is True
    assert req["requested_url"] == exact_url
    assert req["metadata"]["candidate_id"] == str(cand_id)

    unmarked = {
        "ranked_candidates": [{**row, "decision_reason": "other"}],
        "selected_candidate_ids": [str(cand_id)],
    }
    with pytest.raises(ValueError):
        restore_selection(run.service, uuid4(), unmarked)
