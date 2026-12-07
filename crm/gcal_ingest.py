"""Google Calendar ingester: every user with "google": true in crm.config.json.

Strategy:
  * First run (backfill): iterate events from BACKFILL_START forward, with
    `singleEvents=True` so recurring events are expanded. Store sync token
    returned on the final page into `crm.sync_state`.
  * Subsequent runs (incremental): use the stored sync token via
    `syncToken=...`. Google returns only changes since the last run.
    If Google invalidates the token (410), we fall back to a full backfill.

Data model mapping:
  * Every event -> one row in `meetings`, stamped with the owner_email of the
    account that stored it first.
  * Each attendee with a valid email -> upsert into `contacts` and a row
    in `attendees`.
  * Attendee email domain -> upsert into `companies` (metadata enriched later).

Only events on each user's primary calendar are ingested by default.
Subscribed calendars (holidays, shared team cals) are skipped unless
--calendar is passed explicitly.

Usage:
    python -m crm.gcal_ingest                            # every Google user
    python -m crm.gcal_ingest --account you@example.com  # just one
"""
from __future__ import annotations

import argparse
import json
import re
import traceback
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

import httplib2
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from psycopg.types.json import Jsonb

from crm.config import cfg
from crm.db import connect
from crm.exclusions import any_excluded
from crm.google_auth import ConsentRequired, get_credentials, google_accounts
from crm.identity import is_color_authority, is_team

# Domains we do NOT treat as real companies (free mail, calendaring, etc.)
PERSONAL_EMAIL_DOMAINS = {
    "gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "icloud.com",
    "me.com", "mac.com", "aol.com", "proton.me", "protonmail.com", "pm.me",
    "fastmail.com", "hey.com", "duck.com",
}
# Resource/service accounts we don't want to count as contacts.
NON_PERSON_PATTERNS = [
    re.compile(r".+@resource\."),              # gcal resources
    re.compile(r".+@group\.calendar\.google\.com$"),
    re.compile(r"^calendar-notification@"),
    re.compile(r"^noreply@"),
    re.compile(r"^no-reply@"),
]


# ---------------------------------------------------------------------------
# Google Calendar paging
# ---------------------------------------------------------------------------
def iter_events(
    service: Any,
    calendar_id: str,
    *,
    time_min: str | None = None,
    time_max: str | None = None,
    updated_min: str | None = None,
    sync_token: str | None = None,
    ordered: bool = True,
) -> Iterable[tuple[dict, str | None]]:
    """Yield (event, next_sync_token_or_None). Token only set on final page.

    IMPORTANT: Google only returns a syncToken when orderBy is NOT set.
    Pass ordered=False for initial backfills that want to capture a token
    so subsequent syncs can be incremental. Pass ordered=True for ad-hoc
    queries where progress order matters more than the token.
    """
    page_token: str | None = None
    while True:
        params: dict[str, Any] = {
            "calendarId": calendar_id,
            "maxResults": 2500,
            "singleEvents": True,
            "showDeleted": True,
        }
        if sync_token:
            params["syncToken"] = sync_token
        else:
            if time_min:
                params["timeMin"] = time_min
            if time_max:
                params["timeMax"] = time_max
            if updated_min:
                params["updatedMin"] = updated_min
            if ordered:
                params["orderBy"] = "startTime"
        if page_token:
            params["pageToken"] = page_token

        resp = service.events().list(**params).execute(num_retries=3)
        for ev in resp.get("items", []):
            yield ev, None
        page_token = resp.get("nextPageToken")
        if page_token:
            continue
        yield from ((None, resp.get("nextSyncToken")),) if resp.get("nextSyncToken") else ()
        return


# ---------------------------------------------------------------------------
# email / attendee helpers
# ---------------------------------------------------------------------------
def norm_email(email: str | None) -> str | None:
    if not email:
        return None
    email = email.strip().lower()
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        return None
    for pat in NON_PERSON_PATTERNS:
        if pat.match(email):
            return None
    return email


def domain_of(email: str) -> str | None:
    domain = email.rsplit("@", 1)[-1]
    if domain in PERSONAL_EMAIL_DOMAINS:
        return None
    return domain


def parse_ts(ev_time: dict | None) -> datetime | None:
    """Calendar times are either {dateTime: ISO} or {date: YYYY-MM-DD}."""
    if not ev_time:
        return None
    if "dateTime" in ev_time:
        return datetime.fromisoformat(ev_time["dateTime"].replace("Z", "+00:00"))
    if "date" in ev_time:
        # All-day event: midnight UTC
        return datetime.fromisoformat(ev_time["date"]).replace(tzinfo=timezone.utc)
    return None


def extract_meeting_url(ev: dict) -> str | None:
    cd = ev.get("conferenceData", {})
    for ep in cd.get("entryPoints", []) or []:
        if ep.get("entryPointType") == "video":
            return ep.get("uri")
    # Fallback: hangout link field
    return ev.get("hangoutLink")


