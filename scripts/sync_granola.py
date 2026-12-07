#!/usr/bin/env python3
"""Ongoing Granola → Notion sync (runs on a systemd timer).

Polls the official Granola public API (docs.granola.ai; GRANOLA_API_KEY in .env)
for notes created in the last --days days and attaches each summary to the CRM:

  1. Exact match: the note's calendar_event_id locates the Interactions row the
     calendar sync created (Google Event ID property).
  2. No calendar row: attendee emails resolve to known orgs (by domain) and/or
     people (by email) and a standalone Interactions row is created.
  3. Internal-only meetings and notes without summaries are skipped.

Idempotent: rows are keyed on the note's UUID (from web_url), written to the
Granola ID property — the same id space crm/notion_sync.py stamps when it seeds a
row's notes itself, so the two pipelines never double-attach. Notes are appended
exactly once; later edits in Granola are not re-synced.

Multi-account: GRANOLA_API_KEY is the primary user's account (the first user in
crm.config.json); other users go in GRANOLA_EXTRA_KEYS as "<email>:<key>" pairs,
comma-separated (the same convention as crm/granola_ingest.py). Accounts run in
order and **one meeting keeps one set of notes**: a row that already carries a
Granola ID is left alone, so whoever's notes land first own the page body and the
second account's copy stays in Postgres. Known narrow case: a meeting with no
calendar event that two people both took notes on gets a standalone row each,
since there is no shared key to match them on.

Usage:
    python3 scripts/sync_granola.py [--days 14] [--dry-run]
    python3 scripts/sync_granola.py --account teammate@example.com
"""

import argparse
import http.client
import json
import os
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

_SCRIPTS = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.dirname(_SCRIPTS), _SCRIPTS):  # repo root (crm.*), then scripts/
    if _p not in sys.path:
        sys.path.insert(0, _p)

from crm.config import cfg  # noqa: E402
from import_granola import _rich_text, externals, md_to_blocks  # noqa: E402
from notionlib import (INTERACTIONS_DB, ORGS_DB, PEOPLE_DB, api, date_time,  # noqa: E402
                       prop, rich, sel, title, user)

API_BASE = "https://public-api.granola.ai/v1"
REQUEST_DELAY = 0.25  # Granola limit: 5 req/s sustained

# Webmail domains: an address there says nothing about which organization its owner
# is with, so it never resolves to an org row.
FREEMAIL = {
    "gmail.com", "googlemail.com", "yahoo.com", "ymail.com", "outlook.com",
    "hotmail.com", "live.com", "msn.com", "icloud.com", "me.com", "mac.com",
    "aol.com", "protonmail.com", "proton.me", "pm.me", "hey.com", "fastmail.com",
    "duck.com", "yandex.com", "gmx.com", "zoho.com",
}


def _env(name, default=""):
    """Env var (crm.config has already loaded the repo's .env into the environment,
    without overriding what systemd set)."""
    return os.environ.get(name) or default


PRIMARY = cfg().primary.email  # whose account GRANOLA_API_KEY is


def granola_accounts():
    """[(owner_email, api_key)] — the primary key plus GRANOLA_EXTRA_KEYS pairs."""
    out = []
    primary = _env("GRANOLA_API_KEY").strip()
    if primary:
        out.append((PRIMARY, primary))
    for pair in _env("GRANOLA_EXTRA_KEYS").split(","):
        pair = pair.strip()
        if not pair:
            continue
        email, _, key = pair.partition(":")
        if not key.strip():
            sys.exit(f"GRANOLA_EXTRA_KEYS entry {email!r} is not '<email>:<key>'")
        out.append((email.strip().lower(), key.strip()))
    if not out:
        sys.exit("GRANOLA_API_KEY not found in environment or .env")
    return out


def _label(email):
    """Display name for a notes heading — the CRM's user table, which falls back to a
    local-part guess for an account that isn't one of the registered humans."""
    return user(email)["first"]


_last_req = [0.0]
class _ThreadKey:
    """`_key[0]`, per thread: the API key of the account this thread is acting for.

    It was one process-wide slot. The sync is single-threaded, but the email bot
    answers on several worker threads and its transcript tools point this at the
    requester's own key before calling granola(); two people's turns overlapping
    could send one person's request with the other's key. A thread that never set
    a key now has none (a 401), never somebody else's. Same idea, and same
    unchanged call sites, as crm_tools._TurnContext."""

    def __init__(self):
        self._local = threading.local()

    def __getitem__(self, _i):
        return getattr(self._local, "key", "")

    def __setitem__(self, _i, value):
        self._local.key = value


