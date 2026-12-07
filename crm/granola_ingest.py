"""Granola notes ingester.

Pulls meeting notes, AI summaries, and transcripts from the Granola public
API into crm.meeting_notes, joining to crm.meetings via the Google Calendar
event id embedded in each Granola document.

Falls back to the local Granola cache file when no API key is set or
--local-cache is passed.

One Granola account per user: GRANOLA_API_KEY is the primary user's key (the
first user in crm.config.json); other users' keys go in GRANOLA_EXTRA_KEYS as
"<email>:<key>" pairs, comma-separated. API mode runs once per account and
stamps crm.meeting_notes.owner_email, so two people's notes on the same meeting
coexist (one note each, both joined to the one crm.meetings row) instead of
deleting each other via CLEANUP_STALE.

Run it after every user's calendar ingest: a note's meeting_id is resolved once,
at insert, from the gcal event id, and change detection never re-fetches an
unchanged note, so a note ingested before its meeting exists stays unlinked.

API docs: https://docs.granola.ai/introduction
Rate limits: 25 req/5s burst, 5 req/s sustained.

Usage:
    python -m crm.granola_ingest                            # API mode, every account
    python -m crm.granola_ingest --account you@example.com  # just one
    python -m crm.granola_ingest --local-cache              # cache-file mode
    python -m crm.granola_ingest --dry-run                  # preview without writing
"""
from __future__ import annotations

import argparse
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

import requests
from psycopg.types.json import Jsonb

from crm.config import cfg
from crm.db import connect
from crm.exclusions import any_excluded

DEFAULT_CACHE = Path.home() / "Library" / "Application Support" / "Granola" / "cache-v6.json"

# ---------------------------------------------------------------------------
# Granola API client
# ---------------------------------------------------------------------------

API_BASE = "https://public-api.granola.ai/v1"
REQUEST_DELAY = 0.22  # ~4.5 req/s, comfortably under the 5 req/s limit


class GranolaError(Exception): ...


def accounts() -> list[tuple[str, str]]:
    """[(owner_email, api_key)] for every configured Granola account: the primary
    user's GRANOLA_API_KEY plus GRANOLA_EXTRA_KEYS pairs. Empty list = no key at
    all, so the caller falls back to cache mode."""
    out: list[tuple[str, str]] = []
    primary = (os.environ.get("GRANOLA_API_KEY") or "").strip()
    if primary:
        out.append((cfg().primary.email, primary))
    for pair in (os.environ.get("GRANOLA_EXTRA_KEYS") or "").split(","):
        pair = pair.strip()
        if not pair:
            continue
        email, _, key = pair.partition(":")
        if not key.strip():
            raise GranolaError(
                f"GRANOLA_EXTRA_KEYS entry {email!r} is not '<email>:<key>'")
        out.append((email.strip().lower(), key.strip()))
    return out


class GranolaClient:
    def __init__(self, api_key: str | None = None):
        key = api_key or os.environ.get("GRANOLA_API_KEY")
        if not key:
            raise GranolaError("GRANOLA_API_KEY not set")
        self.session = requests.Session()
        self.session.headers["Authorization"] = f"Bearer {key}"
        self._last_req = 0.0

    def _throttle(self):
        gap = REQUEST_DELAY - (time.monotonic() - self._last_req)
        if gap > 0:
            time.sleep(gap)
        self._last_req = time.monotonic()

    def _get(self, path: str, **params) -> Any:
        self._throttle()
        last = ""
        for attempt in range(5):
            try:
                r = self.session.get(f"{API_BASE}{path}", params=params, timeout=30)
                if r.status_code == 429:
                    wait = int(r.headers.get("Retry-After", 5))
                    print(f"  rate-limited, waiting {wait}s ...")
                    time.sleep(wait)
                    continue
                if r.status_code >= 500:  # a blip, not a verdict: this is a GET
                    last = f"{r.status_code} {r.text[:200]}"
                    time.sleep(min(2 ** attempt, 30))
                    continue
                if r.status_code >= 400:
                    raise GranolaError(f"{r.status_code} {r.text[:300]}")
                return r.json()
            except requests.RequestException as e:  # resets, read timeouts, cut-off or non-JSON bodies
                last = repr(e)
                time.sleep(min(2 ** attempt, 30))
        raise GranolaError(f"retries exhausted for {path}: {last}")

    def list_notes(self, created_after: str | None = None) -> Iterable[dict]:
        """Yield all note summaries, handling cursor pagination."""
        params: dict[str, str] = {}
        if created_after:
            params["created_after"] = created_after
        while True:
            page = self._get("/notes", **params)
            yield from page.get("notes", [])
            if not page.get("hasMore"):
                return
            params["cursor"] = page["cursor"]

    def get_note(self, note_id: str, include_transcript: bool = True) -> dict:
        params = {"include": "transcript"} if include_transcript else {}
        return self._get(f"/notes/{note_id}", **params)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _parse_ts(s: Any) -> datetime | None:
    if not s:
        return None
    if isinstance(s, datetime):
        return s
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def _transcript_to_text(transcript: list[dict] | None) -> str | None:
    """Concatenate transcript entries into searchable plain text."""
    if not transcript:
        return None
    parts = []
    for entry in transcript:
        speaker = entry.get("speaker", {})
        label = speaker.get("diarization_label") or speaker.get("source", "")
        text = (entry.get("text") or "").strip()
        if text:
            parts.append(f"{label}: {text}" if label else text)
    return "\n".join(parts) or None


