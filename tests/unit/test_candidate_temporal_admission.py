"""Date checks applied to search candidates before extraction."""

from __future__ import annotations
import importlib.util
import json
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from datetime import datetime, timezone
from uuid import UUID, uuid4
from firecrawl_skill.research_store.read_models import (
    CandidateOccurrenceRecord,
    CandidateRecord,
)
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Self
from firecrawl_skill.research_store import candidate_temporal_policy
from firecrawl_skill.research_store.acquisition.models import AcquisitionResult
from firecrawl_skill.research_store.acquisition.temporal_acquisition import (
    TemporalAcquisitionService,
)
from firecrawl_skill.research_store.candidate_temporal_policy import (
    assess_candidate_temporal,
)


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def _load_research_workflow() -> Any:
    loader = SourceFileLoader(
        "issue307_research_workflow", str(SCRIPTS / "research_workflow.py")
    )
    spec = importlib.util.spec_from_loader("issue307_research_workflow", loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _assessment(status: str, basis: str, reason: str) -> dict[str, Any]:
    return {
        "status": status,
        "basis": basis,
        "reason": reason,
        "published_at": None,
        "updated_at": None,
        "publication_status": "unknown",
        "update_status": "unknown",
    }


def test_candidate_cards_expose_bounded_temporal_card_to_llm() -> None:
    workflow = _load_research_workflow()
    cards = workflow.candidate_cards(
        [
            {
                "candidate_id": "cand-a",
                "url": "https://example.test/a",
                "rank": 1,
                "temporal_assessment": _assessment(
                    "unknown",
                    "freshness",
                    "candidate lacks sufficient explicit temporal authority for pre-scrape proof",
                ),
            },
            {"candidate_id": "cand-b", "url": "https://example.test/b", "rank": 2},
        ]
    )

    assert [card["candidate_id"] for card in cards] == ["cand-a", "cand-b"]
    assert cards[0]["temporal_assessment"]["status"] == "unknown"
    assert cards[1]["temporal_assessment"] is None
    typed = workflow._typed_legacy_candidate(
        {"candidate_id": "cand-a", "url": "https://example.test/a", "rank": 1},
        "cand-a",
    )
    assert isinstance(typed.candidate_id, UUID)


def _semantic_label_stub(
    _provider: Any, _model: Any, _system: str, prompt: str, *_rest: Any, **_kwargs: Any
) -> SimpleNamespace:
    cards = json.loads(prompt.split("Candidate cards:\n", 1)[1])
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
                    "rationale": "semantic label only",
                }
                for card in cards
            ],
        },
        provenance={},
        attempts=1,
        error=None,
    )


def test_triage_cannot_override_deterministic_temporal_ineligibility(
    monkeypatch: Any,
) -> None:
    workflow = _load_research_workflow()
    monkeypatch.setattr(workflow, "_structured", _semantic_label_stub)
    candidates = [
        {
            "candidate_id": "cand-ineligible",
            "url": "https://ineligible.example/a",
            "rank": 1,
            "temporal_assessment": _assessment(
                "ineligible",
                "publication_window",
                "known explicit temporal authority cannot satisfy the ResearchSpec",
            ),
        },
        {
            "candidate_id": "cand-eligible",
            "url": "https://eligible.example/b",
            "rank": 2,
            "temporal_assessment": _assessment(
                "eligible",
                "publication_window",
                "explicit temporal authority satisfies the ResearchSpec",
            ),
        },
        {
            "candidate_id": "cand-unknown",
            "url": "https://unknown.example/c",
            "rank": 3,
            "temporal_assessment": _assessment(
                "unknown",
                "freshness",
                "candidate lacks sufficient explicit temporal authority for pre-scrape proof",
            ),
        },
    ]

    ranked, _provenance = workflow.triage_candidates(
        "objective", {"questions": []}, candidates
    )

    assert [item["candidate_id"] for item in ranked] == [
        "cand-eligible",
        "cand-unknown",
    ]
    by_id: dict[str, Any] = {str(item["candidate_id"]): item for item in candidates}
    forced = by_id["cand-ineligible"]
    assert forced["selected"] is False
    assert "deterministic temporal admission" in forced["selection_reason"]
    assert "scrape" not in forced["triage"]
    assert "priority" not in forced["triage"]
    assert by_id["cand-eligible"]["selected"] is True
    assert by_id["cand-unknown"]["selected"] is True


