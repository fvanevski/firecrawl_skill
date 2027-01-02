"""Tests for Issue #462: authority-over-SEO selection, subdomain scope, and pooling."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from firecrawl_skill.research_store.budget_policy import conservative_research_spec
from firecrawl_skill.research_store.assessment.binding import (
    _disagreement,
    _published_at,
)
from firecrawl_skill.research_store.candidate_selection_policy import (
    MAX_LABELED_CANDIDATES,
    _score,
    select_candidates,
    semantic_candidate_labels,
)
from firecrawl_skill.research_store.domain_authority import (
    DomainTier,
    classify_domain_tier,
    multi_engine_consensus,
    registrable_domain,
)
from firecrawl_skill.research_store.passage_ranking import share_between_pages
from firecrawl_skill.research_store.read_models import CandidateOccurrenceRecord


def _occ(
    url: str,
    *,
    rank: int,
    engines: list[str] | None = None,
) -> CandidateOccurrenceRecord:
    now = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
    raw: dict[str, Any] = {"url": url, "title": f"Title for {url}"}
    if engines is not None:
        raw["engines"] = engines
    return CandidateOccurrenceRecord(
        occurrence_id=uuid4(),
        candidate_id=uuid4(),
        run_id=uuid4(),
        search_response_id=uuid4(),
        plan_id=None,
        plan_query_id=None,
        rank=rank,
        query_text="test query",
        canonical_url=url,
        original_url=url,
        source_url=None,
        final_url=None,
        title=f"Title for {url}",
        snippet="Snippet text",
        raw_item=raw,
        discovered_at=now,
    )


def test_psl_registrable_domain_and_tiers() -> None:
    assert registrable_domain("https://www.gov.uk/guidance/example") == "gov.uk"
    assert registrable_domain("https://docs.ox.ac.uk/policy") == "ox.ac.uk"
    assert registrable_domain("https://www.statcan.gc.ca/en/start") == "statcan.gc.ca"

    assert (
        classify_domain_tier("https://www.gov.uk/guidance/x")
        == DomainTier.AUTHORITATIVE
    )
    assert (
        classify_domain_tier("https://www.rfc-editor.org/rfc/rfc9113.html")
        == DomainTier.AUTHORITATIVE
    )
    assert (
        classify_domain_tier("https://arxiv.org/abs/2612.00001")
        == DomainTier.AUTHORITATIVE
    )
    assert (
        classify_domain_tier("https://www.reuters.com/world/x")
        == DomainTier.AUTHORITATIVE
    )
    assert (
        classify_domain_tier("https://www.postgresql.org/docs/current/")
        == DomainTier.STANDARD
    )
    assert classify_domain_tier("https://gov.com/news") == DomainTier.STANDARD
    assert classify_domain_tier("https://ac.io/tool") == DomainTier.STANDARD
    assert classify_domain_tier("https://edu.org/page") == DomainTier.STANDARD
    assert classify_domain_tier("https://my.ac.com/info") == DomainTier.STANDARD
    assert (
        classify_domain_tier("https://medium.com/@author/post")
        == DomainTier.LOW_AUTHORITY
    )
    assert (
        classify_domain_tier("https://www.prnewswire.com/news-releases/x")
        == DomainTier.LOW_AUTHORITY
    )
    assert (
        classify_domain_tier("https://www.geeksforgeeks.org/postgres/")
        == DomainTier.LOW_AUTHORITY
    )
    assert multi_engine_consensus({"engines": ["google cse", "yandex", "seznam"]}) == 3


def test_pre_label_ranking_prevents_seo_starvation_of_official_docs() -> None:
    """Rank #1-#12 SEO blogs must not starve rank #15 official/.gov docs out of labeling."""
    seo_blogs = [
        _occ(f"https://medium.com/@seo{i}/postgres-guide-{i}", rank=i)
        for i in range(1, MAX_LABELED_CANDIDATES + 1)
    ]
    official_doc = _occ(
        "https://www.postgresql.org/docs/current/runtime-config-connection.html",
        rank=15,
    )
    gov_doc = _occ("https://www.nist.gov/publications/sp800-53", rank=18)

    captured_ids: list[str] = []

    class _CapturingSemantic:
        host_artifact_supplier = None

    def _fake_call(**kwargs: Any):
        schema = kwargs["schema"]
        ids = list(
            schema["properties"]["labels"]["items"]["properties"]["candidate_id"][
                "enum"
            ]
        )
        captured_ids.extend(ids)
        return type(
            "Res",
            (),
            {
                "value": {
                    "schema_version": "candidate-semantic-labels-v1",
                    "labels": [
                        {
                            "candidate_id": cid,
                            "relevance": "high",
                            "source_suitability": "primary",
                            "target_question_ids": [],
                            "evidence_role": "direct",
                            "rationale": "",
                        }
                        for cid in ids
                    ],
                },
                "provenance": {},
                "semantic_call_id": None,
                "artifact_ids": (),
                "error": None,
            },
        )()

    import firecrawl_skill.research_store.candidate_selection_policy as csp

    orig = csp.call_authorized_structured
    csp.call_authorized_structured = _fake_call  # type: ignore[assignment]
    try:
        spec = conservative_research_spec(
            "What is PostgreSQL default max_connections?",
            "technical_docs",
        )
        semantic_candidate_labels(
            candidates=[*seo_blogs, official_doc, gov_doc],
            spec=spec,
            semantic_service=_CapturingSemantic(),  # type: ignore[arg-type]
            semantic_context={},
        )
    finally:
        csp.call_authorized_structured = orig

    assert len(captured_ids) == MAX_LABELED_CANDIDATES
    assert str(gov_doc.candidate_id) in captured_ids
    assert str(official_doc.candidate_id) in captured_ids