def _resolve_meeting(cur, gcal_event_id: str | None) -> int | None:
    """Look up the crm.meetings row for a Google Calendar event id."""
    if not gcal_event_id:
        return None
    cur.execute(
        "SELECT id FROM crm.meetings WHERE source='gcal' AND source_id=%s",
        (gcal_event_id,),
    )
    row = cur.fetchone()
    return row[0] if row else None


# ---------------------------------------------------------------------------
# API-mode row preparation + upsert
# ---------------------------------------------------------------------------

UPSERT_API_SQL = """\
INSERT INTO crm.meeting_notes (
    id, meeting_id, title, notes_markdown, notes_plain,
    summary, gcal_event_id, has_transcript, people,
    transcript_text, url, created_at, updated_at, synced_at, raw, owner_email
) VALUES (
    %(id)s, %(meeting_id)s, %(title)s, %(notes_markdown)s, %(notes_plain)s,
    %(summary)s, %(gcal_event_id)s, %(has_transcript)s,
    %(people)s, %(transcript_text)s, %(url)s,
    %(created_at)s, %(updated_at)s, now(), %(raw)s, %(owner_email)s
)
ON CONFLICT (id) DO UPDATE SET
    meeting_id       = EXCLUDED.meeting_id,
    title            = EXCLUDED.title,
    notes_markdown   = EXCLUDED.notes_markdown,
    notes_plain      = EXCLUDED.notes_plain,
    summary          = EXCLUDED.summary,
    gcal_event_id    = EXCLUDED.gcal_event_id,
    has_transcript   = EXCLUDED.has_transcript,
    people           = EXCLUDED.people,
    transcript_text  = EXCLUDED.transcript_text,
    url              = EXCLUDED.url,
    updated_at       = EXCLUDED.updated_at,
    synced_at        = now(),
    raw              = EXCLUDED.raw,
    owner_email      = EXCLUDED.owner_email
"""

# Retires a cache-sourced row that the API row supersedes. Scoped to the
# running account: a shared meeting holds one note per person, and an unscoped
# delete would make two accounts fight over it. Scoped to source='granola' too:
# notes from other sources share this table (Notion notes), and no Granola row
# ever supersedes those.
CLEANUP_STALE_SQL = """\
DELETE FROM crm.meeting_notes
 WHERE gcal_event_id = %s AND id != %s AND owner_email = %s
   AND source = 'granola'
"""


_EMAIL_RX = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_PEOPLE_KEYS = ("attendees", "people", "calendar_event", "google_calendar_event")


def _excluded_note(note: dict) -> bool:
    """The privacy filter, applied to notes: a note whose attendees or calendar
    invitees include an address in CRM_EXCLUDED_EMAILS is never stored (and a
    stored copy is deleted). Scans those fields' JSON for addresses, so it holds
    whatever shape the API or the desktop cache uses for people."""
    blob = json.dumps({k: note.get(k) for k in _PEOPLE_KEYS}, default=str)
    return any_excluded(_EMAIL_RX.findall(blob))


def _prepare_api_row(cur, note: dict) -> dict:
    cal = note.get("calendar_event") or {}
    gcal_event_id = cal.get("calendar_event_id")
    transcript = note.get("transcript")

    return {
        "id":              note["id"],
        "meeting_id":      _resolve_meeting(cur, gcal_event_id),
        "title":           note.get("title"),
        "notes_markdown":  note.get("summary_markdown"),
        "notes_plain":     note.get("summary_text"),
        "summary":         note.get("summary_text"),
        "gcal_event_id":   gcal_event_id,
        "has_transcript":  bool(transcript),
        "people":          Jsonb(note.get("attendees") or []),
        "transcript_text": _transcript_to_text(transcript),
        "url":             note.get("web_url"),
        "created_at":      _parse_ts(note.get("created_at")),
        "updated_at":      _parse_ts(note.get("updated_at")),
        "raw":             Jsonb(note),
    }


