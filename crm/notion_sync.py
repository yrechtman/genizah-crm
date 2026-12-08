"""Postgres <-> Notion bridge: the hourly sync between the machine layer
(Postgres, the `crm` schema) and the Notion CRM (the human frontend).

Design contract:

  * Field-level ownership, no two-way merge. PG owns the freshness fields
    (Last Meeting / Last Email / Next Meeting / Last Contact, moved forward
    only), the people `Context`, Interactions metadata, and entity creation from
    interaction data. It also BACK-FILLS blank identity fields on existing rows
    (people: LinkedIn / Job Titles / Affiliation / Location, plus PG addresses
    folded into Other Emails; orgs: Description / Industry): fill-if-empty only,
    never an overwrite. Notion owns list membership, workflow fields, manual
    rows and page bodies. This module never touches the body of an existing page
    and never writes a Notion-owned field; the one list property it writes is
    the Dealflow `Status Changed` stamp, derived from Status, never Status itself.

  * Identity: PG mints the key ("CRM ID" on the two masters): persons =
    crm.persons.id, companies = crm.companies.id. Matching a Notion row to PG:
    CRM ID > primary email (people) / domain (orgs).

  * Interactions = meetings. One row per real meeting with >=1 external
    participant (not one of us, not on our own domains), keyed on "CRM Meeting
    ID" (= crm.meetings.id). A row another writer made first (the Granola sync,
    a calendar import, a human) is ADOPTED (matched by Google Event ID, then
    Granola ID, then date+title) and stamped with the CRM Meeting ID, never
    duplicated. New rows get their Google Event ID set so scripts/sync_granola.py
    attaches the notes to them instead of creating a parallel row; when PG
    already has the Granola note at creation time, the body is seeded once
    (heading + note blocks) and the Granola ID stamped so sync_granola skips it.
    Granola ID is never stamped without the body seed: stamping alone would
    block the notes from ever being attached.

  * Notion -> PG poll: registers every row with no CRM ID (manual or bot-made)
    in PG and writes the minted CRM ID back; re-resolves ids that went stale
    (merged away, split off) and collapses a PG-merged pair's two pages through
    scripts/dupes.py; files whatever needs a human into the Error Reports queue.
    Treats an edit to a shared field (Name / Email / LinkedIn on people, Name on
    orgs) as truth and overrides PG, judged field by field: a field whose value
    changed since the previous poll was edited, by a person or by a bot's
    correction, whoever touched the page last (see `changed_fields`). The first
    run arms the cursor, so pre-existing drift is never mass-applied. Folds
    addresses added in Notion into crm.contacts, and Type=Note Interactions rows
    into crm.meeting_notes + crm.note_links. Every PG write is logged. No deletes, ever. An org's Domain
    is never re-keyed from Notion (domain is the companies primary key;
    re-keying needs a human).

  * Privacy: the exclusion list (crm/exclusions.py) is enforced on every path
    that registers an address. PG-side data is already filtered at ingestion.

  * One writer at a time: the hourly unit takes the same flock as the ingest
    jobs (/var/lock/crm-sync.lock), so the bridge never interleaves with them.

Usage:
    python -m crm.notion_sync ensure-schema   # add the props this module writes + Auto-sync option
    python -m crm.notion_sync push [--days 14] [--limit N] [--backfill] [--dry-run]
    python -m crm.notion_sync poll [--dry-run]
    python -m crm.notion_sync notes [--dry-run]   # only the Type=Note ingest
    python -m crm.notion_sync sync            # ensure-schema + push + poll (the hourly unit)

Backfill (one-time, resumable/idempotent; re-running skips synced rows):
    python -m crm.notion_sync push --backfill   # all history + CRM ID stamping

State (poll cursor, backfill progress, last-seen Dealflow statuses and shared
field values) lives in the
machine state dir: $CRM_STATE_DIR, default /var/lib/crm. Set it for a local run.
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
from psycopg.types.json import Jsonb

from crm.config import ROOT, cfg, notion_id
from crm.db import connect
from crm.exclusions import any_excluded, is_excluded
from crm.normalize import linkedin_url as canon_linkedin

STATE_DIR = Path(os.environ.get("CRM_STATE_DIR", "/var/lib/crm"))
STATE_PATH = STATE_DIR / "notion_sync_state.json"
NOTION_VERSION = "2022-06-28"
TZ = ZoneInfo(cfg().timezone)

# Notion database ids come from crm.config.json (`notion.*`); property names are
# API contract. Dealflow is optional: unset, its `Status Changed` stamp is off.
ORGS_DB = notion_id("orgs_db")
PEOPLE_DB = notion_id("people_db")
INTERACTIONS_DB = notion_id("interactions_db")
DEALFLOW_DB = cfg().notion.get("dealflow_db", "")

FREEMAIL = {
    "gmail.com", "googlemail.com", "yahoo.com", "ymail.com", "outlook.com",
    "hotmail.com", "live.com", "msn.com", "icloud.com", "me.com", "mac.com",
    "aol.com", "protonmail.com", "proton.me", "pm.me", "hey.com", "fastmail.com",
    "duck.com", "yandex.com", "gmx.com", "zoho.com",
}
# Robot mailboxes never become People rows (they still count as meeting
# participants for org matching).
ROBOT_LOCAL = re.compile(
    r"(no-?reply|do-?not-?reply|scheduler|calendar-?sync|calendly|notifications?|invite\+|bounces?)",
    re.I,
)
ROBOT_DOMAINS = {"asynccomm.zoom.us", "calendar.google.com",
                 "group.calendar.google.com", "resource.calendar.google.com"}

RELATION_CAP = 100  # Notion relation write limit


def log(msg: str) -> None:
    print(f"{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} {msg}", flush=True)


# scripts/error_queue.py files into the Error Reports database. A run that dies is
# the unit's to report; this is the in-process path for conditions the run
# survives but a human must fix. Its signature dedup turns hourly re-files into a
# Count bump; a filing failure never blocks a tick. Same interpreter (one venv),
# path relative to the repo root.
ERROR_QUEUE_FILER = (sys.executable, str(ROOT / "scripts" / "error_queue.py"))


def file_error(job: str, error_text: str, context: str | None = None) -> None:
    cmd = [*ERROR_QUEUE_FILER, "file", "--job", job, "--error", error_text, "--source", "bot"]
    if context:
        cmd += ["--context", context]
    try:
        subprocess.run(cmd, timeout=60, capture_output=True, check=False)
    except Exception as e:
        log(f"error-queue filing failed ({type(e).__name__}: {e}) — {error_text}")


# ---------------------------------------------------------------------------
# Notion REST client (stdlib only, ~2.7 rps, retry/backoff on 429/5xx; meant to
# behave like scripts/notionlib.py's)
# ---------------------------------------------------------------------------

def _token() -> str:
    tok = os.environ.get("NOTION_TOKEN")  # crm.config loaded .env on import
    if not tok:
        sys.exit("NOTION_TOKEN not set (add it to .env)")
    return tok


_last_request = [0.0]

# Retry budgets, in attempts; each sleeps 1, 2, 4, 8, 16, then 30s a go. An HTTP
# error comes from a Notion that is answering, so 6 (~61s) is plenty. A connection
# reset is the network below that, and urllib pins the one resolved edge IP for the
# whole TLS handshake — `create_connection` only falls through to Notion's other A
# record on a *TCP* failure — so one sick edge can reset every attempt in lockstep.
# 12 (~4 min) rides that out: the job is hourly and idempotent, so patience is free
# and a missed tick (an alert for a one-minute reset window) isn't.
_HTTP_RETRIES = 6
_NET_RETRIES = 12


class NotionUnavailable(RuntimeError):
    """Retries are spent on 429/5xx, the network, or cut-off responses: Notion (or
    the path to it) is down. Not a bug here, and nothing a re-run an hour later
    can't finish, so run_guarded() alerts for it once per outage, not per tick."""


class CreateUnconfirmed(RuntimeError):
    """A create or block-append was sent and the answer never came back cleanly (a
    read timeout, a reset after the request went out, a 5xx page from the edge), so
    Notion may or may not have written it. Re-sending blind is how duplicate pages
    get minted; this is raised instead so the caller, or the next run, checks first."""


def _repeatable(method, path):
    """Safe to send twice: reads, queries, and property PATCHes. Not creates
    (POST /pages, comments) and not PATCH .../children, Notion's block *append*."""
    return (method == "GET" or path.endswith("/query")
            or (method == "PATCH" and not path.endswith("/children")))


def _api_said_no(body):
    """An error object from Notion's own API: the call was rejected, nothing written."""
    try:
        return json.loads(body).get("object") == "error"
    except (ValueError, AttributeError):
        return False


def api(method: str, path: str, payload: dict | None = None, attempt: int = 0):
    wait = 0.37 - (time.monotonic() - _last_request[0])
    if wait > 0:
        time.sleep(wait)
    req = urllib.request.Request(
        "https://api.notion.com/v1" + path,
        data=json.dumps(payload).encode() if payload is not None else None,
        method=method,
        headers={
            "Authorization": f"Bearer {_token()}",
            "Notion-Version": NOTION_VERSION,
            "Content-Type": "application/json",
        },
    )
    _last_request[0] = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        # A gateway error (502/504), or a 5xx that isn't Notion's own error object,
        # says nothing about whether a create went through before the answer was lost.
        if (e.code >= 500 and not _repeatable(method, path)
                and (e.code in (502, 504) or not _api_said_no(body))):
            raise CreateUnconfirmed(f"{method} {path} -> {e.code}, outcome unknown, "
                                    f"not re-sent: {body[:200]}") from None
        # 409 conflict_error = Notion could not complete the transaction and asks
        # for a retry; nothing was written, so every method may repeat it.
        if e.code in (409, 429) or e.code >= 500:
            if attempt >= _HTTP_RETRIES:
                raise NotionUnavailable(f"{method} {path} failed after retries: {e.code} {body[:300]}") from None
            time.sleep(float(e.headers.get("Retry-After") or min(2 ** attempt, 30)))
            return api(method, path, payload, attempt + 1)
        raise RuntimeError(f"{method} {path} -> {e.code}: {body[:500]}") from None
    except OSError as e:  # URLError, socket.timeout, conn resets
        # urllib wraps a failure to connect or send in URLError: the request never
        # fully went out, so any method may go again. A bare OSError (read timeout,
        # reset) comes after it was sent, and a create may already have landed.
        if not isinstance(e, urllib.error.URLError) and not _repeatable(method, path):
            raise CreateUnconfirmed(f"{method} {path} sent, no answer, outcome unknown, "
                                    f"not re-sent: {e!r}") from None
        if attempt >= _NET_RETRIES:
            # `from None` on every terminal raise: retrying recursively chains one
            # near-identical traceback per attempt, and the alert ships only the
            # tail — so the last line has to name the call that died, not urllib's
            # innermost frame. Keep the reset itself via repr.
            raise NotionUnavailable(f"{method} {path} failed after {attempt} retries: {e!r}") from None
        time.sleep(min(2 ** attempt, 30))
        return api(method, path, payload, attempt + 1)
    except (http.client.HTTPException, ValueError) as e:
        # The response died mid-body (IncompleteRead: Notion/its CDN dropped a
        # chunked stream) or arrived as something json can't read (ValueError: an
        # edge error page served with a 200). Not an OSError, so the clause above
        # never sees it, and one truncated page of a long read would fail the run.
        # Repeat only calls that are safe to repeat: by now the server has
        # already acted, so re-sending a create (POST /pages) would mint a
        # second page. Those fail loudly instead; the next run picks them up.
        if not _repeatable(method, path):
            raise CreateUnconfirmed(f"{method} {path} response unreadable, outcome unknown, "
                                    f"not re-sent: {e!r}") from None
        if attempt >= _NET_RETRIES:
            raise NotionUnavailable(f"{method} {path} response unreadable after {attempt} retries: {e!r}") from None
        time.sleep(min(2 ** attempt, 30))
        return api(method, path, payload, attempt + 1)