def test_rank_12_primary_outscores_rank_1_seo_blog() -> None:
    seo = _occ("https://medium.com/@seo/post", rank=1)
    primary = _occ("https://www.postgresql.org/docs/current/config.html", rank=12)

    seo_label = {
        "candidate_id": str(seo.candidate_id),
        "relevance": "high",
        "source_suitability": "independent_secondary",
        "target_question_ids": [],
        "evidence_role": "direct",
    }
    primary_label = {
        "candidate_id": str(primary.candidate_id),
        "relevance": "medium",
        "source_suitability": "primary",
        "target_question_ids": [],
        "evidence_role": "direct",
    }

    seo_score = _score(
        seo,
        seo_label,
        provider_rank=1,
        coverage_gap_question_ids=frozenset(),
    )
    primary_score = _score(
        primary,
        primary_label,
        provider_rank=12,
        coverage_gap_question_ids=frozenset(),
    )
    assert primary_score > seo_score

    selection = select_candidates(
        [seo, primary],
        [seo_label, primary_label],
        max_selected=1,
    )
    assert selection.selected_candidates[0].candidate_id == primary.candidate_id


def test_publication_scope_matches_subdomains_but_not_multi_tenant_hosts() -> None:
    assert _published_at(
        "https://docs.kubernetes.io/concepts/", "https://kubernetes.io/"
    )
    assert _published_at(
        "https://blog.cloudflare.com/http3/", "https://cloudflare.com/"
    )
    assert not _published_at(
        "https://blog.mysql.com/post", "https://dev.mysql.com/doc/"
    )
    assert not _published_at("https://evil.co.uk/page", "https://co.uk/")
    assert not _published_at("https://evil.workers.dev/page", "https://workers.dev/")
    assert not _published_at("https://alice.github.io/post", "https://bob.github.io/")
    assert not _published_at(
        "https://site-a.netlify.app/", "https://site-b.netlify.app/"
    )
    assert not _published_at(
        "https://github.com/other/repo/README.md",
        "https://github.com/redis/redis",
    )


def test_share_between_pages_prioritizes_higher_authority_over_low_authority() -> None:
    ranked = [
        ("blog_1", "medium_page"),
        ("blog_2", "medium_page"),
        ("blog_3", "medium_page"),
        ("blog_4", "medium_page"),
        ("blog_5", "medium_page"),
        ("spec_1", "rfc_page"),
        ("doc_1", "pg_page"),
    ]
    tiers = {
        "medium_page": int(DomainTier.LOW_AUTHORITY),
        "rfc_page": int(DomainTier.AUTHORITATIVE),
        "pg_page": int(DomainTier.STANDARD),
    }
    pooled = share_between_pages(ranked, questions=1, page_tiers=tiers)
    assert pooled[0] == "spec_1"
    assert pooled[1] == "doc_1"
    assert "blog_1" in pooled


def test_low_authority_blog_alone_does_not_contradict_official_primary() -> None:
    evaluation = {
        "changes": False,
        "statements": {
            "p_official": {"compared": "same", "as_of": "2026-10-01", "says": "100"},
            "p_blog": {"compared": "different", "as_of": "2026-10-01", "says": "200"},
        },
    }
    addresses = {
        "p_official": "https://www.postgresql.org/docs/current/runtime-config-connection.html",
        "p_blog": "https://medium.com/@random/postgres-tuning",
    }
    newer, others = _disagreement(
        evaluation,
        ["p_official"],
        "2027-01-01",
        addresses=addresses,
        primary_passages={"p_official"},
    )
    assert not newer
    assert others == []

    # A non-low-authority independent source still triggers a real dispute.
    addresses_indep = {
        "p_official": "https://www.postgresql.org/docs/current/runtime-config-connection.html",
        "p_blog": "https://arstechnica.com/information-technology/2026/10/pg/",
    }
    newer2, others2 = _disagreement(
        evaluation,
        ["p_official"],
        "2027-01-01",
        addresses=addresses_indep,
        primary_passages={"p_official"},
    )
    assert not newer2
    assert others2 == ["p_blog"]

    # Two primary passages on a low-authority host still report a real contradiction.
    addresses_primary_sub = {
        "p_official": "https://company.substack.com/p/v1",
        "p_blog": "https://company.substack.com/p/v2",
    }
    newer3, others3 = _disagreement(
        evaluation,
        ["p_official"],
        "2027-01-01",
        addresses=addresses_primary_sub,
        primary_passages={"p_official", "p_blog"},
    )
    assert not newer3
    assert others3 == ["p_blog"]
