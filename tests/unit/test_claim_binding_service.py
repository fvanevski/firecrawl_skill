"""Tests for semantic claim binding service."""

from collections import defaultdict
import json
from collections.abc import Mapping
from copy import deepcopy
from typing import cast
from uuid import UUID

import pytest

from firecrawl_skill.research_store.assessment.binding import (
    ClaimBindingService,
    UnusableBindings,
)
from firecrawl_skill.research_store.assessment.evidence import EvidenceService
from firecrawl_skill.research_store.semantic_service import (
    HostArtifactResult,
    SemanticCallService,
)


class MockEvidenceService:
    def __init__(self, packet: dict):
        self.packet = packet
        self.persisted = []

    def export_packet(self, run_id, revision):
        return deepcopy(self.packet)

    def persist_packet(self, packet):
        self.persisted.append(packet)
        return packet.coverage_revision + 1


class MockSemanticCallService:
    host_artifact_supplier = None

    def __init__(self):
        pass

    def uow_factory(self):
        class MockUOW:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            class runs:
                @staticmethod
                def get_run_status(run_id):
                    return {
                        "lifecycle_revision": 1,
                        "execution_mode": "autonomous_local",
                    }

        return MockUOW()

    def start_model_call(self, *args, **kwargs):
        return "mock-call-id"

    def record_model_call(self, call_id, *args, **kwargs):
        pass

    def finish_model_call(self, call_id, *args, **kwargs):
        return []


@pytest.fixture
def mock_packet():
    with open("tests/fixtures/research_domain/valid.json") as f:
        data = json.load(f)
    return data["evidence-packet-v1"]


@pytest.fixture
def service(mock_packet):
    ev = MockEvidenceService(mock_packet)
    sem = MockSemanticCallService()
    return ClaimBindingService(
        cast(SemanticCallService, sem),
        cast(EvidenceService, ev),
    )


def _judged(relationship: str = "supports") -> dict:
    return {"relationship": relationship, "confidence": 0.95, "uncertainty": "none"}


def _says(compared: str = "nothing", as_of: str = "", says: str = "") -> dict:
    return {"says": says, "as_of": as_of, "compared": compared}


def _evaluation(
    bindings: dict,
    status: str = "supported",
    changes: bool = False,
    statements: dict | None = None,
) -> dict:
    return {
        "changes": changes,
        "statements": statements or {passage: _says() for passage in bindings},
        "unstated": "",
        "all_stated": True,
        "outdated": False,
        "answers_question": True,
        "semantic_status": status,
        "bindings": bindings,
    }


@pytest.fixture
def check(service, mock_packet, monkeypatch):
    """Check the packet's first claim against ``cited`` with this model answer."""

    def run(value, cited, error="", **options):
        asked = {}

        def answer(**kwargs):
            asked.update(kwargs)
            return HostArtifactResult(
                value=value, provenance={}, attempts=(), error=error
            )

        monkeypatch.setattr(
            "firecrawl_skill.research_store.assessment.binding.call_structured", answer
        )
        revision = service.evaluate_claims(
            questions=defaultdict(str),
            today="2026-12-30",
            run_id=UUID(mock_packet["run_id"]),
            packet_revision=mock_packet["coverage_revision"],
            prompt_version="v1",
            model_name="test-model",
            required_passage_ids_by_claim=cited,
            **options,
        )
        return revision, asked

    return run


@pytest.fixture
def ids(mock_packet):
    """The first claim and two passages."""
    first = mock_packet["passages"][0]
    second = {**first, "passage_id": "00000000-0000-4000-8000-0000000000aa"}
    mock_packet["passages"] = [first, second]
    del mock_packet["claims"][1:]
    return (
        mock_packet["claims"][0]["claim_id"],
        first["passage_id"],
        second["passage_id"],
    )