# ---------------------------------------------------------------------------
# upserts
# ---------------------------------------------------------------------------
UPSERT_COMPANY_SQL = """
INSERT INTO crm.companies (domain, name)
VALUES (%s, %s)
ON CONFLICT (domain) DO NOTHING
"""

UPSERT_CONTACT_SQL = """
INSERT INTO crm.contacts (
    email, name, company_domain, company_name, first_seen_at, last_seen_at
)
VALUES (%s, %s, %s, %s, %s, %s)
ON CONFLICT (email) DO UPDATE SET
    name           = COALESCE(crm.contacts.name, EXCLUDED.name),
    company_domain = COALESCE(crm.contacts.company_domain, EXCLUDED.company_domain),
    company_name   = COALESCE(crm.contacts.company_name, EXCLUDED.company_name),
    first_seen_at  = LEAST(crm.contacts.first_seen_at, EXCLUDED.first_seen_at),
    last_seen_at   = GREATEST(crm.contacts.last_seen_at, EXCLUDED.last_seen_at)
"""

# owner_email is INSERT-only (not in DO UPDATE): a shared event that two
# users' ingests both see stays one row, attributed to whichever account
# stored it first. UNIQUE(source, source_id) is deliberately kept
# owner-less so shared gcal events never double-count in meeting stats.
# colorId (-> category) is per-viewer, so only the color authority's sync may
# set it: the trailing %s says "this sync is the authority"; any other sync
# arrives with colorId stripped and keeps the stored one (crm/identity.py).
UPSERT_MEETING_SQL = """
INSERT INTO crm.meetings (
    source, source_id, calendar_id, title, description, location,
    start_ts, end_ts, organizer_email, status, is_recurring, meeting_url,
    visibility, raw, owner_email
) VALUES (
    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
)
ON CONFLICT (source, source_id) DO UPDATE SET
    calendar_id     = EXCLUDED.calendar_id,
    title           = EXCLUDED.title,
    description     = EXCLUDED.description,
    location        = EXCLUDED.location,
    start_ts        = EXCLUDED.start_ts,
    end_ts          = EXCLUDED.end_ts,
    organizer_email = EXCLUDED.organizer_email,
    status          = EXCLUDED.status,
    is_recurring    = EXCLUDED.is_recurring,
    meeting_url     = EXCLUDED.meeting_url,
    visibility      = EXCLUDED.visibility,
    raw             = CASE WHEN %s THEN EXCLUDED.raw
                           ELSE EXCLUDED.raw || jsonb_strip_nulls(
                               jsonb_build_object('colorId', crm.meetings.raw->'colorId'))
                      END
RETURNING id
"""

UPSERT_ATTENDEE_SQL = """
INSERT INTO crm.attendees (
    meeting_id, contact_email, response_status, is_organizer, is_self
) VALUES (%s, %s, %s, %s, %s)
ON CONFLICT (meeting_id, contact_email) DO UPDATE SET
    response_status = EXCLUDED.response_status,
    is_organizer    = EXCLUDED.is_organizer,
    is_self         = EXCLUDED.is_self
"""


def event_participant_emails(ev: dict) -> set[str]:
    """All raw participant addresses on a gcal event (attendees + organizer),
    lowercased. Used for the hard exclusion check — deliberately NOT run
    through norm_email(), so role-account patterns can't mask an excluded
    address."""
    emails: set[str] = set()
    for att in ev.get("attendees", []) or []:
        e = (att.get("email") or "").strip().lower()
        if e:
            emails.add(e)
    org = ((ev.get("organizer") or {}).get("email") or "").strip().lower()
    if org:
        emails.add(org)
    return emails


