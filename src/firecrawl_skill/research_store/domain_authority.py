"""Shared PublicSuffixList-backed domain authority tier classification."""

from __future__ import annotations

import re
from collections.abc import Mapping
from enum import IntEnum
from ipaddress import ip_address
from typing import Any
from urllib.parse import urlsplit

from publicsuffixlist import PublicSuffixList

_PUBLIC_SUFFIXES = PublicSuffixList()


class DomainTier(IntEnum):
    """Deterministic pre-label authority tier (lower value = higher priority)."""

    AUTHORITATIVE = 0
    STANDARD = 1
    LOW_AUTHORITY = 2


# Multi-tenant hosting suffixes where distinct subdomains belong to unrelated
# publishers and must never be folded together by registrable domain.
MULTI_TENANT_HOSTING_SUFFIXES = frozenset(
    {
        "github.io",
        "gitlab.io",
        "pages.dev",
        "netlify.app",
        "vercel.app",
        "wordpress.com",
        "blogspot.com",
        "medium.com",
        "substack.com",
        "readthedocs.io",
        "readthedocs.org",
        "herokuapp.com",
        "appspot.com",
        "azurewebsites.net",
        "cloudfront.net",
        "s3.amazonaws.com",
    }
)

# Public-record, government, academic, standards, and major wire-service domains.
_AUTHORITATIVE_EXACT_DOMAINS = frozenset(
    {
        "rfc-editor.org",
        "ietf.org",
        "w3.org",
        "iso.org",
        "ieee.org",
        "acm.org",
        "arxiv.org",
        "europepmc.org",
        "doi.org",
        "crossref.org",
        "nature.com",
        "science.org",
        "thelancet.com",
        "nejm.org",
        "bmj.com",
        "plos.org",
        "biorxiv.org",
        "medrxiv.org",
        "who.int",
        "imf.org",
        "worldbank.org",
        "oecd.org",
        "un.org",
        "bis.org",
        "europa.eu",
        "reuters.com",
        "apnews.com",
        "bbc.com",
        "bbc.co.uk",
    }
)

# UGC, SEO tutorial/listicle, content-farm, and paid PR-wire domains.
# These are demoted (not hard-banned) so an official announcement hosted on one
# still surfaces when no higher-authority source exists.
LOW_AUTHORITY_DOMAINS = frozenset(
    {
        "medium.com",
        "substack.com",
        "dev.to",
        "hashnode.dev",
        "geeksforgeeks.org",
        "w3schools.com",
        "tutorialspoint.com",
        "javatpoint.com",
        "educative.io",
        "baeldung.com",
        "reddit.com",
        "quora.com",
        "forbes.com",
        "linkedin.com",
        "hubspot.com",
        "prnewswire.com",
        "businesswire.com",
        "globenewswire.com",
        "accesswire.com",
        "einpresswire.com",
        "cision.com",
        "scribd.com",
        "slideshare.net",
        "pinterest.com",
    }
)


def extract_host(url_or_host: str) -> str:
    """Return normalized lowercase hostname without leading ``www.`` or trailing dot."""
    raw = (url_or_host or "").strip()
    if not raw:
        return ""
    try:
        host = (urlsplit(raw).hostname or "") if "://" in raw else raw.split("/")[0]
    except ValueError:
        return ""
    return host.casefold().rstrip(".").removeprefix("www.")


def registrable_domain(url_or_host: str) -> str:
    """Return the PSL registrable domain (e.g., ``gov.uk``-aware)."""
    host = extract_host(url_or_host)
    if not host:
        return ""
    try:
        return ip_address(host).compressed
    except ValueError:
        pass
    return _PUBLIC_SUFFIXES.privatesuffix(host) or host


def is_apex_registrable_domain(url_or_host: str) -> bool:
    """Return True only when ``url_or_host`` is a concrete PSL registrable apex.

    Bare public suffixes such as ``co.uk`` or ``workers.dev`` return False,
    preventing arbitrary subdomain folding. ``gov.uk`` is explicitly allowed as
    the UK government portal apex.
    """
    host = extract_host(url_or_host)
    if not host:
        return False
    if host == "gov.uk":
        return True
    try:
        ip_address(host)
        return False
    except ValueError:
        pass
    return _PUBLIC_SUFFIXES.privatesuffix(host) == host


