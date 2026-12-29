"""The public `fresearch` commands and schemas."""

from __future__ import annotations
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4
import pytest
from firecrawl_skill.research_store.completion_provenance import (
    CompletionProvenanceError,
    HostHandoffCompletionProvenance,
)
from firecrawl_skill.research_store.orchestrator import SynthesisStage
from firecrawl_skill.research_store.research_controller import (
    ResearchWorkflowController,
)
from firecrawl_skill.research_store.research_controller_cli import (
    _exit_code,
    build_parser,
)
from firecrawl_skill.research_store.research_controller_contract import (
    DELIVERY_HOST_HANDOFF,
    DISPOSITION_BLOCKED,
    RESULT_SCHEMA_VERSION,
    ControllerBlockedError,
)
from firecrawl_skill.research_store.run_service import RunStatus
import os
import subprocess


ROOT = Path(__file__).resolve().parents[2]


PUBLIC_ID = "fr_00000000000000000000000000000001"


def _completed_status() -> RunStatus:
    return RunStatus(
        id=UUID("00000000-0000-0000-0000-000000000001"),
        external_id=PUBLIC_ID,
        state="completed",
        lifecycle_revision=8,
        reopened_from_revision=None,
        execution_mode="deterministic_debug",
        objective="issue314 completed handoff authority",
        declared_outcome=None,
        completed_at=None,
        error=None,
    )


def test_one_normal_smart_entrypoint_and_public_controller_parser() -> None:
    skill = (ROOT / "SKILL.md").read_text(encoding="utf-8")
    assert "scripts/fresearch run" in skill
    assert 'scripts/fsearch_smart" "<topic>' not in skill
    for forbidden in (
        "scripts/frun prepare",
        "scripts/frun seal-acquisition",
        "scripts/frun resume",
        "scripts/frun synthesize",
        "candidate-budget checks",
    ):
        assert forbidden not in skill

    parser = build_parser()
    run = parser.parse_args(["run", "objective"])
    assert run.delivery_mode == DELIVERY_HOST_HANDOFF
    assert parser.parse_args(["continue", "fr_" + "a" * 32]).command == "continue"
    assert parser.parse_args(["result", "fr_" + "a" * 32]).command == "result"


def test_result_and_handoff_schemas_are_current() -> None:
    result = json.loads(
        (ROOT / "schemas/research-workflow/research-result-v3.json").read_text(
            encoding="utf-8"
        )
    )
    handoff = json.loads(
        (ROOT / "schemas/research-workflow/research-handoff-v1.json").read_text(
            encoding="utf-8"
        )
    )
    assert RESULT_SCHEMA_VERSION == "research-result-v3"
    assert result["properties"]["run_id"]["pattern"].startswith("^fr_")
    assert {"delivery_mode", "handoff"} <= set(result["required"])
    assert handoff["properties"]["run_id"]["pattern"].startswith("^fr_")
    assert "citation_ready" in handoff["required"]
    assert result["properties"]["handoff"]["anyOf"][1]["$ref"] == (
        "research-handoff-v1.json"
    )
    authority_properties = handoff["properties"]["authority"]["properties"]
    for internal in (
        "source_membership_sha256",
        "membership_seal_id",
        "evidence_packet_id",
    ):
        assert internal not in authority_properties


