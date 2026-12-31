"""What a finished run hands to the agent that asked.

Every finished run has a handoff. A run whose evidence was checked gives its
claims with their sources; any run that did not settle everything also says what
is still open. Building a handoff only reads.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from firecrawl_skill.research_domain.registry import load_model

from .assessment.coverage import summarize_coverage
from .assessment.validation import bounded_citation_ready_output
from .completion_provenance import (
    json_sha256,
    check_ended_run,
)
from .coverage_gap_authority import COVERAGE_GAP_AUTHORITIES, active_coverage_gap
from .coverage_target_authority import coverage_target_text
from .exact_source_authority import ANSWERING_STATUSES
from .research_controller_contract import HANDOFF_SCHEMA_VERSION
from .run_service import RunStatus

MAX_CLAIMS = 64
MAX_PASSAGES = 128
MAX_BINDINGS = 256
_SETTLED = frozenset({"satisfied", "waived"})
_NOT_CHECKED = "no page was checked for this"


class HandoffUnavailable(ValueError):
    """The stored records do not support a handoff."""


def build_handoff(
    uow_factory: Callable[[], Any],
    status: RunStatus,
    *,
    source_compliance: dict[str, Any] | None,
) -> dict[str, Any]:
    """Return the public handoff of a completed or partial run."""
    with uow_factory() as uow:
        spec = (uow.runs.get_research_spec(status.id) or {}).get("payload")
        if not spec:
            raise HandoffUnavailable("the run has no ResearchSpec")
        record = uow.evidence_packets.get_checked_packet(status.id)
        packet = record.to_dict()["payload"] if record is not None else None
        snapshot = (
            uow.coverage.get_snapshot(status.id, packet["coverage_revision"])
            if packet is not None
            else None
        )
        # The claims belong to the ledger that was sealed with them. A run that
        # stopped before that has only its events.
        ledger = (
            snapshot["ledger"]
            if snapshot is not None
            else uow.coverage.current_ledger(status.id)
        )
        completion = check_ended_run(uow, status.id)
        chosen, unread = uow.snapshots.unread_pages(status.id)
        unmet = [
            contract.limitation
            for contract in COVERAGE_GAP_AUTHORITIES.values()
            if active_coverage_gap(uow, status.id, contract.kind)
        ]

    authority: dict[str, Any] = {}
    if record is not None:
        authority["evidence_packet_revision"] = record.packet_revision
        authority["evidence_packet_sha256"] = json_sha256(packet)
    if snapshot is not None:
        authority["coverage_snapshot_sha256"] = str(snapshot["content_sha256"]).lower()
    if completion is not None:
        authority["completion_schema_version"] = completion.audit_metadata()[
            "schema_version"
        ]
        authority["handoff_authority_sha256"] = completion.handoff_authority_sha256

    evidence = packet or {}
    unresolved = _unresolved_items(spec, ledger)
    limitations = [str(item) for item in evidence.get("limitations", ())] + unmet
    if unread and unresolved:
        # What is missing may be on one of these pages.
        limitations.append(
            f"{len(unread)} of the {chosen} pages chosen could not be read: "
            + "; ".join(f"{url} ({_in_short(error)})" for url, error in unread)
        )
    elif packet is None and not unmet:
        limitations.append("the run ended before any evidence was checked")
    limitations += _doubts(evidence)
    if status.state == "partial" and status.error:
        limitations.append(status.error)
    return {
        "schema_version": HANDOFF_SCHEMA_VERSION,
        "run_id": status.external_id,
        "objective_authority": _public_spec(spec),
        "coverage": {
            **summarize_coverage(ledger),
            "lifecycle_state": status.state,
            "declared_outcome": status.declared_outcome,
            "objective_satisfied": status.state == "completed",
        },
        "citation_ready": _citation_ready(packet),
        "temporal_qualification": {
            "research_spec_time_window": spec.get("time_window"),
            "freshness_requirements": _public_spec(spec)["freshness_requirements"],
            "evidence_freshness": evidence.get("freshness_summary") or {},
        },
        "source_compliance": source_compliance,
        "limitations": list(dict.fromkeys(limitations)),
        "unresolved_item_count": len(unresolved),
        "unresolved_items": unresolved,
        "authority": authority,
    }


def _doubts(packet: Mapping[str, Any]) -> list[str]:
    """Name each answer that one of its own sources contradicts."""
    contradicted = {
        str(binding["claim_id"])
        for binding in packet.get("claim_evidence_bindings", ())
        if binding["relationship"] == "contradicts"
    }
    return [
        f"one of the cited sources contradicts this answer: {claim['statement']}"
        for claim in packet.get("claims", ())
        if claim["semantic_status"] in ANSWERING_STATUSES
        and str(claim["claim_id"]) in contradicted
    ]


def _in_short(error: str) -> str:
    """Return the reason in a stored page error, without its measurements."""
    return error.rpartition("; reason=")[2].partition("; elapsed_seconds=")[0]


def _unresolved_items(
    spec: Mapping[str, Any], ledger: Mapping[str, Any]
) -> list[dict[str, Any]]:
    result = []
    for item in ledger["items"]:
        if item["status"] in _SETTLED:
            continue
        text = coverage_target_text(spec, item["item_type"], item["subject_id"])
        gap = item.get("remaining_gap")
        result.append(
            {
                "unresolved_ref": f"unresolved_{len(result) + 1}",
                "item_type": item["item_type"],
                "text": text,
                "status": item["status"],
                "freshness_status": item.get("freshness_status"),
                # Until something is checked, the gap is only a copy of the text.
                "remaining_gap": _NOT_CHECKED if gap in {None, "", text} else gap,
            }
        )
    return result


def _compact_bindings(bindings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep every citation within the handoff limit by grouping equivalent roles."""
    # At most four relationships per claim and at most 64 claims.
    grouped: dict[tuple[str, str], tuple[dict[str, None], float]] = {}
    for binding in bindings:
        key = (binding["claim_ref"], binding["relationship"])
        refs, confidence = grouped.get(key, ({}, binding["confidence"]))
        refs.update(dict.fromkeys(binding["passage_refs"]))
        grouped[key] = refs, min(confidence, binding["confidence"])
    return [
        {
            "claim_ref": claim,
            "relationship": relationship,
            "passage_refs": list(refs),
            "confidence": confidence,
        }
        for (claim, relationship), (refs, confidence) in grouped.items()
    ]


