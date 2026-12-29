"""What a run must prove before it may be ``completed``.

A completed run is bound to its sealed sources and to the exact current
EvidencePacket: every claim has a persisted link to a sealed passage, and the
packet's coverage snapshot is sufficient. A digest over those identities is
stored with the terminal transition. The loader only reads: callers may use it as
a preflight, and ``GuardedResearchRunService`` repeats the same read inside the
terminal transaction before committing ``completed``.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from psycopg import IntegrityError

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class CompletionProvenanceError(RuntimeError):
    """Authoritative completion provenance is missing, stale, or inconsistent."""


@dataclass(frozen=True)
class CompletionProvenance:
    """Exact persisted identities used to authorize terminal completion.

    The digest over them fills the ``answer_sha256`` column of a run, which the
    guarded terminal transaction compares before it commits.
    """

    run_id: UUID
    membership_seal_id: UUID
    membership_seal_revision: int
    source_manifest_sha256: str
    evidence_packet_id: UUID
    evidence_packet_revision: int
    evidence_packet_sha256: str
    coverage_revision: int
    coverage_snapshot_sha256: str
    handoff_authority_sha256: str
    claim_count: int
    binding_count: int

    @property
    def answer_sha256(self) -> str:
        return self.handoff_authority_sha256

    def audit_metadata(self) -> dict[str, Any]:
        return {
            "schema_version": "completion-provenance-v2",
            "delivery_mode": "host_handoff",
            "membership_seal_id": str(self.membership_seal_id),
            "membership_seal_revision": self.membership_seal_revision,
            "source_membership_sha256": self.source_manifest_sha256,
            "evidence_packet_id": str(self.evidence_packet_id),
            "evidence_packet_revision": self.evidence_packet_revision,
            "evidence_packet_sha256": self.evidence_packet_sha256,
            "coverage_revision": self.coverage_revision,
            "coverage_snapshot_sha256": self.coverage_snapshot_sha256,
            "handoff_authority_sha256": self.handoff_authority_sha256,
            "claim_count": self.claim_count,
            "binding_count": self.binding_count,
        }

    def completion_fields(self) -> dict[str, Any]:
        return {
            "source_manifest_sha256": self.source_manifest_sha256,
            "answer_sha256": self.handoff_authority_sha256,
            "coverage_revision": self.coverage_revision,
            "provenance_type": "authoritative",
            "completion_provenance": self.audit_metadata(),
        }

    def assert_matches_completion(self, completion: dict[str, Any]) -> None:
        _assert_completion_fields(self.completion_fields(), completion)


def _assert_completion_fields(
    expected: dict[str, Any], completion: dict[str, Any]
) -> None:
    for key in ("source_manifest_sha256", "answer_sha256", "provenance_type"):
        if completion.get(key) != expected[key]:
            raise CompletionProvenanceError(
                f"terminal completion provenance changed before commit: {key}"
            )
    if completion.get("completion_provenance") != expected["completion_provenance"]:
        raise CompletionProvenanceError(
            "terminal completion provenance changed before commit"
        )


def normalize_sha256(label: str, value: str | None) -> str | None:
    """Validate an optional caller assertion as canonical SHA-256."""
    if value is None:
        return None
    normalized = str(value).strip().lower()
    if not _SHA256_RE.fullmatch(normalized):
        raise CompletionProvenanceError(
            f"{label} must be exactly 64 hexadecimal SHA-256 characters"
        )
    return normalized


def json_sha256(value: Any) -> str:
    payload = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _load_packet_coverage_authority(
    cur: Any,
    *,
    run_id: UUID,
    coverage_revision: int,
    for_update: bool,
) -> str:
    """Verify the exact completion-compatible coverage snapshot named by a packet."""
    if coverage_revision < 1:
        raise CompletionProvenanceError(
            "completion EvidencePacket has no authoritative coverage revision"
        )
    cur.execute(
        """SELECT ledger,content_sha256
             FROM coverage_snapshots
            WHERE run_id=%s AND coverage_revision=%s"""
        + (" FOR UPDATE" if for_update else ""),
        (run_id, coverage_revision),
    )
    row = cur.fetchone()
    if row is None:
        raise CompletionProvenanceError(
            "completion requires the EvidencePacket-bound coverage snapshot"
        )
    ledger, persisted_hash = row
    if not isinstance(ledger, dict):
        raise CompletionProvenanceError(
            "EvidencePacket-bound coverage snapshot is malformed"
        )
    if str(ledger.get("run_id") or "") != str(run_id):
        raise CompletionProvenanceError(
            "EvidencePacket-bound coverage snapshot belongs to another research run"
        )
    try:
        ledger_revision = int(ledger.get("revision") or 0)
    except (TypeError, ValueError) as exc:
        raise CompletionProvenanceError(
            "EvidencePacket-bound coverage snapshot has a malformed revision"
        ) from exc
    if ledger_revision != coverage_revision:
        raise CompletionProvenanceError(
            "EvidencePacket-bound coverage snapshot revision is contradictory"
        )
    coverage_hash = _require_sha256(
        persisted_hash, "EvidencePacket-bound coverage snapshot"
    )
    if json_sha256(ledger) != coverage_hash:
        raise CompletionProvenanceError(
            "EvidencePacket-bound coverage snapshot hash no longer verifies"
        )
    if str(ledger.get("overall_status") or "") != "sufficient":
        raise CompletionProvenanceError(
            "completion requires the EvidencePacket-bound coverage snapshot to be sufficient"
        )
    return coverage_hash


def _require_uuid(value: Any, label: str) -> UUID:
    try:
        return UUID(str(value))
    except (TypeError, ValueError, AttributeError) as exc:
        raise CompletionProvenanceError(f"{label} is not a valid UUID") from exc


def _require_sha256(value: Any, label: str) -> str:
    normalized = str(value or "").strip().lower()
    if not _SHA256_RE.fullmatch(normalized):
        raise CompletionProvenanceError(
            f"{label} is not a canonical persisted SHA-256 digest"
        )
    return normalized


def _check_stored_claims(
    cur: Any,
    run_id: UUID,
    packet_revision: int,
    claims: list[dict[str, Any]],
    suffix: str = "",
) -> None:
    """Require every claim of the packet to be stored as the packet has it."""
    cur.execute(
        """SELECT claim_id,statement,semantic_status,evidence_packet_revision
             FROM research_claims
            WHERE run_id=%s"""
        + suffix,
        (run_id,),
    )
    stored = {str(row[0]): (row[1], str(row[2]), int(row[3])) for row in cur.fetchall()}
    for claim in claims:
        found = stored.get(str(claim["claim_id"]))
        if found is None:
            raise CompletionProvenanceError(
                "EvidencePacket claim is not backed by a persisted research_claim"
            )
        if found != (
            claim.get("statement"),
            str(claim.get("semantic_status")),
            packet_revision,
        ):
            raise CompletionProvenanceError(
                "EvidencePacket claim does not match current persisted claim provenance"
            )


_PARTIAL_EVIDENCE = (
    "SELECT payload FROM research_specs WHERE run_id=%s ORDER BY spec_revision",
    "SELECT packet_revision,payload FROM evidence_packets WHERE run_id=%s "
    "ORDER BY packet_revision",
    "SELECT coverage_revision,ledger FROM coverage_snapshots WHERE run_id=%s "
    "ORDER BY coverage_revision",
    "SELECT claim_id::text,statement,semantic_status::text,evidence_packet_revision "
    "FROM research_claims WHERE run_id=%s ORDER BY 1",
    "SELECT claim_id::text,passage_id::text,snapshot_id::text,relationship::text "
    "FROM claim_evidence_links WHERE run_id=%s ORDER BY 1,2,3,4",
    "SELECT seal_revision,status::text,membership_sha256 "
    "FROM run_asset_membership_seals WHERE run_id=%s ORDER BY seal_revision",
    "SELECT ordinal,snapshot_id::text,role::text,chunk_ids::text,member_sha256 "
    "FROM run_asset_membership_members WHERE run_id=%s ORDER BY seal_id::text,ordinal",
)


def partial_evidence_sha256(uow: Any, run_id: UUID) -> str:
    """Return one digest of everything that the result of a partial run rests on.

    A completed run has to prove much more, and stores the digest of that proof. A
    partial run may stop anywhere, so its records are only fixed as they are.
    """
    digest = hashlib.sha256(b"partial-evidence-v1")
    with uow.connection.cursor() as cur:
        for query in _PARTIAL_EVIDENCE:
            cur.execute(query, (run_id,))
            digest.update(json_sha256(cur.fetchall()).encode())
    digest.update(json_sha256(uow.coverage.current_ledger(run_id)).encode())
    return digest.hexdigest()


def stored_partial_digest(uow: Any, run_id: UUID) -> str | None:
    """Return the digest stored when the run ended; older partial runs have none."""
    with uow.connection.cursor() as cur:
        cur.execute(
            """SELECT validation_result->'completion'->>'partial_evidence_sha256'
                 FROM research_run_transitions
                WHERE run_id=%s AND next_state='partial'
                ORDER BY lifecycle_revision DESC LIMIT 1""",
            (run_id,),
        )
        row = cur.fetchone()
    return row[0] if row else None


def check_ended_run(uow: Any, run_id: UUID) -> CompletionProvenance | None:
    """Check that the stored evidence is still what it was when the run ended."""
    with uow.connection.cursor() as cur:
        cur.execute(
            """SELECT state::text,source_manifest_sha256,answer_sha256,
                      EXISTS(SELECT 1 FROM synthesis_stages WHERE run_id=run.id)
                 FROM research_runs run WHERE id=%s""",
            (run_id,),
        )
        row = cur.fetchone()
    if row is None:
        raise CompletionProvenanceError("research run was not found")
    state, source_sha256, answer_sha256, wrote_report = row
    provenance = None
    if state == "completed":
        provenance = load_authoritative_completion_provenance(uow, run_id)
        # Older runs that wrote a report stored the digest of that report.
        matches = source_sha256 == provenance.source_manifest_sha256 and (
            wrote_report or answer_sha256 == provenance.answer_sha256
        )
    else:
        stored = stored_partial_digest(uow, run_id) if state == "partial" else None
        matches = stored is None or stored == partial_evidence_sha256(uow, run_id)
    if not matches:
        raise CompletionProvenanceError(
            "the evidence no longer matches the digest stored when the run ended"
        )
    return provenance


def load_authoritative_completion_provenance(
    uow: Any,
    run_id: UUID,
    *,
    for_update: bool = False,
) -> CompletionProvenance:
    """Load and verify the complete PostgreSQL authority chain for ``completed``."""
    connection = getattr(uow, "connection", None)
    if connection is None:
        raise CompletionProvenanceError(
            "authoritative completion requires a transactional PostgreSQL UoW"
        )
    with connection.cursor() as cur:
        suffix = " FOR UPDATE" if for_update else ""
        cur.execute(
            "SELECT 1 FROM research_runs WHERE id=%s" + suffix,
            (run_id,),
        )
        run = cur.fetchone()
        if run is None:
            raise CompletionProvenanceError("research run was not found")

        cur.execute(
            """SELECT id,seal_revision,membership_sha256,
                      expected_asset_count,expected_chunk_count
                 FROM run_asset_membership_seals
                WHERE run_id=%s AND status='sealed'
                ORDER BY seal_revision DESC
                LIMIT 1"""
            + (" FOR UPDATE" if for_update else ""),
            (run_id,),
        )
        seal = cur.fetchone()
        if seal is None:
            raise CompletionProvenanceError(
                "completion requires an active exact PostgreSQL membership seal"
            )
        seal_id = _require_uuid(seal[0], "membership seal id")
        try:
            cur.execute("SELECT validate_run_asset_membership_seal(%s)", (seal_id,))
        except IntegrityError as exc:
            raise CompletionProvenanceError(
                f"the membership seal does not verify: {exc.diag.message_primary}"
            ) from exc
        seal_revision = int(seal[1])
        source_hash = _require_sha256(seal[2], "membership seal hash")
        expected_asset_count = int(seal[3])
        expected_chunk_count = int(seal[4])

        cur.execute(
            """SELECT subject_id,snapshot_id,role,chunk_ids,member_sha256
                 FROM run_asset_membership_members
                WHERE seal_id=%s AND run_id=%s
                ORDER BY ordinal"""
            + (" FOR UPDATE" if for_update else ""),
            (seal_id, run_id),
        )
        membership_rows = cur.fetchall()
        sealed_snapshots = {str(row[1]) for row in membership_rows}
        sealed_chunks = {
            str(chunk_id) for row in membership_rows for chunk_id in tuple(row[3] or ())
        }
        member_payloads = []
        for subject_id, snapshot_id, role, chunk_ids, member_sha256 in membership_rows:
            payload = {
                "subject_id": str(subject_id),
                "snapshot_id": str(snapshot_id),
                "role": str(role),
                "chunk_ids": [str(chunk_id) for chunk_id in tuple(chunk_ids or ())],
            }
            if json_sha256(payload) != _require_sha256(
                member_sha256, "membership member hash"
            ):
                raise CompletionProvenanceError(
                    "membership member hash no longer verifies its exact "
                    "persisted member"
                )
            member_payloads.append(payload)
        if json_sha256(member_payloads) != source_hash:
            raise CompletionProvenanceError(
                "membership seal hash no longer verifies its exact persisted members"
            )
        if len(membership_rows) != expected_asset_count:
            raise CompletionProvenanceError(
                "membership seal asset census no longer matches its persisted members"
            )
        if len(sealed_chunks) != expected_chunk_count:
            raise CompletionProvenanceError(
                "membership seal chunk census no longer matches its persisted members"
            )

        cur.execute(
            """SELECT id,packet_revision,coverage_revision,payload
                 FROM evidence_packets
                WHERE run_id=%s
                ORDER BY packet_revision DESC
                LIMIT 1"""
            + (" FOR UPDATE" if for_update else ""),
            (run_id,),
        )
        packet_row = cur.fetchone()
        if packet_row is None:
            raise CompletionProvenanceError(
                "completion requires a persisted EvidencePacket"
            )
        packet_id = _require_uuid(packet_row[0], "evidence packet id")
        packet_revision = int(packet_row[1])
        packet_coverage_revision = int(packet_row[2])
        packet = packet_row[3]
        if not isinstance(packet, dict):
            raise CompletionProvenanceError(
                "EvidencePacket payload is not structured JSON"
            )
        try:
            payload_coverage_revision = int(packet.get("coverage_revision") or 0)
        except (TypeError, ValueError) as exc:
            raise CompletionProvenanceError(
                "EvidencePacket payload has a malformed coverage revision"
            ) from exc
        if payload_coverage_revision != packet_coverage_revision:
            raise CompletionProvenanceError(
                "EvidencePacket coverage revision contradicts persisted packet authority"
            )
        packet_hash = json_sha256(packet)
        coverage_snapshot_hash = _load_packet_coverage_authority(
            cur,
            run_id=run_id,
            coverage_revision=packet_coverage_revision,
            for_update=for_update,
        )
        claims = packet.get("claims") or []
        passages = packet.get("passages") or []
        omitted_passages = packet.get("omitted_passages") or []
        bindings = packet.get("claim_evidence_bindings") or []
        if not claims or not passages:
            raise CompletionProvenanceError(
                "completion requires non-empty claims and evidence passages"
            )

        packet_items = [*passages, *omitted_passages]
        packet_passages = {
            str(item.get("passage_id")): item
            for item in packet_items
            if item.get("passage_id")
        }
        if len(packet_passages) != len(packet_items):
            raise CompletionProvenanceError(
                "EvidencePacket passage membership contains missing or duplicate "
                "identifiers"
            )
        if not set(packet_passages).issubset(sealed_chunks):
            raise CompletionProvenanceError(
                "EvidencePacket passage membership escapes the sealed source membership"
            )
        packet_snapshot_ids = {
            str(item.get("snapshot_id"))
            for item in packet_items
            if item.get("snapshot_id") is not None
        }
        if not packet_snapshot_ids.issubset(sealed_snapshots):
            raise CompletionProvenanceError(
                "EvidencePacket snapshot membership escapes the sealed source "
                "membership"
            )
        for passage_id, passage in packet_passages.items():
            if passage_id not in sealed_chunks:
                raise CompletionProvenanceError(
                    "EvidencePacket contains a passage outside sealed source membership"
                )
            snapshot_id = passage.get("snapshot_id")
            if snapshot_id is not None and str(snapshot_id) not in sealed_snapshots:
                raise CompletionProvenanceError(
                    "EvidencePacket contains a snapshot outside sealed source "
                    "membership"
                )

        claim_ids = {
            str(claim.get("claim_id")) for claim in claims if claim.get("claim_id")
        }
        if len(claim_ids) != len(claims):
            raise CompletionProvenanceError(
                "EvidencePacket claims require unique persisted claim identifiers"
            )
        binding_passages: dict[str, set[str]] = {
            claim_id: set() for claim_id in claim_ids
        }
        binding_relationships: dict[str, set[str]] = {
            claim_id: set() for claim_id in claim_ids
        }
        packet_binding_pairs: set[tuple[str, str, str]] = set()
        for binding in bindings:
            claim_id = str(binding.get("claim_id") or "")
            relationship = str(binding.get("relationship") or "")
            if claim_id not in claim_ids:
                raise CompletionProvenanceError(
                    "EvidencePacket binding references an unknown claim"
                )
            passage_ids = {str(item) for item in binding.get("passage_ids") or ()}
            if not passage_ids:
                raise CompletionProvenanceError(
                    "completed research requires evidence links for every claim"
                )
            if not passage_ids.issubset(packet_passages) or not passage_ids.issubset(
                sealed_chunks
            ):
                raise CompletionProvenanceError(
                    "claim evidence link escapes the current packet or sealed "
                    "membership"
                )
            binding_passages[claim_id].update(passage_ids)
            binding_relationships[claim_id].add(relationship)
            packet_binding_pairs.update(
                (claim_id, passage_id, relationship) for passage_id in passage_ids
            )
        missing_bindings = [
            claim_id
            for claim_id, passage_ids in binding_passages.items()
            if not passage_ids
        ]
        if missing_bindings:
            raise CompletionProvenanceError(
                "completed research requires persisted evidence links for every claim"
            )

        _check_stored_claims(cur, run_id, packet_revision, claims, suffix)

        cur.execute(
            """SELECT claim_id,passage_id,snapshot_id,relationship
                 FROM claim_evidence_links
                WHERE run_id=%s"""
            + (" FOR UPDATE" if for_update else ""),
            (run_id,),
        )
        persisted_link_pairs: set[tuple[str, str, str]] = set()
        for claim_id, passage_id, snapshot_id, relationship in cur.fetchall():
            if (
                str(passage_id) in sealed_chunks
                and str(snapshot_id) in sealed_snapshots
            ):
                persisted_link_pairs.add(
                    (str(claim_id), str(passage_id), str(relationship))
                )
        if not packet_binding_pairs.issubset(persisted_link_pairs):
            raise CompletionProvenanceError(
                "EvidencePacket bindings are not backed by persisted "
                "claim_evidence_links"
            )

    authority_payload = {
        "schema_version": "host-handoff-completion-v2",
        "run_id": str(run_id),
        "source_membership_sha256": source_hash,
        "evidence_packet_revision": packet_revision,
        "evidence_packet_sha256": packet_hash,
        "coverage_revision": packet_coverage_revision,
        "coverage_snapshot_sha256": coverage_snapshot_hash,
        "claim_count": len(claim_ids),
        "binding_count": len(packet_binding_pairs),
    }
    return CompletionProvenance(
        run_id=run_id,
        membership_seal_id=seal_id,
        membership_seal_revision=seal_revision,
        source_manifest_sha256=source_hash,
        evidence_packet_id=packet_id,
        evidence_packet_revision=packet_revision,
        evidence_packet_sha256=packet_hash,
        coverage_revision=packet_coverage_revision,
        coverage_snapshot_sha256=coverage_snapshot_hash,
        handoff_authority_sha256=json_sha256(authority_payload),
        claim_count=len(claim_ids),
        binding_count=len(packet_binding_pairs),
    )


def resolve_completion_assertions(
    provenance: CompletionProvenance,
    *,
    source_manifest_sha256: str | None,
    answer_sha256: str | None,
) -> CompletionProvenance:
    """Validate optional assertions against authoritative persisted hashes."""
    supplied_source = normalize_sha256("source_manifest_sha256", source_manifest_sha256)
    supplied_answer = normalize_sha256("answer_sha256", answer_sha256)
    if (
        supplied_source is not None
        and supplied_source != provenance.source_manifest_sha256
    ):
        raise CompletionProvenanceError(
            "source_manifest_sha256 does not match the active sealed membership"
        )
    if supplied_answer is not None and supplied_answer != provenance.answer_sha256:
        raise CompletionProvenanceError(
            "answer_sha256 does not match the authoritative handoff digest"
        )
    return provenance


__all__ = [
    "CompletionProvenance",
    "CompletionProvenanceError",
    "check_ended_run",
    "json_sha256",
    "load_authoritative_completion_provenance",
    "normalize_sha256",
    "partial_evidence_sha256",
    "stored_partial_digest",
    "resolve_completion_assertions",
]