def test_each_cited_passage_keeps_its_own_judgement(service, mock_packet, check, ids):
    claim, one, two = ids
    judged = {one: _judged(), two: _judged("qualifies")}
    revision, _ = check(
        {"evaluations": {claim: _evaluation(judged, "qualified")}}, {claim: [one, two]}
    )
    assert revision == mock_packet["coverage_revision"] + 1
    (packet,) = service.evidence.persisted
    assert packet.claims[0].semantic_status == "qualified"
    bindings = packet.claim_evidence_bindings
    assert {
        (str(item.claim_id), *map(str, item.passage_ids), item.relationship)
        for item in bindings
    } == {(claim, one, "supports"), (claim, two, "qualifies")}
    assert len({item.binding_id for item in bindings}) == 2
    assert {
        (item.confidence, item.model, item.prompt_version, item.schema_version)
        for item in bindings
    } == {(0.95, "test-model", "v1", 3)}
    assert {item.input_packet_revision for item in bindings} == {
        mock_packet["coverage_revision"]
    }


UNKNOWN = "00000000-0000-0000-0000-000000009999"


@pytest.mark.parametrize(
    "answer",
    [
        lambda claim, one, two: {},
        lambda claim, one, two: {"evaluations": {}},
        lambda claim, one, two: {
            "evaluations": {
                claim: _evaluation({one: _judged(), two: _judged()}),
                UNKNOWN: _evaluation({one: _judged(), two: _judged()}),
            }
        },
        lambda claim, one, two: {"evaluations": {claim: _evaluation({})}},
        lambda claim, one, two: {"evaluations": {claim: _evaluation({one: _judged()})}},
        lambda claim, one, two: {
            "evaluations": {
                claim: _evaluation({one: _judged(), two: _judged(), UNKNOWN: _judged()})
            }
        },
        lambda claim, one, two: {
            "evaluations": {
                claim: _evaluation({one: _judged(), two: _judged()}, "supportive")
            }
        },
    ],
    ids=[
        "nothing",
        "no claim",
        "unknown claim",
        "no passage",
        "passage left out",
        "unknown passage",
        "unknown status",
    ],
)
def test_an_incomplete_or_invented_check_changes_nothing(service, check, ids, answer):
    claim, one, two = ids
    with pytest.raises(UnusableBindings, match="incomplete check"):
        check(answer(claim, one, two), {claim: [one, two]})
    assert service.evidence.persisted == []


def test_a_claim_must_cite_known_passages(check, ids):
    claim, one, _two = ids
    for cited in ({}, {claim: []}, {claim: [one, UNKNOWN]}):
        with pytest.raises(ValueError, match="passage"):
            check({}, cited)


def test_no_claims_returns_same_revision(mock_packet, check):
    mock_packet["claims"] = []
    assert check({}, {}) == (mock_packet["coverage_revision"], {})


def test_a_failed_model_call_is_reported(check, ids):
    claim, one, _two = ids
    with pytest.raises(
        RuntimeError, match="Semantic claim binding failed: model timeout"
    ):
        check(None, {claim: [one]}, error="model timeout")


def test_the_model_can_only_answer_for_what_it_was_asked(check, ids):
    claim, one, two = ids
    _, asked = check(
        {"evaluations": {claim: _evaluation({two: _judged()})}},
        {claim: [two]},
        compare_with_others=False,
    )
    prompt = json.loads(asked["user_prompt"])
    assert [item["passage_id"] for item in prompt["passages"]] == [two]
    assert asked["max_output_tokens"] == 1024 + 64
    assert asked["expand_output_on_length"] is False
    evaluations = asked["schema"]["properties"]["evaluations"]
    assert evaluations["required"] == [claim]
    assert evaluations["additionalProperties"] is False
    bindings = evaluations["properties"][claim]["properties"]["bindings"]
    assert bindings["required"] == [two]
    assert bindings["additionalProperties"] is False
    assert bindings["properties"][two]["properties"]["uncertainty"]["maxLength"] == 240
    assert one not in json.dumps(asked["schema"])


