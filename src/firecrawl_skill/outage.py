"""Stopping research when a service it needs cannot be used.

An outage says nothing about the question being researched, so it must not be
recorded as a finding or a failure. The process stops where it is, as if it had
been killed, and names the service. ``fresearch continue`` picks the run up again.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_STOPS: ContextVar[bool] = ContextVar("stops_on_outage", default=False)


class ServiceUnavailable(BaseException):  # noqa: N818
    """Not an ``Exception``: no handler on the way may turn it into a result."""

    def __init__(self, service: str, reason: object) -> None:
        super().__init__(f"{service} could not be used: {reason}")
        self.run_id: str | None = None


@contextmanager
def stop_on_outage() -> Iterator[None]:
    """Make outages stop the work inside this block."""
    token = _STOPS.set(True)
    try:
        yield
    finally:
        _STOPS.reset(token)


def report_outage(service: str, reason: object) -> None:
    """Stop if the caller is a research run; other commands handle it themselves."""
    if _STOPS.get():
        raise ServiceUnavailable(service, reason)


__all__ = ["ServiceUnavailable", "report_outage", "stop_on_outage"]