class _FakeRuns:
    def __init__(self, spec_row: dict[str, Any] | None):
        self._spec_row = spec_row

    def get_research_spec(self, _run_id: Any) -> dict[str, Any] | None:
        return self._spec_row


class _FakeSearchResponses:
    def __init__(self, responses: dict[str, dict[str, Any]]):
        self._responses = responses

    def get_search_response(
        self, response_id: Any, run_id: Any = None
    ) -> dict[str, Any]:
        key = str(response_id)
        if key not in self._responses:
            raise KeyError(key)
        return self._responses[key]


class _FakeUow:
    def __init__(
        self, spec_row: dict[str, Any] | None, responses: dict[str, dict[str, Any]]
    ):
        self.runs = _FakeRuns(spec_row)
        self.search_responses = _FakeSearchResponses(responses)


def test_candidate_card_bounded_temporal_card_uses_persisted_reference() -> None:
    from firecrawl_skill.research_store.run_service import ResearchRunService

    run_id = uuid4()
    response_id = uuid4()
    observed = datetime(2026, 8, 17, tzinfo=timezone.utc)
    candidate = CandidateRecord(
        candidate_id=uuid4(),
        run_id=run_id,
        canonical_url="https://example.test/a",
        canonical_url_sha256="a" * 64,
        original_url="https://example.test/a",
        title=None,
        snippet=None,
        domain="example.test",
        backend="firecrawl",
        published_at="2026-08-17T00:00:00Z",
        date_signals={"publication_status": "explicit_provider_valid"},
        backend_metadata={},
        recurrence_count=1,
        duplicate_group_id=None,
        first_seen_at=observed,
        last_seen_at=observed,
        created_at=observed,
        independence_assessment=None,
    )
    spec_row = {
        "payload": {
            "time_window": {
                "start": "2026-08-18",
                "end": "2026-08-22",
                "uncertainty": "none",
            },
            "freshness_requirements": [],
        }
    }
    uow = _FakeUow(
        spec_row,
        {str(response_id): {"responded_at": "2026-08-23T12:00:00Z"}},
    )
    occurrences = [
        CandidateOccurrenceRecord(
            occurrence_id=uuid4(),
            candidate_id=candidate.candidate_id,
            run_id=run_id,
            search_response_id=response_id,
            plan_id=None,
            plan_query_id=None,
            rank=1,
            query_text="fixture",
            canonical_url=candidate.canonical_url,
            original_url=candidate.original_url,
            source_url=None,
            final_url=None,
            title=None,
            snippet=None,
            raw_item={},
        )
    ]

    card = ResearchRunService._bounded_temporal_assessment(
        uow, candidate, occurrences, run_id
    )

    assert card is not None
    assert card["status"] == "ineligible"
    assert card["basis"] == "publication_window"
    assert card["published_at"] == "2026-08-17T00:00:00+00:00"


def test_candidate_card_omits_temporal_card_without_persisted_reference() -> None:
    from firecrawl_skill.research_store.run_service import ResearchRunService

    run_id = uuid4()
    observed = datetime(2026, 8, 17, tzinfo=timezone.utc)
    candidate = CandidateRecord(
        candidate_id=uuid4(),
        run_id=run_id,
        canonical_url="https://example.test/a",
        canonical_url_sha256="a" * 64,
        original_url="https://example.test/a",
        title=None,
        snippet=None,
        domain="example.test",
        backend="firecrawl",
        published_at=None,
        date_signals={},
        backend_metadata={},
        recurrence_count=1,
        duplicate_group_id=None,
        first_seen_at=observed,
        last_seen_at=observed,
        created_at=observed,
        independence_assessment=None,
    )
    spec_row = {"payload": {"time_window": {}, "freshness_requirements": []}}

    assert (
        ResearchRunService._bounded_temporal_assessment(
            _FakeUow(None, {}), candidate, [], run_id
        )
        is None
    )
    assert (
        ResearchRunService._bounded_temporal_assessment(
            _FakeUow(spec_row, {}), candidate, [], run_id
        )
        is None
    )


PERSISTED_RESPONSE_AT = datetime(2026, 8, 1, tzinfo=timezone.utc)


LATER_WALL_CLOCK = PERSISTED_RESPONSE_AT + timedelta(days=730)


FRESHNESS_SPEC = {"freshness_requirements": [{"max_age_days": 30}]}


CANDIDATE_ID = "00000000-0000-0000-0000-00000000c001"