@pytest.mark.parametrize(
    ("changes", "cited_as_of", "other", "status"),
    [
        (False, "", _says("same"), "supported"),
        (False, "", _says("other_thing"), "supported"),
        (False, "", _says("nothing"), "supported"),
        # A lasting fact has one answer, whatever the dates of the pages.
        (False, "2021", _says("different", "2010"), "contradicted"),
        (False, "", _says("different"), "contradicted"),
        # What changes over time may differ because one page is older.
        (True, "2026-08", _says("different", "2025-03"), "supported"),
        (True, "2026-08", _says("different"), "supported"),
        (True, "2026-10-09", _says("different", "2026-10"), "supported"),
        (True, "2026-12-30", _says("different", "2026-12-30"), "contradicted"),
        (True, "2025-03", _says("different", "2026-08"), "unsupported"),
        # The cited page may be a live one.
        (True, "", _says("different", "2023-10-02"), "supported"),
        (True, "", _says("different", "2025-08-07"), "unsupported"),
        (True, "", _says("different"), "contradicted"),
        (True, "", _says("different", "yesterday"), "contradicted"),
    ],
)
def test_an_answer_is_compared_with_what_other_pages_say(
    service, check, ids, changes, cited_as_of, other, status
):
    claim, one, two = ids
    _, asked = check(
        {
            "evaluations": {
                claim: _evaluation(
                    {one: _judged()},
                    changes=changes,
                    statements={
                        one: _says("same", cited_as_of),
                        two: other | {"says": "something else"},
                    },
                )
            }
        },
        {claim: [one]},
        page_dates={two: "2026-01-02"},
    )
    # A publication date must not be treated as the date of a conflicting fact.
    shown = json.loads(asked["user_prompt"])["passages"]
    assert {item["passage_id"] for item in shown} == {one, two}
    assert all("page_date" not in item for item in shown)
    (packet,) = service.evidence.persisted
    assert packet.claims[0].semantic_status == status
    found = {
        str(item.passage_ids[0]): item.relationship
        for item in packet.claim_evidence_bindings
    }
    if status == "supported":
        assert found == {one: "supports"}
        assert "something else" not in packet.claims[0].uncertainty
    else:
        assert found == {one: "supports", two: "contradicts"}
        assert "something else" in packet.claims[0].uncertainty


@pytest.mark.parametrize(
    ("changes", "status"), [(True, "unsupported"), (False, "supported")]
)
def test_old_evidence_is_only_a_gap_for_changing_facts(
    service, check, ids, changes, status
):
    claim, source, other = ids
    evaluation = _evaluation(
        {source: _judged()},
        changes=changes,
        statements={source: _says("same", "2014-04", "62"), other: _says()},
    )
    check({"evaluations": {claim: evaluation}}, {claim: [source]})
    packet = service.evidence.persisted[0]
    assert packet.claims[0].semantic_status == status
    assert ("only old evidence" in packet.claims[0].uncertainty) is changes


