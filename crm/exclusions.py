"""Hard exclusion filter: addresses that must NEVER become CRM records.

Interactions involving an excluded address are dropped at ingestion: any calendar
event or email message with an excluded address as a participant is skipped
entirely, never stored. Excluding only the person would still leave their meetings
and threads in the CRM, so the whole interaction goes. Use it for the people whose
dealings with you are nobody's business (family, a partner, a doctor).

Configuration: CRM_EXCLUDED_EMAILS in .env, comma-separated (lowercased on load).
Unset or empty = the filter is off. There is deliberately no compiled-in default:
the list is personal, so it lives with the other secrets, never in the code.

Enforced in: crm.gcal_ingest and crm.gmail_ingest (the event / message is skipped,
and a copy stored before the address was listed is deleted when it next comes
through: the next Google update to the event, or a `gmail_ingest --force-full`
re-read of the backfill window), crm.person (`alias` refuses the address), and
crm.notion_sync (the poller never registers one from a Notion row).
"""
from __future__ import annotations

import os
from typing import Iterable

from crm import config  # noqa: F401  (loads .env)


def _parse(raw: str) -> frozenset[str]:
    return frozenset(
        e.strip().lower() for e in raw.split(",") if e.strip()
    )


EXCLUDED_EMAILS: frozenset[str] = _parse(os.environ.get("CRM_EXCLUDED_EMAILS", ""))


def is_excluded(email: str | None) -> bool:
    """True if this address must never be stored as a CRM record."""
    if not email:
        return False
    return email.strip().lower() in EXCLUDED_EMAILS


def any_excluded(emails: Iterable[str | None]) -> bool:
    """True if ANY address in the iterable is excluded.

    Use this on the full participant set of an event / email message:
    the whole interaction is skipped, not just the excluded participant.
    """
    return any(is_excluded(e) for e in emails)


def excluded_subset(emails: Iterable[str | None]) -> set[str]:
    """The excluded addresses present in the iterable (for log messages)."""
    return {
        e.strip().lower() for e in emails
        if e and e.strip().lower() in EXCLUDED_EMAILS
    }
