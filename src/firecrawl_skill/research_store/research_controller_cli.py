"""Agent-facing CLI for the canonical deterministic research controller."""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from typing import Any
from uuid import UUID

from .operator_action_service import validate_public_action_id
from ..outage import ServiceUnavailable, stop_on_outage
from .research_controller_contract import (
    ACTION_RESTORE_SERVICE,
    DELIVERY_HOST_HANDOFF,
    DELIVERY_MODES,
    DISPOSITION_BLOCKED,
    DISPOSITION_CANCELLED,
    DISPOSITION_CONTINUE,
    DISPOSITION_FAILED,
    DISPOSITION_OPERATOR,
    RUNTIME_RESULT_SCHEMA_VERSION,
    WorkflowRuntimeResult,
    bounded_messages,
    validate_public_run_id,
)

_RESUMABLE_EXIT = 75


def _validated_arg(value: str, validator: Callable[[str], str]) -> str:
    try:
        return validator(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _public_run_id_arg(value: str) -> str:
    return _validated_arg(value, validate_public_run_id)


def _public_action_id_arg(value: str) -> str:
    return _validated_arg(value, validate_public_action_id)


def _uuid_arg(value: str) -> str:
    try:
        UUID(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected UUID") from exc
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    run = subparsers.add_parser("run", help="start and advance one research run")
    run.add_argument("objective", nargs="+")
    run.add_argument(
        "--retained-only",
        action="store_true",
        help="forbid provider acquisition for this run",
    )
    run.add_argument(
        "--curated",
        action="store_true",
        help="require one durable human evidence-selection action before completion",
    )
    run.add_argument(
        "--delivery-mode",
        choices=tuple(sorted(DELIVERY_MODES)),
        default=DELIVERY_HOST_HANDOFF,
        help="terminal delivery contract (default: host_handoff)",
    )

    for name in ("continue", "status", "result"):
        command = subparsers.add_parser(name)
        command.add_argument("run_id", type=_public_run_id_arg)

    action = subparsers.add_parser("action", help="inspect one public operator action")
    action.add_argument("action_id", type=_public_action_id_arg)

    approve = subparsers.add_parser("approve", help="approve one soft policy action")
    approve.add_argument("action_id", type=_public_action_id_arg)
    approve.add_argument("--reason", required=True)
    approve.add_argument("--authorized-by", required=True)

    resolve = subparsers.add_parser(
        "resolve", help="accept one exact semantic ambiguity proposal"
    )
    resolve.add_argument("action_id", type=_public_action_id_arg)
    resolve.add_argument("--accept-proposed-intent", action="store_true", required=True)
    resolve.add_argument("--reason", required=True)
    resolve.add_argument("--authorized-by", required=True)

    fork = subparsers.add_parser("fork", help="fork a material scope change")
    fork.add_argument("action_id", type=_public_action_id_arg)
    fork.add_argument("revised_objective", nargs="+")
    fork.add_argument("--reason", required=True)
    fork.add_argument("--authorized-by", required=True)

    curate = subparsers.add_parser(
        "curate", help="submit one complete curated selection"
    )
    curate.add_argument("action_id", type=_public_action_id_arg)
    curate.add_argument("--retain", action="append", required=True, type=_uuid_arg)
    curate.add_argument("--reject-rest", action="store_true", required=True)
    curate.add_argument("--reason", required=True)
    curate.add_argument("--authorized-by", required=True)

    return parser


def _emit(value: Any) -> dict[str, Any]:
    payload = value.to_dict() if hasattr(value, "to_dict") else dict(value)
    print(json.dumps(payload, sort_keys=True, default=str))
    return payload


def _exit_code(payload: dict[str, Any]) -> int:
    disposition = str(payload.get("disposition") or "")
    if disposition in {DISPOSITION_FAILED, DISPOSITION_CANCELLED}:
        return 1
    if disposition == DISPOSITION_BLOCKED and (
        payload.get("terminal") is True
        or payload.get("lifecycle_state")
        in {"completed", "partial", "failed", "cancelled"}
    ):
        return 1
    if disposition in {
        DISPOSITION_BLOCKED,
        DISPOSITION_OPERATOR,
        DISPOSITION_CONTINUE,
    }:
        return _RESUMABLE_EXIT
    return 0


def main(argv: list[str] | None = None) -> int:
    from psycopg import OperationalError

    args = build_parser().parse_args(argv)
    try:
        with stop_on_outage():
            value = _run_command(args)
    except (
        KeyError,
        OperationalError,
        RuntimeError,
        ServiceUnavailable,
        TypeError,
        ValueError,
    ) as exc:
        if isinstance(exc, OperationalError):
            exc = ServiceUnavailable("PostgreSQL", exc)
        outage = exc if isinstance(exc, ServiceUnavailable) else None
        value = WorkflowRuntimeResult(
            schema_version=RUNTIME_RESULT_SCHEMA_VERSION,
            command=args.command,
            disposition=DISPOSITION_BLOCKED,
            diagnostics=bounded_messages([exc]),
            run_id=(outage and outage.run_id) or getattr(args, "run_id", None),
            action_id=getattr(args, "action_id", None),
            action_kind=ACTION_RESTORE_SERVICE if outage else None,
        )
    payload = _emit(value)
    return _exit_code(payload)


def _run_command(args: argparse.Namespace) -> Any:
    from .research_controller import build_research_controller

    controller = build_research_controller()
    if args.command == "run":
        return controller.run(
            " ".join(args.objective),
            retained_only=bool(args.retained_only),
            curated=bool(args.curated),
            delivery_mode=args.delivery_mode,
        )
    if args.command == "continue":
        return controller.continue_run(args.run_id)
    if args.command == "status":
        return controller.status(args.run_id)
    if args.command == "result":
        return controller.result(args.run_id)
    if args.command == "action":
        return controller.action(args.action_id)
    if args.command == "approve":
        return controller.approve(
            args.action_id,
            reason=args.reason,
            authorized_by=args.authorized_by,
        )
    if args.command == "resolve":
        return controller.resolve(
            args.action_id,
            accept_proposed_intent=bool(args.accept_proposed_intent),
            reason=args.reason,
            authorized_by=args.authorized_by,
        )
    if args.command == "fork":
        return controller.fork(
            args.action_id,
            " ".join(args.revised_objective),
            reason=args.reason,
            authorized_by=args.authorized_by,
        )
    if args.command == "curate":
        return controller.curate(
            args.action_id,
            retain_subject_ids=[UUID(value) for value in args.retain],
            reject_rest=bool(args.reject_rest),
            reason=args.reason,
            authorized_by=args.authorized_by,
        )
    # argparse enforces the command set.
    raise AssertionError(args.command)


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["build_parser", "main"]
