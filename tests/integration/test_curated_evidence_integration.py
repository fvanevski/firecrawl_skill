"""The evidence of curated runs, and answer quality, on PostgreSQL."""

from __future__ import annotations

import json
from dataclasses import replace
from uuid import UUID, uuid4

import pytest
from asset_promotion_test_support import TEST_DSN
from psycopg import sql

from firecrawl_skill.model_gateway import StructuredResult
from firecrawl_skill.research_store.acquisition.models import ScrapeTransportResult
from firecrawl_skill.research_store.composition import (
    build_curated_run_service,
    build_fscrape_service,
)
from firecrawl_skill.research_store.curated_run_service import CuratedRunError
from firecrawl_skill.research_store.fscrape_contract import FScrapeRequest
from firecrawl_skill.research_store.postgres import connect

pytest_plugins = ("asset_promotion_test_support",)


_FACT_PAGE = (
    "# Authoritative finding\n\n"
    "The persisted source explicitly states the issue 300 integration fact."
)


class _OneAssetAdapter:
    def __init__(self, page: str = _FACT_PAGE) -> None:
        self.page = page

    def scrape(self, url: str, **_kwargs) -> ScrapeTransportResult:
        return ScrapeTransportResult(
            raw_payload=self.page.encode(),
            http_status=200,
            final_url=url,
            title="Issue 300 authoritative finding",
            provider_request_id=f"issue300-{uuid4().hex}",
            metadata={"test": True},
        )


class _HonestHost:
    """Answer each stage as an honest model would, using only what it is given.

    ``answers`` maps question text to the sentence that answers it. A question is
    answered only when a supplied passage contains that sentence.
    """

    def __init__(self, answers: dict[str, str] | None = None) -> None:
        self.answers = (
            {_QUESTION: "explicitly states the issue 300 integration fact"}
            if answers is None
            else answers
        )
        self.binding_status = "supported"

    def _claim(self, item: dict, passages: list[dict]) -> dict:
        answer = self.answers.get(item["text"])
        source = next(
            (
                passage["passage_id"]
                for passage in passages
                if answer and answer in " ".join(passage["text"].split())
            ),
            None,
        )
        return {
            "coverage_item_id": item["coverage_item_id"],
            "source_passage_ids": [source] if source else [],
            "answered": source is not None,
            "statement": f"The source {answer}." if source else "",
            "gap": "" if source else "No supplied passage answers this question.",
            "authority_class": "unclassified",
            "freshness_status": "not_applicable",
        }

    def supply(self, *, semantic_context, schema, **call_kwargs):
        del schema
        stage = str(semantic_context["stage"])
        data = json.loads(call_kwargs["user_prompt"])
        if stage == "claim_extraction":
            payload = {
                "claims": [
                    self._claim(item, data["passages"])
                    for item in data["coverage_items"]
                ]
            }
        elif stage == "claim_binding":
            supported = self.binding_status == "supported"
            payload = {
                "evaluations": {
                    claim["claim_id"]: {
                        "unstated": "",
                        "all_stated": True,
                        "outdated": False,
                        "answers_question": True,
                        "semantic_status": self.binding_status,
                        "bindings": {
                            passage_id: {
                                "relationship": "supports" if supported else "context",
                                "confidence": 1.0,
                                "uncertainty": "",
                            }
                            for passage_id in claim["required_passage_ids"]
                        },
                        "changes": False,
                        "statements": {
                            passage["passage_id"]: {
                                "says": "",
                                "as_of": "",
                                "compared": "nothing",
                            }
                            for passage in data["passages"]
                        },
                    }
                    for claim in data["claims"]
                }
            }
        else:
            raise AssertionError(f"unexpected host semantic stage: {stage}")
        return StructuredResult(
            payload,
            {"authority": "integration-host", "usage": {}},
            (),
        )


_QUESTION = "What fact does the authoritative source state?"


def _research_spec(
    *, execution_mode: str, questions: tuple[str, ...] = (_QUESTION,)
) -> dict:
    spec_id = uuid4()
    return {
        "schema_version": "research-spec-v1",
        "research_spec_id": str(spec_id),
        "objective": "Verify the issue 300 curated synthesis path",
        "research_archetype": "fact_finding",
        "risk_level": "low",
        "execution_mode": execution_mode,
        "questions": [
            {"question_id": str(uuid4()), "text": text} for text in questions
        ],
        "claims_to_validate": [],
        "entities": [],
        "jurisdictions": [],
        "time_window": {
            "start": None,
            "end": None,
            "description": "No explicit temporal bound for this AC4 test.",
            "uncertainty": "",
        },
        "freshness_requirements": [],
        "required_source_classes": [],
        "corroboration_requirements": [],
        "contradiction_requirements": [],
        "excluded_interpretations": [],
        "structured_data_requirements": [],
        "completion_criteria": [
            {
                "criterion_id": str(uuid4()),
                "description": "Produce one source-grounded answer.",
                "mandatory": True,
            }
        ],
        "user_constraints": [],
        "ambiguities": [],
        "assumptions": [],
    }