_key = _ThreadKey()


def granola(path, **params):
    wait = REQUEST_DELAY - (time.monotonic() - _last_req[0])
    if wait > 0:
        time.sleep(wait)
    url = f"{API_BASE}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {_key[0]}"})
    _last_req[0] = time.monotonic()
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                time.sleep(int(e.headers.get("Retry-After") or min(2 ** attempt * 2, 30)))
                continue
            raise RuntimeError(f"granola {path} -> {e.code}: {e.read().decode(errors='replace')[:300]}")
        except (OSError, http.client.HTTPException):  # + a response cut off mid-body; all GETs
            if attempt == 4:
                raise
            time.sleep(2 ** attempt)
    raise RuntimeError(f"granola {path}: retries exhausted")


def list_notes(created_after):
    params = {"created_after": created_after}
    while True:
        page = granola("/notes", **params)
        yield from page.get("notes", [])
        if not page.get("hasMore"):
            return
        params["cursor"] = page["cursor"]


def note_uuid(note):
    """The note UUID lives in web_url (the stable id across Granola surfaces)."""
    return (note.get("web_url") or "").rstrip("/").rsplit("/", 1)[-1] or None


def _query_one(db_id, flt):
    resp = api("POST", f"/databases/{db_id}/query", {"filter": flt, "page_size": 1})
    return resp["results"][0] if resp["results"] else None


def already_synced(uuid):
    return _query_one(INTERACTIONS_DB,
                      {"property": "Granola ID", "rich_text": {"equals": uuid}}) is not None


def row_for_event(event_id):
    return _query_one(INTERACTIONS_DB,
                      {"property": "Google Event ID", "rich_text": {"equals": event_id}})


def resolve_targets(emails):
    """Attendee emails -> (org page ids, person page ids) via Notion lookups."""
    orgs, people = set(), set()
    for e in emails:
        person = _query_one(PEOPLE_DB, {"property": "Email", "email": {"equals": e}})
        if person:
            people.add(person["id"])
        dom = e.split("@")[1]
        if dom not in FREEMAIL:
            org = _query_one(ORGS_DB, {"property": "Domain", "url": {"contains": dom}})
            if org:
                orgs.add(org["id"])
    return sorted(orgs), sorted(people)


STATE_DIR = os.environ.get("CRM_STATE_DIR", "/var/lib/crm")
PAGE_AT = 2          # consecutive failed runs before a note fails the unit (once)
STREAK_MAX = 3       # notes failing back to back = the service, not a note: fail the account now
FORGET_AFTER = 21    # days: a note that has left the --days window drops out


class NoteFailures:
    """Per-note failure memory, used by the Granola sync.

    Without it, one bad note aborts its whole account: every later note waits behind
    it, and the unit fails (and pages) on every timer run for as long as the note
    stays inside the --days window. Instead a failing note is skipped, filed in the
    Error Reports queue on every run it fails (signature-deduped there, so the
    row's Count climbs), and fails the unit exactly once: on its PAGE_AT-th
    consecutive failure, by which point it is not a blip. If the state file can't
    be kept, every failure fails the unit, which is the loud side to err on.
    """

    def __init__(self, job, dry_run=False):
        self.job, self.dry_run = job, dry_run
        self.path = os.path.join(STATE_DIR, "note-sync-failures.json")
        self.to_page = []          # titles that should fail this run
        self.failed_now = self.streak = 0
        try:
            with open(self.path) as f:
                self.state = json.load(f)
        except (OSError, ValueError):
            self.state = {}
        self.durable = os.path.isdir(STATE_DIR) and os.access(STATE_DIR, os.W_OK)

    def ok(self, key):
        self.streak = 0
        self.state.pop(key, None)

    def fail(self, key, title):
        """Call from inside the except block: reads the live traceback. Raises once
        STREAK_MAX notes in a row have failed, so a dead key, an expired sign-in or
        a Notion outage still fails the account on this run, as it always did."""
        tb = traceback.format_exc()
        last = tb.strip().splitlines()[-1]
        print(f"  FAILED: {title} ({key}): {last}", flush=True)
        self.failed_now += 1
        self.streak += 1
        if self.streak >= STREAK_MAX:
            self.streak = 0
            raise RuntimeError(f"{STREAK_MAX} notes in a row failed, last: {last}") from None
        if self.dry_run:
            return
        import error_queue
        error_queue.file_error(self.job, tb, context=f"note {key}: {title}", source="systemd")
        n = (self.state.get(key) or {}).get("n", 0) + 1
        self.state[key] = {"n": n, "title": title,
                           "last": datetime.now(timezone.utc).isoformat()}
        if n == PAGE_AT or not self.durable:
            self.to_page.append(title or key)

    def save(self):
        if self.dry_run or not self.durable:
            return
        cutoff = (datetime.now(timezone.utc) - timedelta(days=FORGET_AFTER)).isoformat()
        self.state = {k: v for k, v in self.state.items() if v.get("last", "") >= cutoff}
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.state, f, indent=1)
        os.replace(tmp, self.path)