def _has_authoritative_tld(host: str) -> bool:
    if not host or "." not in host:
        return False
    labels = host.split(".")
    tld = labels[-1]
    if tld in {"gov", "mil", "edu", "int"}:
        return True
    if host == "europa.eu" or host.endswith(".europa.eu"):
        return True
    if host == "gc.ca" or host.endswith(".gc.ca"):
        return True
    suffix = _PUBLIC_SUFFIXES.publicsuffix(host) or ""
    suffix_labels = suffix.split(".") if suffix else []
    if len(suffix_labels) >= 2 and suffix_labels[-2] in {
        "gov",
        "mil",
        "edu",
        "ac",
        "gouv",
        "gob",
    }:
        return True
    return False


def classify_domain_tier(url_or_host: str) -> DomainTier:
    """Classify a URL or host into AUTHORITATIVE, STANDARD, or LOW_AUTHORITY."""
    host = extract_host(url_or_host)
    if not host:
        return DomainTier.STANDARD
    reg = registrable_domain(host)
    if reg in LOW_AUTHORITY_DOMAINS or host in LOW_AUTHORITY_DOMAINS:
        return DomainTier.LOW_AUTHORITY
    if (
        _has_authoritative_tld(host)
        or reg in _AUTHORITATIVE_EXACT_DOMAINS
        or host in _AUTHORITATIVE_EXACT_DOMAINS
    ):
        return DomainTier.AUTHORITATIVE
    return DomainTier.STANDARD


def is_low_authority_domain(url_or_host: str) -> bool:
    return classify_domain_tier(url_or_host) == DomainTier.LOW_AUTHORITY


def is_multi_tenant_host(host: str) -> bool:
    clean = extract_host(host)
    if not clean:
        return False
    return any(
        clean == suffix or clean.endswith(f".{suffix}")
        for suffix in MULTI_TENANT_HOSTING_SUFFIXES
    )


_KNOWN_LOCALE_LANGS = frozenset(
    {
        "en",
        "ru",
        "cs",
        "de",
        "fr",
        "es",
        "pt",
        "it",
        "nl",
        "pl",
        "sk",
        "uk",
        "tr",
        "ja",
        "ko",
        "zh",
        "ar",
        "vi",
        "id",
        "sv",
        "da",
        "fi",
        "no",
        "hu",
        "ro",
        "bg",
        "hr",
        "sr",
        "el",
        "he",
    }
)
_LOCALE_SEGMENT_RE = re.compile(r"^([a-z]{2})(?:[-_]([a-z]{2}))?$", re.IGNORECASE)


def url_locale_language(url: str) -> str | None:
    """Extract canonical 2-letter language code from an explicit URL locale path segment."""
    raw = (url or "").strip()
    if not raw or "://" not in raw:
        return None
    try:
        path = urlsplit(raw).path or ""
    except ValueError:
        return None
    segments = [seg for seg in path.split("/") if seg]
    if not segments:
        return None
    first = _LOCALE_SEGMENT_RE.match(segments[0])
    if first and first.group(1).casefold() in _KNOWN_LOCALE_LANGS:
        return first.group(1).casefold()
    if len(segments) >= 2:
        second = _LOCALE_SEGMENT_RE.match(segments[1])
        if (
            second
            and second.group(2) is not None
            and second.group(1).casefold() in _KNOWN_LOCALE_LANGS
        ):
            return second.group(1).casefold()
    return None


def is_foreign_locale_url(url: str, *, target_language: str = "en") -> bool:
    """Return True when ``url`` carries an explicit locale segment other than ``target_language``."""
    lang = url_locale_language(url)
    return lang is not None and lang != target_language.casefold()


def multi_engine_consensus(raw_item: Mapping[str, Any] | None) -> int:
    """Return the count of distinct search engines that returned this candidate."""
    if not isinstance(raw_item, Mapping):
        return 0
    engines = raw_item.get("engines")
    if not isinstance(engines, (list, tuple)):
        return 0
    return len({str(e).strip().casefold() for e in engines if str(e).strip()})


__all__ = [
    "DomainTier",
    "LOW_AUTHORITY_DOMAINS",
    "MULTI_TENANT_HOSTING_SUFFIXES",
    "classify_domain_tier",
    "extract_host",
    "is_apex_registrable_domain",
    "is_foreign_locale_url",
    "is_low_authority_domain",
    "is_multi_tenant_host",
    "multi_engine_consensus",
    "registrable_domain",
    "url_locale_language",
]