def test_host_handoff_completion_fields_are_exact_and_tamper_evident() -> None:
    provenance = HostHandoffCompletionProvenance(
        run_id=uuid4(),
        membership_seal_id=uuid4(),
        membership_seal_revision=3,
        source_manifest_sha256="a" * 64,
        evidence_packet_id=uuid4(),
        evidence_packet_revision=7,
        evidence_packet_sha256="b" * 64,
        coverage_revision=11,
        coverage_snapshot_sha256="d" * 64,
        handoff_authority_sha256="c" * 64,
        claim_count=4,
        binding_count=6,
    )

    fields = provenance.completion_fields()
    audit = fields["completion_provenance"]
    assert fields["source_manifest_sha256"] == "a" * 64
    assert fields["answer_sha256"] == "c" * 64
    assert fields["coverage_revision"] == 11
    assert fields["provenance_type"] == "authoritative"
    assert audit["schema_version"] == "completion-provenance-v2"
    assert audit["delivery_mode"] == "host_handoff"
    assert audit["evidence_packet_revision"] == 7
    assert audit["evidence_packet_sha256"] == "b" * 64
    assert audit["coverage_revision"] == 11
    assert audit["coverage_snapshot_sha256"] == "d" * 64
    assert audit["handoff_authority_sha256"] == "c" * 64
    provenance.assert_matches_completion(fields)

    tampered = {**fields, "answer_sha256": "d" * 64}
    with pytest.raises(CompletionProvenanceError, match="answer_sha256"):
        provenance.assert_matches_completion(tampered)


def test_host_handoff_skips_full_prose_and_preserves_validation_transition() -> None:
    transitions: list[dict[str, object]] = []

    class Runs:
        evidence_service = object()

        def transition(self, run_id, next_state, **kwargs):
            transitions.append({"run_id": run_id, "next_state": next_state, **kwargs})

    runs: Any = Runs()
    config: Any = SimpleNamespace()
    stage = SynthesisStage(runs, config, evidence_service=object())
    run_id = uuid4()
    result = stage.execute(
        run_id,
        7,
        4,
        "synthesizing",
        {"evidence_packet_revision": 3, "delivery_mode": "host_handoff"},
    )
    assert result.error is None
    assert transitions[0]["next_state"] == "validating"
    assert "skipped redundant full-prose synthesis" in result.summary


def test_completed_status_without_verifiable_handoff_is_blocked() -> None:
    controller: Any = object.__new__(ResearchWorkflowController)
    controller.run_service = SimpleNamespace(
        status=lambda **_kwargs: _completed_status()
    )
    controller._handoff_ready = lambda _status_value: False

    directive = controller.status(PUBLIC_ID)

    assert directive.disposition == DISPOSITION_BLOCKED
    assert directive.action_kind == "inspect_blocker"
    assert directive.result_ready is False
    assert directive.handoff_ready is False
    assert directive.objective_satisfied is False
    assert any(
        "no verifiable canonical handoff" in item for item in directive.diagnostics
    )


def test_completed_result_without_verifiable_handoff_is_blocked() -> None:
    controller: Any = object.__new__(ResearchWorkflowController)
    controller.run_service = SimpleNamespace(
        status=lambda **_kwargs: _completed_status()
    )
    controller._handoff_ready = lambda _status_value: False
    controller._load_policy = lambda _status_value: SimpleNamespace(
        delivery_mode="host_handoff"
    )
    controller._build_public_handoff = lambda *_args, **_kwargs: (_ for _ in ()).throw(
        ControllerBlockedError(
            "completed lifecycle is not backed by a sufficient "
            "EvidencePacket-bound coverage snapshot"
        )
    )
    controller._searched_questions_as_written = lambda _status_value: False
    controller._searches_that_never_ran = lambda _status_value: []
    controller._source_compliance = lambda _status_value: None

    result = controller.result(PUBLIC_ID)

    assert result.lifecycle_state == "completed"
    assert result.disposition == DISPOSITION_BLOCKED
    assert result.result_ready is False
    assert result.handoff_ready is False
    assert result.objective_satisfied is False
    assert result.handoff is None
    assert any(
        "EvidencePacket-bound coverage snapshot" in item for item in result.diagnostics
    )


def test_completed_blocked_directive_uses_non_resumable_exit_status() -> None:
    assert (
        _exit_code(
            {
                "schema_version": "workflow-directive-v2",
                "lifecycle_state": "completed",
                "disposition": DISPOSITION_BLOCKED,
                "result_ready": False,
                "handoff_ready": False,
            }
        )
        == 1
    )


SCHEMA_ROOT = ROOT / "schemas" / "research-workflow"


RUN_ID = "fr_00000000000000000000000000000001"


