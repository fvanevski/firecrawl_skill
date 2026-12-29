"""Compatibility command family for canonical CLI overlay contracts.

These commands intentionally use raw argv because the canonical package overlays
stricter/current grammar on top of the historical parser definitions.  Keeping
that compatibility boundary in one family preserves the public CLI contract
without retaining command-specific execution in the package root.
"""

from __future__ import annotations

import argparse
import sys

COMMANDS = {"index-reconcile", "reconcile-qdrant"}


def _reconcile_parser(command: str) -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog=f"research-db {command}")
    root.add_argument(
        "run",
        nargs="?",
        help=(
            "research run UUID or external_run_id; when omitted, report only "
            "current projection-wide compatibility (no historical run claim)"
        ),
    )
    root.add_argument(
        "--repair",
        action="store_true",
        help=(
            "explicitly perform bounded projection repairs (requeue exact chunks, "
            "delete PostgreSQL-orphaned points, create missing payload indexes)"
        ),
    )
    return root


def _run_reconcile(command: str, argv: list[str], deps) -> int:
    args = _reconcile_parser(command).parse_args(argv)
    config = deps.StoreConfig.from_env()
    try:
        if args.run:
            result = deps.reconcile_run(config, args.run, repair=args.repair)
        else:
            result = deps.reconcile_projection_compat(
                config,
                repair=args.repair,
                index_build=deps._index_build,
            )
    except deps.ReconciliationError as exc:
        print(
            deps.dumps(
                {
                    "schema_version": "qdrant-reconciliation-v2",
                    "ok": False,
                    "scope": "run" if args.run else "projection",
                    "error": str(exc),
                }
            ),
            file=sys.stderr,
        )
        return 2
    print(deps.dumps(result))
    final = result.get("post_repair") or result
    return 0 if final.get("ok", False) else 1


def run_argv(command: str, argv: list[str], deps) -> int:
    """Parse and execute one canonical compatibility-overlay command."""
    if command in {"index-reconcile", "reconcile-qdrant"}:
        return _run_reconcile(command, argv, deps)
    raise AssertionError(command)
