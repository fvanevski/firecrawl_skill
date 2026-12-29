"""Curated synthesis and answer quality on PostgreSQL."""

from __future__ import annotations

import json
from dataclasses import replace
from uuid import UUID, uuid4

import pytest
from asset_promotion_test_support import TEST_DSN, _mark_run_index_complete
from psycopg import sql

from firecrawl_skill.model_gateway import StructuredResult, schema_errors
from firecrawl_skill.research_store.acquisition.models import ScrapeTransportResult
from firecrawl_skill.research_store.composition import (
    build_curated_run_service,
    build_fscrape_service,
)
from firecrawl_skill.research_store.curated_synthesis_service import (
    CuratedSynthesisError,
)
from firecrawl_skill.research_store.fscrape_contract import FScrapeRequest
from firecrawl_skill.research_store.postgres import connect
from firecrawl_skill.research_store.workflow_service import WorkflowBoundaryError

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


class _SchemaValidHostSupplier:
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
            "source_passage_id": source,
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
            fallback = data["passages"][0]["passage_id"]
            payload = {
                "evaluations": [
                    {
                        "claim_id": claim["claim_id"],
                        "semantic_status": self.binding_status,
                        "bindings": [
                            {
                                "passage_ids": claim.get("required_passage_ids")
                                or [fallback],
                                "relationship": (
                                    "supports"
                                    if self.binding_status == "supported"
                                    else "context"
                                ),
                                "confidence": 1.0,
                                "uncertainty": "",
                            }
                        ],
                    }
                    for claim in data["claims"]
                ]
            }
        elif stage == "outline":
            binding_by_claim = {
                item["claim_id"]: item for item in data.get("bindings", [])
            }
            payload = {
                "schema_version": "synthesis-outline-v1",
                "run_id": data["run_id"],
                "evidence_packet_revision": data["evidence_packet_revision"],
                "outline_sections": [
                    {
                        "section_id": "findings",
                        "title": "Findings",
                        "claims": [
                            {
                                "claim_id": claim["claim_id"],
                                "statement": claim["statement"],
                                "section_role": "primary",
                                "required_passage_ids": binding_by_claim[
                                    claim["claim_id"]
                                ]["passage_ids"],
                            }
                            for claim in data["claims"]
                        ],
                    }
                ],
                "unsupported_claims": [],
            }
        elif stage == "draft":
            binding_by_claim = {
                item["claim_id"]: item for item in data.get("bindings", [])
            }
            payload = {
                "schema_version": "synthesis-draft-v1",
                "run_id": data["run_id"],
                "evidence_packet_revision": data["evidence_packet_revision"],
                "report_sections": [
                    {
                        "section_id": "findings",
                        "title": "Findings",
                        "body": "The authoritative source states the integration fact.",
                        "claim_references": [
                            {
                                "claim_id": claim["claim_id"],
                                "passage_ids": binding_by_claim[claim["claim_id"]][
                                    "passage_ids"
                                ],
                                "relationship": binding_by_claim[claim["claim_id"]][
                                    "relationship"
                                ],
                            }
                            for claim in data["claims"]
                        ],
                    }
                ],
                "unsupported_claims": [],
                "limitations": [],
            }
        elif stage == "citation_pass":
            validation_results = [
                {
                    "section_id": section["section_id"],
                    "claim_id": reference["claim_id"],
                    "passage_ids": reference["passage_ids"],
                    "status": "valid",
                    "issue": "",
                }
                for section in data["draft_sections"]
                for reference in section.get("claim_references", [])
            ]
            payload = {
                "schema_version": "synthesis-citation-pass-v1",
                "run_id": data["run_id"],
                "evidence_packet_revision": data["evidence_packet_revision"],
                "draft_revision": 1,
                "pass_status": "passed",
                "validation_results": validation_results,
                "invented_citations": [],
                "unsupported_claims": [],
                "entailment_mismatches": [],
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
    _mark_run_index_complete(started.run.id)
    current = curated.run_service.status(run_id=started.run.id)
    assert current.state == "indexing"
    curated.run_service.transition(
        started.run.id,
        "coverage_review",
        expected_revision=current.lifecycle_revision,
        idempotency_key=f"issue300:index-complete:{external_id}",
        actor_type="integration-test",
        reason="all test index jobs are complete",
    )
    spec = _research_spec(execution_mode=execution_mode, questions=questions)
    curated.run_service.record_research_spec(
        started.run.id,
        spec,
        revision=1,
        idempotency_key=f"issue300:spec:{external_id}",
    )
    return curated, started, external_id


def test_curated_operator_path_builds_evidence_five_stages_then_finishes(
    promotion_config,
) -> None:
    supplier = _SchemaValidHostSupplier()
    config = replace(
        promotion_config,
        host_artifact_supplier=supplier,
        generative_model="host-model-placeholder",
    )
    curated, started, external_id = _prepare_sealed_coverage_review(
        config, execution_mode="agent_led"
    )

    result = curated.synthesize(external_id)
    assert result["state"] == "validating"
    assert result["finished"] is False
    assert result["evidence"]["mode"] == "prepared"
    assert result["synthesis"]["overall_status"] == "completed"

    with connect(TEST_DSN) as connection, connection.cursor() as cursor:
        assert _count_for_run(cursor, "evidence_packets", started.run.id) >= 1
        assert _count_for_run(cursor, "research_claims", started.run.id) >= 1
        assert _count_for_run(cursor, "claim_evidence_links", started.run.id) >= 1
        cursor.execute(
            """SELECT stage_name,stage_status,semantic_call_id,semantic_artifact_id
                 FROM synthesis_stages WHERE run_id=%s ORDER BY stage_name""",
            (started.run.id,),
        )
        stages = cursor.fetchall()
        assert {row[0] for row in stages} == {
            "outline",
            "binding",
            "draft",
            "citation_pass",
            "validation",
        }
        assert all(row[1] == "completed" for row in stages)
        semantic_by_stage = {row[0]: (row[2], row[3]) for row in stages}
        assert all(semantic_by_stage[name][0] for name in ("draft", "citation_pass"))
        assert all(semantic_by_stage[name][1] for name in ("draft", "citation_pass"))

    finished = curated.finish(external_id, outcome="satisfied")
    assert finished.run.state == "completed"


def test_unavailable_local_endpoint_has_no_evidence_or_semantic_side_effects(
    promotion_config,
    monkeypatch,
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
        "firecrawl_skill.research_store.curated_synthesis_service.model_gateway.probe_local",
        lambda *_args, **_kwargs: {"status": "unavailable", "error": "offline"},
    )

    with pytest.raises(CuratedSynthesisError, match="unavailable before semantic work"):
        curated.synthesize(external_id)

    with connect(TEST_DSN) as connection, connection.cursor() as cursor:
        for table in ("evidence_packets", "semantic_calls", "synthesis_stages"):
            assert _count_for_run(cursor, table, started.run.id) == 0
    assert curated.run_service.status(run_id=started.run.id).state == "coverage_review"


def test_repeated_successful_synthesize_reuses_authority_without_duplication(
    promotion_config,
) -> None:
    supplier = _SchemaValidHostSupplier()
    config = replace(
        promotion_config,
        host_artifact_supplier=supplier,
        generative_model="host-model-placeholder",
    )
    curated, started, external_id = _prepare_sealed_coverage_review(
        config, execution_mode="agent_led"
    )

    first = curated.synthesize(external_id)
    assert first["state"] == "validating"
    assert first["evidence"]["mode"] == "prepared"

    def counts() -> dict[str, int]:
        with connect(TEST_DSN) as connection, connection.cursor() as cursor:
            return {
                table: _count_for_run(cursor, table, started.run.id)
                for table in (
                    "evidence_packets",
                    "research_claims",
                    "claim_evidence_links",
                    "semantic_calls",
                    "semantic_artifacts",
                    "synthesis_stages",
                )
            }

    before = counts()
    second = curated.synthesize(external_id)
    after = counts()

    assert second["state"] == "validating"
    assert second["evidence"]["mode"] == "reused"
    assert second["stale_stage_reset_count"] == 0
    assert second["synthesis"]["overall_status"] == "completed"
    assert {item["status"] for item in second["synthesis"]["stages"].values()} == {
        "skipped"
    }
    assert after == before


def test_stale_stage_pointers_are_reset_without_deleting_semantic_history(
    promotion_config,
) -> None:
    supplier = _SchemaValidHostSupplier()
    config = replace(
        promotion_config,
        host_artifact_supplier=supplier,
        generative_model="host-model-placeholder",
    )
    curated, started, external_id = _prepare_sealed_coverage_review(
        config, execution_mode="agent_led"
    )
    first = curated.synthesize(external_id)
    assert first["state"] == "validating"
    service = curated.synthesis_service
    assert service is not None and hasattr(service, "_reset_stale_stages")

    with service.uow_factory() as uow:
        packet = uow.evidence_packets.get_evidence_packet(started.run.id)
        assert packet is not None
        next_revision = int(packet.packet_revision) + 1
        uow.evidence_packets.persist_evidence_packet(
            started.run.id,
            packet.research_spec_id,
            packet.coverage_revision,
            next_revision,
            packet.payload,
        )

    with connect(TEST_DSN) as connection, connection.cursor() as cursor:
        semantic_calls_before = _count_for_run(cursor, "semantic_calls", started.run.id)
        semantic_artifacts_before = _count_for_run(
            cursor, "semantic_artifacts", started.run.id
        )

    reset_count = service._reset_stale_stages(
        started.run.id, packet_revision=next_revision, model_name=""
    )
    assert reset_count == 5

    with connect(TEST_DSN) as connection, connection.cursor() as cursor:
        cursor.execute(
            """SELECT stage_name,stage_status,evidence_packet_revision,
                      semantic_call_id,semantic_artifact_id,artifact
                 FROM synthesis_stages WHERE run_id=%s ORDER BY stage_name""",
            (started.run.id,),
        )
        rows = cursor.fetchall()
        assert len(rows) == 5
        assert all(row[1] == "pending" for row in rows)
        assert all(int(row[2]) == next_revision for row in rows)
        assert all(row[3] is None and row[4] is None and row[5] is None for row in rows)
        assert (
            _count_for_run(cursor, "semantic_calls", started.run.id)
            == semantic_calls_before
        )
        assert (
            _count_for_run(cursor, "semantic_artifacts", started.run.id)
            == semantic_artifacts_before
        )


def test_same_packet_with_stale_stage_fingerprint_is_reset(
    promotion_config,
) -> None:
    supplier = _SchemaValidHostSupplier()
    config = replace(
        promotion_config,
        host_artifact_supplier=supplier,
        generative_model="host-model-placeholder",
    )
    curated, started, external_id = _prepare_sealed_coverage_review(
        config, execution_mode="agent_led"
    )
    first = curated.synthesize(external_id)
    assert first["state"] == "validating"
    service = curated.synthesis_service
    assert service is not None and hasattr(service, "_reset_stale_stages")

    with service.uow_factory() as uow:
        packet = uow.evidence_packets.get_evidence_packet(started.run.id)
        assert packet is not None
        packet_revision = int(packet.packet_revision)

    with connect(TEST_DSN) as connection, connection.cursor() as cursor:
        cursor.execute(
            "UPDATE synthesis_stages SET model_name='obsolete-model' WHERE run_id=%s",
            (started.run.id,),
        )
        connection.commit()

    reset_count = service._reset_stale_stages(
        started.run.id, packet_revision=packet_revision, model_name=""
    )
    assert reset_count == 5

    with connect(TEST_DSN) as connection, connection.cursor() as cursor:
        cursor.execute(
            """SELECT stage_status,model_name,prompt_version,schema_version,
                      semantic_call_id,semantic_artifact_id,artifact
                 FROM synthesis_stages WHERE run_id=%s""",
            (started.run.id,),
        )
        rows = cursor.fetchall()
        assert len(rows) == 5
        assert all(row[0] == "pending" for row in rows)
        assert all(row[1] == "" for row in rows)
        assert all(row[2] == "synthesis-v1" and int(row[3]) == 1 for row in rows)
        assert all(row[4] is None and row[5] is None and row[6] is None for row in rows)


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
    with curated.synthesis_service.uow_factory() as uow:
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
    config = replace(
        promotion_config,
        host_artifact_supplier=supplier,
        generative_model="host-model-placeholder",
    )
    return _prepare_sealed_coverage_review(
        config, execution_mode="agent_led", page=_long_page(), questions=questions
    )


def test_answer_deep_in_a_long_page_is_found_and_cited(promotion_config) -> None:
    curated, started, external_id = _curated_answer_run(
        promotion_config,
        _SchemaValidHostSupplier({_RETENTION_QUESTION: _RETENTION_ANSWER}),
        (_RETENTION_QUESTION,),
    )

    result = curated.synthesize(external_id)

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
    assert result["next_action"].endswith("--outcome satisfied")
    assert curated.finish(external_id, outcome="satisfied").run.state == "completed"


def test_partly_answered_run_reports_the_gap_and_cannot_finish_satisfied(
    promotion_config,
) -> None:
    curated, started, external_id = _curated_answer_run(
        promotion_config,
        _SchemaValidHostSupplier({_RETENTION_QUESTION: _RETENTION_ANSWER}),
        (_RETENTION_QUESTION, _PRICE_QUESTION),
    )

    result = curated.synthesize(external_id)

    packet, ledger = _packet_and_ledger(curated, started.run.id)
    assert len(packet["claims"]) == 1
    assert _question_statuses(ledger) == ["acquired", "satisfied"]
    unanswered = [i for i in ledger["items"] if i["status"] != "satisfied"]
    assert [i["remaining_gap"] for i in unanswered] == [
        "No supplied passage answers this question."
    ]
    assert packet["unresolved_items"] == [i["coverage_item_id"] for i in unanswered]
    assert result["evidence"]["coverage_status"] == "partial"
    assert result["next_action"].endswith("--outcome partial")
    with pytest.raises(WorkflowBoundaryError, match="sufficient"):
        curated.finish(external_id, outcome="satisfied")
    assert curated.run_service.status(run_id=started.run.id).state == "validating"

    # A repeated call reuses the packet and must still report the gap.
    repeated = curated.synthesize(external_id)
    assert repeated["evidence"]["mode"] == "reused"
    assert repeated["next_action"].endswith("--outcome partial")
    assert curated.finish(external_id, outcome="partial").run.state == "partial"


def test_run_with_no_answers_stops_before_writing_a_report(promotion_config) -> None:
    curated, started, external_id = _curated_answer_run(
        promotion_config, _SchemaValidHostSupplier({}), (_PRICE_QUESTION,)
    )

    with pytest.raises(CuratedSynthesisError, match="none of the research questions"):
        curated.synthesize(external_id)

    packet, ledger = _packet_and_ledger(curated, started.run.id)
    assert packet["claims"] == []
    assert _question_statuses(ledger) == ["acquired"]
    assert curated.finish(external_id, outcome="partial").run.state == "partial"


def test_answer_the_evidence_does_not_support_is_not_counted(promotion_config) -> None:
    supplier = _SchemaValidHostSupplier({_RETENTION_QUESTION: _RETENTION_ANSWER})
    supplier.binding_status = "unsupported"
    curated, started, external_id = _curated_answer_run(
        promotion_config, supplier, (_RETENTION_QUESTION,)
    )

    with pytest.raises(CuratedSynthesisError, match="none of the research questions"):
        curated.synthesize(external_id)

    _packet, ledger = _packet_and_ledger(curated, started.run.id)
    assert _question_statuses(ledger) == ["acquired"]
    assert ledger["overall_status"] != "sufficient"


class _DraftingHost(_SchemaValidHostSupplier):
    """Overstate in the first drafts, and judge drafts by the supplied passages."""

    SUPPORTED = "The persisted source explicitly states the issue 300 integration fact."
    INVENTED = "The fact was first published in 1986."

    def __init__(self, *, bad_drafts: int) -> None:
        super().__init__()
        self.bad_drafts = bad_drafts
        self.drafts: list[dict] = []
        self.checks: list[dict] = []

    def supply(self, *, semantic_context, schema, **call_kwargs):
        stage = str(semantic_context["stage"])
        data = json.loads(call_kwargs["user_prompt"])
        result = super().supply(
            semantic_context=semantic_context, schema=schema, **call_kwargs
        )
        if stage == "draft":
            self.drafts.append(data)
            body = self.SUPPORTED
            if len(self.drafts) <= self.bad_drafts:
                body = f"{body} {self.INVENTED}"
            result.value["report_sections"][0]["body"] = body
        elif stage == "citation_pass":
            self.checks.append(data)
            result.value["draft_revision"] = data["draft_revision"]
            texts = {
                item["passage_id"]: " ".join(item["text"].split())
                for item in data["passages"]
            }
            for section in data["draft_sections"]:
                for verdict in result.value["validation_results"]:
                    cited = " ".join(texts[item] for item in verdict["passage_ids"])
                    if self.INVENTED in section["body"] and self.INVENTED not in cited:
                        verdict["status"] = "entailment_mismatch"
                        verdict["issue"] = f"Not in the passage: {self.INVENTED}"
        return result


def test_rejected_draft_is_rewritten_with_the_objections_and_then_finishes(
    promotion_config,
) -> None:
    supplier = _DraftingHost(bad_drafts=1)
    curated, started, external_id = _prepare_sealed_coverage_review(
        replace(
            promotion_config,
            host_artifact_supplier=supplier,
            generative_model="host-model-placeholder",
        ),
        execution_mode="agent_led",
    )

    result = curated.synthesize(external_id)

    assert result["synthesis"]["overall_status"] == "completed"
    first, second = supplier.drafts
    assert "citation_issues" not in first
    (issue,) = second["citation_issues"]
    assert issue["section_id"] == "findings"
    assert supplier.INVENTED in issue["issue"]
    assert supplier.INVENTED in second["previous_draft_sections"][0]["body"]
    assert [item["draft_revision"] for item in supplier.checks] == [1, 2]
    finished = curated.finish(external_id, outcome="satisfied")
    assert finished.run.state == "completed"


def test_drafting_stops_after_the_last_allowed_draft_is_rejected(
    promotion_config,
) -> None:
    supplier = _DraftingHost(bad_drafts=99)
    curated, started, external_id = _prepare_sealed_coverage_review(
        replace(
            promotion_config,
            host_artifact_supplier=supplier,
            generative_model="host-model-placeholder",
        ),
        execution_mode="agent_led",
    )

    result = curated.synthesize(external_id)
    assert result["synthesis"]["overall_status"] == "failed"
    assert "unresolved validation results" in result["synthesis"]["error"]
    assert result["state"] == "synthesizing"
    assert len(supplier.drafts) == 5
    assert len(supplier.checks) == 5

    # Trying again may re-check the last draft, but must not start writing anew.
    again = curated.synthesize(external_id)
    assert again["synthesis"]["overall_status"] == "failed"
    assert len(supplier.drafts) == 5
    with curated.uow_factory() as uow:
        rejected = uow.synthesis_stages.list_rejected_citation_checks(
            started.run.id,
            uow.synthesis_stages.get_synthesis_stage(started.run.id, "draft")[
                "evidence_packet_revision"
            ],
        )
    assert {item["draft_revision"] for item in rejected} == {1, 2, 3, 4, 5}


class _MiscitingHost(_SchemaValidHostSupplier):
    """Add a section whose citation contradicts the evidence, in early drafts."""

    def __init__(self, *, bad_drafts: int) -> None:
        super().__init__()
        self.bad_drafts = bad_drafts
        self.drafts: list[dict] = []

    def supply(self, *, semantic_context, schema, **call_kwargs):
        result = super().supply(
            semantic_context=semantic_context, schema=schema, **call_kwargs
        )
        if semantic_context["stage"] == "draft":
            self.drafts.append(json.loads(call_kwargs["user_prompt"]))
            if len(self.drafts) <= self.bad_drafts:
                sections = result.value["report_sections"]
                reference = sections[0]["claim_references"][0]
                sections.append(
                    {
                        "section_id": "miscited",
                        "title": "Miscited",
                        "body": "The authoritative source states the integration fact.",
                        "claim_references": [
                            {**reference, "relationship": "contradicts"}
                        ],
                    }
                )
        elif semantic_context["stage"] == "citation_pass":
            data = json.loads(call_kwargs["user_prompt"])
            result.value["draft_revision"] = data["draft_revision"]
        return result


def test_run_finishes_after_a_draft_cites_evidence_wrongly(promotion_config) -> None:
    supplier = _MiscitingHost(bad_drafts=1)
    curated, _started, external_id = _prepare_sealed_coverage_review(
        replace(
            promotion_config,
            host_artifact_supplier=supplier,
            generative_model="host-model-placeholder",
        ),
        execution_mode="agent_led",
    )

    rejected = curated.synthesize(external_id)
    assert rejected["synthesis"]["stages"]["draft"]["status"] == "failed"
    assert "relationship: must equal 'supports'" in rejected["synthesis"]["error"]

    result = curated.synthesize(external_id)

    assert result["synthesis"]["overall_status"] == "completed"
    finished = curated.finish(external_id, outcome="satisfied")
    assert finished.run.state == "completed"


def test_each_citation_alternative_in_the_draft_schema_stands_alone(
    promotion_config,
) -> None:
    """Some servers enforce only the alternatives and drop the rules beside them."""
    schemas = []

    class Host(_SchemaValidHostSupplier):
        def supply(self, *, semantic_context, schema, **call_kwargs):
            if semantic_context["stage"] == "draft":
                schemas.append(schema)
            return super().supply(
                semantic_context=semantic_context, schema=schema, **call_kwargs
            )

    curated, _started, external_id = _prepare_sealed_coverage_review(
        replace(
            promotion_config,
            host_artifact_supplier=Host(),
            generative_model="host-model-placeholder",
        ),
        execution_mode="agent_led",
    )
    curated.synthesize(external_id)

    reference = schemas[0]["properties"]["report_sections"]["items"]["properties"][
        "claim_references"
    ]["items"]
    (alternative,) = reference["oneOf"]
    good = {
        "claim_id": alternative["properties"]["claim_id"]["const"],
        "passage_ids": alternative["properties"]["passage_ids"]["items"]["enum"],
        "relationship": "supports",
    }
    assert schema_errors(good, alternative) == []
    for name in good:
        partial = {key: value for key, value in good.items() if key != name}
        assert schema_errors(partial, alternative) != []
    assert schema_errors({**good, "note": "extra"}, alternative) != []
    assert schema_errors("not an object", alternative) != []
