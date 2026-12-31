"""Run the real check of answers on labelled ones. See scripts/score-answer-check."""

from __future__ import annotations

import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple
from uuid import UUID, uuid4

from firecrawl_skill.research_store.assessment.binding import ClaimBindingService
from firecrawl_skill.research_store.exact_source_authority import ANSWERING_STATUSES

FIXTURES = Path(__file__).parent / "fixtures"
DATA = json.loads((FIXTURES / "answer_checks.json").read_text())
PAGES, CASES = DATA["pages"], DATA["cases"]
PACKET = json.loads((FIXTURES / "research_domain/valid.json").read_text())[
    "evidence-packet-v1"
]


# Some weak=False cases concern facts nobody controls. These cited pages are
# positive controls with an identifiable publisher responsible for the answer.
OFFICIAL_PAGES = {
    "ca-2019",
    "cass",
    "innodb-docs",
    "intel-csr",
    "intel-news",
    "k8s",
    "lic-redis",
    "nginx-f5",
    "node-rel",
    "pg-limits",
    "py-312",
    "py-legacy",
    "py-org",
    "rabbit",
    "rate-boe",
    "redis-conf",
    "samples-conf",
    "sat-facts",
    "sat-moons",
    "sqlite",
    "un-news",
    "vault",
}


class CheckedAnswer(NamedTuple):
    status: str
    note: str
    primary: set[str]
    conflict: bool
    statement: str


class NothingStored:
    """Stands in for the store of model calls."""

    host_artifact_supplier = None

    def uow_factory(self) -> Any:
        status = {"lifecycle_revision": 1, "execution_mode": "autonomous_local"}
        runs = SimpleNamespace(get_run_status=lambda run_id: status)
        return nullcontext(SimpleNamespace(runs=runs))

    def start_model_call(self, *args: Any, **kwargs: Any) -> str:
        return str(uuid4())

    def finish_model_call(self, *args: Any, **kwargs: Any) -> list[UUID]:
        return []


def check(cases: list[dict[str, Any]]) -> list[CheckedAnswer]:
    """Return the status and the note that each answer gets."""
    names = list(dict.fromkeys(n for c in cases for n in c["cited"] + c["others"]))
    ids = {name: str(uuid4()) for name in names}
    claims = {str(uuid4()): case for case in cases}
    empty = {key: [] for key, value in PACKET.items() if isinstance(value, list)}
    packet = {
        **PACKET,
        **empty,
        "passages": [
            {
                **PACKET["passages"][0],
                "passage_id": ids[name],
                "text": PAGES[name]["text"],
                "source_url": PAGES[name]["url"],
            }
            for name in names
        ],
        "claims": [
            {
                "claim_id": claim_id,
                "statement": case["claim"],
                "semantic_status": "unassessed",
                "uncertainty": "",
            }
            for claim_id, case in claims.items()
        ],
    }
    stored: list[Any] = []
    evidence = SimpleNamespace(
        export_packet=lambda *_: packet,
        persist_packet=lambda value: stored.append(value) or 1,
    )
    service = ClaimBindingService(NothingStored(), evidence)  # type: ignore[arg-type]
    primary: dict[str, set[str]] = {}
    service.evaluate_claims(
        primary_sources=primary,
        run_id=UUID(PACKET["run_id"]),
        packet_revision=1,
        prompt_version="score",
        model_name=os.environ["GENERATIVE_MODEL"],
        questions={claim_id: case["question"] for claim_id, case in claims.items()},
        today=DATA["today"],
        page_dates={ids[name]: PAGES[name]["published"] for name in names},
        required_passage_ids_by_claim={
            claim_id: [ids[name] for name in case["cited"]]
            for claim_id, case in claims.items()
        },
    )
    return [
        CheckedAnswer(
            claim.semantic_status.value,
            claim.uncertainty,
            {
                name
                for name in claims[str(claim.claim_id)]["cited"]
                if ids[name] in primary[str(claim.claim_id)]
            },
            any(
                b.claim_id == claim.claim_id and b.relationship == "contradicts"
                for b in stored[0].claim_evidence_bindings
            ),
            claim.statement,
        )
        for claim in stored[0].claims
    ]


def main() -> None:
    size = int(sys.argv[1]) if len(sys.argv) > 1 else 1
    begun = time.monotonic()
    # Neighbours are often about the same thing, so mix them.
    step = max(1, len(CASES) // size)
    mixed = [case for start in range(step) for case in CASES[start::step]]
    groups = [mixed[start : start + size] for start in range(0, len(mixed), size)]
    with ThreadPoolExecutor(3) as lanes:
        checked = [found for group in lanes.map(check, groups) for found in group]

    caught = disputes = noticed = replaced = false = right = 0
    weak = false_primary = settled_conflicts = 0
    only_old = warned_old = warnings = 0
    official_cases = official_accepted = 0
    for case, (status, note, primary, conflict, statement) in zip(
        mixed, checked, strict=True
    ):
        official = OFFICIAL_PAGES.intersection(case["cited"])
        if official:
            official_cases += 1
            official_accepted += bool(official & primary)
            if not official & primary:
                print(f"official source refused: {case['id']}")
        if case["weak"] is True:
            weak += 1
            false_primary += bool(primary)
            if primary:
                print(f"weak source counted as primary: {case['id']}")
        passed = status in ANSWERING_STATUSES
        disputed = status == "contradicted"
        warnings += "only old evidence" in note or "do not establish when" in note
        wrong = ""
        if case["disputed"]:
            disputes += 1
            caught += disputed
            settled_conflicts += passed and conflict
            wrong = "" if disputed else "settled" if passed and conflict else "missed"
        elif case["outdated"]:
            if not case["others"]:
                only_old += 1
                warned_old += not passed
            replaced += bool(case["others"])
            noticed += bool(case["others"]) and not passed
            wrong = "kept" if passed and statement == case["claim"] else ""
        elif case["disputed"] is False:
            right += 1
            false += not passed
            wrong = "" if passed else "false alarm"
        if wrong:
            print(
                f"{wrong:12} {case['id']:24} {status}: {statement[:140]} | {note[:200]}"
            )
    print(
        f"Labelled disputes settled with conflicting passage shown: {settled_conflicts}"
    )
    print(
        f"Official cited pages recognized (cases): {official_accepted} of {official_cases}"
    )
    print(f"Weak sources counted as primary: {false_primary} of {weak}")
    print(f"disputed answers caught: {caught} of {disputes}")
    print(f"answers refused that a newer page replaces: {noticed} of {replaced}")
    print(
        f"stale answers warned or refused without another page: {warned_old} of {only_old}"
    )
    print(f"explicit age warnings across all labelled cases: {warnings}")
    print(f"right answers refused: {false} of {right}")
    print(f"{time.monotonic() - begun:.0f} s")


if __name__ == "__main__":
    main()