def _candidate() -> CandidateRecord:
    one_day_before = PERSISTED_RESPONSE_AT - timedelta(days=1)
    return CandidateRecord(
        candidate_id=UUID(CANDIDATE_ID),
        run_id=uuid4(),
        canonical_url="https://example.org/x",
        canonical_url_sha256="a" * 64,
        original_url="https://example.org/x",
        title=None,
        snippet=None,
        domain="example.org",
        backend="firecrawl",
        published_at=one_day_before.isoformat(),
        date_signals={
            "publication_status": "explicit_provider_valid",
            "update_status": "explicit_provider_valid",
            "updated_date": one_day_before.isoformat(),
        },
        backend_metadata={},
        recurrence_count=1,
        duplicate_group_id=None,
        first_seen_at=one_day_before,
        last_seen_at=one_day_before,
        created_at=one_day_before,
        independence_assessment=None,
    )


def _occurrence(*, raw_item: dict[str, Any] | None = None) -> CandidateOccurrenceRecord:
    return CandidateOccurrenceRecord(
        occurrence_id=uuid4(),
        candidate_id=UUID(CANDIDATE_ID),
        run_id=uuid4(),
        search_response_id=uuid4(),
        plan_id=None,
        plan_query_id=None,
        rank=1,
        query_text="query",
        canonical_url="https://example.org/x",
        original_url="https://example.org/x",
        source_url=None,
        final_url=None,
        title=None,
        snippet=None,
        raw_item=dict(raw_item or {}),
    )


class TestPolicyReplayStability:
    def test_same_persisted_reference_is_deterministic(self) -> None:
        first = assess_candidate_temporal(
            _candidate(), FRESHNESS_SPEC, now=PERSISTED_RESPONSE_AT
        )
        second = assess_candidate_temporal(
            _candidate(), FRESHNESS_SPEC, now=PERSISTED_RESPONSE_AT
        )
        assert first == second
        assert first.to_dict() == second.to_dict()
        assert first.status == "eligible"

    def test_later_reference_would_differ(self) -> None:
        # Proves the regression is meaningful: the same persisted candidate is
        # ineligible when the evaluation reference is far in the future, so a
        # wall-clock reference would have flipped the admission result on replay.
        later = assess_candidate_temporal(
            _candidate(), FRESHNESS_SPEC, now=LATER_WALL_CLOCK
        )
        assert later.status == "ineligible"
        assert (
            later.to_dict()
            != assess_candidate_temporal(
                _candidate(), FRESHNESS_SPEC, now=PERSISTED_RESPONSE_AT
            ).to_dict()
        )