@pytest.mark.parametrize(
    ("cite_manual", "changes", "status"),
    [
        (True, False, "contradicted"),
        (False, False, "contradicted"),
        (True, True, "unsupported"),
    ],
)
def test_primary_source_is_tracked_without_suppressing_disagreements(
    service, mock_packet, ids, monkeypatch, cite_manual, changes, status
):
    claim, manual, blog = ids
    manual_url = "https://docs.zeddb.example/manual"
    mock_packet["passages"][0]["source_url"] = manual_url
    mock_packet["passages"][1]["source_url"] = "https://hosting.example/post"
    mock_packet["claims"][0]["statement"] = "4141" if cite_manual else "1234"

    def answer(**kwargs):
        payload = json.loads(kwargs["user_prompt"])
        proposed = payload["claims"][0]
        correct = proposed["statement"] == "4141"
        statements = {
            manual: _says("same" if correct else "different", "2026-09-01", says="4141")
            | {"issued": True},
            blog: _says("different" if correct else "same", "2026-12-01", says="1234")
            | {"issued": False},
        }
        evaluation = _evaluation(
            {pid: _judged() for pid in proposed["required_passage_ids"]},
            statements=statements,
            changes=changes,
        ) | {"owner": "Zeddb", "publications": ["https://docs.zeddb.example"]}
        return HostArtifactResult(
            value={"evaluations": {claim: evaluation}},
            provenance={},
            attempts=(),
            error="",
        )

    monkeypatch.setattr(
        "firecrawl_skill.research_store.assessment.binding.call_structured", answer
    )
    primary = {}
    service.evaluate_claims(
        UUID(mock_packet["run_id"]),
        1,
        "claim-binding-v4",
        "test",
        questions={claim: "Which port?"},
        today="2026-12-30",
        primary_sources=primary,
        required_passage_ids_by_claim={claim: [manual if cite_manual else blog]},
    )
    packet = service.evidence.persisted[0]
    assert packet.claims[0].semantic_status == status
    assert primary[claim] == {manual}
    other_id = blog if cite_manual else manual
    expected_other = "1234" if cite_manual else "4141"
    assert {
        str(b.passage_ids[0]): b.relationship.value
        for b in packet.claim_evidence_bindings
    } == {manual if cite_manual else blog: "supports", other_id: "contradicts"}
    assert expected_other in packet.claims[0].uncertainty


def test_encyclopedias_never_count_as_primary_sources():
    from firecrawl_skill.research_store.assessment.binding import _primary_passages

    evaluation = {
        "owner": "Wikipedia",
        "publications": [
            "https://en.wikipedia.org/wiki/Oder",
            "https://www.britannica.com/place/Nile-River",
        ],
        "statements": {
            "p1": {"issued": True},
            "p2": {"issued": True},
        },
    }
    addresses = {
        "p1": "https://en.wikipedia.org/wiki/Oder",
        "p2": "https://www.britannica.com/place/Nile-River",
    }
    assert _primary_passages(evaluation, addresses) == set()


def test_undated_secondary_page_does_not_dispute_dated_changing_primary_answer(
    service, mock_packet, ids, monkeypatch
):
    claim, nasa, blog = ids
    mock_packet["passages"][0]["source_url"] = "https://science.nasa.gov/saturn/moons"
    mock_packet["passages"][1]["source_url"] = "https://omnisolveatlas.com/moons"
    mock_packet["claims"][0]["statement"] = "Saturn has 293 confirmed moons."

    def answer(**kwargs):
        evaluation = _evaluation(
            {nasa: _judged()},
            changes=True,
            statements={
                nasa: _says("same", "2026-08", says="293 confirmed moons")
                | {"issued": True},
                blog: _says("different", "", says="146 moons") | {"issued": False},
            },
        ) | {
            "owner": "NASA",
            "publications": ["https://science.nasa.gov/saturn/moons"],
        }
        return HostArtifactResult(
            value={"evaluations": {claim: evaluation}},
            provenance={},
            attempts=(),
            error="",
        )

    monkeypatch.setattr(
        "firecrawl_skill.research_store.assessment.binding.call_structured", answer
    )
    primary = {}
    service.evaluate_claims(
        UUID(mock_packet["run_id"]),
        1,
        "claim-binding-v4",
        "test",
        questions={claim: "How many confirmed moons does Saturn have?"},
        today="2026-12-30",
        primary_sources=primary,
        required_passage_ids_by_claim={claim: [nasa]},
    )
    packet = service.evidence.persisted[0]
    assert packet.claims[0].semantic_status == "supported"
    assert primary[claim] == {nasa}


