"""Integration test collection hooks."""

from __future__ import annotations

import pytest

# Core end-to-end whole-run tests that always run in the default suite.
# The remaining extended subprocess fault-injection matrix in test_whole_runs.py
# is marked ``whole_run_fault`` and run on demand via ``scripts/run-tests --all``.
_CORE_WHOLE_RUN_SMOKE = frozenset(
    {
        "test_a_run_keeps_searching_until_a_page_answers",
        "test_a_killed_run_can_be_continued",
        "test_five_continues_at_once_leave_one_good_result",
        "test_a_postgresql_outage_is_named_by_every_command",
        "test_frun_names_a_postgresql_outage",
        "test_a_curated_finish_stops_when_its_hold_is_lost",
        "test_a_half_answered_run_returns_the_answer_and_the_open_question",
        "test_each_planned_search_is_linked_to_what_it_found",
        "test_secondary_source_keeps_answer_and_leaves_source_gap",
        "test_a_run_is_never_created_without_its_settings",
        "test_a_period_in_the_question_has_to_be_met",
        "test_a_source_requirement_is_judged_on_the_final_evidence",
    }
)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    fault_marker = pytest.mark.whole_run_fault
    for item in items:
        if item.path.name != "test_whole_runs.py":
            continue
        base_name = item.name.split("[", 1)[0]
        if base_name not in _CORE_WHOLE_RUN_SMOKE:
            item.add_marker(fault_marker)
