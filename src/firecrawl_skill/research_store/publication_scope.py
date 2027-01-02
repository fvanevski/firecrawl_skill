"""Normalize publisher hosts and repository identities for binding and search."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from .domain_authority import is_multi_tenant_host, registrable_domain

CODE_HOSTS = frozenset({"github.com", "gitlab.com", "raw.githubusercontent.com"})
_HOST = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+")
_REPO_PART = re.compile(r"[a-z0-9_.-]+")
_HOST_DIRECTORIES = {
    "github.com": frozenset(
        {
            "collections",
            "events",
            "explore",
            "features",
            "marketplace",
            "orgs",
            "search",
            "settings",
            "sponsors",
            "topics",
            "trending",
            "users",
        }
    ),
    "gitlab.com": frozenset({"-", "explore", "groups", "search", "users"}),
}


@dataclass(frozen=True)
class PublicationScope:
    host: str
    port: int | None
    repository: str = ""

    @property
    def site(self) -> str:
        return f"{self.host}/{self.repository}" if self.repository else self.host

    def matches(self, other: PublicationScope) -> bool:
        """Return whether ``other`` belongs to the same publisher or repository.

        Code hosts match strictly by ``(host, port, repository)``. Multi-tenant
        hosting platforms (``github.io``, ``netlify.app``, ``medium.com``, etc.)
        match strictly by exact host. Ordinary publishers match across
        subdomains of the same PSL registrable domain (e.g.
        ``docs.kubernetes.io`` matches ``kubernetes.io``).
        """
        if self.port != other.port:
            return False
        if self.repository or other.repository:
            return self == other
        if self.host == other.host:
            return True
        if is_multi_tenant_host(self.host) or is_multi_tenant_host(other.host):
            return False
        # An apex publisher (e.g. kubernetes.io) matches its subdomains
        # (docs.kubernetes.io), while a specific subdomain (dev.mysql.com)
        # does not match unrelated sibling subdomains (blog.mysql.com).
        return self.host == registrable_domain(self.host) and other.host.endswith(
            "." + self.host
        )


def publication_scope(
    value: str, *, allow_bare: bool = False
) -> PublicationScope | None:
    value = value.strip()
    if allow_bare and "://" not in value:
        value = "https://" + value
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        return None
    host = (url.hostname or "").casefold().rstrip(".").removeprefix("www.")
    if (
        url.scheme not in {"http", "https"}
        or url.username is not None
        or not _HOST.fullmatch(host)
    ):
        return None
    if host not in CODE_HOSTS:
        return PublicationScope(host, port)
    if host == "raw.githubusercontent.com":
        host = "github.com"
    path = url.path.strip("/").casefold()
    parts = (
        path.split("/")[:2]
        if host == "github.com"
        else path.partition("/-/")[0].split("/")
    )
    if (
        len(parts) < 2
        or parts[0] in _HOST_DIRECTORIES[host]
        or any(
            part in {".", "..", "-"} or not _REPO_PART.fullmatch(part) for part in parts
        )
    ):
        return None
    return PublicationScope(host, port, "/".join(parts))