def _agent_led(promotion_config, supplier):
    return replace(
        promotion_config,
        host_artifact_supplier=supplier,
        generative_model="host-model-placeholder",
    )


def _count_for_run(cursor, table: str, run_id: UUID) -> int:
    cursor.execute(
        sql.SQL("SELECT count(*) FROM {} WHERE run_id=%s").format(
            sql.Identifier(table)
        ),
        (run_id,),
    )
    row = cursor.fetchone()
    assert row is not None
    return int(row[0])


def _prepare_sealed_coverage_review(
    config,
    *,
    execution_mode: str,
    page: str = _FACT_PAGE,
    questions: tuple[str, ...] = (_QUESTION,),
):
    curated = build_curated_run_service(config)
    external_id = f"fr_{uuid4().hex}"
    started = curated.start(
        "Issue 300 curated synthesis integration",
        external_id,
        run_mode="curated",
        execution_mode=execution_mode,
    )
    curated.prepare(external_id)
    scrape = build_fscrape_service(
        config, adapter_factory=lambda: _OneAssetAdapter(page)
    ).execute(
        FScrapeRequest(
            urls=(f"https://example.test/issue300/{uuid4().hex}",),
            research_run_id=external_id,
            external_invocation_id=f"fc_{uuid4().hex}",
        )
    )
    assert scrape.status == "complete"
    assets = curated.assets(external_id)["assets"]
    assert len(assets) == 1
    subject_id = UUID(str(assets[0]["id"]))
    curated.retain(external_id, subject_id)
    curated.seal_acquisition(external_id)
    current = curated.run_service.status(run_id=started.run.id)
    assert current.state == "coverage_review"
    spec = _research_spec(execution_mode=execution_mode, questions=questions)
    curated.run_service.record_research_spec(
        started.run.id,
        spec,
        revision=2,
        idempotency_key=f"issue300:spec:{external_id}",
    )
    return curated, started, external_id


_EVIDENCE_TABLES = (
    "evidence_packets",
    "research_claims",
    "claim_evidence_links",
    "semantic_calls",
    "semantic_artifacts",
)


def _counts(run_id: UUID) -> dict[str, int]:
    with connect(TEST_DSN) as connection, connection.cursor() as cursor:
        return {
            table: _count_for_run(cursor, table, run_id) for table in _EVIDENCE_TABLES
        }


def test_finish_checks_the_evidence_and_repeating_it_changes_nothing(
    promotion_config,
) -> None:
    curated, started, external_id = _prepare_sealed_coverage_review(
        _agent_led(promotion_config, _HonestHost()), execution_mode="agent_led"
    )

    assert curated.finish(external_id, outcome="satisfied").run.state == "completed"
    counts = _counts(started.run.id)
    assert all(counts.values()), counts
    assert curated.finish(external_id, outcome="satisfied").run.state == "completed"
    assert _counts(started.run.id) == counts


def test_checked_evidence_is_reused(promotion_config) -> None:
    curated, started, _external_id = _prepare_sealed_coverage_review(
        _agent_led(promotion_config, _HonestHost()), execution_mode="agent_led"
    )
    first = curated.evidence_service().prepare(started.run.id)
    counts = _counts(started.run.id)
    assert first.coverage_status == "sufficient"
    assert curated.evidence_service().prepare(started.run.id) == first
    assert _counts(started.run.id) == counts


@pytest.mark.parametrize("outcome", ["satisfied", "partial"])
def test_finish_waits_for_an_unavailable_model(
    promotion_config, monkeypatch, outcome: str
) -> None:
    config = replace(
        promotion_config,
        host_artifact_supplier=None,
        generative_url="http://127.0.0.1:8002/v1",
        generative_model="chat",
    )
    curated, started, external_id = _prepare_sealed_coverage_review(
        config, execution_mode="autonomous_local"
    )
    monkeypatch.setattr(
        "firecrawl_skill.research_store.curated_evidence_service.model_gateway.probe_local",
        lambda *_args, **_kwargs: {"status": "unavailable", "error": "offline"},
    )

    with pytest.raises(CuratedRunError, match="run the same command again later"):
        curated.finish(external_id, outcome=outcome)

    assert not any(_counts(started.run.id).values())
    assert curated.run_service.status(run_id=started.run.id).state == "coverage_review"