def process_event(cur, ev: dict, calendar_id: str, owner_email: str) -> tuple[int, int]:
    """Returns (meetings_written, attendees_written); (-1, 0) = excluded/skipped.

    owner_email: the Google account being synced (its detected primary calendar
    address). Stamped on new meeting rows, and always flagged is_self, because
    Google's attendee.self field is unreliable.
    """
    # Cancelled events from incremental sync lack most fields; honor the status
    # but still upsert so we reflect the cancellation.
    start_ts = parse_ts(ev.get("start"))
    end_ts = parse_ts(ev.get("end"))
    organizer_email = norm_email((ev.get("organizer") or {}).get("email"))
    title = ev.get("summary")
    status = ev.get("status")

    # Hard exclusion (privacy filter): any event with an excluded address as
    # a participant is skipped entirely — never stored. The DELETE makes the
    # filter self-healing: if a previously-stored recurring event gains an
    # excluded participant, the next update Google pushes removes the stored
    # copy (attendees cascade; meeting_notes.meeting_id FK is SET NULL).
    participants = event_participant_emails(ev)
    if any_excluded(participants):
        cur.execute(
            "DELETE FROM crm.meetings WHERE source = 'gcal' AND source_id = %s",
            (ev["id"],),
        )
        return -1, 0

    color_authority = is_color_authority(owner_email)
    params = [
        "gcal",
        ev["id"],
        calendar_id,
        title,
        ev.get("description"),
        ev.get("location"),
        start_ts,
        end_ts,
        organizer_email,
        status,
        bool(ev.get("recurringEventId")),
        extract_meeting_url(ev),
        ev.get("visibility"),
        Jsonb(ev if color_authority else {k: v for k, v in ev.items() if k != "colorId"}),
        owner_email,
    ]
    cur.execute(UPSERT_MEETING_SQL, params + [color_authority])
    meeting_id = cur.fetchone()[0]

    if status == "cancelled":
        return 1, 0

    attendees_written = 0
    seen_at = start_ts or datetime.now(timezone.utc)
    seen_emails: set[str] = set()

    def _is_self(email: str, google_self: bool) -> bool:
        # Anyone on the team is "us", not just the account doing this sync: otherwise
        # two users' syncs fight over a shared event's flags every cycle and a 1:1
        # between them never reads as internal (crm/identity.py).
        if is_team(email) or email == owner_email:
            return True
        return google_self

    def _upsert_contact(email: str, name: str | None) -> None:
        if email in seen_emails:
            return
        seen_emails.add(email)
        if _is_self(email, False):
            return  # never store one of us as a CRM contact, any of us
        domain = domain_of(email)
        if domain:
            cur.execute(UPSERT_COMPANY_SQL, (domain, domain))
        cur.execute(
            UPSERT_CONTACT_SQL,
            (email, name, domain, domain, seen_at, seen_at),
        )

    for att in ev.get("attendees", []) or []:
        email = norm_email(att.get("email"))
        if not email:
            continue
        name = att.get("displayName")
        is_self = _is_self(email, bool(att.get("self")))
        _upsert_contact(email, name)
        cur.execute(
            UPSERT_ATTENDEE_SQL,
            (
                meeting_id,
                email,
                att.get("responseStatus"),
                bool(att.get("organizer")),
                is_self,
            ),
        )
        attendees_written += 1

    # ALWAYS ensure the organizer is recorded, even if attendees were listed.
    # Google often omits the organizer from the attendees array in events
    # that originated on someone else's calendar.
    if organizer_email and organizer_email not in {a[0] for a in [(e,) for e in seen_emails]}:
        if organizer_email not in seen_emails:
            name = (ev.get("organizer") or {}).get("displayName")
            is_self = _is_self(organizer_email, bool((ev.get("organizer") or {}).get("self")))
            _upsert_contact(organizer_email, name)
            cur.execute(
                UPSERT_ATTENDEE_SQL,
                (meeting_id, organizer_email, "accepted", True, is_self),
            )
            attendees_written += 1

    return 1, attendees_written


# ---------------------------------------------------------------------------
# sync_state helpers
# ---------------------------------------------------------------------------
def load_sync_token(cur, source_key: str, owner_email: str) -> str | None:
    cur.execute(
        "SELECT cursor FROM crm.sync_state "
        "WHERE source = %s AND owner_email = %s",
        (source_key, owner_email),
    )
    row = cur.fetchone()
    return row[0] if row else None