ACTION_ID = "oa_00000000000000000000000000000001"


SUBJECT_ID = "00000000-0000-0000-0000-000000000001"


def test_fresearch_operator_surface_accepts_only_high_level_human_inputs() -> None:
    parser = build_parser()

    approve = vars(
        parser.parse_args(
            [
                "approve",
                ACTION_ID,
                "--reason",
                "human approval",
                "--authorized-by",
                "operator@example.test",
            ]
        )
    )
    assert approve == {
        "command": "approve",
        "action_id": ACTION_ID,
        "reason": "human approval",
        "authorized_by": "operator@example.test",
    }

    curate = vars(
        parser.parse_args(
            [
                "curate",
                ACTION_ID,
                "--retain",
                SUBJECT_ID,
                "--reject-rest",
                "--reason",
                "curated evidence",
                "--authorized-by",
                "operator@example.test",
            ]
        )
    )
    assert curate == {
        "command": "curate",
        "action_id": ACTION_ID,
        "retain": [SUBJECT_ID],
        "reject_rest": True,
        "reason": "curated evidence",
        "authorized_by": "operator@example.test",
    }

    resolve = vars(
        parser.parse_args(
            [
                "resolve",
                ACTION_ID,
                "--accept-proposed-intent",
                "--reason",
                "human accepts the exact proposed interpretation",
                "--authorized-by",
                "operator@example.test",
            ]
        )
    )
    assert resolve == {
        "command": "resolve",
        "action_id": ACTION_ID,
        "accept_proposed_intent": True,
        "reason": "human accepts the exact proposed interpretation",
        "authorized_by": "operator@example.test",
    }

    fork = vars(
        parser.parse_args(
            [
                "fork",
                ACTION_ID,
                "revised",
                "objective",
                "--reason",
                "human scope change",
                "--authorized-by",
                "operator@example.test",
            ]
        )
    )
    assert fork == {
        "command": "fork",
        "action_id": ACTION_ID,
        "revised_objective": ["revised", "objective"],
        "reason": "human scope change",
        "authorized_by": "operator@example.test",
    }

    forbidden_generated_parameters = (
        "--check-id",
        "--limit-name",
        "--lifecycle-revision",
        "--fingerprint",
        "--research-spec-id",
    )
    for flag in forbidden_generated_parameters:
        with pytest.raises(SystemExit):
            parser.parse_args(
                [
                    "approve",
                    ACTION_ID,
                    "--reason",
                    "approval",
                    "--authorized-by",
                    "operator@example.test",
                    flag,
                    "generated-value",
                ]
            )


def test_fresearch_operator_surface_preserves_public_run_and_action_identities() -> (
    None
):
    parser = build_parser()
    assert parser.parse_args(["continue", RUN_ID]).run_id == RUN_ID
    assert parser.parse_args(["action", ACTION_ID]).action_id == ACTION_ID
    curated = parser.parse_args(["run", "objective", "--curated"])
    assert curated.curated is True


def test_public_action_identity_is_canonical_lowercase() -> None:
    from firecrawl_skill.research_store.operator_action_service import (
        validate_public_action_id,
    )

    assert validate_public_action_id(ACTION_ID) == ACTION_ID
    with pytest.raises(ValueError, match="public oa_<uuid>"):
        validate_public_action_id("oa_A0000000000000000000000000000001")


def test_operator_action_schema_exposes_no_generated_internal_authority() -> None:
    schema = json.loads(
        (SCHEMA_ROOT / "operator-action-v1.json").read_text(encoding="utf-8")
    )
    assert schema["properties"]["schema_version"]["const"] == "operator-action-v1"
    assert schema["properties"]["action_id"]["pattern"].startswith("^oa_")
    assert schema["properties"]["run_id"]["pattern"].startswith("^fr_")
    assert "semantic_resolution_required" in schema["properties"]["kind"]["enum"]
    assert schema["additionalProperties"] is False
    serialized = json.dumps(schema, sort_keys=True)
    for forbidden in (
        "check_id",
        "limit_name",
        "lifecycle_revision",
        "authority_fingerprint",
        "research_spec_id",
    ):
        assert forbidden not in serialized