def ingest_api(*, dry_run: bool = False, owner: str | None = None,
               api_key: str | None = None) -> None:
    """Ingest one Granola account. `owner` is the email stamped on its notes
    (default: the primary user); `api_key` defaults to GRANOLA_API_KEY."""
    owner = (owner or cfg().primary.email).strip().lower()
    client = GranolaClient(api_key)

    # --- 1. Load existing note timestamps for change detection ---
    # Note ids are globally unique and belong to exactly one account, so one
    # unscoped read serves every account's change detection.
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, updated_at FROM crm.meeting_notes")
        existing = {r[0]: r[1] for r in cur.fetchall()}

    # --- 2. List all notes from API ---
    print(f"Listing notes from Granola API ({owner}) ...")
    summaries = list(client.list_notes())
    print(f"  {len(summaries)} notes returned by API")

    # --- 3. Determine which notes are new or updated ---
    to_fetch: list[str] = []
    for s in summaries:
        nid = s["id"]
        api_ts = _parse_ts(s.get("updated_at"))
        db_ts = existing.get(nid)
        if db_ts is None or api_ts != db_ts:
            to_fetch.append(nid)

    print(f"  {len(to_fetch)} new/updated to fetch")
    if not to_fetch:
        print("Granola API ingest: nothing new.")
        return

    # --- 4. Fetch full details + upsert ---
    fetched = linked = with_text = with_transcript = excluded = 0

    with connect() as conn, conn.cursor() as cur:
        for i, nid in enumerate(to_fetch, 1):
            try:
                note = client.get_note(nid)
            except GranolaError as e:
                print(f"  WARN: skipping {nid}: {e}")
                continue

            if _excluded_note(note):
                excluded += 1
                if not dry_run:
                    cur.execute("DELETE FROM crm.meeting_notes WHERE id = %s", (nid,))
                continue
            row = _prepare_api_row(cur, note)
            row["owner_email"] = owner
            fetched += 1
            if row["meeting_id"]:
                linked += 1
            if row["notes_plain"] or row["notes_markdown"]:
                with_text += 1
            if row["transcript_text"]:
                with_transcript += 1

            if not dry_run:
                # Retire the stale cache-sourced record for this calendar event:
                # this account's only (another user's note on it stays).
                if row["gcal_event_id"]:
                    cur.execute(CLEANUP_STALE_SQL,
                                (row["gcal_event_id"], row["id"], owner))
                cur.execute(UPSERT_API_SQL, row)

            if i % 50 == 0:
                print(f"  fetched {i}/{len(to_fetch)} ...")

        if not dry_run:
            conn.commit()

    print(f"Granola API ingest done ({owner}).")
    print(f"  notes fetched:       {fetched}")
    print(f"  linked to a meeting: {linked}")
    print(f"  with summary text:   {with_text}")
    print(f"  with transcript:     {with_transcript}")
    print(f"  excluded (privacy):  {excluded}")


# ---------------------------------------------------------------------------
# Local-cache mode (fallback when there is no API key)
# ---------------------------------------------------------------------------

# owner_email is INSERT-only here, so a cache run never re-attributes a note an
# API run already stamped.
UPSERT_CACHE_SQL = """\
INSERT INTO crm.meeting_notes (
    id, meeting_id, title, notes_markdown, notes_plain,
    summary, overview, gcal_event_id, has_transcript, people, chapters,
    visibility, url, created_at, updated_at, synced_at, raw, owner_email
) VALUES (
    %(id)s, %(meeting_id)s, %(title)s, %(notes_markdown)s, %(notes_plain)s,
    %(summary)s, %(overview)s, %(gcal_event_id)s, %(has_transcript)s,
    %(people)s, %(chapters)s, %(visibility)s, %(url)s,
    %(created_at)s, %(updated_at)s, now(), %(raw)s, %(owner_email)s
)
ON CONFLICT (id) DO UPDATE SET
    meeting_id     = EXCLUDED.meeting_id,
    title          = EXCLUDED.title,
    notes_markdown = EXCLUDED.notes_markdown,
    notes_plain    = EXCLUDED.notes_plain,
    summary        = COALESCE(EXCLUDED.summary, crm.meeting_notes.summary),
    overview       = COALESCE(EXCLUDED.overview, crm.meeting_notes.overview),
    gcal_event_id  = EXCLUDED.gcal_event_id,
    has_transcript = EXCLUDED.has_transcript,
    people         = EXCLUDED.people,
    chapters       = EXCLUDED.chapters,
    visibility     = EXCLUDED.visibility,
    url            = EXCLUDED.url,
    updated_at     = EXCLUDED.updated_at,
    synced_at      = now(),
    raw            = EXCLUDED.raw
"""