@pytest.mark.parametrize(
    ("owner", "publications", "expected_unowned"),
    [
        ("", [], True),
        ("", ["https://zeddb.example"], False),
        ("No single owner; general algorithmic trade-off", [], True),
        ("Zeddb", ["https://zeddb.example"], False),
        ("Zeddb", [], False),
    ],
)
def test_unowned_claims_tracks_claims_with_no_single_owner(
    service,
    mock_packet,
    ids,
    monkeypatch,
    owner: str,
    publications: list[str],
    expected_unowned: bool,
):
    claim, one, two = ids

    def answer(*_args, **_kwargs):
        evaluation = _evaluation(
            {one: _judged()},
            statements={
                one: _says("same") | {"issued": False},
                two: _says("nothing") | {"issued": False},
            },
        ) | {
            "owner": owner,
            "publications": publications,
        }
        return HostArtifactResult(
            value={"evaluations": {claim: evaluation}},
            provenance={},
            attempts=(),
            error="",
        )

    monkeypatch.setattr(
        "firecrawl_skill.research_store.assessment.binding.call_structured", answer
    )
    primary: dict[str, set[str]] = {}
    unowned: set[str] = set()
    service.evaluate_claims(
        UUID(mock_packet["run_id"]),
        1,
        "claim-binding-v4",
        "test",
        questions={claim: "What are the trade-offs between HNSW and IVF?"},
        today="2026-12-31",
        primary_sources=primary,
        unowned_claims=unowned,
        required_passage_ids_by_claim={claim: [one]},
    )
    assert (claim in unowned) is expected_unowned
    assert primary[claim] == set()


def test_pointer_only_answer_flagged_not_answering_becomes_unsupported(
    service, check, ids
):
    claim, one, two = ids
    evaluation = _evaluation(
        {one: _judged()},
        statements={one: _says("nothing"), two: _says("nothing")},
    ) | {
        "answers_question": False,
        "all_stated": True,
    }
    check({"evaluations": {claim: evaluation}}, {claim: [one]})
    (packet,) = service.evidence.persisted
    assert packet.claims[0].semantic_status == "unsupported"
    assert "do not state the answer" in packet.claims[0].uncertainty


@pytest.mark.parametrize(
    ("cited_url", "other_url", "expected_status"),
    [
        (
            "https://www.postgresql.org/docs/current/limits.html",
            "https://www.postgresql.org/docs/9.6/limits.html",
            "supported",
        ),
        (
            "https://www.postgresql.org/docs/current/limits.html",
            "https://www.postgresql.org/message-id/20040101.abc@example.org",
            "supported",
        ),
        (
            "https://redis.io/docs/latest/develop/reference/eviction",
            "https://github.com/nexcess/whitepaper-v1-configs/blob/master/redis/redis.conf",
            "supported",
        ),
        (
            "https://redis.io/docs/latest/develop/reference/eviction",
            "https://server-guides.example/redis-eviction",
            "contradicted",
        ),
    ],
)
def test_superseded_docs_and_low_authority_mirrors_do_not_dispute_current_docs(
    service,
    mock_packet,
    check,
    ids,
    cited_url: str,
    other_url: str,
    expected_status: str,
):
    claim, one, two = ids
    mock_packet["passages"][0]["source_url"] = cited_url
    mock_packet["passages"][1]["source_url"] = other_url
    evaluation = _evaluation(
        {one: _judged()},
        statements={
            one: _says("same"),
            two: _says("different", says="an older value"),
        },
    )
    check({"evaluations": {claim: evaluation}}, {claim: [one]})
    (packet,) = service.evidence.persisted
    assert packet.claims[0].semantic_status == expected_status


def test_two_cited_passages_that_disagree_dispute_the_answer(service, check, ids):
    claim, one, two = ids
    statements = {one: _says("same"), two: _says("different", says="the opposite")}
    evaluation = _evaluation({one: _judged(), two: _judged()}, statements=statements)
    check({"evaluations": {claim: evaluation}}, {claim: [one, two]})
    (packet,) = service.evidence.persisted
    assert packet.claims[0].semantic_status == "contradicted"
    assert [str(i.relationship.value) for i in packet.claim_evidence_bindings] == [
        "supports",
        "contradicts",
    ]


