"""Gmail metadata ingester: every user with "google": true in crm.config.json.

Strategy:
  * First run (backfill): list messages from the last N days via
    `messages.list(q="after:...")`, then fetch metadata headers for each.
    Save the highest `historyId` seen into `crm.sync_state`.
  * Subsequent runs (incremental): use `history.list(startHistoryId=...)`
    to pick up only new messages since the last run.

Only emails involving at least one known CRM contact (by email address)
are stored. This filters out spam, newsletters, and cold inbound. Run it after
the calendar ingest: calendar attendees are where most contacts come from.

Usage:
    python -m crm.gmail_ingest                            # every Google user
    python -m crm.gmail_ingest --account you@example.com  # just one
"""
from __future__ import annotations

import argparse
import email.utils
import re
import traceback
from datetime import datetime, timedelta, timezone
from typing import Any

import httplib2
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from crm.config import cfg
from crm.db import connect
from crm.exclusions import any_excluded
from crm.google_auth import ConsentRequired, get_credentials, google_accounts
from crm.identity import is_team
from crm.name_backfill import clean_name

# Gap-fill a contact's and its person's name from a header display name, only
# while they are still empty or an address. Never overwrites a real name.
FILL_NAME_SQL = """
WITH c AS (
    UPDATE crm.contacts SET name = %(name)s, updated_at = now()
    WHERE email = %(email)s AND (name IS NULL OR name = '' OR name LIKE '%%@%%')
    RETURNING person_id
)
UPDATE crm.persons p SET name = %(name)s, updated_at = now()
FROM crm.contacts ct
WHERE ct.email = %(email)s AND p.id = ct.person_id
  AND (p.name IS NULL OR p.name = '' OR p.name LIKE '%%@%%')
"""

# Patterns we never count as real people (same as gcal_ingest).
NON_PERSON_PATTERNS = [
    re.compile(r".+@resource\."),
    re.compile(r".+@group\.calendar\.google\.com$"),
    re.compile(r"^calendar-notification@"),
    re.compile(r"^noreply@"),
    re.compile(r"^no-reply@"),
    re.compile(r"^mailer-daemon@"),
    re.compile(r"^notifications?@"),
    re.compile(r"^donotreply@"),
    re.compile(r"^do-not-reply@"),
]

CHECKPOINT_EVERY = 100

# ---------------------------------------------------------------------------
# SQL
# ---------------------------------------------------------------------------
# gmail_id is mailbox-scoped, so rows from different owner accounts never
# collide. Caveat: a thread two users are both on gets stored once per owner
# (different gmail_ids) — email_count over-counts shared threads slightly.
# Dedupe by RFC Message-ID is a possible follow-up if that ever bites.
UPSERT_EMAIL_SQL = """
INSERT INTO crm.emails (
    gmail_id, thread_id, subject, from_email,
    to_emails, cc_emails, sent_at, direction, labels, owner_email
) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (gmail_id) DO UPDATE SET
    subject    = EXCLUDED.subject,
    labels     = EXCLUDED.labels
RETURNING id
"""

UPSERT_PARTICIPANT_SQL = """
INSERT INTO crm.email_participants (email_id, person_id, email_address, role)
VALUES (%s, %s, %s, %s)
ON CONFLICT (email_id, email_address, role) DO UPDATE SET
    person_id = EXCLUDED.person_id
"""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def norm_email(raw: str | None) -> str | None:
    """Normalise an email address; return None for non-person addresses."""
    if not raw:
        return None
    # Handle "Display Name <addr>" format
    _, addr = email.utils.parseaddr(raw)
    if not addr:
        return None
    addr = addr.strip().lower()
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", addr):
        return None
    for pat in NON_PERSON_PATTERNS:
        if pat.match(addr):
            return None
    return addr


def parse_addresses(header_value: str | None) -> list[str]:
    """Extract normalised email addresses from a To/Cc header."""
    if not header_value:
        return []
    addrs = []
    for _name, addr in email.utils.getaddresses([header_value]):
        normed = norm_email(addr)
        if normed:
            addrs.append(normed)
    return addrs


