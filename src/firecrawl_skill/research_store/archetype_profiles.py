"""Single declarative domain-archetype routing and authority profile table."""

from __future__ import annotations

from dataclasses import dataclass

RESEARCH_ARCHETYPES = (
    "technical_docs",
    "breaking_news",
    "academic_science",
    "legislative_gov",
    "general",
)
DEFAULT_RESEARCH_ARCHETYPE = "general"


@dataclass(frozen=True)
class ArchetypeProfile:
    """Additive search routing, query craft, and authority hints for one archetype."""

    name: str
    search_sources: str
    search_categories: str | None
    planner_guidance: str
    authority_guidance: str
    binding_source_note: str
    boosted_domains: frozenset[str]
    tier_floor: bool = False
    default_risk: str = "medium"


ARCHETYPE_PROFILES: dict[str, ArchetypeProfile] = {
    "technical_docs": ArchetypeProfile(
        name="technical_docs",
        search_sources="web",
        search_categories=None,
        planner_guidance=(
            "Domain archetype is technical_docs: prefer official vendor docs, "
            "RFCs/standards, and repository-scoped site:github.com/org/repo; "
            "quote exact parameter, symbol, or error identifiers."
        ),
        authority_guidance=(
            "Domain archetype is technical_docs: official vendor documentation, "
            "RFCs/standards, and primary repositories outrank third-party "
            "tutorials and blogs."
        ),
        binding_source_note="",
        boosted_domains=frozenset({"rfc-editor.org", "ietf.org", "w3.org"}),
        tier_floor=False,
        default_risk="low",
    ),
    "breaking_news": ArchetypeProfile(
        name="breaking_news",
        search_sources="web,news",
        search_categories=None,
        planner_guidance=(
            "Domain archetype is breaking_news: pair an unscoped current-events "
            "query with wire-service or official-statement queries."
        ),
        authority_guidance=(
            "Domain archetype is breaking_news: official primary statements and "
            "established wire services or major newsrooms (Reuters, AP, BBC) "
            "outrank aggregators and paid PR wires."
        ),
        binding_source_note=(
            "For breaking news or current events, established wire services and "
            "major newsrooms reporting primary events count as authoritative when "
            "no single official registry owns the event. "
        ),
        boosted_domains=frozenset(
            {"reuters.com", "apnews.com", "bbc.com", "bbc.co.uk"}
        ),
        tier_floor=True,
        default_risk="medium",
    ),
    "academic_science": ArchetypeProfile(
        name="academic_science",
        search_sources="web",
        search_categories="research",
        planner_guidance=(
            "Domain archetype is academic_science: use precise scientific "
            "terminology, method/gene/compound names, and arXiv:/doi: identifiers "
            "where applicable."
        ),
        authority_guidance=(
            "Domain archetype is academic_science: peer-reviewed journals, "
            "preprint servers (arXiv, bioRxiv, medRxiv), PubMed/EuropePMC, and "
            ".edu/.ac.* institutions outrank pop-science blogs."
        ),
        binding_source_note=(
            "For scientific or biomedical questions, peer-reviewed journal "
            "articles and primary preprints (PubMed, EuropePMC, Nature, Science, "
            "arXiv, NEJM, Lancet) are primary evidence for scientific findings. "
        ),
        boosted_domains=frozenset(
            {
                "arxiv.org",
                "pubmed.ncbi.nlm.nih.gov",
                "europepmc.org",
                "nature.com",
                "science.org",
                "doi.org",
            }
        ),
        tier_floor=True,
        default_risk="medium",
    ),
    "legislative_gov": ArchetypeProfile(
        name="legislative_gov",
        search_sources="web",
        search_categories=None,
        planner_guidance=(
            "Domain archetype is legislative_gov: target official government, "
            "regulatory, statutory, or statistical agency portals matching the "
            "stated jurisdiction."
        ),
        authority_guidance=(
            "Domain archetype is legislative_gov: official government (.gov, "
            ".gov.*, .gc.ca, .europa.eu, .int) and statutory/judicial portals "
            "outrank law-firm marketing blogs and summaries."
        ),
        binding_source_note="",
        boosted_domains=frozenset(
            {"europa.eu", "who.int", "un.org", "oecd.org", "imf.org", "worldbank.org"}
        ),
        tier_floor=True,
        default_risk="high",
    ),
    "general": ArchetypeProfile(
        name="general",
        search_sources="web",
        search_categories=None,
        planner_guidance="",
        authority_guidance="",
        binding_source_note="",
        boosted_domains=frozenset(),
    ),
}


def normalize_archetype(value: object) -> str:
    """Return a canonical 5-value archetype, defaulting to ``general``."""
    raw = str(value or "").strip().casefold()
    if raw in ARCHETYPE_PROFILES:
        return raw
    if raw == "legislative_legal":
        return "legislative_gov"
    if raw == "academic_debate":
        return "academic_science"
    return DEFAULT_RESEARCH_ARCHETYPE


def archetype_profile(value: object) -> ArchetypeProfile:
    """Return the declarative profile for ``value`` (gracefully defaulting to ``general``)."""
    return ARCHETYPE_PROFILES[normalize_archetype(value)]


def resolve_query_routing(
    archetype: object,
    query: dict[str, object] | object,
    *,
    category_already_assigned: bool = False,
) -> tuple[str, str | None, bool]:
    """Resolve additive ``(sources, categories, category_assigned)`` for one query.

    Explicit ``sources``/``categories`` on the query win. Otherwise:
    - ``breaking_news`` uses ``sources="web,news"`` (additive web + news).
    - ``academic_science`` assigns ``categories="research"`` to the first
      non-domain-scoped query in the round so general web queries still run.
    """
    from collections.abc import Mapping

    profile = archetype_profile(archetype)
    mapping = query if isinstance(query, Mapping) else {}
    explicit_sources = str(mapping.get("sources") or "").strip()
    sources = explicit_sources or profile.search_sources

    explicit_categories = str(mapping.get("categories") or "").strip() or None
    if explicit_categories:
        return sources, explicit_categories, True

    domain_restrictions = mapping.get("domain_restrictions")
    is_domain_scoped = bool(mapping.get("is_domain_scoped")) or (
        isinstance(domain_restrictions, (list, tuple)) and len(domain_restrictions) > 0
    )
    if (
        profile.search_categories
        and not is_domain_scoped
        and not category_already_assigned
    ):
        return sources, profile.search_categories, True
    return sources, None, category_already_assigned


__all__ = [
    "ARCHETYPE_PROFILES",
    "DEFAULT_RESEARCH_ARCHETYPE",
    "RESEARCH_ARCHETYPES",
    "ArchetypeProfile",
    "archetype_profile",
    "normalize_archetype",
    "resolve_query_routing",
]
