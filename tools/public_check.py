#!/usr/bin/env python3
"""Leak gate: run before every push of this repo (and in CI).

A personal CRM's code is written next to a lot of private data. This check is the
last line between a careless commit and the public internet. It fails (exit 1) on:

  secret       API keys and tokens (Anthropic, OpenAI, Notion, GitHub, AWS,
               Google, DigitalOcean, Slack, Stripe, Telegram bot), PEM private
               keys, Postgres URLs with a password, JWTs
  email        any address not on example.com / example.org / example.net
  ip           any IPv4 address other than loopback, 0.0.0.0 and the RFC 5737
               documentation ranges
  uuid         UUID-shaped or 32-hex ids (Notion page/database/user ids)
  wallet       0x-prefixed 40/64-hex strings (wallet addresses, private keys)
  longnum      9+ digit numbers (Telegram user/chat ids, account ids)
  path         absolute home/server paths (/Users/..., /home/..., /root/...)
  denylist     every term in a private, uncommitted denylist (names, domains,
               hostnames, codenames): PUBLIC_CHECK_DENYLIST=/path/to/denylist.txt

A line that legitimately matches can carry the pragma `public-check: ok`.

Usage:
    python3 tools/public_check.py            # every tracked (or, outside git, every) file
    PUBLIC_CHECK_DENYLIST=~/private/denylist.txt python3 tools/public_check.py
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PRAGMA = "public-check: ok"
SKIP_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".ico", ".pdf", ".woff", ".woff2"}

PATTERNS = {
    "secret": re.compile(
        r"sk-ant-[A-Za-z0-9_\-]{20,}"
        r"|\bsk-(?:proj-)?[A-Za-z0-9]{20,}"
        r"|\b(?:ntn_[A-Za-z0-9]{30,}|secret_[A-Za-z0-9]{40,})"
        r"|\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})"
        r"|\bAKIA[0-9A-Z]{16}\b"
        r"|\bAIza[0-9A-Za-z_\-]{35}\b"
        r"|GOCSPX-[A-Za-z0-9_\-]{20,}"
        r"|\b1//[0-9A-Za-z_\-]{30,}"
        r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
        r"|postgres(?:ql)?://[^:\s/@]+:[^@\s]{6,}@"
        r"|\b\d{8,10}:AA[A-Za-z0-9_\-]{33}\b"
        r"|\bdop_v1_[a-f0-9]{64}\b"
        r"|\bAVNS_[A-Za-z0-9_\-]{10,}"
        r"|\bxox[abposr]-[A-Za-z0-9\-]{10,}"
        r"|\b[sr]k_live_[A-Za-z0-9]{20,}"
        r"|\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),
    "email": re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}"),
    "ip": re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])"),
    "uuid": re.compile(r"\b[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}\b"),
    "wallet": re.compile(r"\b0x[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?\b"),
    "longnum": re.compile(r"(?<![\w.\-])\d{9,}(?![\w.])"),
    "path": re.compile(r"(?:/Users/|/home/|/root/)[A-Za-z0-9_.\-]+"),
}
OK_EMAIL = re.compile(r"@(?:[a-z0-9\-]+\.)*example\.(?:com|org|net)$", re.I)
OK_EMAIL_LITERALS = {"noreply@anthropic.com"}       # commit trailers, if ever quoted
OK_IPS = {"127.0.0.1", "0.0.0.0"}
DOC_NETS = ("192.0.2.", "198.51.100.", "203.0.113.")   # RFC 5737: for examples and tests
OK_UUIDS = {"00000000-0000-0000-0000-000000000000"}


def files() -> list[Path]:
    try:
        out = subprocess.run(["git", "-c", f"safe.directory={ROOT}", "-C", str(ROOT), "ls-files", "-co", "--exclude-standard"],
                             check=True, capture_output=True, text=True).stdout
        paths = [ROOT / p for p in out.splitlines() if p]
    except (subprocess.CalledProcessError, FileNotFoundError):
        paths = [p for p in ROOT.rglob("*") if p.is_file() and ".git" not in p.parts]
    return [p for p in paths if p.is_file() and p.suffix.lower() not in SKIP_SUFFIXES]


def load_denylist() -> tuple[list[re.Pattern], dict[str, list[str]]]:
    """-> (term patterns, {relative path: [exact lines allowed there]}).

    Denylist file format, one entry per line ('#' comments):
        some term                 deny everywhere (case-insensitive, whole word)
        allow:LICENSE:Copyright (c) 2026 Your Name
                                  this exact line may appear in this one file
    """
    path = os.environ.get("PUBLIC_CHECK_DENYLIST")
    if not path:
        return [], {}
    terms, allow = [], {}
    for line in Path(path).expanduser().read_text().splitlines():
        t = line.strip()
        if not t or t.startswith("#"):
            continue
        if t.startswith("allow:"):
            rel, _, exact = t[len("allow:"):].partition(":")
            allow.setdefault(rel.strip(), []).append(exact.strip())
            continue
        terms.append(re.compile(r"(?<![A-Za-z0-9])" + re.escape(t) + r"(?![A-Za-z0-9])", re.I))
    return terms, allow


def scan(path: Path, deny: list[re.Pattern], allowed: list[str]) -> list[tuple[int, str, str]]:
    try:
        text = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return []
    hits = []
    for n, line in enumerate(text.splitlines(), 1):
        if PRAGMA in line or line.strip() in allowed:
            continue
        for kind, rx in PATTERNS.items():
            for m in rx.finditer(line):
                v = m.group(0)
                if kind == "email" and (OK_EMAIL.search(v) or v.lower() in OK_EMAIL_LITERALS):
                    continue
                if kind == "ip" and (v in OK_IPS or v.startswith(DOC_NETS)
                                     or any(int(o) > 255 for o in v.split("."))):
                    continue
                if kind == "uuid" and v.lower() in OK_UUIDS:
                    continue
                hits.append((n, kind, v))
        for rx in deny:
            m = rx.search(line)
            if m:
                hits.append((n, "denylist", m.group(0)))
    return hits


def main() -> int:
    deny, allow = load_denylist()
    total = 0
    for path in sorted(files()):
        if path.resolve() == Path(__file__).resolve():
            continue  # this file names the patterns it looks for
        rel = str(path.relative_to(ROOT))
        for n, kind, v in scan(path, deny, allow.get(rel, [])):
            total += 1
            print(f"{path.relative_to(ROOT)}:{n}: {kind}: {v[:80]}")
    scope = f"{len(deny)} denylist terms" if deny else "no private denylist (set PUBLIC_CHECK_DENYLIST)"
    if total:
        print(f"\npublic_check: {total} finding(s) [{scope}]. Fix, or mark a deliberate line "
              f"with '{PRAGMA}'.")
        return 1
    print(f"public_check: clean [{scope}]")
    return 0


if __name__ == "__main__":
    sys.exit(main())
