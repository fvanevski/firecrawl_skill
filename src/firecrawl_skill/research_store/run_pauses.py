"""Pausing a run for a problem that may pass, but not for ever.

Some problems look the same whether they pass or not: Firecrawl rejects every
search, no page of a round gets a reply, or the model's answer is unusable. The
run then stops so that it can be continued later. After ``MAX_PAUSES`` pauses for
the same cause it goes on without what it could not get.

A service that cannot be reached at all is never the run's fault. It has no limit.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from uuid import UUID

MAX_PAUSES = 2
_EVENT = "run_paused"

SEARCHES_REJECTED = "searches rejected"
NO_PAGE_REPLY = "no page got a reply"
UNUSABLE_ANSWER = "unusable model answer"


def may_pause(
    uow_factory: Callable[[], Any], run_id: UUID, cause: str, reason: object
) -> bool:
    """Record a pause for this cause, unless the run has used them all."""
    with uow_factory() as uow:
        events = uow.runs.list_events(run_id, event_type=_EVENT, limit=1000, offset=0)
        pauses = sum(event["payload"]["cause"] == cause for event in events)
        if pauses >= MAX_PAUSES:
            return False
        uow.runs.append_event(
            run_id,
            _EVENT,
            "system",
            f"{_EVENT}:{cause}:{pauses + 1}",
            actor_identifier="run_pauses",
            payload={"cause": cause, "reason": str(reason)},
        )
    return True


__all__ = [
    "MAX_PAUSES",
    "NO_PAGE_REPLY",
    "SEARCHES_REJECTED",
    "UNUSABLE_ANSWER",
    "may_pause",
]