def _citation_ready(packet: dict[str, Any] | None) -> dict[str, Any]:
    if packet is None:
        return {"claims": [], "passages": [], "bindings": [], "metadata": {}}
    ready = bounded_citation_ready_output(
        load_model(packet), max_passages=MAX_PASSAGES, max_claims=MAX_CLAIMS
    )
    # A run that was stopped early may hold claims that nothing has checked yet.
    ready["claims"] = [
        item for item in ready["claims"] if item["semantic_status"] != "unassessed"
    ]
    ready["metadata"]["claim_count"] = len(ready["claims"])
    # The packet also holds the pages that the answers were compared with.
    used = {
        passage_id
        for claim in ready["claims"]
        for binding in ready["bindings"].get(claim["claim_id"], ())
        for passage_id in binding["passage_ids"]
    }
    ready["passages"] = [
        item for item in ready["passages"] if item["passage_id"] in used
    ]
    ready["metadata"]["passage_count"] = len(ready["passages"])
    claim_refs = {
        item["claim_id"]: f"claim_{index}"
        for index, item in enumerate(ready["claims"], start=1)
    }
    passage_refs = {
        item["passage_id"]: f"passage_{index}"
        for index, item in enumerate(ready["passages"], start=1)
    }
    bindings = []
    for claim_id, values in ready["bindings"].items():
        for value in values:
            refs = [
                passage_refs[item]
                for item in value["passage_ids"]
                if item in passage_refs
            ]
            if refs and claim_id in claim_refs:
                bindings.append(
                    {
                        "claim_ref": claim_refs[claim_id],
                        "passage_refs": refs,
                        "relationship": value["relationship"],
                        "confidence": value["confidence"],
                    }
                )
    if len(bindings) > MAX_BINDINGS:
        bindings = _compact_bindings(bindings)
    ready["metadata"]["binding_count"] = len(bindings)
    return {
        "claims": [
            {
                "claim_ref": claim_refs[item["claim_id"]],
                "statement": item["statement"],
                "semantic_status": item["semantic_status"],
                "uncertainty": item["uncertainty"],
            }
            for item in ready["claims"]
        ],
        "passages": [
            {
                "passage_ref": passage_refs[item["passage_id"]],
                "text": item["text"],
                "source_url": item["source_url"],
            }
            for item in ready["passages"]
        ],
        "bindings": bindings,
        "metadata": {
            name: ready["metadata"][name]
            for name in (
                "coverage_revision",
                "claim_count",
                "passage_count",
                "omitted_passage_count",
                "binding_count",
                "source_diversity",
            )
        },
    }


def _public_spec(spec: Mapping[str, Any]) -> dict[str, Any]:
    """The ResearchSpec without its internal identities."""

    def values(field: str, *names: str) -> list[dict[str, Any]]:
        return [
            {name: item.get(name) for name in names} for item in spec.get(field) or ()
        ]

    evidence = ("description", "required_independent_source_count")
    result = {
        key: spec[key]
        for key in (
            "schema_version",
            "objective",
            "research_archetype",
            "risk_level",
            "execution_mode",
            "entities",
            "jurisdictions",
            "time_window",
            "excluded_interpretations",
            "user_constraints",
            "ambiguities",
            "assumptions",
        )
        if key in spec
    }
    result["questions"] = [item["text"] for item in spec.get("questions") or ()]
    result["claims_to_validate"] = [
        item["statement"] for item in spec.get("claims_to_validate") or ()
    ]
    for field, names in {
        "freshness_requirements": ("description", "max_age_days"),
        "required_source_classes": ("source_class", "minimum_count"),
        "exact_source_requirements": ("canonical_url",),
        "corroboration_requirements": evidence,
        "contradiction_requirements": evidence,
        "completion_criteria": ("description", "mandatory"),
    }.items():
        result[field] = values(field, *names)
    result["structured_data_requirements"] = [
        {
            "description": item.get("description"),
            "required_fields": list(item.get("required_fields") or ()),
        }
        for item in spec.get("structured_data_requirements") or ()
    ]
    return result


__all__ = ["HandoffUnavailable", "build_handoff"]