def test_v2_controller_contracts_require_public_operator_action_identity() -> None:
    directive = json.loads(
        (SCHEMA_ROOT / "workflow-directive-v2.json").read_text(encoding="utf-8")
    )
    result = json.loads(
        (SCHEMA_ROOT / "research-result-v2.json").read_text(encoding="utf-8")
    )
    assert directive["properties"]["schema_version"]["const"] == (
        "workflow-directive-v2"
    )
    assert result["properties"]["schema_version"]["const"] == "research-result-v2"
    for schema in (directive, result):
        assert schema["properties"]["action_id"]["pattern"].startswith("^oa_")
        assert "action_kind" in schema["required"]
        assert "action_id" in schema["required"]


FRESEARCH = ROOT / "scripts" / "fresearch"


def test_fresearch_shim_executes_module_entrypoint() -> None:
    env = dict(os.environ)
    env["FIRECRAWL_RESEARCH_AUTO_ENV"] = "0"

    completed = subprocess.run(
        [str(FRESEARCH), "--help"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0
    assert "usage:" in completed.stdout
    for command in ("run", "continue", "status", "result"):
        assert command in completed.stdout


def test_fresearch_public_surface_is_high_level_and_version_appropriate() -> None:
    parser = build_parser()
    run_id = "fr_00000000000000000000000000000001"
    action_id = "oa_00000000000000000000000000000001"
    for command in ("continue", "status", "result"):
        assert parser.parse_args([command, run_id]).command == command
    assert parser.parse_args(["run", "research", "objective"]).command == "run"

    if (SCHEMA_ROOT / "research-result-v3.json").is_file():
        assert parser.parse_args(["action", action_id]).command == "action"
        assert (
            parser.parse_args(
                ["run", "--delivery-mode", "host_handoff", "research objective"]
            ).delivery_mode
            == "host_handoff"
        )
        assert (
            parser.parse_args(
                ["approve", action_id, "--reason", "ok", "--authorized-by", "human"]
            ).command
            == "approve"
        )
        assert (
            parser.parse_args(
                [
                    "fork",
                    action_id,
                    "revised objective",
                    "--reason",
                    "scope changed",
                    "--authorized-by",
                    "human",
                ]
            ).command
            == "fork"
        )

    parsed = parser.parse_args(["continue", run_id])
    assert vars(parsed) == {"command": "continue", "run_id": run_id}
    with pytest.raises(SystemExit):
        parser.parse_args(["prepare", run_id])
    with pytest.raises(SystemExit):
        parser.parse_args(["continue", run_id, "--revision", "3"])


def test_machine_contract_schemas_require_public_identity_and_result_flags() -> None:
    modern_result = SCHEMA_ROOT / "research-result-v3.json"
    directive_path = (
        SCHEMA_ROOT / "workflow-directive-v2.json"
        if modern_result.is_file()
        else SCHEMA_ROOT / "workflow-directive-v1.json"
    )
    result_path = (
        modern_result
        if modern_result.is_file()
        else SCHEMA_ROOT / "research-result-v1.json"
    )
    directive = json.loads(directive_path.read_text(encoding="utf-8"))
    result = json.loads(result_path.read_text(encoding="utf-8"))

    assert directive["properties"]["schema_version"]["const"] in {
        "workflow-directive-v1",
        "workflow-directive-v2",
    }
    assert result["properties"]["schema_version"]["const"] in {
        "research-result-v1",
        "research-result-v3",
    }
    assert directive["properties"]["run_id"]["pattern"].startswith("^fr_")
    assert result["properties"]["run_id"]["pattern"].startswith("^fr_")
    for field in ("result_ready", "handoff_ready", "objective_satisfied"):
        assert field in directive["required"]
        assert field in result["required"]
    if modern_result.is_file():
        assert result["properties"]["handoff"]["anyOf"][1]["$ref"] == (
            "research-handoff-v1.json"
        )
