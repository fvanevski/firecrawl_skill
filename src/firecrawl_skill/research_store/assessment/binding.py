"""Semantic claim-to-passage binding service."""

import json
import logging
import re
from collections.abc import Collection, Mapping
from copy import deepcopy
from datetime import date
from difflib import SequenceMatcher
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from firecrawl_skill.research_domain.models import EvidenceRelationship, SemanticStatus
from firecrawl_skill.research_domain.registry import load_model
from firecrawl_skill.research_store.assessment.evidence import EvidenceService

from ..acquisition.adapters.page_fallback import DEFAULT_EXCLUDED_HOSTS
from ..authorized_semantic import call_authorized_structured as call_structured
from ..archetype_profiles import archetype_profile
from ..domain_authority import is_low_authority_domain
from ..exact_source_authority import (
    ANSWERING_STATUSES,
    is_low_authority_mirror_or_archive,
    is_superseded_doc_url,
)
from ..publication_scope import publication_scope
from ..semantic_service import (
    SemanticCallService,
    UnusableModelAnswer,
    allow_only_ids,
    validate_structured_payload,
)
from ..temporal_policy import (
    answer_date_range,
    answer_recency_cutoff,
    current_answer_gap,
    time_window_gap,
)

logger = logging.getLogger(__name__)

BINDING_SCHEMA_VERSION = 3
_PRESENT = (
    "A page that shows a state as present makes it certain for today, unless a "
    "passage says that it has ended or was due to end by today. "
)

_COMPARE = (
    "After that, compare the claim with every passage. First set changes: true if "
    "the question asks how something is at present and the answer is of a kind that "
    "changes within months or a few years, such as a count, a price or rate, who holds "
    "a post, or the latest version. False for lasting facts, for settings, limits and "
    "rules in documentation, and for questions about the past or a named version. "
    "Then fill in statements for every passage, whether or not the claim cites it. "
    "says: the words or value with which the passage answers the question itself, in a "
    "few words, empty if it does not. as_of: the date for which it says so, as "
    "YYYY-MM-DD, YYYY-MM or YYYY: the date the text actually ties to this value or "
    "state. Leave it empty if the passage does not date the answer. Do not substitute "
    "the page date, website build date, date of a related article, or date of another "
    "event mentioned in the same passage. compared: how that stands to "
    "the claim. "
    "same: both can be right at once. The passage may round the value, use another "
    "unit or other words, explain it differently, say more or less, name the "
    "claim's answer beside something else, or differ only in a detail that the "
    "question does not ask about. "
    "different: both cannot be right at once: another length, number, date, name or "
    "rule for exactly the same thing. This holds also if the sources merely measured, "
    "counted or estimated differently or speak of different days, and if only a part "
    "of the answer is affected. "
    "other_thing: it is about something else than the question: another version, "
    "product, service, place or stage, such as a preview, a successor who has not "
    "started yet, or a hosted service built on the product; or a past state while the "
    "question is about another time. An enterprise or cluster edition (such as Redis "
    "Enterprise vs Redis OSS) or a deprecated older release is other_thing when the "
    "question asks about the standard current product. "
    "nothing: it does not answer the question. "
)


_SOURCE = (
    "Identify the owner independently of the pages found: who sets the rule, issues "
    "the product, maintains the official count or publishes the original finding? "
    "Give their name and the root URLs of their own relevant publications. Include "
    "the exact subdomain or, on a code host, the project repository. A distributor, "
    "packager, consultancy, mirror, aggregator or news reporter does not own "
    "someone else's fact or upstream project. Facts of nature, geography, history, "
    "general algorithms or encyclopedic trivia have no single owner: leave owner "
    "and publications empty (never name Wikipedia, Britannica or another "
    "encyclopedia as owner). "
    "An independent study or measurement is primary for its own published findings "
    "only if the question asks for that study or that publisher's figure. "
    "For a vendor-maintained product, the vendor's documentation and first-party "
    "engineering articles both count. For national population, use the statistical "
    "agency or organisation that produces the official figure. A site that copies "
    "the figure or projects its own number from that dataset is secondary. "
    "For each statement set issued only if the owner actually issued the page in its "
    "own capacity. An archived user's message, repost or copy is not issued by the "
    "owner, even on the same host. Judge what each page says independently of who "
    "published it. "
)