def query_all(db_id: str, flt: dict | None = None):
    cursor = None
    while True:
        payload: dict = {"page_size": 100}
        if flt:
            payload["filter"] = flt
        if cursor:
            payload["start_cursor"] = cursor
        resp = api("POST", f"/databases/{db_id}/query", payload)
        yield from resp["results"]
        if not resp.get("has_more"):
            return
        cursor = resp["next_cursor"]


# property builders / readers

def rich(s, limit=1990):
    s = (s or "").strip()
    return {"rich_text": [{"text": {"content": s[:limit]}}]} if s else {"rich_text": []}


# Company descriptions are shortened at the Notion boundary: PG keeps the full
# scraped text (embeddings and search want the detail), the human frontend gets
# one line — what the company does, no funding/HQ/marketing copy (style:
# crm/prompts/company_description.md). LLM one-liner with a deterministic
# first-sentence fallback, so a missing key or API hiccup degrades to a clamp
# and never blocks the sync. The per-run cap only matters on a backfill — the
# hourly steady state is a handful of new orgs.
DESC_MODEL = "claude-haiku-5-5"  # pinned
DESC_PROMPT = ROOT / "crm" / "prompts" / "company_description.md"
DESC_SHORT_ENOUGH = 160  # already-short text passes through untouched
DESC_LLM_CAP = 60
_desc_state = {"calls": 0, "client": None}


def _first_clause(s, limit=DESC_SHORT_ENOUGH):
    """First sentence, word-clamped — the no-LLM fallback."""
    s = re.split(r"(?<=[.!?])\s", s.strip(), 1)[0].strip()
    if len(s) <= limit:
        return s
    return s[:limit].rsplit(" ", 1)[0].rstrip(",;:-") + "…"


def short_desc(text, name=""):
    """One line of description for Notion; the full text stays in PG."""
    text = (text or "").strip()
    if len(text) <= DESC_SHORT_ENOUGH and "\n" not in text:
        return text
    if _desc_state["calls"] >= DESC_LLM_CAP or os.environ.get("CRM_DESC_NO_LLM"):
        return _first_clause(text)
    try:
        if _desc_state["client"] is None:
            import anthropic
            _desc_state["client"] = anthropic.Anthropic()
        _desc_state["calls"] += 1
        resp = _desc_state["client"].messages.create(
            model=DESC_MODEL, max_tokens=80, system=DESC_PROMPT.read_text(),
            thinking={"type": "disabled"},  # haiku-5-5 thinks by default; these are one-shot judges
            messages=[{"role": "user", "content": json.dumps(
                {"name": name or None, "description": text[:2000]}, ensure_ascii=False)}])
        line = next((b.text for b in resp.content if b.type == "text"), "")
        line = line.strip().splitlines()[0].strip().strip('"').strip()
        # a reply that rambles past the style contract doesn't get written
        return line if 0 < len(line) <= 200 else _first_clause(text)
    except Exception as e:  # noqa: BLE001 — a description is never worth failing the sync
        log(f"short_desc: LLM unavailable ({str(e)[:120]}); clamping")
        return _first_clause(text)


def title_prop(s):
    return {"title": [{"text": {"content": (s or "Untitled")[:1990]}}]}


def sel(name):
    return {"select": {"name": name} if name else None}


def num(v):
    return {"number": v if v is not None else None}


def date_only(dt: datetime | None):
    return {"date": {"start": dt.astimezone(TZ).date().isoformat()}} if dt else {"date": None}


def date_time(dt: datetime | None):
    return {"date": {"start": dt.astimezone(TZ).isoformat()}} if dt else {"date": None}


def plain(prop) -> str:
    return "".join(t.get("plain_text", "") for t in (prop or {}).get("rich_text", []))


def title_text(prop) -> str:
    return "".join(t.get("plain_text", "") for t in (prop or {}).get("title", []))


def date_start(prop) -> str | None:
    return ((prop or {}).get("date") or {}).get("start")


def select_name(prop) -> str:
    """The chosen option of a select (or Notion `status`) property; '' when empty."""
    p = prop or {}
    return (p.get("select") or p.get("status") or {}).get("name") or ""


def norm_domain(d: str | None) -> str:
    d = (d or "").strip().lower()
    for prefix in ("https://", "http://"):
        if d.startswith(prefix):
            d = d[len(prefix):]
    d = d.split("/")[0]
    return d[4:] if d.startswith("www.") else d


def norm_title(s: str | None) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


# ---------------------------------------------------------------------------
# markdown -> Notion blocks
# ---------------------------------------------------------------------------

def _rich_text(text):
    out = []
    for part in re.split(r"(\*\*.+?\*\*)", text):
        if not part:
            continue
        bold = part.startswith("**") and part.endswith("**") and len(part) > 4
        content = part[2:-2] if bold else part
        for i in range(0, len(content), 1990):
            seg = {"type": "text", "text": {"content": content[i:i + 1990]}}
            if bold:
                seg["annotations"] = {"bold": True}
            out.append(seg)
    return out or [{"type": "text", "text": {"content": ""}}]


def md_to_blocks(md):
    blocks, parents = [], {}
    for raw in md.splitlines():
        if not raw.strip():
            continue
        m = re.match(r"^(#{1,3})\s+(.*)", raw)
        if m:
            level = min(len(m.group(1)), 3)
            blocks.append({"type": f"heading_{level}",
                           f"heading_{level}": {"rich_text": _rich_text(m.group(2))}})
            parents = {}
            continue
        m = re.match(r"^(\s*)[-*]\s+(.*)", raw)
        if m:
            depth = min(len(m.group(1)) // 4, 2)
            block = {"type": "bulleted_list_item",
                     "bulleted_list_item": {"rich_text": _rich_text(m.group(2))}}
            if depth and (depth - 1) in parents:
                parents[depth - 1]["bulleted_list_item"].setdefault("children", []).append(block)
            else:
                depth = 0
                blocks.append(block)
            parents[depth] = block
            for d in list(parents):
                if d > depth:
                    del parents[d]
            continue
        if raw.lstrip().startswith(">"):
            blocks.append({"type": "quote", "quote": {"rich_text": _rich_text(raw.lstrip()[1:].strip())}})
        else:
            blocks.append({"type": "paragraph", "paragraph": {"rich_text": _rich_text(raw.strip())}})
        parents = {}
    return blocks


def append_blocks(page_id, blocks):
    for i in range(0, len(blocks), 90):
        api("PATCH", f"/blocks/{page_id}/children", {"children": blocks[i:i + 90]})


# ---------------------------------------------------------------------------
# state file (machine state dir, outside the repo: it holds Notion page ids)
# ---------------------------------------------------------------------------

def load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text())
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, indent=1))


# ---------------------------------------------------------------------------
# ensure-schema: Notion schema changes are allowed (PG DDL is not)
# ---------------------------------------------------------------------------

def ensure_schema(dry_run=False) -> None:
    for db_id, want_prop in ((PEOPLE_DB, "CRM ID"), (ORGS_DB, "CRM ID"),
                             (INTERACTIONS_DB, "CRM Meeting ID")):
        db = api("GET", f"/databases/{db_id}")
        patch: dict = {}
        if want_prop not in db["properties"]:
            patch.setdefault("properties", {})[want_prop] = {"number": {}}
        if db_id == INTERACTIONS_DB and "Google Event ID" not in db["properties"]:
            patch.setdefault("properties", {})["Google Event ID"] = {"rich_text": {}}
        if db_id == PEOPLE_DB and "Context" not in db["properties"]:
            # machine-owned relationship context (crm.person_context)
            patch.setdefault("properties", {})["Context"] = {"rich_text": {}}
        src = db["properties"].get("Source")
        if src and src["type"] == "select":
            options = src["select"]["options"]
            if not any(o["name"] == "Auto-sync" for o in options):
                patch.setdefault("properties", {})["Source"] = {
                    "select": {"options": options + [{"name": "Auto-sync"}]}}
        if patch:
            log(f"schema: PATCH {db['title'][0]['plain_text'] if db.get('title') else db_id}: "
                f"{sorted(patch['properties'])}")
            if not dry_run:
                api("PATCH", f"/databases/{db_id}", patch)
    if DEALFLOW_DB:
        # the one list property this module writes (see stamp_status_changed)
        props = api("GET", f"/databases/{DEALFLOW_DB}").get("properties") or {}
        if STATUS_PROP in props and STATUS_CHANGED_PROP not in props:
            log(f"schema: PATCH Dealflow: ['{STATUS_CHANGED_PROP}']")
            if not dry_run:
                api("PATCH", f"/databases/{DEALFLOW_DB}",
                    {"properties": {STATUS_CHANGED_PROP: {"date": {}}}})


# ---------------------------------------------------------------------------
# PG readers (all read-only)
# ---------------------------------------------------------------------------

