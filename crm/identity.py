"""Who "we" are: one answer for every ingest path, read from crm.config.

With one user, "us" could be the account being synced. With two or more it can't:
if each sync decided for itself, whoever synced last would decide whether a
teammate counted as "us", so

  * `attendees.is_self` would flip every cycle on a meeting both attended, which
    keeps `has_external_attendee` true: an internal 1:1 would count as a
    relationship touch (`crm.real_meetings`) and each user would accrue meeting
    counts against the other;
  * each teammate would be stored as the other's CRM *contact*, and from there land
    in `crm.persons`, search, and the embeddings.

`TEAM_EMAILS` (= `cfg().team_emails`) is every address that belongs to one of us:
each user's email and aliases, plus the bot's mailbox. List every address you show
up under as `aliases` in crm.config.json, including old personal addresses Google
still reports as your attendee identity on older events.

Not the same thing as the exclusion filter (crm/exclusions.py): excluded addresses
must never be stored at all; team addresses are *us*, and the point is that we are
not our own CRM contacts. Nor the same as `cfg().is_internal_domain` (your org's
domains, which covers colleagues who aren't CRM users).
"""
from __future__ import annotations

from typing import Iterable

from crm.config import cfg


def is_team(email: str | None) -> bool:
    """True if this address is one of us (so: never a CRM contact, always is_self)."""
    return cfg().is_team(email)


def any_team(emails: Iterable[str | None]) -> bool:
    return any(is_team(e) for e in emails)


def all_team(emails: Iterable[str | None]) -> bool:
    """True when every participant is one of us: an internal-only interaction."""
    addrs = [e for e in emails if e]
    return bool(addrs) and all(is_team(e) for e in addrs)


# Whose calendar colors ARE the category system (crm.category_map; the user with
# "calendar_colors": true, else the primary). A gcal colorId is a per-viewer property
# of an event, but a shared event is one crm.meetings row: if every account's sync
# wrote its own copy's colorId, whichever synced last would decide the category, and
# one user's uncolored copies would erase the other's categories off every shared
# meeting. So only this account's colorId is ever stored; other accounts' syncs keep
# whatever it last said (crm/gcal_ingest.py).
def is_color_authority(email: str | None) -> bool:
    return bool(email) and email.strip().lower() == cfg().color_authority


def __getattr__(name: str):
    """`TEAM_EMAILS` and `COLOR_AUTHORITY` stay importable as constants, but read
    the config on first use, so importing this module never needs
    crm.config.json (PEP 562)."""
    if name == "TEAM_EMAILS":
        return cfg().team_emails
    if name == "COLOR_AUTHORITY":
        return cfg().color_authority
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
