"""Provider-agnostic normalization.

All enrichment providers should route their writes through these helpers
so the stored representation is identical regardless of source. This makes
data portable across providers: switching providers (or running several)
produces comparable rows.

Canonical formats:
  * linkedin_url:  "linkedin.com/in/<slug>"  (lowercase, no protocol, no www, no trailing slash)
  * twitter_handle: "<handle>"  (lowercase, no @, no URL)
  * github_handle:  "<handle>"  (lowercase, no URL)
  * website:        "<domain>/..."  (lowercase, no protocol, no www)
"""
from __future__ import annotations

import re
from typing import Optional


def _strip(s: Optional[str]) -> Optional[str]:
    if s is None:
        return None
    s = str(s).strip()
    return s or None


def _strip_proto_www(s: str) -> str:
    s = s.strip()
    s = re.sub(r"^https?://", "", s, flags=re.IGNORECASE)
    if s.startswith("www."):
        s = s[4:]
    return s.rstrip("/")


def linkedin_url(v: Optional[str]) -> Optional[str]:
    s = _strip(v)
    if not s:
        return None
    s = _strip_proto_www(s).lower()
    # Only canonicalize recognizable linkedin paths
    if "linkedin.com/" not in s:
        return None
    # Drop query strings and fragments
    s = s.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    return s


def twitter_handle(v: Optional[str]) -> Optional[str]:
    s = _strip(v)
    if not s:
        return None
    s = s.lower()
    # Accept full URL, @handle, or bare handle
    s = re.sub(r"^https?://(www\.)?(twitter|x)\.com/", "", s)
    s = s.lstrip("@").rstrip("/")
    if not re.match(r"^[a-z0-9_]{1,15}$", s):
        return None
    return s


def github_handle(v: Optional[str]) -> Optional[str]:
    s = _strip(v)
    if not s:
        return None
    s = s.lower()
    s = re.sub(r"^https?://(www\.)?github\.com/", "", s)
    s = s.rstrip("/")
    if not re.match(r"^[a-z0-9][a-z0-9-]{0,38}$", s):
        return None
    return s


def website(v: Optional[str]) -> Optional[str]:
    s = _strip(v)
    if not s:
        return None
    return _strip_proto_www(s).lower() or None


def domain_from_site(v: Optional[str]) -> Optional[str]:
    s = website(v)
    if not s:
        return None
    return s.split("/", 1)[0] or None


def phone(v: Optional[str]) -> Optional[str]:
    s = _strip(v)
    if not s:
        return None
    # Keep digits + leading + only; normalize spaces/dashes away
    s = re.sub(r"[^\d+]", "", s)
    return s or None
