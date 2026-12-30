"""Semantic claim-to-passage binding service."""

import json
import logging
from collections.abc import Mapping
from copy import deepcopy
from functools import partial
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from firecrawl_skill.research_domain.models import SemanticStatus
from firecrawl_skill.research_domain.registry import load_model
from firecrawl_skill.research_store.assessment.evidence import EvidenceService

from ..authorized_semantic import call_authorized_structured as call_structured
from ..semantic_service import (
    SemanticCallService,
    UnusableModelAnswer,
    allow_only_ids,
)

logger = logging.getLogger(__name__)

BINDING_SCHEMA_VERSION = 2
_PRESENT = (
    "A page that shows a state as present makes it certain for today, unless a "
    "passage says that it has ended or was due to end by today. "
)
# How the uncertainty of a claim starts when its passages lack part of it.
UNSTATED = "what the passages do not state: "


class UnusableBindings(UnusableModelAnswer, ValueError):
    """The checking model left out or made up part of its answer."""


def _overstated(
    evaluations: Mapping[str, dict[str, Any]], claim: Mapping[str, Any]
) -> bool:
    """Whether a claim that counts as an answer says more than its passages."""
    evaluation = evaluations[claim["claim_id"]]
    return bool(
        evaluation["answers_question"]
        and evaluation["semantic_status"] in {"supported", "qualified"}
        and not evaluation["outdated"]
        and not evaluation["all_stated"]
    )