def parse_date(header_value: str | None) -> datetime | None:
    if not header_value:
        return None
    # Primary: RFC 2822 (standard email Date: header)
    try:
        parsed = email.utils.parsedate_to_datetime(header_value)
    except (ValueError, TypeError):
        # Fallback: some clients send ISO 8601 (YYYY-MM-DDTHH:MM:SS.000Z).
        # Accept that, and if still unparseable, skip rather than crash the run.
        try:
            iso = header_value.strip().replace("Z", "+00:00")
            parsed = datetime.fromisoformat(iso)
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def header_value(headers: list[dict], name: str) -> str | None:
    """Get a header value by name (case-insensitive)."""
    name_lower = name.lower()
    for h in headers:
        if h["name"].lower() == name_lower:
            return h["value"]
    return None


def load_known_contacts(cur) -> dict[str, int | None]:
    """Return {email: person_id} for all contacts in the CRM."""
    cur.execute("SELECT email, person_id FROM crm.contacts")
    return {row[0]: row[1] for row in cur.fetchall()}


def load_history_id(cur, owner_email: str) -> str | None:
    cur.execute(
        "SELECT cursor FROM crm.sync_state "
        "WHERE source = %s AND owner_email = %s",
        ("gmail", owner_email),
    )
    row = cur.fetchone()
    return row[0] if row else None


def save_history_id(cur, history_id: str, owner_email: str) -> None:
    cur.execute(
        """
        INSERT INTO crm.sync_state (source, owner_email, last_synced_at, cursor)
        VALUES ('gmail', %s, now(), %s)
        ON CONFLICT (owner_email, source) DO UPDATE
        SET last_synced_at = EXCLUDED.last_synced_at,
            cursor         = EXCLUDED.cursor
        """,
        (owner_email, history_id),
    )


# ---------------------------------------------------------------------------
# Gmail API pagination
# ---------------------------------------------------------------------------
def iter_message_ids(
    service: Any,
    *,
    query: str | None = None,
    max_results: int | None = None,
) -> list[dict]:
    """Yield {id, threadId} dicts from messages.list."""
    page_token: str | None = None
    fetched = 0
    while True:
        params: dict[str, Any] = {"userId": "me", "maxResults": 500}
        if query:
            params["q"] = query
        if page_token:
            params["pageToken"] = page_token
        resp = service.users().messages().list(**params).execute(num_retries=3)
        for msg in resp.get("messages", []):
            yield msg
            fetched += 1
            if max_results and fetched >= max_results:
                return
        page_token = resp.get("nextPageToken")
        if not page_token:
            return


def fetch_metadata(service: Any, msg_id: str) -> dict | None:
    """Fetch a single message with metadata-only format."""
    try:
        return (
            service.users()
            .messages()
            .get(
                userId="me",
                id=msg_id,
                format="metadata",
                metadataHeaders=["From", "To", "Cc", "Subject", "Date"],
            )
            .execute(num_retries=3)
        )
    except HttpError as e:
        if e.resp.status == 404:
            return None  # message deleted between list and get
        raise


def iter_history_message_ids(
    service: Any, start_history_id: str
) -> list[str] | None:
    """Return message IDs added since start_history_id.

    None means the cursor expired (404) and the caller must backfill; an
    empty list is a quiet window and must NOT trigger a backfill (a 365-day
    backfill can outlast a scheduled run's step timeout).
    """
    ids: list[str] = []
    page_token: str | None = None
    while True:
        params: dict[str, Any] = {
            "userId": "me",
            "startHistoryId": start_history_id,
            "historyTypes": ["messageAdded"],
            "maxResults": 500,
        }
        if page_token:
            params["pageToken"] = page_token
        try:
            resp = service.users().history().list(**params).execute(num_retries=3)
        except HttpError as e:
            if e.resp.status == 404:
                # historyId too old; caller should fall back to full backfill
                return None
            raise
        for record in resp.get("history", []):
            for added in record.get("messagesAdded", []):
                ids.append(added["message"]["id"])
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return ids


