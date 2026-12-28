#!/usr/bin/env python3
"""Verify RC-9 documentation against authoritative parser and storage contracts."""

from __future__ import annotations

import argparse

import pytest

RUN_ID = "fr_" + "a" * 32
INVOCATION_ID = "fc_" + "b" * 32


def _subcommands(parser: argparse.ArgumentParser) -> set[str]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return set(action.choices)
    return set()


def _options(parser: argparse.ArgumentParser) -> set[str]:
    return {
        option
        for action in parser._actions
        for option in getattr(action, "option_strings", ())
    }


class TestParserBackedExamples:
    def test_fsearch_examples_parse(self) -> None:
        from firecrawl_skill.research_store.fsearch_service import build_parser

        parser = build_parser()
        args = parser.parse_args(
            [
                "bounded query",
                "--research-run-id",
                RUN_ID,
                "--limit",
                "20",
                "--scrape-limit",
                "5",
                "--sources",
                "web,news",
                "--tbs",
                "qdr:d",
                "--invocation-id",
                INVOCATION_ID,
                "--idempotency-key",
                "stable-key",
                "--json",
            ]
        )
        assert args.research_run_id == RUN_ID
        assert args.scrape_limit == 5

        options = _options(parser)
        assert "--dir" in options
        assert "--reuse-search" not in options
        assert "--scrape-ranks" not in options

    def test_fscrape_examples_parse(self) -> None:
        from firecrawl_skill.research_store.fscrape_cli import build_parser

        parser = build_parser()
        args = parser.parse_args(
            [
                "https://example.com",
                "--research-run-id",
                RUN_ID,
                "--format",
                "markdown",
                "--invocation-id",
                INVOCATION_ID,
                "--idempotency-key",
                "stable-key",
                "--json",
            ]
        )
        assert args.research_run_id == RUN_ID
        assert args.format == "markdown"
        assert "--output-dir" not in _options(parser)

    @pytest.mark.parametrize(
        "argv",
        [
            ["runs", "--limit", "20"],
            ["invocations", "--run", RUN_ID, "--limit", "20"],
            ["search-responses", "--run", RUN_ID, "--limit", "20"],
            ["replay-search", "00000000-0000-0000-0000-000000000001"],
            [
                "scrape-candidates",
                "00000000-0000-0000-0000-000000000001",
                "--format",
                "markdown",
                "--idempotency-key",
                "stable-key",
            ],
            [
                "retry-candidates",
                "00000000-0000-0000-0000-000000000002",
                "--idempotency-key",
                "new-key",
            ],
            ["attempts", "--run", RUN_ID],
            ["inspect", "00000000-0000-0000-0000-000000000003"],
            [
                "passages",
                "00000000-0000-0000-0000-000000000003",
                "--limit",
                "20",
                "--max-chars",
                "20000",
                "--max-tokens",
                "4000",
            ],
            ["lexical-search", "terms", "--run", RUN_ID],
            ["pattern-search", "literal.identifier", "--mode", "literal"],
        ],
    )
    def test_finspect_examples_parse(self, argv: list[str]) -> None:
        from firecrawl_skill.research_store.inspection_cli import parser

        parsed = parser().parse_args(argv)
        assert parsed.command

    @pytest.mark.parametrize(
        "argv",
        [
            ["migrate"],
            ["status"],
            ["ingest-ready"],
            ["doctor"],
            ["verify-blobs"],
            ["worker", "--once", "--batch-size", "64"],
            ["index-list"],
            ["index-build", "--current-config", "--all"],
            ["reconcile-qdrant"],
            ["index-activate", "index-id"],
            ["index-rollback", "prior-index-id"],
            ["index-prune", "--dry-run"],
            ["endpoint-health"],
            ["resource-status"],
            ["rederive", "--snapshot", "snapshot-id"],
            ["export-invocation", INVOCATION_ID, "--output", "invocation.json"],
            ["export-run", RUN_ID, "--output", "run.json"],
            ["corpus-overview"],
            ["search-assets", "query", "--limit", "20"],
            ["inspect-asset", "candidate-id"],
            ["fetch-passages", "candidate-id", "--max-tokens", "2000"],
            ["run-status", RUN_ID],
        ],
    )
    def test_research_db_examples_parse(self, argv: list[str]) -> None:
        from firecrawl_skill.research_store.cli import parser

        parsed = parser().parse_args(argv)
        assert parsed.command

    def test_current_research_db_has_no_legacy_import_command(self) -> None:
        from firecrawl_skill.research_store.cli import parser

        commands = _subcommands(parser())
        assert "import-scratch" not in commands