_NON_OWNER_DOMAINS = (
    "wikipedia.org",
    "britannica.com",
    "worldhistory.org",
)
_NO_OWNER_RE = re.compile(
    r"^(?:none|n/?a|no\s+(?:single\s+)?owner|unowned|not\s+applicable)\b",
    re.IGNORECASE,
)


def _claim_has_no_owner(evaluation: Mapping[str, Any]) -> bool:
    """Return whether claim_binding judged this fact to have no single owner."""
    if evaluation.get("publications"):
        return False
    owner = str(evaluation.get("owner") or "").strip()
    return not owner or bool(_NO_OWNER_RE.match(owner))


def _is_non_owner_host(address: str) -> bool:
    try:
        host = (urlsplit(address).hostname or "").casefold()
    except ValueError:
        return False
    return any(
        host == domain or host.endswith("." + domain) for domain in _NON_OWNER_DOMAINS
    )


def _published_at(address: str, publication: str) -> bool:
    """Match a named publishing site or repository against a stored page address."""
    root = publication_scope(publication)
    addr = publication_scope(address)
    return root is not None and addr is not None and root.matches(addr)


def _extract_primary_hint(evaluation: Mapping[str, Any]) -> dict[str, Any] | None:
    """Extract clean official domains and owning organization for follow-up queries."""
    if _claim_has_no_owner(evaluation):
        return None
    owner = str(evaluation.get("owner") or "").strip()
    sites: list[str] = []
    seen: set[str] = set()
    for raw in evaluation.get("publications") or ():
        scope = publication_scope(str(raw or ""), allow_bare=True)
        if scope is None or scope.port is not None:
            continue
        host = scope.host
        if _is_non_owner_host(f"https://{host}/"):
            continue
        if is_low_authority_mirror_or_archive(f"https://{host}/"):
            continue
        if any(
            host == excl or host.endswith("." + excl) for excl in DEFAULT_EXCLUDED_HOSTS
        ):
            continue
        if scope.site not in seen:
            seen.add(scope.site)
            sites.append(scope.site)
    if not owner and not sites:
        return None
    return {"owner": owner, "sites": tuple(sites)}


def _primary_passages(
    evaluation: Mapping[str, Any], addresses: Mapping[str, str]
) -> set[str]:
    if not evaluation.get("owner", "").strip():
        return set()
    return {
        pid
        for pid, statement in evaluation["statements"].items()
        if statement["issued"]
        and not _is_non_owner_host(addresses[pid])
        and any(
            _published_at(addresses[pid], site) for site in evaluation["publications"]
        )
    }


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


_MONTH_NUMBERS = {
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sep": 9,
    "sept": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}
_HISTORICAL_ISO_RE = re.compile(
    r"\b(?:as\s+of|in|on|during)\s+(\d{4}(?:-\d{2}(?:-\d{2})?)?)\b",
    re.IGNORECASE,
)
_HISTORICAL_MONTH_YEAR_RE = re.compile(
    r"\b(?:as\s+of|in|during)\s+(" + "|".join(_MONTH_NUMBERS) + r")\.?\s+(\d{4})\b",
    re.IGNORECASE,
)
_ANY_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2}|2100)\b")
_NON_HISTORICAL_CUE_RE = re.compile(
    r"\b(?:vs\.?|versus|compare[ds]?|current(?:ly)?|latest|now|today|since)\b",
    re.IGNORECASE,
)


def _historical_target_end(question: str, today: date) -> date | None:
    """Return the end date of an explicit past point-in-time question, if strictly before today."""
    if not question or _NON_HISTORICAL_CUE_RE.search(question):
        return None
    ends: list[date] = []
    for match in _HISTORICAL_MONTH_YEAR_RE.finditer(question):
        month_num = _MONTH_NUMBERS.get(match.group(1).casefold())
        year_num = int(match.group(2))
        if month_num and 1900 <= year_num <= 2100:
            days = answer_date_range(f"{year_num:04d}-{month_num:02d}")
            if days and days[1] < today:
                ends.append(days[1])
    for match in _HISTORICAL_ISO_RE.finditer(question):
        raw_date = match.group(1)
        year_num = int(raw_date[:4])
        if not (1900 <= year_num <= 2100):
            continue
        days = answer_date_range(raw_date)
        if days and days[1] < today:
            ends.append(days[1])
    if not ends:
        return None
    target_end = max(ends)
    # Disqualify if the question mentions any other plausible year later than
    # target_end (e.g. "2022 vs 2026" or "in 2020 ... in 2027").
    for year_match in _ANY_YEAR_RE.finditer(question):
        year_num = int(year_match.group(1))
        if year_num > target_end.year or year_num >= today.year:
            return None
    return target_end