# ---------------------------------------------------------------------------
# Process one message
# ---------------------------------------------------------------------------
def process_message(
    cur,
    msg: dict,
    self_emails: set[str],
    known_contacts: dict[str, int | None],
    *,
    owner_email: str,
    dry_run: bool = False,
) -> str:
    """Insert one email + participants, stamped with owner_email (whose mailbox).

    Returns "stored", "skipped" (no known contact / unparseable), or
    "excluded" (privacy filter — never stored, prior copy deleted).
    """
    headers = msg.get("payload", {}).get("headers", [])
    from_raw = header_value(headers, "From")
    to_raw = header_value(headers, "To")
    cc_raw = header_value(headers, "Cc")
    subject = header_value(headers, "Subject")
    date_raw = header_value(headers, "Date")

    from_email = norm_email(from_raw)
    if not from_email:
        return "skipped"
    to_emails = parse_addresses(to_raw)
    cc_emails = parse_addresses(cc_raw)
    sent_at = parse_date(date_raw)
    if not sent_at:
        return "skipped"

    # Hard exclusion (privacy filter): any message with an excluded address
    # anywhere in From/To/Cc is skipped entirely — never stored. The DELETE
    # makes --force-full re-backfills double as a purge sweep for anything
    # stored before the filter existed.
    if any_excluded([from_email, *to_emails, *cc_emails]):
        if not dry_run:
            cur.execute(
                "DELETE FROM crm.emails WHERE gmail_id = %s", (msg["id"],)
            )
        return "excluded"

    # Direction: sent if from_email is one of our addresses
    direction = "sent" if from_email in self_emails else "received"

    # Determine all non-self participants. "Self" here is the whole team, not just this
    # mailbox (crm/identity.py): a colleague on the thread is us, not a contact of ours.
    # Without that, a thread between two users would store each as the other's
    # participant, inflating their email counts and pushing "last emailed" freshness
    # onto your own org's row; an internal-only thread leaves no participants, so it's
    # skipped below.
    def _ours(addr: str) -> bool:
        return addr in self_emails or is_team(addr)

    all_participants: list[tuple[str, str]] = []  # (email, role)
    if not _ours(from_email):
        all_participants.append((from_email, "from"))
    for addr in to_emails:
        if not _ours(addr):
            all_participants.append((addr, "to"))
    for addr in cc_emails:
        if not _ours(addr):
            all_participants.append((addr, "cc"))

    # Filter: at least one non-self participant must be a known contact
    known_participants = [
        (addr, role) for addr, role in all_participants
        if addr in known_contacts
    ]
    if not known_participants:
        return "skipped"

    if dry_run:
        return "stored"

    # Gmail label IDs → names (we store the raw IDs for now)
    labels = msg.get("labelIds", [])

    gmail_id = msg["id"]
    thread_id = msg.get("threadId")

    params = [
        gmail_id,
        thread_id,
        subject,
        from_email,
        to_emails,
        cc_emails,
        sent_at,
        direction,
        labels,
        owner_email,
    ]
    cur.execute(UPSERT_EMAIL_SQL, params)
    email_id = cur.fetchone()[0]

    # Insert known participants (linked to person_id)
    for addr, role in known_participants:
        person_id = known_contacts.get(addr)
        cur.execute(UPSERT_PARTICIPANT_SQL, (email_id, person_id, addr, role))

    # Keep header display names: a contact/person still named by its address
    # gets "Jane Doe" from `Jane Doe <jane.doe@example.com>` (gap-fill only;
    # crm.name_backfill is the one-time pass for history).
    known = {a for a, _ in known_participants}
    for raw in (from_raw, to_raw, cc_raw):
        for disp, addr in email.utils.getaddresses([raw or ""]):
            addr = (addr or "").lower()
            name = clean_name(disp, addr) if addr in known else None
            if name:
                cur.execute(FILL_NAME_SQL, {"name": name, "email": addr})

    return "stored"