def _iter_cache_documents(cache_path: Path) -> Iterable[dict]:
    with cache_path.open() as f:
        data = json.load(f)
    docs = data.get("cache", {}).get("state", {}).get("documents", {})
    items = docs.values() if isinstance(docs, dict) else (docs if isinstance(docs, list) else [])
    for doc in items:
        if isinstance(doc, dict):
            yield doc


def _prepare_cache_row(cur, doc: dict) -> dict | None:
    doc_id = doc.get("id")
    if not doc_id:
        return None
    if doc.get("deleted_at") or doc.get("was_trashed"):
        return None

    gce = doc.get("google_calendar_event")
    gcal_id = gce.get("id") if isinstance(gce, dict) else None

    return {
        "id":             doc_id,
        "meeting_id":     _resolve_meeting(cur, gcal_id),
        "title":          doc.get("title"),
        "notes_markdown": doc.get("notes_markdown"),
        "notes_plain":    doc.get("notes_plain"),
        "summary":        doc.get("summary"),
        "overview":       doc.get("overview"),
        "gcal_event_id":  gcal_id,
        "has_transcript": bool(doc.get("transcribe") or doc.get("external_transcription_id")),
        "people":         Jsonb(doc.get("people") or []),
        "chapters":       Jsonb(doc.get("chapters") or []),
        "visibility":     doc.get("visibility"),
        "url":            f"https://notes.granola.ai/d/{doc_id}",
        "created_at":     _parse_ts(doc.get("created_at")),
        "updated_at":     _parse_ts(doc.get("updated_at")),
        "raw":            Jsonb(doc),
    }


def ingest_cache(cache_path: Path, *, owner: str | None = None,
                 dry_run: bool = False) -> None:
    """Ingest a Granola desktop cache file. `owner` is whose cache it is (the
    email stamped on its notes; default: the primary user)."""
    owner = (owner or cfg().primary.email).strip().lower()
    if not cache_path.exists():
        raise SystemExit(f"Granola cache file not found: {cache_path}")

    total = with_meeting = with_notes = skipped = 0
    with connect() as conn, conn.cursor() as cur:
        for doc in _iter_cache_documents(cache_path):
            total += 1
            if _excluded_note(doc):
                skipped += 1
                if not dry_run and doc.get("id"):
                    cur.execute("DELETE FROM crm.meeting_notes WHERE id = %s", (doc["id"],))
                continue
            row = _prepare_cache_row(cur, doc)
            if row is None:
                skipped += 1
                continue
            row["owner_email"] = owner
            if row["meeting_id"] is not None:
                with_meeting += 1
            if row["notes_plain"] or row["notes_markdown"]:
                with_notes += 1
            if not dry_run:
                cur.execute(UPSERT_CACHE_SQL, row)
        if not dry_run:
            conn.commit()

    print(f"Granola cache ingest done ({owner}).")
    print(f"  documents scanned: {total}")
    print(f"  skipped (deleted/trashed/excluded/no id): {skipped}")
    print(f"  linked to a meeting: {with_meeting}")
    print(f"  with notes content: {with_notes}")


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main() -> None:
    p = argparse.ArgumentParser(description="Ingest Granola notes into CRM")
    p.add_argument("--local-cache", action="store_true",
                    help="Read local cache file instead of using the API")
    p.add_argument("--cache-file", default=str(DEFAULT_CACHE),
                    help="Path to Granola cache JSON (local-cache mode only)")
    p.add_argument("--dry-run", action="store_true",
                    help="Preview without writing to the database")
    p.add_argument("--account", default=None,
                    help="Ingest only this account's notes (default: all "
                         "configured, GRANOLA_API_KEY + GRANOLA_EXTRA_KEYS). In "
                         "cache mode: whose cache it is (default: the primary user)")
    args = p.parse_args()

    configured = accounts()
    if args.local_cache or not configured:
        if not configured:
            print("no Granola API key configured — falling back to local cache mode")
        ingest_cache(Path(args.cache_file), owner=args.account, dry_run=args.dry_run)
        return

    if args.account:
        want = args.account.strip().lower()
        configured = [(e, k) for e, k in configured if e == want]
        if not configured:
            raise SystemExit(
                f"no Granola key configured for {want} — add "
                f"'{want}:<key>' to GRANOLA_EXTRA_KEYS in .env")

    # One account's failure must not cost the others their sync; the run still
    # exits non-zero.
    failed = []
    for email, key in configured:
        try:
            ingest_api(dry_run=args.dry_run, owner=email, api_key=key)
        except (GranolaError, SystemExit) as e:
            print(f"Granola ingest FAILED for {email}: {e}")
            failed.append(email)
    if failed:
        raise SystemExit(f"granola ingest failed for: {', '.join(failed)}")


if __name__ == "__main__":
    main()