def pg_persons(cur, notion_crm_ids: list[int]):
    """Persons that matter to the sync: any interaction stats, or already
    stamped on a Notion row (so every Notion-known person is walked)."""
    cur.execute(
        """
        SELECT p.id, p.name, p.title, p.company_name, p.company_domain, p.linkedin_url,
               p.context,
               trim(BOTH ', ' FROM concat_ws(', ', p.location_city, p.location_region,
                                             p.location_country)) AS location,
               (SELECT array_agg(c.email ORDER BY c.first_seen_at)
                  FROM crm.contacts c WHERE c.person_id = p.id)   AS emails,
               ms.last_met_at, es.last_emailed_at,
               COALESCE(ms.meeting_count, 0)                      AS meeting_count,
               COALESCE(es.email_count, 0)                        AS email_count,
               (COALESCE(ms.meeting_count, 0) > 0 OR EXISTS (
                    SELECT 1 FROM crm.email_participants ep
                    JOIN crm.emails e ON e.id = ep.email_id
                    WHERE ep.person_id = p.id AND e.direction = 'sent'
               ))                                                 AS engaged
        FROM crm.persons p
        LEFT JOIN crm.person_meeting_stats ms ON ms.person_id = p.id
        LEFT JOIN crm.person_email_stats   es ON es.person_id = p.id
        WHERE NOT p.exclude_from_crm
          AND (COALESCE(ms.meeting_count, 0) > 0
               OR COALESCE(es.email_count, 0) > 0
               OR p.id = ANY(%s))
        """,
        (notion_crm_ids,),
    )
    cols = [d.name for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def pg_companies(cur, notion_crm_ids: list[int]):
    """Companies with interaction activity (attendee/email domains) or already
    stamped on a Notion row. Freshness aggregates included."""
    cur.execute(
        """
        WITH meet AS (
            SELECT split_part(lower(a.contact_email), '@', 2) AS dom,
                   max(m.start_ts) FILTER (WHERE m.start_ts <= now()) AS last_meeting,
                   min(m.start_ts) FILTER (WHERE m.start_ts >  now()) AS next_meeting
            FROM crm.attendees a
            JOIN crm.meetings m ON m.id = a.meeting_id
            JOIN crm.contacts ct ON ct.email = a.contact_email
            JOIN crm.persons  p  ON p.id = ct.person_id AND NOT p.exclude_from_crm
            WHERE NOT a.is_self
              AND m.status IS DISTINCT FROM 'cancelled'
              AND m.has_external_attendee
              AND m.visibility IS DISTINCT FROM 'private'
            GROUP BY 1
        ),
        mail AS (
            SELECT split_part(lower(ep.email_address), '@', 2) AS dom,
                   max(e.sent_at) AS last_email
            FROM crm.email_participants ep
            JOIN crm.emails e ON e.id = ep.email_id
            WHERE ep.person_id IS NOT NULL
            GROUP BY 1
        )
        SELECT c.id, c.domain, c.name, c.industry, c.location, c.linkedin_url,
               c.website, c.description,
               meet.last_meeting, meet.next_meeting, mail.last_email
        FROM crm.companies c
        LEFT JOIN meet ON meet.dom = c.domain
        LEFT JOIN mail ON mail.dom = c.domain
        WHERE meet.dom IS NOT NULL OR mail.dom IS NOT NULL
           OR c.id = ANY(%s)
        """,
        (notion_crm_ids,),
    )
    cols = [d.name for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def pg_meetings(cur, days: int | None):
    """Past, real meetings (mirrors crm.real_meetings) with external emails."""
    window = "AND m.start_ts >= now() - make_interval(days => %(days)s)" if days else ""
    cur.execute(
        f"""
        SELECT m.id, m.source, m.source_id, m.title, m.start_ts, m.owner_email,
               array_agg(DISTINCT lower(a.contact_email))
                   FILTER (WHERE NOT a.is_self) AS attendee_emails
        FROM crm.meetings m
        JOIN crm.attendees a ON a.meeting_id = m.id
        JOIN crm.contacts ct ON ct.email = a.contact_email
        JOIN crm.persons  p  ON p.id = ct.person_id AND NOT p.exclude_from_crm
        WHERE m.status IS DISTINCT FROM 'cancelled'
          AND m.has_external_attendee
          AND m.visibility IS DISTINCT FROM 'private'
          AND m.start_ts <= now()
          {window}
        GROUP BY m.id
        ORDER BY m.id
        """,
        {"days": days},
    )
    cols = [d.name for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def pg_granola_notes(cur):
    """meeting_id -> list of granola notes (uuid from web_url, markdown)."""
    cur.execute(
        """
        SELECT meeting_id, url, COALESCE(NULLIF(notes_markdown, ''), summary) AS md, title
        FROM crm.meeting_notes
        WHERE source = 'granola' AND meeting_id IS NOT NULL AND url IS NOT NULL
        ORDER BY created_at
        """
    )
    out: dict[int, list] = {}
    for meeting_id, url, md, note_title in cur.fetchall():
        uuid = url.rstrip("/").rsplit("/", 1)[-1]
        out.setdefault(meeting_id, []).append({"uuid": uuid, "md": md, "title": note_title})
    return out


def externals_of(emails: list[str] | None) -> list[str]:
    """The participants who aren't us: not a team address, not on our own domains."""
    conf = cfg()
    team = conf.team_emails
    out = []
    for e in emails or []:
        e = (e or "").lower()
        if "@" not in e or e in team or conf.is_internal_domain(e):
            continue
        out.append(e)
    return sorted(set(out))


# Placeholders enrichment leaves in company_name / title that must never reach a
# Notion row as a firm or a job.
JUNK_VALUES = {"-", "n/a", "na", "none", "stealth", "something new", "new things", "self"}


def affiliation_text(pg: dict) -> str | None:
    """Notion's Affiliation convention is "Firm (domain)", and the bots read it that
    way. A bare domain masquerading as a name, or a placeholder, yields nothing
    rather than a junk firm."""
    name = (pg.get("company_name") or "").strip()
    dom = (pg.get("company_domain") or "").strip().lower()
    if not name or name.lower() in JUNK_VALUES or ("." in name and " " not in name):
        return None
    if dom and dom not in name.lower():
        return f"{name} ({dom})"
    return name


def job_title_text(pg: dict) -> str | None:
    t = (pg.get("title") or "").strip()
    if len(t) < 4 or t.lower() in JUNK_VALUES or t.lower() == (pg.get("company_name") or "").strip().lower():
        return None  # "How", "CEO" alone and other fragments enrichment leaves behind
    return t


def is_robot(email: str) -> bool:
    local, _, dom = email.partition("@")
    return dom in ROBOT_DOMAINS or bool(ROBOT_LOCAL.search(local))


# ---------------------------------------------------------------------------
# "Was this FIELD edited?" — the gate on every Notion→PG override
# ---------------------------------------------------------------------------
# The bridge remembers each page's shared fields as it last saw them (a short hash
# per field, in the state file). A field whose value no longer matches was edited
# in Notion since the last poll, by a person or by a bot making a correction, and
# its new value overrides PG.
#
# Who last touched the PAGE can't answer this. Any later write to the page (this
# bridge stamping Last Contact, a bot setting Owner) replaces `last_edited_by`, so
# a person's correction was dropped whenever the bridge touched the page first, and
# a correction made through the bot never counted at all. Nor can the edit time
# alone: the bridge's own push writes come back on the next poll as "edited".
# Field values don't have either problem: on an existing page the bridge writes a
# shared field only with PG's own value (the LinkedIn fill), which leaves nothing
# to override.
#
# A page with no baseline yet (the run that first records baselines, a page made
# since the last poll) falls back to the page-level rule: a PERSON edited the page
# since the cursor. With no cursor (the first run ever) nothing overrides.
SHARED_FIELDS = {"person": ("name", "email", "linkedin"), "org": ("name",)}


def _field_hash(value) -> str:
    return hashlib.blake2b((value or "").encode(), digest_size=6).hexdigest()


def field_baseline(kind: str, row: dict) -> str:
    """The row's shared fields as one state-file string (hashes, never the values)."""
    return ":".join(_field_hash(row.get(f)) for f in SHARED_FIELDS[kind])


def changed_fields(kind: str, row: dict, baselines: dict, cursor) -> set[str]:
    """The shared fields edited in Notion since the last poll."""
    fields = SHARED_FIELDS[kind]
    base = baselines.get(row["page_id"])
    if base is None:
        return set(fields) if _human_edit_since(row, cursor) else set()
    return {f for f, h in zip(fields, base.split(":")) if _field_hash(row.get(f)) != h}


def record_baselines(state: dict, kind: str, rows: list[dict]) -> None:
    """Baseline = what this poll read. Pages gone from Notion drop out."""
    state.setdefault("field_baselines", {})[kind] = {
        r["page_id"]: field_baseline(kind, r) for r in rows}


# Fallback only (pages with no baseline). Notion tells us who: `last_edited_by`.
# Integrations are `bot` users, people are `person` users. Each editor id is
# resolved once per run. If the token can't read user info (the capability is
# optional), fall back to the users in crm.config.json (their `notion_user_id`), so
# a lookup failure degrades to "only our users count", never to "nobody does".
_EDITOR_KIND: dict[str, str] = {}


def editor_label(user_id: str) -> str:
    """Human-readable editor for log lines."""
    if not user_id:
        return "unknown"
    u = cfg().user_by_notion_id(user_id)
    return u.first if u else f"{_EDITOR_KIND.get(user_id, 'user')}:{user_id[:8]}"


def is_human_editor(user_id: str) -> bool:
    if not user_id:
        return False
    kind = _EDITOR_KIND.get(user_id)
    if kind is None:
        try:
            kind = (api("GET", f"/users/{user_id}") or {}).get("type") or "unknown"
        except Exception:  # noqa: BLE001 — capability may be off; fall back below
            kind = "unknown"
        _EDITOR_KIND[user_id] = kind
    if kind in ("person", "bot"):
        return kind == "person"
    return cfg().user_by_notion_id(user_id) is not None


def _human_edit_since(row: dict, cursor) -> bool:
    """True when a PERSON edited this page after the last poll."""
    if not (cursor and row.get("last_edited") and row["last_edited"] > cursor):
        return False
    return is_human_editor(row.get("last_editor") or "")


# ---------------------------------------------------------------------------
# Notion index readers
# ---------------------------------------------------------------------------

def read_people_index():
    rows = []
    for p in query_all(PEOPLE_DB):
        pr = p["properties"]
        rows.append({
            "page_id": p["id"],
            "crm_id": (pr.get("CRM ID") or {}).get("number"),
            "email": ((pr.get("Email") or {}).get("email") or "").lower(),
            "other_emails": [e.strip().lower() for e in plain(pr.get("Other Emails")).split(",")
                             if e.strip()],
            "name": title_text(pr.get("Name")),
            "linkedin": (pr.get("LinkedIn") or {}).get("url"),
            "has_title": bool(plain(pr.get("Job Titles")).strip()),
            "has_aff": bool(plain(pr.get("Affiliation")).strip()),
            "has_loc": bool(plain(pr.get("Location")).strip()),
            "context": plain(pr.get("Context")).strip(),
            "last_contact": date_start(pr.get("Last Contact")),
            "last_edited": p.get("last_edited_time"),
            "last_editor": ((p.get("last_edited_by") or {}).get("id") or ""),
        })
    return rows


def read_orgs_index():
    rows = []
    for p in query_all(ORGS_DB):
        pr = p["properties"]
        rows.append({
            "page_id": p["id"],
            "crm_id": (pr.get("CRM ID") or {}).get("number"),
            "domain": norm_domain((pr.get("Domain") or {}).get("url")),
            "name": title_text(pr.get("Name")),
            "has_desc": bool(plain(pr.get("Description")).strip()),
            "has_ind": bool(plain(pr.get("Industry")).strip()),
            "last_meeting": date_start(pr.get("Last Meeting")),
            "next_meeting": date_start(pr.get("Next Meeting")),
            "last_email": date_start(pr.get("Last Email")),
            "last_edited": p.get("last_edited_time"),
            "last_editor": ((p.get("last_edited_by") or {}).get("id") or ""),
        })
    return rows


def read_interactions_index():
    by_mid, by_event, by_granola, untagged = {}, {}, {}, {}
    for p in query_all(INTERACTIONS_DB):
        pr = p["properties"]
        mid = (pr.get("CRM Meeting ID") or {}).get("number")
        event_id = plain(pr.get("Google Event ID"))
        granola_id = plain(pr.get("Granola ID"))
        # Each relation judged on its own: an Interaction born before its
        # attendee's People row (or its org's) existed has one side filled and the
        # other empty, and an either-or flag would leave that side empty forever.
        # Fill-if-empty per relation still never fights a human who trimmed a
        # relation, only one who emptied it.
        has_people = bool((pr.get("People") or {}).get("relation"))
        has_orgs = bool((pr.get("Organizations") or {}).get("relation"))
        rec = {"page_id": p["id"], "has_people": has_people, "has_orgs": has_orgs,
               "date": date_start(pr.get("Date")), "title": title_text(pr.get("Title"))}
        if mid is not None:
            by_mid[int(mid)] = rec
        if event_id:
            by_event[event_id] = rec
        if granola_id:
            by_granola[granola_id] = rec
        if mid is None and not event_id:
            key = ((rec["date"] or "")[:10], norm_title(rec["title"]))
            untagged.setdefault(key, rec)
    return by_mid, by_event, by_granola, untagged


def person_lookups(people_rows):
    by_crm, by_email = {}, {}
    for r in people_rows:
        if r["crm_id"] is not None:
            by_crm.setdefault(int(r["crm_id"]), r)
        for e in [r["email"], *r["other_emails"]]:
            if e:
                by_email.setdefault(e, r)
    return by_crm, by_email


def org_lookups(org_rows):
    by_crm, by_domain = {}, {}
    for r in org_rows:
        if r["crm_id"] is not None:
            by_crm.setdefault(int(r["crm_id"]), r)
        if r["domain"]:
            by_domain.setdefault(r["domain"], r)
    return by_crm, by_domain


def match_person(pg, by_crm, by_email):
    """CRM ID > email."""
    hit = by_crm.get(pg["id"])
    if hit:
        return hit
    for e in pg["emails"] or []:
        hit = by_email.get(e.lower())
        if hit:
            return hit
    return None


def match_org(pg, by_crm, by_domain):
    hit = by_crm.get(int(pg["id"]))
    if hit:
        return hit
    return by_domain.get(pg["domain"])


# ---------------------------------------------------------------------------
# PG -> Notion push
# ---------------------------------------------------------------------------

def fwd(new_dt: datetime | None, cur_iso: str | None) -> bool:
    """Forward-only date update: True when new_dt (date) > current value."""
    if not new_dt:
        return False
    new_d = new_dt.astimezone(TZ).date().isoformat()
    return not cur_iso or new_d > cur_iso[:10]


def push(days: int | None, limit: int | None, backfill: bool, dry_run: bool) -> None:
    mode = "backfill" if backfill else f"incremental ({days}d window)"
    log(f"push starting: {mode}{' DRY RUN' if dry_run else ''}")

    people_rows = read_people_index()
    org_rows = read_orgs_index()
    log(f"notion: {len(people_rows)} people, {len(org_rows)} orgs")
    p_by_crm, p_by_email = person_lookups(people_rows)
    o_by_crm, o_by_domain = org_lookups(org_rows)

    with connect() as conn, conn.cursor() as cur:
        cur.execute("SET TRANSACTION READ ONLY")
        persons = pg_persons(cur, sorted(p_by_crm))
        companies = pg_companies(cur, sorted(o_by_crm))
        meetings = pg_meetings(cur, None if backfill else days)
        granola = pg_granola_notes(cur)
        conn.rollback()
    log(f"pg: {len(persons)} persons, {len(companies)} companies, "
        f"{len(meetings)} meetings, {len(granola)} meetings w/ granola notes")

    conf = cfg()
    live_ids = {p["id"] for p in persons}  # every live PG id a page carries
    owner_of = {e.lower(): p["id"] for p in persons for e in (p["emails"] or [])}
    stats = {"person_patch": 0, "person_create": 0, "person_skip_robot": 0,
             "person_skip_inbound_only": 0, "person_shared_page": 0,
             "org_patch": 0, "org_create": 0,
             "mtg_create": 0, "mtg_adopt": 0, "mtg_fill": 0, "mtg_ok": 0,
             "mtg_skip_no_external": 0, "body_seed": 0}

    # ---- people: CRM ID stamping + freshness + creation --------------------
    # --limit caps writes per category (people / orgs / meetings) so a
    # verification run is bounded end to end.
    for pg in persons:
        if limit and stats["person_patch"] + stats["person_create"] >= limit:
            log(f"push: --limit {limit} reached, stopping people pass")
            break
        emails = [e.lower() for e in (pg["emails"] or [])]
        last_contact = max(filter(None, [pg["last_met_at"], pg["last_emailed_at"]]), default=None)
        hit = match_person(pg, p_by_crm, p_by_email)
        if (hit and hit["crm_id"] is not None and int(hit["crm_id"]) != pg["id"]
                and int(hit["crm_id"]) in live_ids):
            # An email match onto a page another live person's id is on: two PG
            # persons sharing one page (a split identity, or a split's leftover
            # address) would re-stamp it to each other every run, filling each
            # other's LinkedIn/titles onto it. Leave the page alone and mint no
            # second one: merge or split the pair.
            stats["person_shared_page"] += 1
            log(f"person: pg id {pg['id']} shares an address with page={hit['page_id']} "
                f"(CRM ID {int(hit['crm_id'])}) — left alone; merge or split the pair")
            continue
        if hit and owner_of.get(hit.get("email") or "", pg["id"]) != pg["id"]:
            # The page's own Email (its identity, a human's call) belongs to
            # another person: it isn't this person's page whatever id it carries.
            # Filling it here would put this person's addresses and titles back
            # on it every run; poll's mis-stamp heal re-stamps it, a merge settles it.
            stats["person_shared_page"] += 1
            log(f"person: page={hit['page_id']} carries CRM ID {pg['id']} but its Email "
                f"{hit['email']} is person {owner_of[hit['email']]}'s — left alone")
            continue
        if hit:
            props = {}
            if hit["crm_id"] != pg["id"]:
                if hit["crm_id"] is not None:
                    log(f"person: CRM ID re-stamp page={hit['page_id']} {hit['crm_id']} -> {pg['id']}")
                props["CRM ID"] = num(pg["id"])
            if fwd(last_contact, hit["last_contact"]):
                props["Last Contact"] = date_only(last_contact)
            # Fill-if-empty, like the org branch's Description/Industry: a row made
            # by hand or imported before PG knew anything would otherwise never
            # receive what PG learns later (a LinkedIn, a title, a firm, a second
            # address). Never overwrites: a human's value wins, and the poller
            # carries human edits to Email/LinkedIn the other way.
            if pg["linkedin_url"] and not hit.get("linkedin"):
                props["LinkedIn"] = {"url": pg["linkedin_url"]}
                hit["linkedin"] = pg["linkedin_url"]
            if job_title_text(pg) and not hit.get("has_title"):
                props["Job Titles"] = rich(job_title_text(pg))
                hit["has_title"] = True
            if affiliation_text(pg) and not hit.get("has_aff"):
                props["Affiliation"] = rich(affiliation_text(pg))
                hit["has_aff"] = True
            if pg["location"] and not hit.get("has_loc"):
                props["Location"] = rich(pg["location"])
                hit["has_loc"] = True
            # Context is machine-owned (crm.person_context): overwritten, not
            # fill-if-empty — it is regenerated as the relationship moves, and
            # cleared when PG drops it (a colleague, an exclusion). Rows with none
            # on either side are untouched.
            ctx = (pg.get("context") or "").strip()
            if ctx != (hit.get("context") or ""):
                props["Context"] = rich(ctx)
                hit["context"] = ctx
            known = {hit.get("email") or ""} | set(hit.get("other_emails") or [])
            extra = [e for e in emails if e not in known and not is_robot(e)]
            if extra and hit.get("email"):
                # PG addresses the row doesn't carry yet ride in Other Emails, so
                # the person stays matchable by every address that identifies
                # them (the healer and dupes.py match on Other Emails too). The
                # primary is never displaced — it is the CRM's match key and a
                # human's call.
                merged = list(hit.get("other_emails") or []) + extra
                props["Other Emails"] = rich(", ".join(merged))
                hit["other_emails"] = merged
                for e in extra:
                    p_by_email.setdefault(e, hit)
            if props:
                stats["person_patch"] += 1
                if not dry_run:
                    api("PATCH", f"/pages/{hit['page_id']}", {"properties": props})
                hit["crm_id"] = pg["id"]
                p_by_crm[pg["id"]] = hit
            continue
        # no Notion row: create if there's a real interaction — a meeting, or an
        # email one of us sent (inbound-only rows stay out: spam, newsletters)
        if not (pg["meeting_count"] or pg["email_count"] or pg["engaged"]):
            continue
        if not pg["engaged"]:
            stats["person_skip_inbound_only"] += 1
            continue
        if emails and all(conf.is_team(e) or conf.is_internal_domain(e) for e in emails):
            continue  # only our own / our org's addresses: not an external relationship
        if emails and all(is_robot(e) for e in emails):
            stats["person_skip_robot"] += 1
            log(f"person: skip robot address {emails[0]} (pg id {pg['id']})")
            continue
        primary = next((e for e in emails if not is_robot(e)), emails[0] if emails else "")
        others = [e for e in emails if e != primary]
        props = {
            "Name": title_prop(pg["name"] or primary or f"Person {pg['id']}"),
            "Source": sel("Auto-sync"),
            "CRM ID": num(pg["id"]),
        }
        if primary:
            props["Email"] = {"email": primary}
        if others:
            props["Other Emails"] = rich(", ".join(others))
        if pg["linkedin_url"]:
            props["LinkedIn"] = {"url": pg["linkedin_url"]}
        if job_title_text(pg):
            props["Job Titles"] = rich(job_title_text(pg))
        if affiliation_text(pg):
            props["Affiliation"] = rich(affiliation_text(pg))
        if pg["location"]:
            props["Location"] = rich(pg["location"])
        if (pg.get("context") or "").strip():
            props["Context"] = rich(pg["context"])
        if last_contact:
            props["Last Contact"] = date_only(last_contact)
        stats["person_create"] += 1
        log(f"person: create '{pg['name'] or primary}' (pg id {pg['id']})")
        if not dry_run:
            page = api("POST", "/pages", {"parent": {"database_id": PEOPLE_DB},
                                          "properties": props})
            rec = {"page_id": page["id"], "crm_id": pg["id"],
                   "email": primary, "other_emails": others,
                   "name": pg["name"] or primary, "linkedin": pg["linkedin_url"],
                   "has_title": bool(job_title_text(pg)), "has_aff": bool(affiliation_text(pg)),
                   "has_loc": bool(pg["location"]), "context": (pg.get("context") or "").strip(),
                   "last_contact": None, "last_edited": None, "last_editor": ""}
            people_rows.append(rec)
            p_by_crm[pg["id"]] = rec
            for e in emails:
                p_by_email.setdefault(e, rec)

    # ---- orgs: CRM ID stamping + freshness + creation ----------------------
    for pg in companies:
        if limit and stats["org_patch"] + stats["org_create"] >= limit:
            log(f"push: --limit {limit} reached, stopping org pass")
            break
        hit = match_org(pg, o_by_crm, o_by_domain)
        if hit:
            props = {}
            if hit["crm_id"] != pg["id"]:
                props["CRM ID"] = num(pg["id"])
            if fwd(pg["last_meeting"], hit["last_meeting"]):
                props["Last Meeting"] = date_only(pg["last_meeting"])
            if fwd(pg["last_email"], hit["last_email"]):
                props["Last Email"] = date_only(pg["last_email"])
            nxt = pg["next_meeting"]
            if nxt:
                cur_next = hit["next_meeting"]
                today = datetime.now(TZ).date().isoformat()
                new_iso = nxt.astimezone(TZ).isoformat()
                if not cur_next or cur_next[:10] < today or new_iso < cur_next:
                    props["Next Meeting"] = date_time(nxt)
            # Enrichment fill-if-empty: PG owns firmographics, but never
            # clobber a human-entered value — only fill when Notion is blank.
            # The create branch below already seeds these on new orgs; this
            # back-fills the orgs that predate enrichment (Description/Industry
            # feed Notion browsing/filtering, not the PG-side vector search).
            if pg["description"] and not hit.get("has_desc"):
                props["Description"] = rich(short_desc(pg["description"], pg["name"]))
                hit["has_desc"] = True
            if pg["industry"] and not hit.get("has_ind"):
                props["Industry"] = rich(pg["industry"])
                hit["has_ind"] = True
            if props:
                stats["org_patch"] += 1
                if not dry_run:
                    api("PATCH", f"/pages/{hit['page_id']}", {"properties": props})
                if "CRM ID" in props:
                    hit["crm_id"] = pg["id"]
                    o_by_crm[pg["id"]] = hit
            continue
        if not (pg["last_meeting"] or pg["last_email"] or pg["next_meeting"]):
            continue  # no activity -> nothing to create
        if pg["domain"] in FREEMAIL:
            continue
        props = {
            "Name": title_prop(pg["name"] or pg["domain"]),
            "Domain": {"url": pg["domain"]},
            "Source": sel("Auto-sync"),
            "CRM ID": num(pg["id"]),
        }
        if pg["description"]:
            props["Description"] = rich(short_desc(pg["description"], pg["name"]))
        if pg["industry"]:
            props["Industry"] = rich(pg["industry"])
        if pg["location"]:
            props["Location"] = rich(pg["location"])
        if pg["linkedin_url"]:
            props["LinkedIn"] = {"url": pg["linkedin_url"]}
        if pg["last_meeting"]:
            props["Last Meeting"] = date_only(pg["last_meeting"])
        if pg["last_email"]:
            props["Last Email"] = date_only(pg["last_email"])
        if pg["next_meeting"]:
            props["Next Meeting"] = date_time(pg["next_meeting"])
        stats["org_create"] += 1
        log(f"org: create '{pg['name'] or pg['domain']}' ({pg['domain']})")
        if not dry_run:
            page = api("POST", "/pages", {"parent": {"database_id": ORGS_DB},
                                          "properties": props})
            rec = {"page_id": page["id"], "crm_id": pg["id"],
                   "domain": pg["domain"], "name": pg["name"] or pg["domain"],
                   "has_desc": bool(pg["description"]), "has_ind": bool(pg["industry"]),
                   "last_meeting": None, "next_meeting": None, "last_email": None,
                   "last_edited": None, "last_editor": ""}
            org_rows.append(rec)
            o_by_domain.setdefault(pg["domain"], rec)
            o_by_crm[pg["id"]] = rec

    # ---- meetings -> Interactions ------------------------------------------
    by_mid, by_event, by_granola, untagged = read_interactions_index()
    log(f"notion interactions: {len(by_mid)} keyed, {len(by_event)} by event id, "
        f"{len(by_granola)} by granola id, {len(untagged)} untagged")

    state = load_state()
    done = 0
    for m in meetings:
        if limit and done >= limit:
            log(f"push: --limit {limit} reached, stopping meeting pass")
            break
        ext = externals_of(m["attendee_emails"])
        if not ext:
            stats["mtg_skip_no_external"] += 1
            continue
        done += 1
        notes = granola.get(m["id"], [])
        event_id = m["source_id"] if m["source"] == "gcal" else None
        date_iso = m["start_ts"].astimezone(TZ).date().isoformat()

        rec = by_mid.get(m["id"])
        adopted_via = None
        if not rec and event_id and event_id in by_event:
            rec, adopted_via = by_event[event_id], "google event id"
        if not rec:
            for n in notes:
                if n["uuid"] in by_granola:
                    rec, adopted_via = by_granola[n["uuid"]], "granola id"
                    break
        if not rec:
            for t in [m["title"]] + [n["title"] for n in notes]:
                rec = untagged.get((date_iso, norm_title(t)))
                if rec:
                    adopted_via = "date+title"
                    break

        people_rel = []
        orgs_rel = []
        for e in ext:
            p = p_by_email.get(e)
            if p and p["page_id"] not in people_rel:
                people_rel.append(p["page_id"])
            dom = e.split("@")[1]
            if dom not in FREEMAIL:
                o = o_by_domain.get(dom)
                if o and o["page_id"] not in orgs_rel:
                    orgs_rel.append(o["page_id"])

        if rec:
            props = {}
            if m["id"] not in by_mid:
                props["CRM Meeting ID"] = num(m["id"])
            if adopted_via and adopted_via != "google event id" and event_id:
                props["Google Event ID"] = rich(event_id)
            filled = False
            if not rec["has_people"] and people_rel:
                props["People"] = {"relation": [{"id": p} for p in people_rel[:RELATION_CAP]]}
                rec["has_people"] = filled = True
            if not rec["has_orgs"] and orgs_rel:
                props["Organizations"] = {"relation": [{"id": o} for o in orgs_rel[:RELATION_CAP]]}
                rec["has_orgs"] = filled = True
            if filled:
                stats["mtg_fill"] += 1
            if props:
                if adopted_via:
                    stats["mtg_adopt"] += 1
                    log(f"meeting {m['id']}: adopt page {rec['page_id']} via {adopted_via}")
                else:
                    stats["mtg_ok"] += 1
                if not dry_run:
                    api("PATCH", f"/pages/{rec['page_id']}", {"properties": props})
                by_mid[m["id"]] = rec
            else:
                stats["mtg_ok"] += 1
            continue

        props = {
            "Title": title_prop(m["title"] or f"Meeting {date_iso}"),
            "Date": date_time(m["start_ts"]),
            "Type": sel("Meeting"),
            "Organizations": {"relation": [{"id": o} for o in orgs_rel[:RELATION_CAP]]},
            "People": {"relation": [{"id": p} for p in people_rel[:RELATION_CAP]]},
            "Summary": rich("Attendees: " + ", ".join(ext)),
            "CRM Meeting ID": num(m["id"]),
            "Source": sel("Auto-sync"),
        }
        # Whose meeting it was, from the account that ingested it. CREATE-ONLY on purpose:
        # a human who reassigns Owner in Notion keeps that, since this never PATCHes it.
        # No backfill either: a blank Owner reads as the primary user's.
        owner = conf.user(m.get("owner_email"))
        if owner and owner.notion_user_id:
            props["Owner"] = {"people": [{"id": owner.notion_user_id}]}
        if event_id:
            props["Google Event ID"] = rich(event_id)
        seed = next((n for n in notes if (n["md"] or "").strip()), None)
        if seed:
            props["Granola ID"] = rich(seed["uuid"])
            stats["body_seed"] += 1
        stats["mtg_create"] += 1
        if not dry_run:
            page = api("POST", "/pages", {"parent": {"database_id": INTERACTIONS_DB},
                                          "properties": props})
            by_mid[m["id"]] = {"page_id": page["id"], "has_people": True, "has_orgs": True,
                               "date": date_iso, "title": m["title"]}
            if seed:
                append_blocks(page["id"],
                              [{"type": "heading_2",
                                "heading_2": {"rich_text": _rich_text("Meeting notes (Granola)")}}]
                              + md_to_blocks(seed["md"]))
        if backfill and not dry_run:
            state["backfill_last_meeting_id"] = m["id"]
            if stats["mtg_create"] % 200 == 0:
                save_state(state)
                log(f"backfill progress: {stats['mtg_create']} created, last meeting id {m['id']}")

    if backfill and not dry_run:
        state["backfill_done_at"] = datetime.now(timezone.utc).isoformat()
        save_state(state)
    log(f"push done: {stats}")


# ---------------------------------------------------------------------------
# Notion -> PG poller
# ---------------------------------------------------------------------------

def resolve_live_person(cur, r) -> int | None:
    """Live crm.persons.id for a Notion person row: one with no CRM ID yet, or one
    whose CRM ID has gone stale (its PG person was merged away / re-id'd). Resolves
    by email: crm.contacts FKs are repointed to the survivor on merge, so a shared
    email reliably finds it. Excluded addresses never match. When no address
    matches, falls back to the row's LinkedIn (exactly one live owner): enrichment
    merges LinkedIn twins, and an email-less page has no other way back. Returns
    None when nothing live matches (a new person, or a true duplicate / deleted row
    that needs a human Notion page-merge)."""
    emails = [e for e in [r["email"], *r["other_emails"]] if e and not is_excluded(e)]
    if emails:
        cur.execute("SELECT person_id FROM crm.contacts "
                    "WHERE email = ANY(%s) AND person_id IS NOT NULL LIMIT 1",
                    (emails,))
        hit = cur.fetchone()
        if hit:
            return hit[0]
    li = canon_linkedin(r.get("linkedin"))
    if li:
        cur.execute("SELECT id FROM crm.persons WHERE regexp_replace(lower(rtrim(linkedin_url, '/')), "
                    "'^(https?://)?(www\\.)?', '') = %s", (li,))
        hits = cur.fetchall()
        if len(hits) == 1:
            return hits[0][0]
    return None


# ---------------------------------------------------------------------------
# Notion notes -> PG: the half that makes a written-down judgment findable
# ---------------------------------------------------------------------------

# Every other row in crm.meeting_notes is a machine's record of something that
# happened elsewhere (a Granola note). A judgment a human writes down, by hand or
# through the bot's log_interaction, is a Type=Note Interactions row, which lives
# on its Notion page and nowhere else. Off the corpus means off the embeddings:
# semantic note search can't find it, and neither can the bot or the MCP server;
# the note is retrievable only by whoever thinks to open that one record.
#
# So the poller pulls those rows into the notes table, where the next
# `python -m crm.embed backfill` vectorises them like any other note. Source is
# 'notion' (where the row came from), with the Notion `Source` select (which
# surface wrote it) kept in `raw` so a query can still ask.
NOTE_PREFIX = "notion-"


def read_note_rows():
    """Type=Note Interactions rows -> note records, newest Notion edit last."""
    rows = []
    for p in query_all(INTERACTIONS_DB, {"property": "Type", "select": {"equals": "Note"}}):
        pr = p["properties"]
        text = plain(pr.get("Summary")).strip()
        if not text:
            continue  # a note with no body is a stub; nothing to embed
        owner_ids = [u.get("id") for u in (pr.get("Owner") or {}).get("people", [])
                     if u.get("id")]
        rows.append({
            "id": NOTE_PREFIX + p["id"].replace("-", ""),
            "page_id": p["id"],
            "title": title_text(pr.get("Title")),
            "text": text,
            "notion_source": select_name(pr.get("Source")),
            "note_key": plain(pr.get("Note Key")),
            "date": date_start(pr.get("Date")),
            "created": p.get("created_time"),
            "updated": p.get("last_edited_time"),
            "owner_ids": owner_ids,
            "people": [r["id"] for r in (pr.get("People") or {}).get("relation", [])],
            "orgs": [r["id"] for r in (pr.get("Organizations") or {}).get("relation", [])],
        })
    return rows


UPSERT_NOTE_SQL = """
INSERT INTO crm.meeting_notes
    (id, source, title, notes_plain, notes_markdown, summary, author,
     owner_email, created_at, updated_at, synced_at, raw)
VALUES (%(id)s, 'notion', %(title)s, %(text)s, %(text)s, %(summary)s, %(author)s,
        %(owner_email)s, %(created_at)s, %(updated_at)s, now(), %(raw)s)
ON CONFLICT (id) DO UPDATE SET
    title          = EXCLUDED.title,
    notes_plain    = EXCLUDED.notes_plain,
    notes_markdown = EXCLUDED.notes_markdown,
    summary        = EXCLUDED.summary,
    author         = EXCLUDED.author,
    owner_email    = EXCLUDED.owner_email,
    updated_at     = EXCLUDED.updated_at,
    synced_at      = now(),
    raw            = EXCLUDED.raw,
    -- The body changed, so the vector is stale. Clearing it re-queues the row
    -- for the next embed backfill instead of leaving a note that searches as
    -- whatever it used to say.
    embedding      = CASE WHEN crm.meeting_notes.notes_plain IS DISTINCT FROM
                               EXCLUDED.notes_plain
                          THEN NULL ELSE crm.meeting_notes.embedding END
WHERE crm.meeting_notes.source = 'notion'
"""


def ingest_notes(dry_run: bool) -> dict:
    """Type=Note Interactions rows -> crm.meeting_notes + crm.note_links.

    One-way, Notion->PG, and scoped to `source = 'notion'` on the way in: the
    ON CONFLICT can only ever touch a row this step wrote, so a note id that
    somehow collided with a Granola row would be left alone rather than
    overwritten.
    """
    rows = read_note_rows()
    stats = {"notes": 0, "links": 0, "unlinked": 0, "skip_no_entity": 0, "deferred": 0,
             "failed": 0}
    failed = []
    if not rows:
        log("notes: no Type=Note interactions to ingest")
        return stats

    # Notion page id -> PG identity, via the same indexes the poller already reads.
    person_by_page = {r["page_id"]: r["crm_id"] for r in read_people_index()
                      if r["crm_id"] is not None}
    domain_by_page = {r["page_id"]: r["domain"] for r in read_orgs_index() if r["domain"]}
    conf = cfg()

    with connect() as conn, conn.cursor() as cur:
        # The orgs index above is read minutes after poll() registered orgs, so
        # a page the bot created in between carries a Domain PG has never seen
        # (linking it would violate the FK and kill the run). Link only domains
        # PG holds; notes are re-read in full every run, so the next poll —
        # after it registers the org — adds the link.
        cur.execute("SELECT domain FROM crm.companies WHERE domain = ANY(%s)",
                    (list(set(domain_by_page.values())),))
        known_domains = {d for (d,) in cur.fetchall()}
        # Same race for people: a dedupe merge deletes the drop row, but the
        # Notion page keeps the dead CRM ID until it is restamped, and a link to
        # it fails the FK on every run until then. Follow merge_log to the
        # survivor; anything PG still lacks is deferred to a later poll, never
        # inserted.
        cur.execute("SELECT drop_id, keep_id FROM crm.merge_log")
        absorbed = dict(cur.fetchall())

        def survivor(pid):
            seen = set()
            while pid in absorbed and pid not in seen:
                seen.add(pid)
                pid = absorbed[pid]
            return pid

        cur.execute("SELECT id FROM crm.persons WHERE id = ANY(%s)",
                    (list({survivor(p) for p in person_by_page.values()}),))
        known_persons = {i for (i,) in cur.fetchall()}
        for r in rows:
            owner = next((u for u in map(conf.user_by_notion_id, r["owner_ids"]) if u), None)
            all_pids = list(dict.fromkeys(survivor(person_by_page[p]) for p in r["people"]
                                          if p in person_by_page))
            person_ids = [p for p in all_pids if p in known_persons]
            if len(person_ids) < len(all_pids):
                stats["deferred"] += 1
                log(f"notes: {r['id']} links deferred, person id(s) not in PG "
                    f"{sorted(set(all_pids) - known_persons)}")
            all_domains = [domain_by_page[o] for o in r["orgs"] if o in domain_by_page]
            domains = [d for d in all_domains if d in known_domains]
            if len(domains) < len(all_domains):
                stats["deferred"] += 1
                log(f"notes: {r['id']} links deferred to next poll, unregistered "
                    f"domain(s) {sorted(set(all_domains) - known_domains)}")
            if not person_ids and not domains:
                # Nothing to hang it off. A note nobody can reach from a person or
                # a company is noise in the corpus — it would rank on a semantic
                # query and then tell the reader nothing about whom it concerns.
                stats["skip_no_entity"] += 1
                continue
            if not (r["people"] or r["orgs"]):
                stats["unlinked"] += 1
            log(f"notes: {r['id']} {r['title'][:60]!r} "
                f"({r['notion_source'] or 'unknown'}; {len(person_ids)}p/{len(domains)}c)")
            if dry_run:
                stats["notes"] += 1
                continue
            counted = (stats["notes"], stats["links"])
            try:
                write_note(cur, r, owner.email if owner else None, person_ids, domains, stats)
                conn.commit()
            except psycopg.Error as e:
                # One bad row (an FK the guards above didn't foresee) skips that
                # note, not the rest: they are all re-read every run anyway.
                conn.rollback()
                stats["notes"], stats["links"] = counted
                stats["failed"] += 1
                failed.append(f"{r['id']} {r['title'][:50]!r}: "
                              f"{type(e).__name__}: {str(e).splitlines()[0][:200]}")

    if failed:
        log(f"notes: {len(failed)} note(s) failed and were skipped: {failed}")
        if not dry_run:
            file_error("notion-sync", "ingest_notes: note write failed, note skipped",
                       context="\n".join(failed))
    log(f"notes done: {stats}")
    return stats


def write_note(cur, r, owner_email, person_ids, domains, stats) -> None:
    """Upsert one note and its links; the caller commits or rolls back."""
    conf = cfg()
    author = conf.user_by_notion_id(r["owner_ids"][0]) if r["owner_ids"] else None
    cur.execute(UPSERT_NOTE_SQL, {
        "id": r["id"],
        "title": r["title"] or None,
        "text": r["text"],
        "summary": r["text"][:2000],
        "author": (author.name or author.first) if author else None,
        # owner_email is NOT NULL. A row with no `Owner` (made by hand, or by a
        # writer that doesn't stamp one) belongs to the primary user.
        "owner_email": owner_email or conf.primary.email,
        "created_at": r["date"] or r["created"],
        "updated_at": r["updated"],
        "raw": Jsonb({"notion_page_id": r["page_id"],
                      "notion_source": r["notion_source"],
                      "note_key": r["note_key"]}),
    })
    stats["notes"] += 1
    for pid in person_ids:
        cur.execute(
            """INSERT INTO crm.note_links (note_id, person_id) VALUES (%s, %s)
               ON CONFLICT (note_id, person_id) WHERE person_id IS NOT NULL
               DO NOTHING""", (r["id"], pid))
        stats["links"] += cur.rowcount
    for dom in domains:
        cur.execute(
            """INSERT INTO crm.note_links (note_id, company_domain) VALUES (%s, %s)
               ON CONFLICT (note_id, company_domain) WHERE company_domain IS NOT NULL
               DO NOTHING""", (r["id"], dom))
        stats["links"] += cur.rowcount


# ---------------------------------------------------------------------------
# PG-merged people -> one Notion page
# ---------------------------------------------------------------------------
# A dedupe merge in PG deletes the drop person, but Notion keeps both pages: one
# on the dead id, one on the survivor's. Left alone the pairs pile up and the dead
# id leaks into PG writes (a note link to it fails the FK). PG already certified
# the pair, so collapse it here with scripts/dupes.py's page-merge (reversible:
# `dupes.py unmerge`, while the merged-away page sits in Notion's trash): certified
# pairs get merged, not queued. Only contradicting identity evidence (two
# different LinkedIns) or a dupes.py blocker goes to a human, via the error queue.
# Same interpreter (one venv), path relative to the repo root.
DUPES_CLI = (sys.executable, str(ROOT / "scripts" / "dupes.py"))
COLLAPSE_PER_RUN = 10   # each merge is dozens of Notion calls; a backlog drains over runs


def _address_name(name) -> bool:
    """A page titled by an email address (or untitled) — a placeholder, not a name."""
    return not (name or "").strip() or "@" in name


def _dupes(*args) -> dict:
    p = subprocess.run([*DUPES_CLI, *args], capture_output=True, text=True,
                       timeout=900, check=False)
    if p.returncode != 0:
        raise RuntimeError(f"dupes.py {args[0]} exit {p.returncode}: "
                           f"{(p.stderr or p.stdout).strip()[-300:]}")
    return json.loads(p.stdout)


def collapse_pg_merged_pages(pairs, page_by_id, stats, dry_run) -> None:
    """pairs = [(stale page row, survivor id)]; page_by_id = crm id -> live page row."""
    stats.setdefault("page_merge", 0)
    held, plans, left = [], 0, 0
    for stale, new_id in pairs:
        # Budget plans as well as merges, so a pair held every run can't starve the rest.
        if stats["page_merge"] >= COLLAPSE_PER_RUN or plans >= 2 * COLLAPSE_PER_RUN:
            left += 1
            continue
        live = page_by_id.get(new_id)
        what = f"{stale['crm_id']}->{new_id} ('{stale['name']}' / '{(live or {}).get('name')}')"
        if not live or live["page_id"] == stale["page_id"]:
            continue
        li_a, li_b = canon_linkedin(stale.get("linkedin")), canon_linkedin(live.get("linkedin"))
        if li_a and li_b and li_a != li_b:
            held.append(f"{what}: two different LinkedIns ({li_a} / {li_b})")
            continue
        try:
            plans += 1
            plan = _dupes("plan", stale["page_id"], live["page_id"], "--type", "people", "--force")
            if plan.get("blockers"):
                held.append(f"{what}: {'; '.join(plan['blockers'])}")
                continue
            # Keep the page named for a human rather than an address (richness
            # alone can keep a page titled by an address over one with a real
            # name), else the richer one.
            k_real, d_real = (not _address_name(plan["keep"]["name"]),
                              not _address_name(plan["duplicate"]["name"]))
            swap = (d_real, plan["duplicate"]["score"]) > (k_real, plan["keep"]["score"])
            keep, dup = (live, stale) if swap else (stale, live)
            log(f"poll: page-merge {what}: keep {keep['page_id']} drop {dup['page_id']}"
                f"{' (dry run)' if dry_run else ''}")
            if dry_run:
                continue
            res = _dupes("merge", keep["page_id"], dup["page_id"], "--type", "people", "--force")
            if not res.get("applied"):
                held.append(f"{what}: merge not applied {res.get('blockers')}")
                continue
            props = {}
            if keep is stale:  # survivor page still on the dead id; the live one is trashed
                props["CRM ID"] = num(new_id)
                keep["crm_id"] = new_id
            if _address_name(keep["name"]) and not _address_name(dup["name"]):
                props["Name"] = title_prop(dup["name"])  # dupes keeps a clashing name
                keep["name"] = dup["name"]
            if props:
                api("PATCH", f"/pages/{keep['page_id']}", {"properties": props})
            page_by_id[new_id] = keep
            stats["page_merge"] += 1
        except Exception as e:  # one pair never costs the run
            held.append(f"{what}: {type(e).__name__}: {str(e)[:200]}")
    if left:
        log(f"poll: {left} more PG-merged pair(s) left for later runs")
    if held:
        log(f"poll: {len(held)} PG-merged pair(s) need a human page-merge: {held}")
        if not dry_run:
            file_error("notion-sync", "PG-merged person pages need a human Notion page-merge",
                       context="\n".join(held))


# ---------------------------------------------------------------------------
# Notion -> PG: addresses added in Notion
# ---------------------------------------------------------------------------

def plan_email_folds(people_rows, known_emails: set[str],
                     live_ids: set[int]) -> list[tuple[str, str | None, int]]:
    """-> (email, name, person_id) for every address on a registered People row
    that crm.contacts has never seen. An address a human or the bot put in Other
    Emails lands here; without it that address never joins its person, and a
    meeting booked from it never reaches them. Addresses PG already knows are
    left alone even when they point elsewhere (that's a merge, not a fill), and
    excluded addresses are never planned (crm/exclusions.py), nor our own. An
    address on two people's pages is ambiguous and skipped, as is one with no
    dotted domain."""
    team = cfg().team_emails
    owners: dict[str, set[int]] = {}
    names: dict[str, str | None] = {}
    for r in people_rows:
        if r.get("crm_id") is None or int(r["crm_id"]) not in live_ids:
            continue
        for e in [r.get("email"), *(r.get("other_emails") or [])]:
            e = (e or "").strip().lower()
            if ("." not in e.partition("@")[2] or e in known_emails or is_excluded(e)
                    or e in team):
                continue
            owners.setdefault(e, set()).add(int(r["crm_id"]))
            names.setdefault(e, r.get("name") or None)
    return [(e, names[e], next(iter(ids))) for e, ids in owners.items() if len(ids) == 1]


def fold_notion_emails(cur, people_rows, dry_run: bool, stats: dict) -> None:
    emails = sorted({e for r in people_rows if r.get("crm_id") is not None
                     for e in [r.get("email"), *(r.get("other_emails") or [])] if e})
    ids = sorted({int(r["crm_id"]) for r in people_rows if r.get("crm_id") is not None})
    cur.execute("SELECT email FROM crm.contacts WHERE email = ANY(%s)", (emails,))
    known = {row[0] for row in cur.fetchall()}
    cur.execute("SELECT id FROM crm.persons WHERE id = ANY(%s) AND NOT exclude_from_crm",
                (ids,))
    live = {row[0] for row in cur.fetchall()}
    for email, name, pid in plan_email_folds(people_rows, known, live):
        log(f"poll: PG INSERT crm.contacts {email} -> person {pid} (Notion address)")
        stats["email_fold"] = stats.get("email_fold", 0) + 1
        if not dry_run:
            cur.execute("""INSERT INTO crm.contacts (email, name, person_id)
                           VALUES (%s, %s, %s) ON CONFLICT (email) DO NOTHING""",
                        (email, name, pid))


# ---------------------------------------------------------------------------
# Dealflow `Status Changed`: the day a row's Status last moved
# ---------------------------------------------------------------------------
# Notion keeps no history its API can reach, so "how long has this deal sat in its
# stage" has no answer unless something writes it down; a row's creation time is a
# different fact, and its last-edit time moves with any edit to any property. The
# poll remembers the Status it last saw on each Dealflow row (in the state file)
# and, when it differs, stamps `Status Changed` with the day of the page's last
# edit. It reads the resulting state rather than intercepting writers, so a card
# dragged on the board, a bot write and an import are all caught. Day precision in
# the CRM's timezone on purpose: an hourly poll can't honestly claim more. A row
# seen for the first time keeps a date it already carries; a blank one with a
# Status gets its creation day, a real arrival date rather than an invented move.
STATUS_PROP, STATUS_CHANGED_PROP = "Status", "Status Changed"
# First-sight fills per run. A large existing list would otherwise cost one write
# per row on the first poll, holding the lock shared with ingest for minutes;
# capped, the backlog drains over a few runs. A row that moved is never capped.
STATUS_FILL_CAP = 100


def _local_day(iso: str | None) -> str | None:
    """A Notion timestamp -> 'YYYY-MM-DD' in the CRM's timezone (an evening move
    belongs to that day, not to the next day's UTC date)."""
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(TZ).date().isoformat()
    except ValueError:
        return None


def stamp_status_changed(state: dict, stats: dict, dry_run: bool) -> None:
    if not DEALFLOW_DB:
        return
    seen = state.setdefault("dealflow_status", {})  # page id -> Status last seen
    present: set[str] = set()
    fills = 0
    for page in query_all(DEALFLOW_DB):
        pr = page["properties"]
        if STATUS_PROP not in pr or (pr.get(STATUS_CHANGED_PROP) or {}).get("type") != "date":
            log(f"poll: Dealflow has no {STATUS_PROP!r} select or no {STATUS_CHANGED_PROP!r} "
                "date property; not stamping (ensure-schema adds the date)")
            return
        pid = page["id"]
        present.add(pid)
        status = select_name(pr.get(STATUS_PROP))
        stamped = (date_start(pr.get(STATUS_CHANGED_PROP)) or "")[:10] or None
        if pid not in seen:
            if stamped or not status:
                seen[pid] = status  # nothing to fill: adopt what the row says
                continue
            if fills >= STATUS_FILL_CAP:
                continue  # left unseen, so a later run fills it
            fills += 1
            day, why = _local_day(page.get("created_time")), "first seen"
        elif seen[pid] == status:
            continue
        else:
            day = _local_day(page.get("last_edited_time"))
            why = f"{seen[pid] or '(none)'} -> {status or '(none)'}"
        if day and day != stamped:
            log(f"poll: Dealflow {title_text(pr.get('Name'))!r}: {why}, "
                f"{STATUS_CHANGED_PROP} {stamped or '(blank)'} -> {day}")
            stats["status_stamp"] = stats.get("status_stamp", 0) + 1
            if not dry_run:
                try:
                    api("PATCH", f"/pages/{pid}",
                        {"properties": {STATUS_CHANGED_PROP: {"date": {"start": day}}}})
                except NotionUnavailable:
                    raise
                except RuntimeError as e:
                    # One row that won't take the write is skipped, not the run;
                    # left unrecorded, so the next poll tries it again.
                    log(f"poll: Dealflow stamp {pid} failed: {str(e)[:200]}")
                    continue
        seen[pid] = status
    for pid in set(seen) - present:
        del seen[pid]  # off the list (deleted, archived, merged away)


def poll(dry_run: bool) -> None:
    state = load_state()
    cursor = state.get("poll_cursor")
    now_iso = datetime.now(timezone.utc).isoformat()
    log(f"poll starting (cursor={cursor or 'NONE - first run, corrections armed from now'})"
        f"{' DRY RUN' if dry_run else ''}")

    people_rows = read_people_index()
    org_rows = read_orgs_index()
    baselines = state.get("field_baselines") or {}
    stats = {"person_register": 0, "org_register": 0, "correction": 0, "fill": 0,
             "restamp": 0, "dup": 0, "stale": 0, "skip": 0, "status_stamp": 0}

    # One CRM ID must live on exactly one page. Two pages sharing an id are a
    # split identity: push stamps freshness on whichever the index yields first,
    # and every other writer picks a twin at random, so a status change can land
    # on the duplicate while the visible row stays put. These maps also arm the
    # registration guards below.
    ids_on_pages = {"person": {}, "org": {}}
    twins = {}  # (kind, crm id) -> every page carrying it, 2+ only
    for kind, rows in (("person", people_rows), ("org", org_rows)):
        for r in rows:
            if r["crm_id"] is None:
                continue
            first = ids_on_pages[kind].setdefault(int(r["crm_id"]), r)
            if first is not r:
                twins[(kind, int(r["crm_id"]))] = (twins.get((kind, int(r["crm_id"])))
                                                   or [first]) + [r]

    with connect() as conn, conn.cursor() as cur:
        # ---- 0. twins PG has already split ----------------------------------
        # A split (one PG record found to be two humans) mints a new person and
        # moves the split-off human's addresses to it, but both pages keep the old
        # id: it still resolves, so the stale-id re-stamp below never looks at
        # them. Re-stamp a twin whose own Email (else all its addresses) lives on
        # one other person no page holds yet — never the last page on the id;
        # anything murkier stays a human page-merge. Push refills a twin's blanks
        # from the fused record, so its Other Emails and LinkedIn are often the
        # other human's: strip those as it moves, or step 2 below copies them
        # onto the new person.
        def restamp_to(r, cid, new_id, why):
            props = {"CRM ID": num(new_id)}
            cur.execute("SELECT lower(email) FROM crm.contacts WHERE person_id = %s "
                        "AND lower(email) = ANY(%s)", (cid, r["other_emails"]))
            theirs = {row[0] for row in cur.fetchall()}
            if theirs:
                r["other_emails"] = [e for e in r["other_emails"] if e not in theirs]
                props["Other Emails"] = rich(", ".join(r["other_emails"]))
            cur.execute("SELECT linkedin_url FROM crm.persons WHERE id = %s", (cid,))
            their_li = canon_linkedin((cur.fetchone() or [None])[0])
            if their_li and canon_linkedin(r["linkedin"]) == their_li:
                r["linkedin"] = None
                props["LinkedIn"] = {"url": None}
            stats["restamp"] += 1
            log(f"poll: re-stamp {why} CRM ID {cid} -> {new_id} "
                f"page={r['page_id']} ('{r['name']}')"
                + (f", dropped {sorted(set(props) - {'CRM ID'})} of {cid}'s"
                   if len(props) > 1 else ""))
            if not dry_run:
                api("PATCH", f"/pages/{r['page_id']}", {"properties": props})
            r["crm_id"] = new_id
            ids_on_pages["person"][new_id] = r

        for (kind, cid), pages in list(twins.items()):
            if kind != "person":
                continue
            for r in pages:
                if len(twins[(kind, cid)]) < 2:
                    break
                emails = ([r["email"]] if r["email"] and not is_excluded(r["email"]) else
                          [e for e in r["other_emails"] if e and not is_excluded(e)])
                if not emails:
                    continue
                cur.execute("SELECT DISTINCT person_id FROM crm.contacts "
                            "WHERE lower(email) = ANY(%s) AND person_id IS NOT NULL", (emails,))
                owners = {row[0] for row in cur.fetchall()}
                if len(owners) != 1:
                    continue
                new_id = owners.pop()
                if new_id == cid or new_id in ids_on_pages["person"]:
                    continue
                restamp_to(r, cid, new_id, "split twin")
                twins[(kind, cid)] = [p for p in twins[(kind, cid)] if p is not r]
                if ids_on_pages["person"].get(cid) is r:
                    ids_on_pages["person"][cid] = twins[(kind, cid)][0]

        # ---- 0b. a lone page stamped with someone it doesn't describe -------
        # After a split, a page can be left carrying the split-off person's id.
        # When the id's person has addresses, none of them on the page, and every
        # address on the page belongs to one other person no page holds, the page
        # is that person's.
        shared = {cid for (kind, cid), pages in twins.items() if kind == "person" and len(pages) > 1}
        stamped = [r for r in people_rows if r["crm_id"] is not None
                   and int(r["crm_id"]) not in shared]
        addrs = sorted({e for r in stamped for e in [r["email"], *r["other_emails"]]
                        if e and not is_excluded(e)})
        cur.execute("SELECT lower(email), person_id FROM crm.contacts "
                    "WHERE lower(email) = ANY(%s) AND person_id IS NOT NULL", (addrs,))
        owner = dict(cur.fetchall())
        cur.execute("SELECT DISTINCT person_id FROM crm.contacts WHERE person_id = ANY(%s)",
                    (sorted({int(r["crm_id"]) for r in stamped}),))
        has_addr = {row[0] for row in cur.fetchall()}
        for r in stamped:
            cid = int(r["crm_id"])
            emails = [e for e in [r["email"], *r["other_emails"]] if e and not is_excluded(e)]
            owners = {owner.get(e) for e in emails}
            if cid not in has_addr or not emails or len(owners) != 1 or None in owners:
                continue
            new_id = owners.pop()
            if new_id == cid or new_id in ids_on_pages["person"]:
                continue
            restamp_to(r, cid, new_id, "mis-stamped page")
            if ids_on_pages["person"].get(cid) is r:
                del ids_on_pages["person"][cid]

        split = [f"{kind} {cid}: " + " + ".join(f"'{p['name']}'" for p in pages)
                 for (kind, cid), pages in twins.items() if len(pages) > 1]
        if split:
            log(f"poll: {len(split)} CRM IDs on multiple pages — page-merges needed: "
                f"{split[:10]}")
            if not dry_run:
                file_error("notion-sync",
                           "CRM IDs shared by multiple Notion pages — run the page-merges "
                           "(scripts/dupes.py merge)",
                           context="; ".join(split[:40]))

        # ---- 1. register rows with no CRM ID (manual or bot-made) -----------
        for r in people_rows:
            if r["crm_id"] is not None:
                continue
            emails = [e for e in [r["email"], *r["other_emails"]] if e]
            if any_excluded(emails):
                stats["skip"] += 1
                log(f"poll: SKIP excluded-address manual row page={r['page_id']}")
                continue
            # An existing PG person by address, else by a LinkedIn exactly one
            # person holds, before minting: a hand-made row for someone PG already
            # knows must register against them, not mint a twin.
            person_id = resolve_live_person(cur, r)
            if person_id is None:
                log(f"poll: PG INSERT crm.persons name='{r['name']}' (unregistered Notion row)")
                if dry_run:
                    continue
                cur.execute(
                    "INSERT INTO crm.persons (name, linkedin_url) VALUES (%s, %s) RETURNING id",
                    (r["name"] or None, r["linkedin"] or None),
                )
                person_id = cur.fetchone()[0]
                for e in emails:
                    cur.execute(
                        """INSERT INTO crm.contacts (email, name, person_id)
                           VALUES (%s, %s, %s) ON CONFLICT (email) DO NOTHING""",
                        (e, r["name"] or None, person_id),
                    )
                    log(f"poll: PG INSERT crm.contacts {e} -> person {person_id}")
            else:
                log(f"poll: unregistered row matched existing person {person_id}")
            twin = ids_on_pages["person"].get(person_id)
            if twin is not None:
                # Same rule as the stale re-stamp below: never mint a second
                # page carrying a live page's CRM ID. Leave this one unstamped
                # and put the page-merge on the queue.
                stats["dup"] += 1
                msg = (f"person CRM ID {person_id} already on page {twin['page_id']} "
                       f"('{twin['name']}') — leaving duplicate page {r['page_id']} "
                       f"('{r['name']}') unstamped; merge the pair")
                log(f"poll: DUP {msg}")
                if not dry_run:
                    conn.commit()
                    file_error("notion-sync", msg, context="poll registration twin guard")
                continue
            stats["person_register"] += 1
            if not dry_run:
                conn.commit()
                api("PATCH", f"/pages/{r['page_id']}",
                    {"properties": {"CRM ID": num(person_id)}})
                r["crm_id"] = person_id
                ids_on_pages["person"][person_id] = r

        for r in org_rows:
            if r["crm_id"] is not None:
                continue
            if not r["domain"]:
                stats["skip"] += 1
                log(f"poll: org '{r['name']}' has no Domain — cannot register, skipping")
                continue
            log(f"poll: PG UPSERT crm.companies domain={r['domain']} name='{r['name']}'")
            stats["org_register"] += 1
            if dry_run:
                continue
            cur.execute(
                """INSERT INTO crm.companies (domain, name) VALUES (%s, %s)
                   ON CONFLICT (domain) DO UPDATE
                   SET name = COALESCE(crm.companies.name, EXCLUDED.name)""",
                (r["domain"], r["name"] or None),
            )
            conn.commit()
            cur.execute("SELECT id FROM crm.companies WHERE domain = %s", (r["domain"],))
            cid = cur.fetchone()[0]
            twin = ids_on_pages["org"].get(cid)
            if twin is not None:
                # A manual page that gains its Domain only after the push already
                # made a page for that org: the domain UPSERT hands back the twin's
                # id. Stamping it would split the identity across two pages —
                # leave it unstamped and put the page-merge on the queue.
                stats["dup"] += 1
                msg = (f"org CRM ID {cid} already on page {twin['page_id']} "
                       f"('{twin['name']}') — leaving duplicate page {r['page_id']} "
                       f"('{r['name']}') unstamped; merge the pair")
                log(f"poll: DUP {msg}")
                file_error("notion-sync", msg, context="poll registration twin guard")
                continue
            api("PATCH", f"/pages/{r['page_id']}", {"properties": {"CRM ID": num(cid)}})
            r["crm_id"] = cid
            ids_on_pages["org"][cid] = r

        # ---- 2. corrections (shared fields edited since the last poll) ------
        # Batch-prefetch PG truth (one round-trip instead of one per row).
        ids = [int(r["crm_id"]) for r in people_rows if r["crm_id"] is not None]
        cur.execute("SELECT id, name, linkedin_url FROM crm.persons WHERE id = ANY(%s)", (ids,))
        pg_people = {i: (n, lu) for i, n, lu in cur.fetchall()}
        doms = [r["domain"] for r in org_rows if r["domain"]]
        cur.execute("SELECT domain, name FROM crm.companies WHERE domain = ANY(%s)", (doms,))
        pg_orgs = dict(cur.fetchall())

        # CRM IDs currently on a Notion page — guards the re-stamp below from
        # minting a second page carrying an id a live page already owns.
        present_ids = set(ids)
        unresolved, dup_merge = [], []
        for r in people_rows:
            if r["crm_id"] is None:
                continue
            row = pg_people.get(int(r["crm_id"]))
            if not row:
                # CRM ID no longer resolves in PG: its person was merged away
                # or re-id'd. push runs before poll and only walks live PG
                # persons, so it never heals these — re-resolve here instead
                # (by email; contacts repoint to the survivor on merge).
                # Re-stamp a clean re-id; but if the live record already owns
                # another page, this one is its duplicate: never mint a second
                # page with the same CRM ID, collapse the pair instead
                # (collapse_pg_merged_pages). Anything unresolved is left for a
                # human. None fatal.
                new_id = resolve_live_person(cur, r)
                if new_id is None:
                    stats["stale"] += 1
                    unresolved.append(int(r["crm_id"]))
                elif new_id in present_ids:
                    stats["dup"] += 1
                    dup_merge.append((r, new_id))
                else:
                    stats["restamp"] += 1
                    log(f"poll: re-stamp stale CRM ID {r['crm_id']} -> {new_id} "
                        f"page={r['page_id']}")
                    present_ids.add(new_id)
                    if not dry_run:
                        api("PATCH", f"/pages/{r['page_id']}",
                            {"properties": {"CRM ID": num(new_id)}})
                        r["crm_id"] = new_id
                continue
            pg_name, pg_linkedin = row
            edited = changed_fields("person", r, baselines.get("person") or {}, cursor)
            # NULL-fills are always safe; overrides only for fields edited in Notion
            if r["name"] and not (pg_name or "").strip():
                log(f"poll: PG fill persons.name={r['name']!r} id={r['crm_id']}")
                stats["fill"] += 1
                if not dry_run:
                    cur.execute("UPDATE crm.persons SET name=%s WHERE id=%s",
                                (r["name"], r["crm_id"]))
            elif ("name" in edited and r["name"] and pg_name
                  and norm_title(r["name"]) != norm_title(pg_name)):
                log(f"poll: PG override persons.name {pg_name!r} -> {r['name']!r} "
                    f"id={r['crm_id']} (page last edited by {editor_label(r['last_editor'])})")
                stats["correction"] += 1
                if not dry_run:
                    cur.execute("UPDATE crm.persons SET name=%s WHERE id=%s",
                                (r["name"], r["crm_id"]))
            li = canon_linkedin(r["linkedin"])
            if li and (not pg_linkedin or
                       ("linkedin" in edited and li != canon_linkedin(pg_linkedin))):
                # canonical on both sides: an https:// spelling of another person's
                # URL slipped the exact-string check and gave two humans one profile
                cur.execute("SELECT 1 FROM crm.persons WHERE id<>%s AND regexp_replace("
                            "lower(rtrim(linkedin_url, '/')), '^(https?://)?(www\\.)?', '') = %s",
                            (r["crm_id"], li))
                if cur.fetchone():
                    log(f"poll: linkedin {li} already owned by another person — "
                        f"skip (id={r['crm_id']}, possible merge candidate)")
                else:
                    log(f"poll: PG set persons.linkedin_url={li} id={r['crm_id']}")
                    stats["fill" if not pg_linkedin else "correction"] += 1
                    if not dry_run:
                        cur.execute("UPDATE crm.persons SET linkedin_url=%s WHERE id=%s",
                                    (li, r["crm_id"]))
            if "email" in edited and r["email"] and not is_excluded(r["email"]):
                cur.execute("SELECT person_id FROM crm.contacts WHERE email=%s", (r["email"],))
                row = cur.fetchone()
                if row is None:
                    log(f"poll: PG INSERT crm.contacts {r['email']} -> person {r['crm_id']} "
                        "(human-added email)")
                    stats["correction"] += 1
                    if not dry_run:
                        cur.execute(
                            """INSERT INTO crm.contacts (email, name, person_id)
                               VALUES (%s, %s, %s) ON CONFLICT (email) DO NOTHING""",
                            (r["email"], r["name"] or None, r["crm_id"]),
                        )
                elif row[0] != r["crm_id"]:
                    log(f"poll: email {r['email']} owned by person {row[0]}, Notion row says "
                        f"{r['crm_id']} — merge candidate, no write")
            if not dry_run:
                conn.commit()

        if unresolved:
            log(f"poll: {len(unresolved)} stale CRM IDs unresolved "
                "(merged-away/deleted, no live match): "
                f"{sorted(unresolved)[:20]}")
        if dup_merge:
            log(f"poll: {len(dup_merge)} stale CRM IDs duplicate a live page: "
                f"{sorted(int(r['crm_id']) for r, _ in dup_merge)[:20]}")
            collapse_pg_merged_pages(dup_merge, ids_on_pages["person"], stats, dry_run)

        for r in org_rows:
            if not r["domain"] or r["domain"] not in pg_orgs:
                continue
            pg_name = pg_orgs[r["domain"]]
            edited = changed_fields("org", r, baselines.get("org") or {}, cursor)
            if r["name"] and not (pg_name or "").strip():
                log(f"poll: PG fill companies.name={r['name']!r} domain={r['domain']}")
                stats["fill"] += 1
                if not dry_run:
                    cur.execute("UPDATE crm.companies SET name=%s WHERE domain=%s",
                                (r["name"], r["domain"]))
                    conn.commit()
            elif ("name" in edited and r["name"] and pg_name
                  and norm_title(r["name"]) != norm_title(pg_name)
                  and norm_title(pg_name) != r["domain"]):
                log(f"poll: PG override companies.name {pg_name!r} -> {r['name']!r} "
                    f"domain={r['domain']} (page last edited by {editor_label(r['last_editor'])})")
                stats["correction"] += 1
                if not dry_run:
                    cur.execute("UPDATE crm.companies SET name=%s WHERE domain=%s",
                                (r["name"], r["domain"]))
                    conn.commit()

        # ---- 2b. Notion addresses PG has never seen. Fill-only: never
        # repoints a contact.
        fold_notion_emails(cur, people_rows, dry_run, stats)
        if not dry_run:
            conn.commit()

    # ---- 3. Dealflow `Status Changed` (Notion-only, no PG) ------------------
    stamp_status_changed(state, stats, dry_run)

    if not dry_run:
        state["poll_cursor"] = now_iso
        record_baselines(state, "person", people_rows)
        record_baselines(state, "org", org_rows)
        save_state(state)
    log(f"poll done: {stats}")

    # Same direction (Notion -> PG), same hourly cadence: notes written by a
    # human or a bot reach the corpus within the hour, and the next embed
    # backfill makes them searchable.
    ingest_notes(dry_run)


# ---------------------------------------------------------------------------


OUTAGE_STAMP = STATE_DIR / "notion-unavailable"
OUTAGE_REPAGE_S = 24 * 3600
UNCONFIRMED_STAMP = OUTAGE_STAMP.with_name("notion-create-unconfirmed")


def run_guarded(fn):
    """Run a scheduled job's body; a Notion outage alerts once, not once per tick.

    The sync runs hourly, so an outage would otherwise alert every hour for as
    long as it lasts. The first tick to hit one still fails (and alerts) as usual
    and leaves a stamp; while the stamp stands, a tick that hits the outage again
    exits 75, which the unit counts as a clean skip (SuccessExitStatus=75, the
    same code `flock -E 75` uses for "the ingest holds the lock"). The first tick
    that gets through clears the stamp; an outage that outlasts a day alerts again.
    """
    try:
        rc = fn()
    except CreateUnconfirmed as e:
        # Every create here carries its CRM ID / CRM Meeting ID, and each run starts
        # by reading the Notion index, so the next tick finds the page if it was
        # made and creates it if it wasn't. One of these is a skipped tick, not an
        # alert; two ticks running is a real problem and fails as usual.
        if UNCONFIRMED_STAMP.exists():
            UNCONFIRMED_STAMP.unlink(missing_ok=True)
            log("a create went unconfirmed on two ticks running")
            raise
        try:
            UNCONFIRMED_STAMP.parent.mkdir(parents=True, exist_ok=True)
            UNCONFIRMED_STAMP.write_text(str(e))
        except OSError:
            raise e from None
        log(f"stopping this tick: {e}. The next tick reads the index and reconciles.")
        sys.exit(75)
    except NotionUnavailable as e:
        try:
            age = time.time() - OUTAGE_STAMP.stat().st_mtime
        except OSError:
            age = None
        if age is not None and age < OUTAGE_REPAGE_S:
            log(f"notion still unavailable ({age / 3600:.1f}h, already alerted): skipping. {e}")
            sys.exit(75)
        try:
            OUTAGE_STAMP.parent.mkdir(parents=True, exist_ok=True)
            OUTAGE_STAMP.write_text(datetime.now(timezone.utc).isoformat())
            quiet = "later ticks skip quietly until it is back"
        except OSError:
            quiet = "no state dir, so every tick will alert"
        log(f"notion unavailable; {quiet}")
        raise
    UNCONFIRMED_STAMP.unlink(missing_ok=True)
    try:
        age = time.time() - OUTAGE_STAMP.stat().st_mtime
        OUTAGE_STAMP.unlink()
        log(f"notion is back ({age / 3600:.1f}h after the outage alert)")
    except OSError:
        pass
    return rc


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("command", choices=["ensure-schema", "push", "poll", "notes", "sync"])
    ap.add_argument("--days", type=int, default=14,
                    help="incremental push window (default 14)")
    ap.add_argument("--limit", type=int, default=None,
                    help="cap writes per category (people / orgs / meetings) this run (verification)")
    ap.add_argument("--backfill", action="store_true",
                    help="full history + CRM ID stamping across all masters")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if args.command == "ensure-schema":
        ensure_schema(args.dry_run)
    elif args.command == "push":
        ensure_schema(args.dry_run)
        push(args.days, args.limit, args.backfill, args.dry_run)
    elif args.command == "poll":
        ensure_schema(args.dry_run)
        poll(args.dry_run)
    elif args.command == "notes":
        ingest_notes(args.dry_run)
    elif args.command == "sync":
        ensure_schema(args.dry_run)
        push(args.days, args.limit, args.backfill, args.dry_run)
        poll(args.dry_run)


if __name__ == "__main__":
    run_guarded(main)