# ---------------------------------------------------------------------------
# Main sync
# ---------------------------------------------------------------------------
def sync(
    backfill_days: int = 365,
    dry_run: bool = False,
    force_full: bool = False,
    account: str | None = None,
) -> None:
    """Sync one user's mailbox (default: the primary user)."""
    account = (account or cfg().primary.email).strip().lower()
    # Batch job: never open a browser (crm/google_auth.py).
    creds = get_credentials(account, interactive=False)
    http = AuthorizedHttp(creds, http=httplib2.Http(timeout=60))
    service = build("gmail", "v1", http=http, cache_discovery=False)

    # Discover owner's email addresses (primary + aliases/send-as).
    # primary_email is also the owner_email stamped on rows + sync_state:
    # always the DETECTED address, checked against the user asked for, so a
    # token minted for the wrong account can't cross wires.
    profile = service.users().getProfile(userId="me").execute(num_retries=3)
    primary_email = profile["emailAddress"].lower()
    if account != primary_email:
        raise SystemExit(
            f"token for {account} belongs to {primary_email}; re-run "
            f"`python -m crm.google_auth --account {account}` as the right account."
        )
    self_emails = {primary_email}
    # Also grab send-as aliases so we correctly detect outbound from aliases
    try:
        aliases = (
            service.users().settings().sendAs().list(userId="me").execute(num_retries=3)
        )
        for alias in aliases.get("sendAs", []):
            addr = alias.get("sendAsEmail", "").lower()
            if addr:
                self_emails.add(addr)
    except HttpError:
        pass  # gmail.readonly may not cover settings; primary is enough
    print(f"Owner emails: {self_emails}")

    with connect() as conn, conn.cursor() as cur:
        known_contacts = load_known_contacts(cur)
        print(f"Known contacts: {len(known_contacts)} email addresses")

        history_id = None if force_full else load_history_id(cur, primary_email)
        max_history_id: int = 0
        stored = 0
        skipped = 0
        excluded = 0

        if history_id:
            # -- Incremental sync --
            print(f"Incremental sync from historyId={history_id}")
            msg_ids = iter_history_message_ids(service, history_id)
            if msg_ids is None:
                print("History expired (404); falling back to backfill.")
                history_id = None

        if not history_id:
            # -- Full backfill --
            cutoff = datetime.now(timezone.utc) - timedelta(days=backfill_days)
            query = f"after:{cutoff.strftime('%Y/%m/%d')}"
            print(f"Full backfill: {query}")
            msg_ids = [m["id"] for m in iter_message_ids(service, query=query)]

        print(f"Messages to process: {len(msg_ids)}")

        for i, msg_id in enumerate(msg_ids):
            msg = fetch_metadata(service, msg_id)
            if not msg:
                continue

            # Track highest historyId for sync cursor
            h = int(msg.get("historyId", 0))
            if h > max_history_id:
                max_history_id = h

            outcome = process_message(
                cur, msg, self_emails, known_contacts,
                owner_email=primary_email, dry_run=dry_run,
            )
            if outcome == "stored":
                stored += 1
            elif outcome == "excluded":
                excluded += 1
            else:
                skipped += 1

            if (i + 1) % CHECKPOINT_EVERY == 0:
                if not dry_run:
                    conn.commit()
                print(
                    f"  ... {i + 1}/{len(msg_ids)} processed "
                    f"({stored} stored, {skipped} skipped, "
                    f"{excluded} excluded)",
                    flush=True,
                )

        # Save sync cursor
        if max_history_id and not dry_run:
            save_history_id(cur, str(max_history_id), primary_email)
            print(f"Saved historyId={max_history_id}")

        if not dry_run:
            conn.commit()

    print(f"Done ({primary_email}). stored: {stored}, skipped: {skipped}, "
          f"excluded (privacy filter): {excluded}")


def main() -> None:
    p = argparse.ArgumentParser(description="Ingest Gmail email metadata.")
    p.add_argument(
        "--backfill-days",
        type=int,
        default=365,
        help="On first run, fetch emails from the last N days (default 365).",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Count relevant emails without writing to the database.",
    )
    p.add_argument(
        "--force-full",
        action="store_true",
        help="Ignore stored historyId and do a full backfill.",
    )
    p.add_argument(
        "--account",
        default=None,
        help='Sync only this user (default: every user with "google": true in '
             "crm.config.json). Each user's token is "
             "secrets/google_token_<email>.json (crm/google_auth.py).",
    )
    args = p.parse_args()
    # One user's failure (a revoked token, an API error) must not cost the others
    # their sync; the run still exits non-zero.
    failed = []
    for account in google_accounts(args.account):
        try:
            sync(
                backfill_days=args.backfill_days,
                dry_run=args.dry_run,
                force_full=args.force_full,
                account=account,
            )
        except (Exception, SystemExit) as e:  # noqa: BLE001
            if not isinstance(e, (ConsentRequired, SystemExit)):
                traceback.print_exc()
            print(f"gmail ingest FAILED for {account}: {e}", flush=True)
            failed.append(account)
    if failed:
        raise SystemExit(f"gmail ingest failed for: {', '.join(failed)}")


if __name__ == "__main__":
    main()
