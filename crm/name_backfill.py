"""Give a real name to people the CRM only knows by email address.

Persons are minted from contacts by the ensure_person_for_contact trigger,
which copies contact.name. A calendar guest often has no displayName, and Gmail
ingest gap-fills header display names only on the messages it processes, so many
people we email or meet end up named by their address ("jane.doe@example.com").
That breaks every name-keyed join: the enrichment waterfall (Minerva/Exa need a
multi-word name), dedupe, Notion.

Sources, best first; the first that yields a clean 2+ word name wins:
  1. contact   crm.contacts.name / given_name + family_name for any of the
               person's addresses (a later calendar invite may have named them).
  2. header    the display name on Gmail From/To/Cc headers for their address,
               read back with the metadata-only Gmail API (free) from the
               mailbox that holds the message (emails.owner_email).
  3. local     a separator-split local part: jane.doe@ -> "Jane Doe".
Rejected as names: anything with '@', digits, role words (team, support,
info, billing...), or a single token. Accepted names are written to
persons.name only while it is still an address (or empty), to contacts.name
if empty, and stamped in persons.raw->'name_backfill' {source, at}.

Scope: engaged people (met, or emailed either way), not every address ever seen.

Usage:
    python -m crm.name_backfill --dry-run
    python -m crm.name_backfill
"""
from __future__ import annotations

import argparse
import email.utils
import json
import re
from collections import Counter
from datetime import datetime, timezone

import httplib2
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from crm.db import connect
from crm.google_auth import ConsentRequired, get_credentials

ROLE_WORDS = {"team", "support", "info", "billing", "admin", "hello", "contact", "sales",
              "noreply", "no", "reply", "notifications", "office", "hr", "careers", "jobs",
              "accounts", "invoices", "help", "service", "services", "inc", "llc", "via",
              "group", "partners", "capital", "ventures", "labs", "studio", "newsletter",
              "calendar", "assistant", "bot", "the", "archive", "old", "new", "hq",
              "downstairs", "upstairs", "room", "conference", "events", "event", "desk",
              "front", "lobby", "floor", "shared", "general", "test", "list", "updates",
              "blockchain", "crypto", "nft", "eth", "btc", "official", "media", "design",
              "music", "art", "dev", "tech", "biz", "work", "mail", "personal"}

TARGETS_SQL = """
SELECT p.id, p.name,
       (SELECT array_agg(lower(c.email)) FROM crm.contacts c WHERE c.person_id = p.id) AS emails
FROM crm.persons p
LEFT JOIN crm.person_meeting_stats ms ON ms.person_id = p.id
LEFT JOIN crm.person_email_stats   es ON es.person_id = p.id
WHERE NOT p.exclude_from_crm
  AND (p.name IS NULL OR p.name = '' OR p.name LIKE '%@%')
  AND (COALESCE(ms.meeting_count, 0) > 0 OR COALESCE(es.email_count, 0) > 0)
"""


def clean_name(raw: str | None, addr: str | None = None) -> str | None:
    """'Doe, Jane' -> 'Jane Doe'; strips quotes, (Company), | taglines.
    None if it isn't a plausible human name."""
    if not raw:
        return None
    s = raw.strip().strip("'\"")
    s = re.split(r"\s[|(\[]|\s-\s|\s—\s| via ", s)[0].strip()
    if "," in s:  # "Last, First"
        last, _, first = s.partition(",")
        s = f"{first.strip()} {last.strip()}"
    if "@" in s or re.search(r"\d", s):
        return None
    toks = s.split()
    if len(toks) < 2 or len(toks) > 4:
        return None
    if any(t.lower().strip(".") in ROLE_WORDS for t in toks):
        return None
    if addr and s.lower() == addr.split("@")[0].lower():
        return None
    # Title-case only shouty or all-lowercase input; keep "MacLeod", "de la Cruz".
    if s.isupper() or s.islower():
        s = " ".join(t.capitalize() for t in toks)
    return s


def from_local(addr: str) -> str | None:
    local = addr.split("@")[0]
    parts = re.split(r"[._\-]", local)
    if len(parts) != 2 or not all(p.isalpha() and len(p) >= 2 for p in parts):
        return None
    return clean_name(" ".join(p.capitalize() for p in parts))


