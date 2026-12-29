"""One process at a time works on a run.

The hold is a PostgreSQL session lock, so it ends with the process: nothing has to
expire or be cleaned up after a kill.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import UUID

from .postgres import connect
from .run_service import StaleRunRevisionError

# Long enough for PostgreSQL to notice that a killed holder is gone.
WAIT_SECONDS = 2
_KEY = "hashtextextended('research-run:' || %s::text, 0)"


class RunHoldLostError(StaleRunRevisionError):
    """The hold's connection dropped, so another process may have the run."""


class RunHold:
    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def alive(self) -> bool:
        import psycopg

        try:
            self._connection.execute("SELECT 1")
        except psycopg.Error:
            return False
        return True

    def check(self) -> None:
        if not self.alive():
            raise RunHoldLostError("this process no longer holds the research run")


@contextmanager
def hold_run(
    run_service: Any, database_url: str, run_id: UUID
) -> Iterator[RunHold | None]:
    """Hold the run for this process, or yield ``None`` if another one has it.

    Until the hold ends, ``run_service`` changes the run's state only while it lasts.
    """
    from psycopg.errors import LockNotAvailable

    connection = connect(database_url)
    try:
        connection.autocommit = True
        # Over a network, a holder whose machine vanished is dropped in a minute.
        connection.execute("SET tcp_keepalives_idle = 30")
        connection.execute("SET tcp_keepalives_interval = 10")
        connection.execute("SET tcp_keepalives_count = 3")
        connection.execute(
            "SELECT set_config('lock_timeout', %s, false)", (f"{WAIT_SECONDS}s",)
        )
        try:
            connection.execute(f"SELECT pg_advisory_lock({_KEY})", (run_id,))
        except LockNotAvailable:
            yield None
        else:
            run_service.hold = RunHold(connection)
            try:
                yield run_service.hold
            finally:
                run_service.hold = None
    finally:
        connection.close()


def run_is_held(uow: Any, run_id: UUID) -> bool:
    """Whether some process is working on the run now."""
    with uow.connection.cursor() as cursor:
        cursor.execute(f"SELECT pg_try_advisory_xact_lock_shared({_KEY})", (run_id,))
        return not cursor.fetchone()[0]


__all__ = ["RunHold", "RunHoldLostError", "hold_run", "run_is_held"]
