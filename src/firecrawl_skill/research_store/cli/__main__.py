import sys

from psycopg import OperationalError

from . import main

OUTAGE_EXIT = 75  # the same as ``fresearch``


def _connection_failed(exc: OperationalError) -> bool:
    """Tell a lost server from an error that a working server reported."""
    return exc.sqlstate is None or exc.sqlstate.startswith(("08", "57P"))


try:
    code = main()
except OperationalError as exc:
    if not _connection_failed(exc):
        raise
    print(f"ERROR: PostgreSQL could not be used: {exc}", file=sys.stderr)
    code = OUTAGE_EXIT
raise SystemExit(code)