def from_contacts(cur, pid: int) -> str | None:
    cur.execute("""SELECT name, given_name, family_name, email FROM crm.contacts
                   WHERE person_id = %s ORDER BY last_seen_at DESC NULLS LAST""", (pid,))
    for name, given, family, addr in cur.fetchall():
        for cand in (name, f"{given or ''} {family or ''}".strip()):
            n = clean_name(cand, addr)
            if n:
                return n
    return None


class Headers:
    """Read display names back from Gmail, one service per mailbox."""

    def __init__(self) -> None:
        self.services: dict[str, object] = {}
        self.calls = 0

    def service(self, owner: str):
        """None when this mailbox has no usable token here: never start an
        interactive OAuth flow from a batch job (crm/google_auth.py)."""
        if owner not in self.services:
            try:
                creds = get_credentials(owner, interactive=False)
            except ConsentRequired:
                print(f"  ! no Gmail token for {owner}; header source skipped for it")
                self.services[owner] = None
            else:
                http = AuthorizedHttp(creds, http=httplib2.Http(timeout=60))
                self.services[owner] = build("gmail", "v1", http=http, cache_discovery=False)
        return self.services[owner]

    def name_for(self, cur, pid: int, emails: list[str]) -> str | None:
        cur.execute("""SELECT e.gmail_id, e.owner_email, ep.role
                       FROM crm.email_participants ep JOIN crm.emails e ON e.id = ep.email_id
                       WHERE ep.person_id = %s
                       ORDER BY (ep.role = 'from') DESC, e.sent_at DESC LIMIT 3""", (pid,))
        for gmail_id, owner, _role in cur.fetchall():
            svc = self.service(owner)
            if svc is None:
                continue
            try:
                msg = svc.users().messages().get(
                    userId="me", id=gmail_id, format="metadata",
                    metadataHeaders=["From", "To", "Cc"]).execute(num_retries=3)
                self.calls += 1
            except HttpError:
                continue
            except Exception as e:  # missing token for a mailbox: skip that mailbox
                print(f"  ! {owner}: {str(e)[:80]}")
                continue
            for h in msg.get("payload", {}).get("headers", []):
                for disp, addr in email.utils.getaddresses([h.get("value", "")]):
                    if addr.lower() in emails:
                        n = clean_name(disp, addr)
                        if n:
                            return n
        return None


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-gmail", action="store_true", help="skip the header source")
    ap.add_argument("--show", type=int, default=40)
    args = ap.parse_args()
    hdr = None if args.no_gmail else Headers()
    now = datetime.now(timezone.utc).isoformat()
    found: list[tuple[int, str, str, str]] = []
    misses = 0
    with connect() as conn, conn.cursor() as cur:
        cur.execute(TARGETS_SQL)
        targets = cur.fetchall()
        print(f"people named by an address (engaged): {len(targets)}")
        for pid, old, emails in targets:
            emails = emails or []
            name, src = from_contacts(cur, pid), "contact"
            if not name and hdr:
                name, src = hdr.name_for(cur, pid, emails), "header"
            if not name:
                name = next(filter(None, (from_local(e) for e in emails)), None)
                src = "local"
            if name:
                found.append((pid, old or "", name, src))
            else:
                misses += 1
        by_src = Counter(s for *_, s in found)
        print(f"named: {len(found)} ({dict(by_src)}); no clean name: {misses}"
              + (f"; gmail calls: {hdr.calls}" if hdr else ""))
        for pid, old, name, src in found[: args.show]:
            print(f"  #{pid:<7} {old[:38]:<38} -> {name:<28} [{src}]")
        if args.dry_run:
            conn.rollback()
            print("dry run: nothing written")
            return
        for pid, _old, name, src in found:
            cur.execute(
                """UPDATE crm.persons
                   SET name = %s, updated_at = now(),
                       raw = COALESCE(raw, '{}'::jsonb)
                             || jsonb_build_object('name_backfill', %s::jsonb)
                   WHERE id = %s AND (name IS NULL OR name = '' OR name LIKE '%%@%%')""",
                (name, json.dumps({"source": src, "at": now}), pid))
            cur.execute("""UPDATE crm.contacts SET name = %s, updated_at = now()
                           WHERE person_id = %s AND (name IS NULL OR name = '' OR name LIKE '%%@%%')""",
                        (name, pid))
        conn.commit()
        print(f"written: {len(found)}")


if __name__ == "__main__":
    main()