def save_sync_token(cur, source_key: str, token: str | None,
                    owner_email: str) -> None:
    cur.execute(
        """
        INSERT INTO crm.sync_state (source, owner_email, last_synced_at, cursor)
        VALUES (%s, %s, now(), %s)
        ON CONFLICT (owner_email, source) DO UPDATE
        SET last_synced_at = EXCLUDED.last_synced_at,
            cursor         = EXCLUDED.cursor
        """,
        (source_key, owner_email, token),
    )


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def sync(
    calendar_id: str = "primary",
    backfill_years: int = 2,
    forward_days: int = 60,
    force_full: bool = False,
    account: str | None = None,
) -> None:
    """Sync one user's calendar (default: the primary user)."""
    account = (account or cfg().primary.email).strip().lower()
    # Batch job: never open a browser (crm/google_auth.py).
    creds = get_credentials(account, interactive=False)
    # 60-second socket timeout so a dropped connection fails loudly instead of
    # hanging forever in CLOSE_WAIT.
    http = AuthorizedHttp(creds, http=httplib2.Http(timeout=60))
    service = build("calendar", "v3", http=http, cache_discovery=False)

    # Resolve the account's own address (its primary calendar's id) so we can
    # correctly flag is_self. This is also the owner_email stamped on rows +
    # sync_state: always the DETECTED address, checked against the user asked
    # for, so a token minted for the wrong account can't cross wires.
    cal_info = service.calendarList().get(calendarId="primary").execute(num_retries=3)
    self_email = cal_info["id"].lower()
    print(f"Detected owner email: {self_email}")
    if account != self_email:
        raise SystemExit(
            f"token for {account} belongs to {self_email}; re-run "
            f"`python -m crm.google_auth --account {account}` as the right account."
        )

    source_key = f"gcal:{calendar_id}"
    meetings_written = 0
    attendees_written = 0
    excluded_skipped = 0

    with connect() as conn, conn.cursor() as cur:
        sync_token = None if force_full else load_sync_token(cur, source_key, self_email)
        time_min = None
        time_max = None
        ordered = True
        if not sync_token:
            now = datetime.now(timezone.utc)
            time_min = (now - timedelta(days=365 * backfill_years)).isoformat()
            time_max = (now + timedelta(days=forward_days)).isoformat()
            print(f"Full backfill {time_min} -> {time_max} for {calendar_id}")
        else:
            print(f"Incremental sync for {calendar_id}")
            ordered = False  # syncToken queries don't allow orderBy

        next_token: str | None = None
        try:
            for ev, tok in iter_events(
                service,
                calendar_id,
                time_min=time_min,
                time_max=time_max,
                sync_token=sync_token,
                ordered=ordered,
            ):
                if ev is not None:
                    m, a = process_event(cur, ev, calendar_id, self_email)
                    if m < 0:
                        excluded_skipped += 1
                    else:
                        meetings_written += m
                        attendees_written += a
                    if meetings_written and meetings_written % 100 == 0:
                        print(
                            f"  ... {meetings_written} meetings, "
                            f"{attendees_written} attendees so far",
                            flush=True,
                        )
                        conn.commit()  # checkpoint so we don't lose work on crash
                if tok:
                    next_token = tok
        except HttpError as e:
            if e.resp.status == 410 and sync_token:
                print("Sync token invalidated by Google; will full-backfill on next run.")
                save_sync_token(cur, source_key, None, self_email)
                conn.commit()
                return
            raise

        # If we didn't capture a sync token from the backfill (Google omits
        # it when orderBy=startTime is used — which we rely on for progress),
        # do a tiny follow-up query to establish one. This query is cheap:
        # updatedMin=<a few seconds ago> returns ~0 events but yields a
        # fresh sync token that makes future runs incremental.
        if not next_token and not sync_token:
            bootstrap_updated_min = (
                datetime.now(timezone.utc) - timedelta(seconds=30)
            ).isoformat()
            print(f"Bootstrapping sync token (updatedMin={bootstrap_updated_min}) ...")
            try:
                for ev, tok in iter_events(
                    service,
                    calendar_id,
                    updated_min=bootstrap_updated_min,
                    ordered=False,
                ):
                    if ev is not None:
                        process_event(cur, ev, calendar_id, self_email)
                    if tok:
                        next_token = tok
            except HttpError as e:
                print(f"Bootstrap failed ({e}); will retry next run.")

        if next_token:
            save_sync_token(cur, source_key, next_token, self_email)
            print(f"Saved sync token (len={len(next_token)}) for {source_key}")
        conn.commit()

    print(
        f"Done ({self_email}). meetings upserted: {meetings_written}, "
        f"attendee rows: {attendees_written}, "
        f"excluded (privacy filter): {excluded_skipped}"
    )


def main() -> None:
    p = argparse.ArgumentParser(description="Ingest Google Calendar events.")
    p.add_argument("--calendar", default="primary",
                   help='Calendar id (default "primary").')
    p.add_argument("--years", type=int, default=2,
                   help="Backfill this many years on first run (default 2).")
    p.add_argument("--forward-days", type=int, default=60,
                   help="Cap future events at now + N days (default 60). "
                        "Without this, recurring rules expand for years.")
    p.add_argument("--force-full", action="store_true",
                   help="Ignore stored sync token and do a full backfill.")
    p.add_argument("--account", default=None,
                   help='Sync only this user (default: every user with "google": '
                        "true in crm.config.json). Each user's token is "
                        "secrets/google_token_<email>.json (crm/google_auth.py).")
    args = p.parse_args()
    # One user's failure (a revoked token, an API error) must not cost the others
    # their sync; the run still exits non-zero.
    failed = []
    for account in google_accounts(args.account):
        try:
            sync(args.calendar, args.years, args.forward_days, args.force_full,
                 account=account)
        except (Exception, SystemExit) as e:  # noqa: BLE001
            if not isinstance(e, (ConsentRequired, SystemExit)):
                traceback.print_exc()
            print(f"gcal ingest FAILED for {account}: {e}", flush=True)
            failed.append(account)
    if failed:
        raise SystemExit(f"gcal ingest failed for: {', '.join(failed)}")


if __name__ == "__main__":
    main()
