"""Removing credentials from text and records before they are sent or stored."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

_SENSITIVE_KEY = re.compile(
    r"^(?:authorization|proxy[-_]authorization|cookie|set[-_]cookie|password|passwd|secret|client[-_]secret|api[-_]?key|apikey|access[-_]token|refresh[-_]token|auth[-_]token|token)$",
    re.IGNORECASE,
)
_BEARER = re.compile(r"(?i)(\bbearer\s+)[^\s,;]+")
_QUERY_SECRET = re.compile(
    r"(?i)([?&](?:api[_-]?key|access[_-]?token|refresh[_-]?token|token|password|secret|key)=)[^&#\s]+"
)
_URL_PASSWORD = re.compile(r"(://[^/@:\s\"'\\]*:)[^/\s\"'\\]+(?=@)")
# Page text reaches a prompt inside JSON, so a quote may have backslashes before it.
_QUOTE = r"\\*[\"']"
_ASSIGNMENT_SECRET = re.compile(
    rf"""(?ix)
    (                                     # the name, and what separates it
      (?<![\w-])
      (?: [\w-]*? (?: password | passwd | passphrase | pwd | [_-]pass | secret
                    | (?:api|access|private|secret)[_-]?key
                    | (?:access|refresh|auth|api|session|client)[_-]?token
                    | x-amz-(?:signature|credential) )
        | (?-i:[A-Z0-9_]+_TOKEN) | token )
      (?:{_QUOTE})? \s* (?: => | [:=] ) \s*
      (?! (?:{_QUOTE})? (?:none|null|empty|blank|required|optional|unset|true|false) \b (?!-) )
    | (?<![\w-]) [\w-]+ token (?:{_QUOTE})? \s* [:=] \s*  # may be a term, such as pad_token
      (?=(?:{_QUOTE})?(?=[^\s,;&\"'\\]{{7}})[^\s,;&\"'\\]*\d)
    | \b key \s* [:=] \s* (?=[^\s,;&]{{16}})  # too common a word to hide more
    )
    (?: (?P<quote>{_QUOTE}) (?: (?! \\+n ) . ){{0,200}}? (?P=quote) | [^\s,;&]+ )"""
)
_AUTHORIZATION = re.compile(
    rf"(?i)(authorization(?:{_QUOTE})?\s*[:=]\s*(?:{_QUOTE})?"
    r"(?:basic|digest|token|apikey)\s+)[^\s\"'\\,;]+"
)
# A word without a digit is more likely to be the next word of a sentence.
_FLAG_SECRET = re.compile(
    r"(?i)(?<![\w-])(--[\w-]*(?:password|passwd|secret|token|api-key)\s+)"
    r"(?=\S*\d)[^\s\"'\\,;]+"
)
_COOKIE = re.compile(
    rf"(?i)(\bcookie(?:{_QUOTE})?\s*:\s*(?:{_QUOTE})?)(?=[\w.-]+=)[^\r\n\"'\\]+"
)
_PRIVATE_KEY = re.compile(
    r"(?s)(-----BEGIN [A-Z ]*PRIVATE KEY-----).{0,9999}?(-----END [A-Z ]*PRIVATE KEY-----)"
)
_KNOWN_KEY = re.compile(
    r"\b(?:sk-[\w-]{20,}|gh[pousr]_\w{36,}|github_pat_\w{20,}|AKIA[0-9A-Z]{16}"
    r"|xox[abprs]-[\w-]{10,}|AIza[\w-]{35}|glpat-[\w-]{20,}|hf_[A-Za-z0-9]{30,}"
    r"|npm_[A-Za-z0-9]{36}|eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]+)"
)


def _hide_value(match: re.Match[str]) -> str:
    quote = match["quote"] or ""
    return f"{match[1]}{quote}[REDACTED]{quote}"


def redact_sensitive(value: Any) -> Any:
    """Return a JSON-compatible value with credential material removed."""
    if isinstance(value, Mapping):
        return {
            str(key): "[REDACTED]"
            if _SENSITIVE_KEY.search(str(key))
            else redact_sensitive(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_sensitive(item) for item in value]
    if isinstance(value, str):
        text = _BEARER.sub(r"\1[REDACTED]", value)
        text = _QUERY_SECRET.sub(r"\1[REDACTED]", text)
        text = _URL_PASSWORD.sub(r"\1[REDACTED]", text)
        text = _AUTHORIZATION.sub(r"\1[REDACTED]", text)
        text = _FLAG_SECRET.sub(r"\1[REDACTED]", text)
        text = _COOKIE.sub(r"\1[REDACTED]", text)
        text = _PRIVATE_KEY.sub(r"\1[REDACTED]\2", text)
        text = _KNOWN_KEY.sub("[REDACTED]", text)
        return _ASSIGNMENT_SECRET.sub(_hide_value, text)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact_sensitive(str(value))


__all__ = ["redact_sensitive"]