def test_an_answer_is_not_disputed_by_the_only_passage_it_cites(service, check, ids):
    claim, one, _two = ids
    evaluation = _evaluation(
        {one: _judged()}, statements={one: _says("different", "2026")}
    )
    check(
        {"evaluations": {claim: evaluation}},
        {claim: [one]},
        compare_with_others=False,
    )
    (packet,) = service.evidence.persisted
    assert packet.claims[0].semantic_status == "supported"


def test_missing_packet_raises_value_error(mock_packet, monkeypatch):
    """When export_packet returns None, a ValueError is raised."""

    class NoneEvidenceService:
        def export_packet(self, run_id, revision):
            return None

        def persist_packet(self, packet):
            return 1

    class MockSemanticCallService:
        host_artifact_supplier = None

        def uow_factory(self):
            class MockUOW:
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    pass

                class runs:
                    @staticmethod
                    def get_run_status(run_id):
                        return {"lifecycle_revision": 1, "execution_mode": "agent_led"}

            return MockUOW()

        def start_model_call(self, *args, **kwargs):
            return "mock-call-id"

        def record_model_call(self, call_id, *args, **kwargs):
            pass

        def finish_model_call(self, call_id, *args, **kwargs):
            return []

    svc = ClaimBindingService(
        cast(SemanticCallService, MockSemanticCallService()),
        cast(EvidenceService, NoneEvidenceService()),
    )

    with pytest.raises(ValueError, match="not found"):
        svc.evaluate_claims(
            questions=defaultdict(str),
            today="2026-12-30",
            run_id=UUID(mock_packet["run_id"]),
            packet_revision=mock_packet["coverage_revision"],
            prompt_version="v1",
            model_name="test-model",
            required_passage_ids_by_claim={},
        )


import os


CI_CLOSED_LLM_BASE_URL = "http://127.0.0.1:1/v1"


def _credentialed_llm_integration_available(
    environment: Mapping[str, str] | None = None,
) -> bool:
    env = os.environ if environment is None else environment
    if env.get("FIRECRAWL_RELEASE_DETERMINISTIC_FIXTURES") == "1":
        return False
    base_url = None
    for key in (
        "FIRECRAWL_LLM_LOCAL_BASE_URL",
        "GENERATIVE_URL",
        "FIRECRAWL_AUDIT_LOCAL_BASE_URL",
    ):
        if key in env:
            base_url = env[key]
            break
    return bool(base_url and base_url.rstrip("/") != CI_CLOSED_LLM_BASE_URL)


INTEGRATION_MARK = pytest.mark.skipif(
    not _credentialed_llm_integration_available(),
    reason="requires LLM endpoint",
)


def test_credentialed_llm_integration_rejects_deterministic_fixture_runtime():
    assert not _credentialed_llm_integration_available(
        {
            "FIRECRAWL_RELEASE_DETERMINISTIC_FIXTURES": "1",
            "FIRECRAWL_LLM_LOCAL_BASE_URL": CI_CLOSED_LLM_BASE_URL,
        }
    )
    assert not _credentialed_llm_integration_available(
        {
            "FIRECRAWL_RELEASE_DETERMINISTIC_FIXTURES": "1",
            "FIRECRAWL_LLM_LOCAL_BASE_URL": "http://127.0.0.1:8002/v1",
        }
    )


def test_credentialed_llm_integration_rejects_closed_sentinel_by_precedence():
    assert not _credentialed_llm_integration_available(
        {"FIRECRAWL_LLM_LOCAL_BASE_URL": CI_CLOSED_LLM_BASE_URL}
    )
    assert not _credentialed_llm_integration_available(
        {
            "FIRECRAWL_LLM_LOCAL_BASE_URL": CI_CLOSED_LLM_BASE_URL,
            "GENERATIVE_URL": "http://127.0.0.1:8003/v1",
        }
    )
    assert not _credentialed_llm_integration_available(
        {
            "GENERATIVE_URL": CI_CLOSED_LLM_BASE_URL,
            "FIRECRAWL_AUDIT_LOCAL_BASE_URL": "http://127.0.0.1:8004/v1",
        }
    )


