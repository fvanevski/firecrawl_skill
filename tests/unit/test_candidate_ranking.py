"""Candidate ranking and the coverage it scores against."""

from __future__ import annotations
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import pytest
from firecrawl_skill.research_domain.models import FreshnessStatus
from firecrawl_skill.research_store.acquisition.candidate_ranking import (
    CandidateBudget,
    RankingPolicy,
    UrlType,
    assess_freshness,
    check_corpus_budget,
    classify_url,
    compute_ranking_score,
    rank_to_base_score,
)
from firecrawl_skill.research_store.acquisition.classifier import classify_url_type
from uuid import uuid4
from firecrawl_skill.research_store.acquisition.temporal_acquisition import (
    TemporalAcquisitionService,
)
from firecrawl_skill.research_store.budget_policy import conservative_research_spec


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://example.com/2026/news/story", UrlType.ARTICLE),
        ("https://example.com/live-updates/election", UrlType.LIVE_BLOG),
        ("https://www.postgresql.org/about/press-release/18", UrlType.OFFICIAL_RELEASE),
        ("https://www.prnewswire.com/news-releases/x", UrlType.TOPIC_HUB),
        ("https://apnews.com/hub/climate-change", UrlType.TOPIC_HUB),
        ("https://www.whitehouse.gov/", UrlType.HOME_PAGE),
        ("https://en.wikipedia.org/wiki/Web_scraping", UrlType.REFERENCE_PAGE),
        ("https://example.com/search?q=research", UrlType.SEARCH_PAGE),
        ("not-a-url", UrlType.UNKNOWN),
        ("file:///tmp/local", UrlType.UNKNOWN),
    ],
)
def test_structural_url_types_are_reachable(url, expected):
    assert classify_url(url) == expected


def test_classifier_compatibility_surface_delegates_to_canonical_classifier():
    urls = [
        "https://apnews.com/hub/climate-change",
        "https://en.wikipedia.org/wiki/Web_scraping",
        "https://www.whitehouse.gov/",
        "not-a-url",
    ]
    for url in urls:
        assert classify_url_type(url) == classify_url(url).value


def test_wikipedia_reference_receives_narrow_objective_penalty():
    url_type = classify_url("https://en.wikipedia.org/wiki/Web_scraping")
    score = compute_ranking_score(
        0.8,
        url_type,
        FreshnessStatus.SATISFIED,
        False,
        20_000,
    )
    assert url_type == UrlType.REFERENCE_PAGE
    assert score.url_type_penalty > 0
    assert score.total < score.base_score


def test_ap_hub_and_white_house_home_receive_stronger_structural_penalties():
    ap = compute_ranking_score(
        0.8,
        classify_url("https://apnews.com/hub/climate-change"),
        FreshnessStatus.SATISFIED,
        False,
        20_000,
    )
    white_house = compute_ranking_score(
        0.8,
        classify_url("https://www.whitehouse.gov/"),
        FreshnessStatus.SATISFIED,
        False,
        20_000,
    )
    article = compute_ranking_score(
        0.8,
        UrlType.ARTICLE,
        FreshnessStatus.SATISFIED,
        False,
        20_000,
    )
    assert article.total > ap.total
    assert article.total > white_house.total


def test_freshness_threshold_matches_documented_contract():
    now = datetime(2026, 8, 7, tzinfo=timezone.utc)
    within = now - timedelta(days=365)
    outside = now - timedelta(days=366)
    within_status, within_reason = assess_freshness(within, now)
    outside_status, outside_reason = assess_freshness(outside, now)
    assert within_status == FreshnessStatus.SATISFIED
    assert outside_status == FreshnessStatus.UNSATISFIED
    assert "365" in within_reason
    assert "exceeds stale threshold 365" in outside_reason


def test_explicit_freshness_window_is_configurable():
    now = datetime(2026, 8, 7, tzinfo=timezone.utc)
    published = now - timedelta(days=8)
    status, _ = assess_freshness(published, now, stale_after_days=7)
    assert status == FreshnessStatus.UNSATISFIED


def test_provider_ordinal_translates_to_monotonic_base_score():
    values = [rank_to_base_score(rank, 5) for rank in range(1, 6)]
    assert values == sorted(values, reverse=True)
    assert values[0] == 1.0
    assert values[-1] == pytest.approx(0.2)


def test_relevant_dated_article_outranks_generic_hub():
    article = compute_ranking_score(
        0.8,
        UrlType.ARTICLE,
        FreshnessStatus.SATISFIED,
        False,
        10_000,
    )
    hub = compute_ranking_score(
        0.8,
        UrlType.TOPIC_HUB,
        FreshnessStatus.SATISFIED,
        False,
        10_000,
    )
    assert article.total > hub.total