class _FakeRuns_temporal_replay_stability:
    def __init__(self, owner: _FakeUow_temporal_replay_stability) -> None:
        self._owner = owner

    def get_research_spec(self, run_id: UUID) -> dict[str, Any] | None:
        if self._owner.spec_payload is None:
            return None
        return {
            "id": "spec-1",
            "run_id": str(run_id),
            "spec_revision": 1,
            "payload": self._owner.spec_payload,
        }

    def append_event(
        self,
        run_id: UUID,
        event_type: str,
        actor_type: str,
        idempotency_key: str,
        *,
        invocation_id: str | None = None,
        actor_identifier: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> str:
        self._owner.events.append((event_type, idempotency_key, payload))
        return "event-1"


class _FakeCandidates:
    def __init__(self, owner: _FakeUow_temporal_replay_stability) -> None:
        self._owner = owner

    def get_candidate(
        self, candidate_id: UUID, run_id: UUID | None = None
    ) -> CandidateRecord | None:
        return self._owner.candidate


class _FakeSearchResponses_temporal_replay_stability:
    def get_search_plan(self, run_id: UUID) -> dict[str, Any]:
        del run_id
        raise ValueError("no persisted search plan for low-level replay fixture")


class _FakeCursor:
    def execute(self, *args: Any, **kwargs: Any) -> None:
        return None

    def fetchone(self) -> None:
        return None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


class _FakeConnection:
    def cursor(self) -> _FakeCursor:
        return _FakeCursor()


class _FakeUow_temporal_replay_stability:
    def __init__(
        self,
        spec_payload: dict[str, Any] | None,
        candidate: CandidateRecord | None,
    ) -> None:
        self.spec_payload = spec_payload
        self.candidate = candidate
        self.events: list[tuple[str, str, dict[str, Any] | None]] = []
        self.committed = 0
        self.connection = _FakeConnection()
        self.runs = _FakeRuns_temporal_replay_stability(self)
        self.candidates = _FakeCandidates(self)
        self.search_responses = _FakeSearchResponses_temporal_replay_stability()

    def commit(self) -> None:
        self.committed += 1

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


@dataclass
class _FakeResult:
    search_response: dict[str, Any] = field(default_factory=dict)
    candidates: list[CandidateOccurrenceRecord] = field(default_factory=list)
    search_response_id: UUID = field(default_factory=uuid4)
    candidate_count: int = 0


class _FakeDelegate:
    def __init__(self, result: _FakeResult, uow_factory: Any) -> None:
        self._result = result
        self.uow_factory = uow_factory
        self.calls = 0

    def execute_search(self, *args: Any, **kwargs: Any) -> _FakeResult:
        self.calls += 1
        return self._result


class _FakeDateTime:
    """Stand-in for the wall clock that the admission policy must never use."""

    @staticmethod
    def now(tz: Any = None) -> datetime:
        return LATER_WALL_CLOCK


def test_service_threads_persisted_reference_across_wall_clocks(
    monkeypatch: Any,
) -> None:
    uow = _FakeUow_temporal_replay_stability(FRESHNESS_SPEC, _candidate())
    result = _FakeResult(
        search_response={"responded_at": PERSISTED_RESPONSE_AT},
        candidates=[
            _occurrence(
                raw_item={
                    "url": "https://example.org/x",
                    "date": "2026-08-22T12:00:00Z",
                }
            )
        ],
    )
    delegate = _FakeDelegate(result, lambda: uow)
    service = TemporalAcquisitionService(delegate)

    first = service.execute_search(uuid4(), "query", tbs="qdr:30d")
    first_admission = first.search_response["temporal_admission"]
    assert first_admission["eligible"] == 1
    assert first_admission["evaluated_at"] == PERSISTED_RESPONSE_AT.isoformat()

    # Simulate a replay that happens much later on the wall clock. The service
    # must still evaluate the persisted response at its own responded_at, so the
    # admission payload is byte-stable across replays.
    monkeypatch.setattr(candidate_temporal_policy, "datetime", _FakeDateTime)
    second = service.execute_search(uuid4(), "query", tbs="qdr:30d")
    second_admission = second.search_response["temporal_admission"]
    assert second_admission == first_admission
    assert second_admission["eligible"] == 1

    event_payloads = [payload for _, _, payload in uow.events if payload]
    assert len(event_payloads) == 2
    assert event_payloads[0] == event_payloads[1]


def test_generic_provider_date_never_populates_admission_reference() -> None:
    # A generic provider date carried by the raw item must not leak into the
    # admission reference: the reference comes only from the persisted response.
    uow = _FakeUow_temporal_replay_stability(FRESHNESS_SPEC, _candidate())
    result = _FakeResult(
        search_response={
            "responded_at": PERSISTED_RESPONSE_AT,
            "date": "1999-01-01T00:00:00Z",
        },
        candidates=[_occurrence()],
    )
    service = TemporalAcquisitionService(_FakeDelegate(result, lambda: uow))
    out = service.execute_search(uuid4(), "query", tbs="qdr:30d")
    assert out.search_response["temporal_admission"]["evaluated_at"] == (
        PERSISTED_RESPONSE_AT.isoformat()
    )


def _acquisition_result(search_response: dict[str, Any]) -> AcquisitionResult:
    return AcquisitionResult(
        search_response_id=uuid4(),
        run_id=uuid4(),
        query_text="replay-stability query",
        backend="firecrawl",
        status="ok",
        candidate_count=0,
        candidates=[],
        postgres_committed=True,
        search_response=search_response,
    )


class TestPersistedResponseReference:
    def test_returns_persisted_datetime(self) -> None:
        result = _acquisition_result({"responded_at": PERSISTED_RESPONSE_AT})
        reference = TemporalAcquisitionService._persisted_response_reference(result)
        assert reference == PERSISTED_RESPONSE_AT

    def test_missing_reference_returns_none(self) -> None:
        result = _acquisition_result({})
        assert TemporalAcquisitionService._persisted_response_reference(result) is None

    def test_non_datetime_reference_returns_none(self) -> None:
        result = _acquisition_result({"responded_at": "2026-08-01T00:00:00Z"})
        assert TemporalAcquisitionService._persisted_response_reference(result) is None