def test_credentialed_llm_integration_preserves_empty_endpoint_precedence():
    assert not _credentialed_llm_integration_available(
        {
            "FIRECRAWL_LLM_LOCAL_BASE_URL": "",
            "GENERATIVE_URL": "http://127.0.0.1:8003/v1",
        }
    )
    assert not _credentialed_llm_integration_available(
        {
            "GENERATIVE_URL": "",
            "FIRECRAWL_AUDIT_LOCAL_BASE_URL": "http://127.0.0.1:8004/v1",
        }
    )


def test_credentialed_llm_integration_accepts_explicit_local_provider_endpoint():
    assert _credentialed_llm_integration_available(
        {"FIRECRAWL_LLM_LOCAL_BASE_URL": "http://127.0.0.1:8002/v1"}
    )
    assert _credentialed_llm_integration_available(
        {"GENERATIVE_URL": "http://127.0.0.1:8003/v1"}
    )
    assert _credentialed_llm_integration_available(
        {"FIRECRAWL_AUDIT_LOCAL_BASE_URL": "http://127.0.0.1:8004/v1"}
    )
    assert not _credentialed_llm_integration_available({"OPENAI_API_KEY": "test-key"})


def test_published_at_matches_mixed_case_repository_paths():
    from firecrawl_skill.research_store.assessment.binding import _published_at

    assert _published_at(
        "https://github.com/Redis/Redis/blob/unstable/redis.conf",
        "https://github.com/redis/redis",
    )
    assert _published_at(
        "https://raw.githubusercontent.com/Redis/Redis/unstable/redis.conf",
        "https://github.com/redis/redis",
    )
    assert not _published_at(
        "https://github.com/Redis/Redis-Py/blob/main/README.md",
        "https://github.com/redis/redis",
    )


def test_published_at_matches_versioned_docs_on_same_host_and_rejects_unissued():
    from firecrawl_skill.research_store.assessment.binding import (
        _primary_passages,
        _published_at,
    )

    assert _published_at(
        "https://dev.mysql.com/doc/refman/9.7/en/server-system-variables.html",
        "https://dev.mysql.com/doc/refman/8.4/en/server-system-variables.html",
    )
    assert _published_at(
        "https://www.postgresql.org/docs/19/limits.html",
        "https://www.postgresql.org/docs/current/limits.html",
    )
    assert _published_at(
        "https://learn.microsoft.com/en-us/sql/t-sql/statements/set-transaction-isolation-level-transact-sql?view=sql-server-ver17",
        "https://learn.microsoft.com/en-us/sql/t-sql/statements/set-transaction-isolation-level-transact-sql?view=sql-server-ver17",
    )
    assert _published_at(
        "https://learn.microsoft.com/en-us/sql/t-sql/statements/other?view=sql-server-ver16",
        "https://learn.microsoft.com/en-us/sql/t-sql/statements/set-transaction-isolation-level-transact-sql?view=sql-server-ver17",
    )
    assert not _published_at(
        "https://blog.mysql.com/post",
        "https://dev.mysql.com/doc/refman/8.4/en/server-system-variables.html",
    )
    evaluation = {
        "owner": "PostgreSQL Global Development Group",
        "publications": ["https://www.postgresql.org/docs/current/limits.html"],
        "statements": {
            "manual": {"issued": True},
            "list_post": {"issued": False},
        },
    }
    addresses = {
        "manual": "https://www.postgresql.org/docs/19/limits.html",
        "list_post": "https://www.postgresql.org/message-id/12345",
    }
    assert _primary_passages(evaluation, addresses) == {"manual"}
