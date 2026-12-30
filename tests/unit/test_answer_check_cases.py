"""The labelled answers that the check of answers is measured on."""

import json
from pathlib import Path

import pytest

DATA = json.loads(
    (Path(__file__).parents[1] / "fixtures/answer_checks.json").read_text()
)
PAGES, CASES = DATA["pages"], DATA["cases"]


def test_every_case_names_known_pages_and_every_page_is_used():
    assert len({case["id"] for case in CASES}) == len(CASES)
    assert all(case["cited"] for case in CASES)
    named = [page for case in CASES for page in case["cited"] + case["others"]]
    assert set(named) == set(PAGES)


@pytest.mark.parametrize("label", ["disputed", "outdated", "weak"])
def test_each_label_has_enough_cases_of_both_kinds(label):
    # Fewer than ten could not show nine out of ten; the clean ones show false alarms.
    values = [case[label] for case in CASES]
    assert set(values) <= {True, False, None}
    assert values.count(True) >= 10
    assert values.count(False) >= 2 * values.count(True)


def test_made_up_pages_do_not_carry_the_address_of_a_real_site():
    for name, page in PAGES.items():
        host = page["url"].split("/")[2]
        assert name.endswith("*") == host.endswith(".example")