def _remove_blocks(ids):
    for bid in ids:
        try:
            api("DELETE", f"/blocks/{bid}")
        except Exception:                           # noqa: BLE001 - best effort
            return


def append_tracked(page_id, blocks):
    """Append blocks in chunks of 90 (Notion's per-call cap is 100), returning the new
    block ids; if a later chunk fails, remove the earlier ones: a retry must not find
    half a note already there."""
    written = []
    try:
        for i in range(0, len(blocks), 90):
            resp = api("PATCH", f"/blocks/{page_id}/children", {"children": blocks[i:i + 90]})
            written += [b["id"] for b in resp.get("results", [])]
    except Exception:
        _remove_blocks(written)
        raise
    return written


def attach_notes(page_id, blocks, id_prop, value):
    """Notes onto an existing page, then the ID stamp, in that order. The stamp is
    what `already_synced` reads, so stamping first meant a failed append left a
    page that looked synced forever with no notes on it. If the stamp fails, the
    notes come back off so the next run starts clean."""
    written = append_tracked(page_id, blocks)
    try:
        api("PATCH", f"/pages/{page_id}", {"properties": {id_prop: rich(value)}})
    except Exception:
        _remove_blocks(written)
        raise


def _sync_note(s, owner, others, heading, dry_run):
    """One listed note -> Notion. Returns the outcome to count it under."""
    # A note shared from another synced account lists here but 404s on fetch; its
    # owner's own run syncs it, so skip it rather than fail the whole account.
    if ((s.get("owner") or {}).get("email") or owner).lower() in others:
        return "other"
    try:
        note = granola(f"/notes/{s['id']}")
    except RuntimeError as e:
        if "-> 404" not in str(e):
            raise
        print(f"  gone since listing: {s.get('title')} ({s['id']})", flush=True)
        return "gone"
    uuid = note_uuid(note)
    md = (note.get("summary_markdown") or "").strip()
    if not uuid or not md:
        return "empty"
    if already_synced(uuid):
        return "done"
    cal = note.get("calendar_event") or {}
    people = ([a.get("email") for a in note.get("attendees") or []]
              + [i.get("email") for i in cal.get("invitees") or []])
    # The privacy filter: a meeting with anyone in CRM_EXCLUDED_EMAILS never
    # reaches Notion, same rule as every ingest path.
    from crm.exclusions import any_excluded
    if any_excluded(people):
        return "excluded"
    emails = externals(people)
    if not emails:
        return "internal"

    blocks = ([{"type": "heading_2",
                "heading_2": {"rich_text": _rich_text(heading)}}]
              + md_to_blocks(md))

    row = row_for_event(cal.get("calendar_event_id")) if cal.get("calendar_event_id") else None
    if row and str(prop(row, "Granola ID") or "").strip():
        # Another account's notes are already on this meeting's page. One meeting
        # keeps one set of notes in Notion; this one stays in Postgres.
        return "other"
    if row:
        if not dry_run:
            attach_notes(row["id"], blocks, "Granola ID", uuid)
        print(f"  attached: {note.get('title')}", flush=True)
        return "attached"

    orgs, people = resolve_targets(emails)
    if not orgs and not people:
        return "unmatched"
    when = cal.get("scheduled_start_time") or note.get("created_at")
    owner_id = user(owner)["notion_id"]   # "" for an account no configured user owns
    if not dry_run:
        # The first 90 blocks ride in the create itself, so the usual note lands
        # whole or not at all; a longer one that fails on its tail is archived,
        # since a page carrying the Granola ID reads as synced forever.
        page = api("POST", "/pages", {
            "parent": {"database_id": INTERACTIONS_DB},
            "properties": {
                "Title": title(note.get("title") or "Meeting"),
                "Date": date_time(when),
                "Type": sel("Meeting"),
                "Organizations": {"relation": [{"id": o} for o in orgs]},
                "People": {"relation": [{"id": p} for p in people]},
                "Summary": rich("Attendees: " + ", ".join(emails)),
                "Granola ID": rich(uuid),
                # whose account's key returned this note, and what wrote the row
                "Source": sel("Granola sync"),
                **({"Owner": {"people": [{"id": owner_id}]}} if owner_id else {}),
            },
            "children": blocks[:90]})
        try:
            append_tracked(page["id"], blocks[90:])
        except Exception:
            try:
                api("PATCH", f"/pages/{page['id']}", {"archived": True})
            except Exception:                       # noqa: BLE001 - the append error is the story
                pass
            raise
    print(f"  created:  {note.get('title')}", flush=True)
    return "created"


