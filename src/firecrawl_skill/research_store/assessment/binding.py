"""Semantic claim-to-passage binding service."""

import json
import logging
import re
from collections.abc import Mapping
from copy import deepcopy
from difflib import SequenceMatcher
from functools import partial
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from firecrawl_skill.research_domain.models import SemanticStatus
from firecrawl_skill.research_domain.registry import load_model
from firecrawl_skill.research_store.assessment.evidence import EvidenceService

from ..authorized_semantic import call_authorized_structured as call_structured
from ..exact_source_authority import ANSWERING_STATUSES
from ..semantic_service import (
    SemanticCallService,
    UnusableModelAnswer,
    allow_only_ids,
    validate_structured_payload,
)

logger = logging.getLogger(__name__)

BINDING_SCHEMA_VERSION = 2
_PRESENT = (
    "A page that shows a state as present makes it certain for today, unless a "
    "passage says that it has ended or was due to end by today. "
)


class UnusableBindings(UnusableModelAnswer, ValueError):
    """The checking model left out or made up part of its answer."""


def _one_each(fields: dict[str, Any]) -> dict[str, Any]:
    """Describe an object that holds each of these fields exactly once."""
    return {
        "type": "object",
        "properties": fields,
        "required": list(fields),
        "additionalProperties": False,
    }


def _overstated(
    evaluations: Mapping[str, dict[str, Any]], claim: Mapping[str, Any]
) -> bool:
    """Whether a claim that counts as an answer says more than its passages."""
    evaluation = evaluations[claim["claim_id"]]
    return bool(
        evaluation["answers_question"]
        and evaluation["semantic_status"] in ANSWERING_STATUSES
        and not evaluation["outdated"]
        and not evaluation["all_stated"]
    )


def _removed(before: str, after: str) -> str:
    """Return the words a correction took out of an answer."""
    words = before.split()
    old, new = (
        [re.sub(r"\W+", "", word).casefold() or word for word in text.split()]
        for text in (before, after)
    )
    changes = SequenceMatcher(None, old, new, autojunk=False).get_opcodes()
    return "; ".join(
        " ".join(words[start:end]).rstrip(",;")
        for change, start, end, _, _ in changes
        if change in {"delete", "replace"}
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
        required_passage_ids_by_claim: Mapping[str, list[str]],
        idempotency_key: str | None = None,
    ) -> int:
        """Check each claim against its passages, and take out what they lack.

        A claim that says more than its passages is corrected and checked once
        more. What was taken out is noted with the claim. A doubt about an answer
        that passes is not: when measured, no such doubt was right.
        """
        packet_record = self.evidence.export_packet(run_id, packet_revision)
        if not packet_record:
            raise ValueError(f"EvidencePacket {run_id} r{packet_revision} not found")
        packet_dict = packet_record.get("payload", packet_record)
        claims = packet_dict.get("claims", [])
        if not claims:
            return packet_revision

        required = required_passage_ids_by_claim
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
                    if removed := _removed(claim["statement"], answers[claim_id]):
                        notes[claim_id] = (
                            f"left out, as the passages do not state it: {removed}"
                        )
                    claim["statement"] = answers[claim_id]
                    corrected.append(claim)
            if corrected:
                evaluations |= check(
                    claims=corrected,
                    required={
                        claim["claim_id"]: required[claim["claim_id"]]
                        for claim in corrected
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
        cited = {claim["claim_id"]: required[claim["claim_id"]] for claim in claims}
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
        required: Mapping[str, list[str]],
        provider: str,
        model_name: str,
        prompt_version: str,
        idempotency_key: str,
    ) -> dict[str, dict[str, Any]]:
        """Ask the model about these claims and return its answers by claim."""
        passages = packet_dict.get("passages", [])
        claim_ids = [claim["claim_id"] for claim in claims]
        if set(required) != set(claim_ids) or not all(required.values()):
            raise ValueError("every checked claim needs the passages it cites")
        cited = {passage_id for ids in required.values() for passage_id in ids}
        unknown = cited - {passage["passage_id"] for passage in passages}
        if unknown:
            raise ValueError(f"claims cite unknown passage IDs: {sorted(unknown)}")
        prompt_passages = [
            passage for passage in passages if passage["passage_id"] in cited
        ]

        system_prompt = (
            "You are a rigorous evidence evaluator. Determine whether the supplied "
            "passages support, contradict, qualify, or contextualize each claim. "
            "Return exactly one compact evaluation for every claim. "
            "Judge every passage of a claim on its own, under its ID. "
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
                    "required_passage_ids": required[claim["claim_id"]],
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
        # Each claim and passage has its own field, so the model can neither leave
        # one out nor mix up two long IDs.
        schema = deepcopy(self.schema)
        evaluation = schema["properties"]["evaluations"]["additionalProperties"]
        fields = evaluation["properties"]
        judgement = fields["bindings"]["additionalProperties"]
        schema["properties"]["evaluations"] = _one_each(
            {
                claim_id: evaluation
                | {
                    "properties": fields
                    | {"bindings": _one_each(dict.fromkeys(passage_ids, judgement))}
                }
                for claim_id, passage_ids in required.items()
            }
        )
        deterministic_fixture = {
            "evaluations": {
                claim_id: {
                    "unstated": "",
                    "all_stated": True,
                    "outdated": False,
                    "answers_question": True,
                    "semantic_status": "supported",
                    "bindings": {
                        passage_id: {
                            "relationship": "supports",
                            "confidence": 0.8,
                            "uncertainty": "deterministic debug fixture",
                        }
                        for passage_id in passage_ids
                    },
                }
                for claim_id, passage_ids in required.items()
            }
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
            max_output_tokens=min(
                8192, max(1024, 512 * sum(map(len, required.values())))
            ),
            expand_output_on_length=False,
            prompt_version=prompt_version,
        )
        if result.error:
            raise UnusableModelAnswer(f"Semantic claim binding failed: {result.error}")
        errors = validate_structured_payload(result.value, schema)
        if errors:
            raise UnusableBindings(f"incomplete check of the claims: {errors[0]}")
        return {
            claim_id: evaluation
            | {
                "bindings": [
                    {"passage_ids": [passage_id], **judged}
                    for passage_id, judged in evaluation["bindings"].items()
                ]
            }
            for claim_id, evaluation in result.value["evaluations"].items()
        }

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
            answers = (
                evaluation["answers_question"]
                and not evaluation["outdated"]
                and semantic_status in ANSWERING_STATUSES
            )
            if not answers and not evaluation["all_stated"]:
                unstated = str(evaluation.get("unstated") or "").strip()
                said.append(f"what the passages do not state: {unstated}")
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
                new_bindings.append(
                    {
                        "binding_id": str(uuid4()),
                        "claim_id": claim_id_value,
                        "passage_ids": binding["passage_ids"],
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