class ClaimBindingService:
    """Bind packet claims to authoritative evidence passages via a semantic model."""

    def __init__(
        self, semantic_service: SemanticCallService, evidence_service: EvidenceService
    ):
        self.semantic = semantic_service
        self.evidence = evidence_service
        schemas = Path(__file__).resolve().parents[4] / "schemas/research-workflow"
        self.schema = json.loads((schemas / "claim-binding-v2.json").read_text())
        self.correction_schema = json.loads(
            (schemas / "claim-correction-v1.json").read_text()
        )

    def evaluate_claims(
        self,
        run_id: UUID,
        packet_revision: int,
        prompt_version: str,
        model_name: str,
        provider: str = "local",
        *,
        questions: Mapping[str, str],
        today: str,
        required_passage_ids_by_claim: dict[str, list[str]] | None = None,
        idempotency_key: str | None = None,
    ) -> int:
        """Check each claim against its passages, and take out what they lack.

        A claim that says more than its passages is corrected and checked once
        more. What a check still finds unstated stays visible with the claim.
        """
        packet_record = self.evidence.export_packet(run_id, packet_revision)
        if not packet_record:
            raise ValueError(f"EvidencePacket {run_id} r{packet_revision} not found")
        packet_dict = packet_record.get("payload", packet_record)
        claims = packet_dict.get("claims", [])
        if not claims:
            return packet_revision

        required = required_passage_ids_by_claim or {}
        key = idempotency_key or f"{run_id}-r{packet_revision}-binding"
        check = partial(
            self._check,
            run_id=run_id,
            packet_revision=packet_revision,
            packet_dict=packet_dict,
            questions=questions,
            today=today,
            provider=provider,
            model_name=model_name,
            prompt_version=prompt_version,
        )
        evaluations = check(claims=claims, required=required, idempotency_key=key)
        notes: dict[str, str] = {}
        overstated = [claim for claim in claims if _overstated(evaluations, claim)]
        if overstated:
            answers = self._correct(
                run_id=run_id,
                packet_revision=packet_revision,
                packet_dict=packet_dict,
                claims=overstated,
                evaluations=evaluations,
                questions=questions,
                today=today,
                required=required,
                provider=provider,
                model_name=model_name,
                idempotency_key=f"{key}-correction",
            )
            corrected = []
            for claim in overstated:
                claim_id = claim["claim_id"]
                if not answers[claim_id]:
                    evaluations[claim_id]["answers_question"] = False
                elif answers[claim_id] != claim["statement"]:
                    claim["statement"] = answers[claim_id]
                    notes[claim_id] = (
                        "left out, as the passages do not state it: "
                        f"{evaluations[claim_id]['unstated'].strip()}"
                    )
                    corrected.append(claim)
            if corrected:
                evaluations |= check(
                    claims=corrected,
                    required={
                        claim["claim_id"]: required[claim["claim_id"]]
                        for claim in corrected
                        if claim["claim_id"] in required
                    },
                    idempotency_key=f"{key}-corrected",
                )
        return self._store_evaluations(
            packet_dict=packet_dict,
            evaluations=evaluations,
            notes=notes,
            model_name=model_name,
            prompt_version=prompt_version,
            packet_revision=packet_revision,
        )

    def _correct(
        self,
        *,
        run_id: UUID,
        packet_revision: int,
        packet_dict: dict[str, Any],
        claims: list[dict[str, Any]],
        evaluations: Mapping[str, dict[str, Any]],
        questions: Mapping[str, str],
        today: str,
        required: Mapping[str, list[str]],
        provider: str,
        model_name: str,
        idempotency_key: str,
    ) -> dict[str, str]:
        """Return each claim without what its passages do not state."""
        cited = {
            claim["claim_id"]: required.get(claim["claim_id"])
            or [
                passage_id
                for binding in evaluations[claim["claim_id"]]["bindings"]
                for passage_id in binding["passage_ids"]
            ]
            for claim in claims
        }
        wanted = {passage_id for ids in cited.values() for passage_id in ids}
        schema = deepcopy(self.correction_schema)
        corrections = schema["properties"]["corrections"]
        corrections["minItems"] = corrections["maxItems"] = len(claims)
        allow_only_ids(corrections["items"]["properties"]["claim_id"], list(cited))
        result = call_structured(
            semantic_service=self.semantic,
            semantic_context=self._context(
                run_id,
                packet_revision,
                "claim_correction",
                "claim-correction-v1",
                1,
                idempotency_key,
            ),
            deterministic_fixture={
                "corrections": [
                    {"claim_id": claim["claim_id"], "answer": claim["statement"]}
                    for claim in claims
                ]
            },
            actor_identifier="release-campaign-host-claim-binder",
            host_artifact_supplier=self.semantic.host_artifact_supplier,
            provider=provider,
            model=model_name,
            schema=schema,
            system_prompt=(
                "You correct answers so that each says only what its sources say. You get "
                "today's date, and for each claim the question, the answer, the IDs of the passages it "
                "cites and a reviewer's note on what the passages do not state. The note "
                "may also complain about something the passages do state or make "
                "certain; ignore that. " + _PRESENT + "Take out of the answer every "
                "detail that none of its passages states or makes certain, above all "
                "dates, versions, numbers, names and sources, and anything that rests on "
                "it. Leave the rest word for word and add nothing. Never replace what the "
                "answer says by something else. If the detail is what "
                "the question asks for, or what remains does not answer the question "
                "about exactly the thing, version, person, place and date it names, "
                "return an empty string. Return exactly one correction for every claim."
            ),
            user_prompt=json.dumps(
                {
                    "today": today,
                    "claims": [
                        {
                            "claim_id": claim["claim_id"],
                            "question": questions[claim["claim_id"]],
                            "answer": claim["statement"],
                            "note": evaluations[claim["claim_id"]]["unstated"],
                            "passage_ids": cited[claim["claim_id"]],
                        }
                        for claim in claims
                    ],
                    "passages": [
                        {"passage_id": passage["passage_id"], "text": passage["text"]}
                        for passage in packet_dict["passages"]
                        if passage["passage_id"] in wanted
                    ],
                },
                indent=2,
            ),
            # An answer only gets shorter; four characters are about one token.
            max_output_tokens=min(
                8192, 1024 + sum(len(claim["statement"]) for claim in claims)
            ),
            expand_output_on_length=False,
            prompt_version="claim-correction-v1",
        )
        if result.error:
            raise UnusableModelAnswer(f"Claim correction failed: {result.error}")
        items = result.value.get("corrections", [])
        answers = {str(item["claim_id"]): str(item["answer"]).strip() for item in items}
        if set(answers) != set(cited) or len(items) != len(answers):
            raise UnusableBindings("claim correction must return every claim once")
        return answers

    def _context(
        self,
        run_id: UUID,
        packet_revision: int,
        stage: str,
        schema_name: str,
        schema_version: int,
        idempotency_key: str,
    ) -> dict[str, Any]:
        with self.semantic.uow_factory() as uow:
            status = uow.runs.get_run_status(run_id=run_id)
        return {
            "run_id": str(run_id),
            "stage": stage,
            "schema_name": schema_name,
            "schema_version": schema_version,
            "idempotency_key": idempotency_key,
            "input_artifact_ids": [f"packet-{run_id}-r{packet_revision}"],
            "run_revision": status["lifecycle_revision"],
        }

    def _check(
        self,
        *,
        run_id: UUID,
        packet_revision: int,
        packet_dict: dict[str, Any],
        claims: list[dict[str, Any]],
        questions: Mapping[str, str],
        today: str,
        required: dict[str, list[str]],
        provider: str,
        model_name: str,
        prompt_version: str,
        idempotency_key: str,
    ) -> dict[str, dict[str, Any]]:
        """Ask the model about these claims and return its answers by claim."""
        passages = packet_dict.get("passages", [])
        required_passage_ids_by_claim = required
        valid_claim_ids = [claim["claim_id"] for claim in claims]
        passage_by_id = {passage["passage_id"]: passage for passage in passages}
        unknown_required_claims = set(required_passage_ids_by_claim) - set(
            valid_claim_ids
        )
        if unknown_required_claims:
            raise ValueError(
                "required passage lineage has unknown claim IDs: "
                f"{sorted(unknown_required_claims)}"
            )
        unknown_required_passages = sorted(
            {
                passage_id
                for passage_ids in required_passage_ids_by_claim.values()
                for passage_id in passage_ids
                if passage_id not in passage_by_id
            }
        )
        if unknown_required_passages:
            raise ValueError(
                "required passage lineage has unknown passage IDs: "
                f"{unknown_required_passages}"
            )

        fully_scoped = all(
            required_passage_ids_by_claim.get(claim_id) for claim_id in valid_claim_ids
        )
        if fully_scoped:
            scoped_ids = {
                passage_id
                for claim_id in valid_claim_ids
                for passage_id in required_passage_ids_by_claim[claim_id]
            }
            prompt_passages = [
                passage for passage in passages if passage["passage_id"] in scoped_ids
            ]
        else:
            prompt_passages = passages
        if not prompt_passages:
            raise ValueError("claim binding has no eligible evidence passages")

        system_prompt = (
            "You are a rigorous evidence evaluator. Determine whether the supplied "
            "passages support, contradict, qualify, or contextualize each claim. "
            "Return exactly one compact evaluation for every claim. When a claim "
            "has required_passage_ids, return exactly one independent binding for each "
            "required passage ID, with exactly that one ID in the binding. Never group "
            "multiple required sources under one relationship. Otherwise use only the "
            "minimum passages needed. "
            "Each claim comes with the question it is meant to answer, and today's date "
            "is given. First write in unstated what the claim says that the passages "
            "neither state nor make certain, above all a date, version, number or name; "
            "leave it empty if there is nothing. That something seems likely, or that "
            "nothing contradicts it, does not make it certain; a period that covers a "
            "date does. "
            + _PRESENT
            + "Then set all_stated: true if nothing in unstated matters, because "
            "it is empty, or only repeats or explains what the passages do state; false "
            "if the claim holds any detail that they neither state nor make certain. "
            "Then set outdated: true only if the question asks about the present, such as "
            "who holds a post now or the current or latest version, and the claim gives "
            "as present a state that, by the passages themselves, ended or was due, planned "
            "or scheduled to end or be replaced on a date that has passed by today; "
            "otherwise false. "
            "Then set answers_question: does what the passages do state "
            "answer the question, about exactly the thing, version, person, place and "
            "date the question names? A true statement about another one does not. An "
            "unstated detail that the question does not ask for makes a claim "
            "qualified, not contradicted. "
            "Never repeat identifiers. Keep uncertainty concise. Respond strictly "
            "using the supplied JSON schema and do not invent IDs."
        )
        user_prompt_data = {
            "today": today,
            "claims": [
                {
                    "claim_id": claim["claim_id"],
                    "question": questions[claim["claim_id"]],
                    "statement": claim["statement"],
                    "required_passage_ids": required_passage_ids_by_claim.get(
                        claim["claim_id"], []
                    ),
                }
                for claim in claims
            ],
            "passages": [
                {"passage_id": passage["passage_id"], "text": passage["text"]}
                for passage in prompt_passages
            ],
        }
        user_prompt = json.dumps(user_prompt_data, indent=2)
        context = self._context(
            run_id,
            packet_revision,
            "claim_binding",
            "claim-binding-v2",
            BINDING_SCHEMA_VERSION,
            idempotency_key,
        )
        answers = sum(
            len(required_passage_ids_by_claim.get(claim_id, ())) or 1
            for claim_id in valid_claim_ids
        )
        schema = deepcopy(self.schema)
        valid_passage_ids = [passage["passage_id"] for passage in prompt_passages]
        evaluations_schema = schema["properties"]["evaluations"]
        evaluations_schema["minItems"] = len(valid_claim_ids)
        evaluations_schema["maxItems"] = len(valid_claim_ids)
        bindings_schema = evaluations_schema["items"]["properties"]["bindings"]
        bindings_schema["minItems"] = 1
        allow_only_ids(
            evaluations_schema["items"]["properties"]["claim_id"], valid_claim_ids
        )
        bindings_schema["maxItems"] = (
            max(
                len(required_passage_ids_by_claim.get(claim_id, ()))
                for claim_id in valid_claim_ids
            )
            if fully_scoped
            else min(4, len(valid_passage_ids))
        )
        passage_ids_schema = bindings_schema["items"]["properties"]["passage_ids"]
        allow_only_ids(passage_ids_schema, valid_passage_ids)
        passage_ids_schema["maxItems"] = (
            1 if fully_scoped else min(4, len(valid_passage_ids))
        )
        bindings_schema["items"]["properties"]["uncertainty"]["maxLength"] = 240

        deterministic_fixture = {
            "evaluations": [
                {
                    "claim_id": claim["claim_id"],
                    "unstated": "",
                    "all_stated": True,
                    "outdated": False,
                    "answers_question": True,
                    "semantic_status": "supported",
                    "bindings": [
                        {
                            "passage_ids": [passage_id],
                            "relationship": "supports",
                            "confidence": 0.8,
                            "uncertainty": "deterministic debug fixture",
                        }
                        for passage_id in required_passage_ids_by_claim.get(
                            claim["claim_id"],
                            [
                                prompt_passages[index % len(prompt_passages)][
                                    "passage_id"
                                ]
                            ],
                        )
                    ],
                }
                for index, claim in enumerate(claims)
            ]
        }
        result = call_structured(
            semantic_service=self.semantic,
            semantic_context=context,
            deterministic_fixture=deterministic_fixture,
            actor_identifier="release-campaign-host-claim-binder",
            host_artifact_supplier=self.semantic.host_artifact_supplier,
            provider=provider,
            model=model_name,
            schema=schema,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_output_tokens=min(8192, max(1024, 512 * answers)),
            expand_output_on_length=False,
            prompt_version=prompt_version,
        )
        if result.error:
            raise UnusableModelAnswer(f"Semantic claim binding failed: {result.error}")
        evaluations = result.value.get("evaluations", [])
        self._validate(evaluations, set(valid_claim_ids), set(passage_by_id), required)
        return {item["claim_id"]: item for item in evaluations}

    @staticmethod
    def _validate(
        evaluations: list[dict[str, Any]],
        valid_claim_ids: set[str],
        valid_passage_ids: set[str],
        required_passage_ids_by_claim: Mapping[str, list[str]],
    ) -> None:
        """Refuse an answer that skips a claim or a passage, or makes one up."""
        valid_semantic_statuses = {status.value for status in SemanticStatus}
        for evaluation in evaluations:
            claim_id_value = evaluation.get("claim_id")
            if (
                not isinstance(claim_id_value, str)
                or claim_id_value not in valid_claim_ids
            ):
                raise UnusableBindings(f"unknown claim IDs: ['{claim_id_value}']")
            semantic_status = evaluation.get("semantic_status")
            if semantic_status not in valid_semantic_statuses:
                raise UnusableBindings(
                    f"invalid semantic_status '{semantic_status}' for claim {claim_id_value}; "
                    f"expected one of {sorted(valid_semantic_statuses)}"
                )
            for judged in ("all_stated", "outdated", "answers_question"):
                if not isinstance(evaluation.get(judged), bool):
                    raise UnusableBindings(
                        f"claim {claim_id_value} has no usable {judged}"
                    )
            bindings = evaluation.get("bindings", [])
            if not bindings:
                raise UnusableBindings(
                    f"claim {claim_id_value} has no authoritative passage binding"
                )
            required_ids = list(
                dict.fromkeys(required_passage_ids_by_claim.get(claim_id_value, []))
            )
            observed_required_ids: list[str] = []
            for binding in bindings:
                passage_ids = binding.get("passage_ids", [])
                if required_ids and len(passage_ids) != 1:
                    raise UnusableBindings(
                        f"claim {claim_id_value} exact-source bindings must be singleton"
                    )
                for passage_id in passage_ids:
                    if passage_id not in valid_passage_ids:
                        raise UnusableBindings(f"unknown passage IDs: ['{passage_id}']")
                    if required_ids:
                        observed_required_ids.append(passage_id)
            if required_ids and (
                len(observed_required_ids) != len(set(observed_required_ids))
                or set(observed_required_ids) != set(required_ids)
            ):
                raise UnusableBindings(
                    f"claim {claim_id_value} must independently bind every required passage"
                )

        evaluated_claim_ids = [item.get("claim_id") for item in evaluations]
        if len(evaluated_claim_ids) != len(set(evaluated_claim_ids)):
            raise UnusableBindings(
                "claim binding output contains duplicate claim evaluations"
            )
        if set(evaluated_claim_ids) != valid_claim_ids:
            raise UnusableBindings(
                "claim binding output must evaluate every packet claim"
            )

    def _store_evaluations(
        self,
        *,
        packet_dict: dict[str, Any],
        evaluations: Mapping[str, dict[str, Any]],
        notes: Mapping[str, str],
        model_name: str,
        prompt_version: str,
        packet_revision: int,
    ) -> int:
        new_bindings = []
        updated_claims_map: dict[str, str] = {}
        uncertainties: dict[str, list[str]] = {}
        for claim_id_value, evaluation in evaluations.items():
            semantic_status = evaluation["semantic_status"]
            said = [notes[claim_id_value]] if claim_id_value in notes else []
            if not evaluation["all_stated"]:
                said.append(UNSTATED + str(evaluation.get("unstated") or "").strip())
            if evaluation["outdated"]:
                semantic_status = SemanticStatus.UNSUPPORTED.value
                said = ["the passages say that this has changed by today", *said]
            elif not evaluation["answers_question"]:
                # Its passages may well support it, but not as an answer to this.
                semantic_status = SemanticStatus.UNSUPPORTED.value
                said = said or ["the passages do not state the answer"]
            updated_claims_map[claim_id_value] = semantic_status
            uncertainties[claim_id_value] = said + [
                text
                for binding in evaluation.get("bindings", [])
                if (text := str(binding.get("uncertainty") or "").strip())
            ]
            for binding in evaluation.get("bindings", []):
                passage_ids = binding.get("passage_ids", [])
                if not passage_ids:
                    continue
                new_bindings.append(
                    {
                        "binding_id": str(uuid4()),
                        "claim_id": claim_id_value,
                        "passage_ids": passage_ids,
                        "relationship": binding["relationship"],
                        "confidence": binding.get("confidence", 0.0),
                        "uncertainty": binding.get("uncertainty", ""),
                        "model": model_name,
                        "prompt_version": prompt_version,
                        "schema_version": BINDING_SCHEMA_VERSION,
                        "input_packet_revision": packet_revision,
                    }
                )

        packet_dict["claim_evidence_bindings"] = []
        for claim in packet_dict.get("claims", []):
            claim_id = claim["claim_id"]
            if claim_id in updated_claims_map:
                claim["semantic_status"] = updated_claims_map[claim_id]
                claim["uncertainty"] = "; ".join(dict.fromkeys(uncertainties[claim_id]))
        packet_dict["claim_evidence_bindings"].extend(new_bindings)
        new_packet = load_model(packet_dict)
        return self.evidence.persist_packet(new_packet)