def _disagreement(
    evaluation: Mapping[str, Any],
    cited: Collection[str],
    today: str,
    addresses: Mapping[str, str] | None = None,
    question: str = "",
    primary_passages: Collection[str] = (),
) -> tuple[bool, list[str]]:
    """Return the passages that give another answer, and whether they are newer.

    The model reports what each passage says and for when. Asked for the verdict
    itself, it often described a disagreement and then denied it.
    """
    statements = evaluation["statements"]
    cited_urls = [
        addresses[passage_id]
        for passage_id in cited
        if addresses and passage_id in addresses
    ]
    dates = [
        days
        for passage_id in cited
        if (days := answer_date_range(statements[passage_id]["as_of"]))
    ]
    # A cited page without a date may well be a live one, so only a recent page
    # can be taken as newer than it.
    now = date.fromisoformat(today)
    hist_end = (
        _historical_target_end(question, now) if not evaluation["changes"] else None
    )
    recently = answer_recency_cutoff(now)
    first = max((days[0] for days in dates), default=recently)
    last = max((days[1] for days in dates), default=recently)
    primary_set = set(primary_passages)
    cited_has_primary = bool(set(cited) & primary_set)
    newer, disputing = [], []
    for passage_id, statement in statements.items():
        if statement["compared"] != "different":
            continue
        if passage_id in cited:
            # The claim passed the check against its only passage.
            if len(cited) > 1:
                disputing.append(passage_id)
            continue
        if (
            addresses
            and passage_id in addresses
            and is_superseded_doc_url(addresses[passage_id], cited_urls)
        ):
            continue
        days = answer_date_range(statement["as_of"])
        if not evaluation["changes"]:
            if hist_end is not None and days and days[0] > hist_end:
                continue
            disputing.append(passage_id)
        elif days and last < days[0] <= now:
            newer.append(passage_id)
        elif first <= days[0] <= now if days else not dates:
            disputing.append(passage_id)
        # Otherwise it may be an older state of something that has changed since.
    # Do not let low-authority blogs/UGC/PR-wires alone contradict an official
    # primary source unless at least one non-low-authority source also disagrees.
    if cited_has_primary and addresses and not newer and disputing:
        non_low = [
            pid
            for pid in disputing
            if pid in primary_set
            or pid not in addresses
            or not is_low_authority_domain(addresses[pid])
        ]
        if not non_low:
            disputing = []
    return bool(newer), newer or disputing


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
        self.schema = json.loads((schemas / "claim-binding-v3.json").read_text())
        self.source_schema = json.loads((schemas / "claim-binding-v4.json").read_text())
        self.correction_schema = json.loads(
            (schemas / "claim-correction-v1.json").read_text()
        )

    def evaluate_packet(
        self,
        *,
        run_id: UUID,
        packet_dict: dict[str, Any],
        packet_revision: int,
        prompt_version: str,
        model_name: str,
        provider: str = "local",
        questions: Mapping[str, str],
        today: str,
        required_passage_ids_by_claim: Mapping[str, list[str]],
        page_dates: Mapping[str, str | None] | None = None,
        compare_with_others: bool = True,
        primary_sources: dict[str, set[str]] | None = None,
        unowned_claims: set[str] | None = None,
        primary_hints: dict[str, dict[str, Any]] | None = None,
        time_window: Mapping[str, Any] | None = None,
        temporal_basis: str = "none",
        research_archetype: str = "general",
        idempotency_key: str | None = None,
    ) -> Any:
        """Evaluate claims against passages and return the bound packet in memory."""
        return self._evaluate_claims_impl(
            run_id=run_id,
            packet_dict=deepcopy(packet_dict),
            packet_revision=packet_revision,
            prompt_version=prompt_version,
            model_name=model_name,
            provider=provider,
            questions=questions,
            today=today,
            required_passage_ids_by_claim=required_passage_ids_by_claim,
            page_dates=page_dates,
            compare_with_others=compare_with_others,
            primary_sources=primary_sources,
            unowned_claims=unowned_claims,
            primary_hints=primary_hints,
            time_window=time_window,
            temporal_basis=temporal_basis,
            research_archetype=research_archetype,
            idempotency_key=idempotency_key,
            persist=False,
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
        page_dates: Mapping[str, str | None] | None = None,
        compare_with_others: bool = True,
        primary_sources: dict[str, set[str]] | None = None,
        unowned_claims: set[str] | None = None,
        primary_hints: dict[str, dict[str, Any]] | None = None,
        time_window: Mapping[str, Any] | None = None,
        temporal_basis: str = "none",
        research_archetype: str = "general",
        idempotency_key: str | None = None,
    ) -> int:
        """Check each claim against its passages, and take out what they lack.

        A claim that says more than its passages is corrected and checked once
        more. What was taken out is noted with the claim. A doubt about an answer
        that passes is not: when measured, no such doubt was right.

        The same call compares each claim with every passage of the packet. An
        answer that another page disputes, or that a newer page replaces, does not
        count as one. ``compare_with_others`` is off when the question names the
        pages to answer from.
        """
        packet_record = self.evidence.export_packet(run_id, packet_revision)
        if not packet_record:
            raise ValueError(f"EvidencePacket {run_id} r{packet_revision} not found")
        packet_dict = packet_record.get("payload", packet_record)
        if not packet_dict.get("claims", []):
            return packet_revision
        return int(
            self._evaluate_claims_impl(
                run_id=run_id,
                packet_dict=packet_dict,
                packet_revision=packet_revision,
                prompt_version=prompt_version,
                model_name=model_name,
                provider=provider,
                questions=questions,
                today=today,
                required_passage_ids_by_claim=required_passage_ids_by_claim,
                page_dates=page_dates,
                compare_with_others=compare_with_others,
                primary_sources=primary_sources,
                unowned_claims=unowned_claims,
                primary_hints=primary_hints,
                time_window=time_window,
                temporal_basis=temporal_basis,
                research_archetype=research_archetype,
                idempotency_key=idempotency_key,
                persist=True,
            )
        )

    def _evaluate_claims_impl(
        self,
        *,
        run_id: UUID,
        packet_dict: dict[str, Any],
        packet_revision: int,
        prompt_version: str,
        model_name: str,
        provider: str,
        questions: Mapping[str, str],
        today: str,
        required_passage_ids_by_claim: Mapping[str, list[str]],
        page_dates: Mapping[str, str | None] | None,
        compare_with_others: bool,
        primary_sources: dict[str, set[str]] | None,
        unowned_claims: set[str] | None,
        primary_hints: dict[str, dict[str, Any]] | None,
        time_window: Mapping[str, Any] | None = None,
        temporal_basis: str = "none",
        research_archetype: str = "general",
        idempotency_key: str | None,
        persist: bool,
    ) -> Any:
        claims = packet_dict.get("claims", [])
        if not claims:
            return packet_revision if persist else load_model(packet_dict)

        required = dict(required_passage_ids_by_claim)
        version = 4 if primary_sources is not None else BINDING_SCHEMA_VERSION
        key = idempotency_key or f"{run_id}-r{packet_revision}-binding"
        if version == 4:
            key += "-v4"
        check = partial(
            self._check,
            run_id=run_id,
            packet_revision=packet_revision,
            packet_dict=packet_dict,
            questions=questions,
            today=today,
            compare_with_others=compare_with_others,
            check_sources=primary_sources is not None,
            research_archetype=research_archetype,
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
        if primary_sources is not None:
            addresses = {
                p["passage_id"]: p["source_url"] for p in packet_dict["passages"]
            }
            primary_sources.update(
                {
                    cid: _primary_passages(evaluation, addresses)
                    for cid, evaluation in evaluations.items()
                }
            )
            if unowned_claims is not None:
                unowned_claims.update(
                    cid
                    for cid, evaluation in evaluations.items()
                    if _claim_has_no_owner(evaluation)
                )
            if primary_hints is not None:
                for cid, evaluation in evaluations.items():
                    hint = _extract_primary_hint(evaluation)
                    if hint is not None:
                        primary_hints[cid] = hint
        return self._store_evaluations(
            packet_dict=packet_dict,
            evaluations=evaluations,
            cited=required,
            questions=questions,
            today=today,
            notes=notes,
            preferred=primary_sources if compare_with_others else None,
            check_current=compare_with_others,
            page_dates=page_dates,
            time_window=time_window,
            temporal_basis=temporal_basis,
            schema_version=version,
            model_name=model_name,
            prompt_version=prompt_version,
            packet_revision=packet_revision,
            persist=persist,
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
        compare_with_others: bool,
        check_sources: bool,
        research_archetype: str = "general",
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
            passage
            for passage in passages
            if compare_with_others or passage["passage_id"] in cited
        ]
        shown = [passage["passage_id"] for passage in prompt_passages]

        source_guidance = (
            _SOURCE + archetype_profile(research_archetype).binding_source_note
            if check_sources
            else ""
        )
        system_prompt = (
            "You are a rigorous evidence evaluator. Determine whether the supplied "
            "passages that a claim requires support, contradict, qualify, or "
            "contextualize it. "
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
            "date the question names? A true statement about another one does not. "
            "If the question asks for a specific number, limit, size, date, or version, "
            "a vague summary or pointer to another page without stating that value does "
            "not answer it (answers_question=false). An "
            "unstated detail that the question does not ask for makes a claim "
            "qualified, not contradicted. "
            + _COMPARE
            + source_guidance
            + "Never repeat identifiers. Keep uncertainty concise. Respond strictly "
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
                {
                    "passage_id": passage["passage_id"],
                    "address": passage["source_url"],
                    "text": passage["text"],
                }
                for passage in prompt_passages
            ],
        }
        user_prompt = json.dumps(user_prompt_data, separators=(",", ":"))
        context = self._context(
            run_id,
            packet_revision,
            "claim_binding",
            "claim-binding-v4" if check_sources else "claim-binding-v3",
            4 if check_sources else BINDING_SCHEMA_VERSION,
            idempotency_key,
        )
        # Each claim and passage has its own field, so the model can neither leave
        # one out nor mix up two long IDs.
        schema = deepcopy(self.source_schema if check_sources else self.schema)
        evaluation = schema["properties"]["evaluations"]["additionalProperties"]
        fields = evaluation["properties"]
        judgement = fields["bindings"]["additionalProperties"]
        statement = fields["statements"]["additionalProperties"]
        schema["properties"]["evaluations"] = _one_each(
            {
                claim_id: evaluation
                | {
                    "properties": fields
                    | {
                        "bindings": _one_each(dict.fromkeys(passage_ids, judgement)),
                        "statements": _one_each(dict.fromkeys(shown, statement)),
                    }
                }
                for claim_id, passage_ids in required.items()
            }
        )
        fixture_addresses = {
            p["passage_id"]: p["source_url"].split("?", 1)[0].split("#", 1)[0]
            for p in prompt_passages
        }
        deterministic_fixture = {
            "evaluations": {
                claim_id: {
                    **(
                        {
                            "owner": "deterministic fixture publisher",
                            "publications": list(
                                dict.fromkeys(
                                    fixture_addresses[pid] for pid in passage_ids
                                )
                            )[:6],
                        }
                        if check_sources
                        else {}
                    ),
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
                    "changes": False,
                    "statements": {
                        passage_id: {
                            "says": "",
                            "as_of": "",
                            "compared": "nothing",
                            **(
                                {"issued": passage_id in passage_ids}
                                if check_sources
                                else {}
                            ),
                        }
                        for passage_id in shown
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
                8192,
                max(1024, 512 * sum(map(len, required.values())))
                + 64 * len(required) * len(shown),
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
        cited: Mapping[str, list[str]],
        today: str,
        notes: Mapping[str, str],
        questions: Mapping[str, str] | None = None,
        preferred: Mapping[str, set[str]] | None = None,
        schema_version: int = BINDING_SCHEMA_VERSION,
        check_current: bool = False,
        page_dates: Mapping[str, str | None] | None = None,
        time_window: Mapping[str, Any] | None = None,
        temporal_basis: str = "none",
        model_name: str,
        prompt_version: str,
        packet_revision: int,
        persist: bool = True,
    ) -> Any:
        new_bindings = []
        updated_claims_map: dict[str, str] = {}
        uncertainties: dict[str, list[str]] = {}
        addresses = {
            passage["passage_id"]: passage["source_url"]
            for passage in packet_dict["passages"]
        }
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
            primary = (preferred or {}).get(claim_id_value, set())
            sources = cited[claim_id_value]
            newer, others = _disagreement(
                evaluation,
                sources,
                today,
                addresses=addresses,
                question=(questions or {}).get(claim_id_value, ""),
                primary_passages=primary,
            )
            if answers and others:
                semantic_status = (
                    SemanticStatus.UNSUPPORTED if newer else SemanticStatus.CONTRADICTED
                ).value
                found = {
                    passage_id: f"{addresses[passage_id]} says: "
                    + evaluation["statements"][passage_id]["says"]
                    for passage_id in others
                }
                kind = "a newer page" if newer else "another page"
                said = [
                    f"{kind} gives another answer: {'; '.join(found.values())}",
                    *said,
                ]
                evaluation["bindings"] = [
                    binding
                    for binding in evaluation["bindings"]
                    if binding["passage_ids"][0] not in found
                ] + [
                    {
                        "passage_ids": [passage_id],
                        "relationship": EvidenceRelationship.CONTRADICTS.value,
                        # The model compares without saying how sure it is.
                        "confidence": 0.5,
                        "uncertainty": "",
                    }
                    for passage_id in found
                ]
            if (
                answers
                and not others
                and semantic_status in ANSWERING_STATUSES
                and primary
            ):
                cited_supporting = {
                    pid
                    for binding in evaluation["bindings"]
                    if binding["relationship"] in {"supports", "qualifies"}
                    for pid in binding["passage_ids"]
                }
                if not (cited_supporting & primary):
                    existing_pids = {
                        pid
                        for binding in evaluation["bindings"]
                        for pid in binding["passage_ids"]
                    }
                    agreeing_primary = [
                        pid
                        for pid in sorted(primary)
                        if pid not in existing_pids
                        and (stmt := evaluation.get("statements", {}).get(pid))
                        and stmt.get("compared") == "same"
                        and str(stmt.get("says") or "").strip()
                    ][:2]
                    if agreeing_primary:
                        evaluation["bindings"] = list(evaluation["bindings"]) + [
                            {
                                "passage_ids": [pid],
                                "relationship": EvidenceRelationship.SUPPORTS.value,
                                "confidence": 0.9,
                                "uncertainty": "",
                            }
                            for pid in agreeing_primary
                        ]
            if (
                check_current
                and evaluation["changes"]
                and semantic_status in ANSWERING_STATUSES
            ):
                supporting = {
                    pid: evaluation["statements"][pid]["as_of"]
                    for binding in evaluation["bindings"]
                    if binding["relationship"] in {"supports", "qualifies"}
                    for pid in binding["passage_ids"]
                }
                gap = current_answer_gap(
                    supporting,
                    page_dates or {},
                    primary if preferred is not None else None,
                    today=date.fromisoformat(today),
                )
                if gap:
                    semantic_status = SemanticStatus.UNSUPPORTED.value
                    said.insert(0, gap)
            if time_window and semantic_status in ANSWERING_STATUSES:
                statements = evaluation.get("statements") or {}
                supporting = {
                    pid: str((statements.get(pid) or {}).get("as_of") or "")
                    for binding in evaluation["bindings"]
                    if binding["relationship"] in {"supports", "qualifies"}
                    for pid in binding["passage_ids"]
                }
                w_gap = time_window_gap(
                    supporting,
                    page_dates or {},
                    time_window,
                    temporal_basis=temporal_basis,
                )
                if w_gap:
                    semantic_status = SemanticStatus.UNSUPPORTED.value
                    said.insert(0, w_gap)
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
                        "schema_version": schema_version,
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
        return self.evidence.persist_packet(new_packet) if persist else new_packet