def sync_account(owner, since, failures, dry_run=False):
    """One Granola account's notes -> Notion. Returns a counts dict."""
    summaries = list(list_notes(since))
    print(f"granola notes for {owner} created since {since}: {len(summaries)}", flush=True)

    # Label every account, primary included: with several users, an unlabelled
    # section would quietly read as the primary user's.
    heading = f"Meeting notes (Granola — {_label(owner)})"
    n = dict.fromkeys(["attached", "created", "done", "other", "internal", "excluded", "empty",
                       "unmatched", "gone", "failed"], 0)
    others = {e for e, _ in granola_accounts()} - {owner}
    failures.streak = 0
    for s in summaries:
        key = f"granola:{s['id']}"
        try:
            n[_sync_note(s, owner, others, heading, dry_run)] += 1
            failures.ok(key)
        except Exception:                           # noqa: BLE001 - one note, not the account
            n["failed"] += 1
            failures.fail(key, s.get("title") or "")

    print(f"{owner}: attached: {n['attached']} | created: {n['created']} | already synced: "
          f"{n['done']} | notes from another account: {n['other']} | "
          f"internal-only: {n['internal']} | no summary: {n['empty']} | "
          f"no CRM match: {n['unmatched']}"
          + (f" | FAILED: {n['failed']}" if n["failed"] else ""), flush=True)
    return {"attached": n["attached"], "created": n["created"]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--account", help="sync only this account (default: all configured)")
    args = ap.parse_args()

    since = (datetime.now(timezone.utc) - timedelta(days=args.days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    accounts = granola_accounts()
    if args.account:
        want = args.account.strip().lower()
        accounts = [(e, k) for e, k in accounts if e == want]
        if not accounts:
            sys.exit(f"no Granola key configured for {want} — add '{want}:<key>' "
                     f"to GRANOLA_EXTRA_KEYS in .env")

    # An account whose key is dead must not cost the others their sync; the
    # systemd unit still fails at the end so the error queue sees it.
    failed = []
    failures = NoteFailures("granola-sync", dry_run=args.dry_run)
    for owner, key in accounts:
        _key[0] = key
        try:
            sync_account(owner, since, failures, dry_run=args.dry_run)
        except Exception as e:                      # noqa: BLE001 - report, keep going
            print(f"{owner}: FAILED — {e}", flush=True)
            failed.append(owner)
    failures.save()
    sys.exit(exit_message("granola", failed, failures))


def exit_message(name, failed_accounts, failures):
    """-> None (exit 0) or the one line the unit fails with."""
    problems = []
    if failed_accounts:
        problems.append(f"{name} sync failed for: {', '.join(failed_accounts)}")
    if failures.to_page:
        problems.append(f"{len(failures.to_page)} note(s) failed {PAGE_AT} runs in a row "
                        f"(skipped; see Error Reports): {'; '.join(failures.to_page)[:300]}")
    elif failures.failed_now:
        print(f"{failures.failed_now} note(s) failed and were skipped; filed in Error Reports",
              flush=True)
    return "; ".join(problems) or None


if __name__ == "__main__":
    main()