_RETENTION_QUESTION = "How long are deleted backups retained?"
_RETENTION_ANSWER = "retains deleted backups for 37 days"
_PRICE_QUESTION = "What does the enterprise plan cost per seat?"


def _long_page() -> str:
    """Build a page whose answer sits well past its opening passages."""

    filler = "This section covers general setup and navigation of the console. " * 40
    sections = [f"## Section {index}\n\n{filler}" for index in range(30)]
    sections[24] = (
        f"## Backup retention\n\nThe service {_RETENTION_ANSWER}, after which "
        "they are purged."
    )
    return "# Product manual\n\n" + "\n\n".join(sections)


def _packet_and_ledger(curated, run_id: UUID) -> tuple[dict, dict]:
    with curated.run_service.uow_factory() as uow:
        packet = uow.evidence_packets.get_evidence_packet(run_id)
        assert packet is not None
        snapshot = uow.coverage.get_snapshot(run_id, packet.coverage_revision)
    assert snapshot is not None
    return packet.payload, snapshot["ledger"]


def _question_statuses(ledger: dict) -> list[str]:
    return sorted(
        item["status"] for item in ledger["items"] if item["item_type"] == "question"
    )


def _curated_answer_run(promotion_config, supplier, questions):
    return _prepare_sealed_coverage_review(
        _agent_led(promotion_config, supplier),
        execution_mode="agent_led",
        page=_long_page(),
        questions=questions,
    )


def test_answer_deep_in_a_long_page_is_found_and_cited(promotion_config) -> None:
    curated, started, external_id = _curated_answer_run(
        promotion_config,
        _HonestHost({_RETENTION_QUESTION: _RETENTION_ANSWER}),
        (_RETENTION_QUESTION,),
    )

    assert curated.finish(external_id, outcome="satisfied").run.state == "completed"

    packet, ledger = _packet_and_ledger(curated, started.run.id)
    cited = {
        passage_id
        for binding in packet["claim_evidence_bindings"]
        for passage_id in binding["passage_ids"]
    }
    cited_text = [p["text"] for p in packet["passages"] if p["passage_id"] in cited]
    assert len(cited_text) == 1
    assert _RETENTION_ANSWER in cited_text[0]
    assert ledger["overall_status"] == "sufficient"


def test_partly_answered_run_reports_the_gap_and_cannot_finish_satisfied(
    promotion_config,
) -> None:
    curated, started, external_id = _curated_answer_run(
        promotion_config,
        _HonestHost({_RETENTION_QUESTION: _RETENTION_ANSWER}),
        (_RETENTION_QUESTION, _PRICE_QUESTION),
    )

    with pytest.raises(CuratedRunError, match="coverage: partial"):
        curated.finish(external_id, outcome="satisfied")

    packet, ledger = _packet_and_ledger(curated, started.run.id)
    assert len(packet["claims"]) == 1
    assert _question_statuses(ledger) == ["acquired", "satisfied"]
    unanswered = [i for i in ledger["items"] if i["status"] != "satisfied"]
    assert [i["remaining_gap"] for i in unanswered] == [
        "No supplied passage answers this question."
    ]
    assert packet["unresolved_items"] == [i["coverage_item_id"] for i in unanswered]
    assert curated.run_service.status(run_id=started.run.id).state == "coverage_review"
    assert curated.finish(external_id, outcome="partial").run.state == "partial"


def test_a_run_with_no_answers_can_only_finish_as_partial(promotion_config) -> None:
    curated, started, external_id = _curated_answer_run(
        promotion_config, _HonestHost({}), (_PRICE_QUESTION,)
    )

    with pytest.raises(CuratedRunError, match="do not answer every research question"):
        curated.finish(external_id, outcome="satisfied")

    packet, ledger = _packet_and_ledger(curated, started.run.id)
    assert packet["claims"] == []
    assert _question_statuses(ledger) == ["acquired"]
    assert curated.finish(external_id, outcome="partial").run.state == "partial"


def test_answer_the_evidence_does_not_support_is_not_counted(promotion_config) -> None:
    supplier = _HonestHost({_RETENTION_QUESTION: _RETENTION_ANSWER})
    supplier.binding_status = "unsupported"
    curated, started, external_id = _curated_answer_run(
        promotion_config, supplier, (_RETENTION_QUESTION,)
    )

    with pytest.raises(CuratedRunError, match="do not answer every research question"):
        curated.finish(external_id, outcome="satisfied")

    _packet, ledger = _packet_and_ledger(curated, started.run.id)
    assert _question_statuses(ledger) == ["acquired"]
    assert ledger["overall_status"] != "sufficient"