def test_ranking_penalizes_stale_duplicate_and_extreme_size():
    policy = RankingPolicy()
    score = compute_ranking_score(
        1.0,
        UrlType.ARTICLE,
        FreshnessStatus.UNSATISFIED,
        True,
        policy.extreme_size_large_threshold,
        policy=policy,
    )
    assert score.freshness_penalty == policy.stale_date_penalty
    assert score.duplication_penalty == policy.duplication_penalty
    assert score.size_penalty == policy.extreme_size_penalty
    assert "freshness=unsatisfied" in score.rationale
    assert "duplication=yes" in score.rationale


def test_normal_article_size_is_not_treated_as_extreme():
    score = compute_ranking_score(
        0.9,
        UrlType.ARTICLE,
        FreshnessStatus.SATISFIED,
        False,
        20_000,
    )
    assert score.size_penalty == 0.0


@pytest.mark.parametrize(
    ("limit", "position"),
    [
        ("max_candidates", 0),
        ("max_exploratory_extraction_attempts", 1),
    ],
)
def test_a_limit_holds_up_to_its_value_and_not_beyond(limit: str, position: int):
    budget = replace(CandidateBudget(), **{limit: 5})
    for used, accepted in ((5, True), (6, False)):
        amounts = [0, 0]
        amounts[position] = used
        result = check_corpus_budget(*amounts, budget=budget)
        assert result.accepted is accepted
        assert [item.limit_name for item in result.violations] == (
            [] if accepted else [limit]
        )


def test_budget_is_environment_configurable(monkeypatch):
    monkeypatch.setenv("FIRECRAWL_BUDGET_MAX_CANDIDATES", "3")
    assert CandidateBudget.from_env().max_candidates == 3


def test_ranking_policy_is_environment_configurable(monkeypatch):
    monkeypatch.setenv("FIRECRAWL_RANK_REFERENCE_PAGE_PENALTY", "0.45")
    monkeypatch.setenv("FIRECRAWL_RANK_STALE_AFTER_DAYS", "14")
    policy = RankingPolicy.from_env()
    assert policy.reference_page_penalty == 0.45
    assert policy.stale_after_days == 14


class _Coverage:
    def __init__(self, current_revision: int, snapshot: dict | None) -> None:
        self.current_revision = current_revision
        self.snapshot = snapshot

    def get_current_revision(self, run_id):
        del run_id
        return self.current_revision

    def get_latest_snapshot(self, run_id):
        del run_id
        return self.snapshot


class _Uow:
    def __init__(self, coverage) -> None:
        self.coverage = coverage


def _snapshot(question_id: str, *, revision: int, status: str) -> dict:
    return {
        "coverage_revision": revision,
        "ledger": {
            "schema_version": "coverage-ledger-v1",
            "items": [
                {
                    "item_type": "question",
                    "subject_id": question_id,
                    "status": status,
                }
            ],
        },
    }


def test_stale_snapshot_cannot_close_current_question_gap() -> None:
    spec = conservative_research_spec("current coverage authority", "general")
    question_id = str(spec.questions[0].question_id)
    uow = _Uow(
        _Coverage(
            current_revision=2,
            snapshot=_snapshot(question_id, revision=1, status="satisfied"),
        )
    )

    gaps = TemporalAcquisitionService._coverage_gap_question_ids(
        uow,
        uuid4(),
        spec,
    )

    assert gaps == (question_id,)


def test_current_snapshot_may_close_satisfied_question_gap() -> None:
    spec = conservative_research_spec("current coverage authority", "general")
    question_id = str(spec.questions[0].question_id)
    uow = _Uow(
        _Coverage(
            current_revision=2,
            snapshot=_snapshot(question_id, revision=2, status="satisfied"),
        )
    )

    gaps = TemporalAcquisitionService._coverage_gap_question_ids(
        uow,
        uuid4(),
        spec,
    )

    assert gaps == ()


def test_missing_snapshot_or_repository_conservatively_keeps_questions_open() -> None:
    spec = conservative_research_spec("current coverage authority", "general")
    question_id = str(spec.questions[0].question_id)

    assert TemporalAcquisitionService._coverage_gap_question_ids(
        _Uow(_Coverage(current_revision=3, snapshot=None)),
        uuid4(),
        spec,
    ) == (question_id,)

    class _NoCoverage:
        pass

    assert TemporalAcquisitionService._coverage_gap_question_ids(
        _NoCoverage(),
        uuid4(),
        spec,
    ) == (question_id,)
