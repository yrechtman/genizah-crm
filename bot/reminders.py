"""Reminders: the bot can promise a future thing and actually keep it.

"On Tuesday remind me to set up lunch with Jane" used to get an honest no: there
was no clock on this side, so a promise would have silently never fired, which is
worse than a refusal. The `remind_me` tool (crm_tools) writes a record here;
`crm-reminders.timer` runs this script every 5 minutes and delivers whatever is due
back down the channel the reminder was set on (bot/deliver.py: the same Telegram DM
or mail thread), then appends it to that conversation. So "move it to Thursday",
"done", "make it weekly" is just the next message, with the reminder already in
context.

A reminder can also PREPARE: with `prepare=true` the tick runs the full agent on
the reminder text first, so "set up lunch with Jane" arrives carrying her address
and when you last met instead of as a bare nudge. It fires unattended with nobody
to ask, so that run is fenced READ-ONLY (crm_tools.CONTEXT) and can send no mail and
dispatch no deep work: a 9am reminder must never edit the CRM on its own. A prepare
that errors still delivers the plain reminder: the promise is the reminder, the
lookups are a bonus.

Precision is the tick (something due at 9:00 arrives by 9:05), and every time is in
the CRM's configured timezone (crm.config.json `timezone`). A box that was off still
delivers on the next tick, late and saying so, rather than dropping it; a recurring
reminder catches up by advancing to its next future slot, so a week of downtime
yields one message, not seven.

State: <CRM_STATE_DIR, default /var/lib/crm>/reminders (REMINDERS_STATE_DIR
overrides), one JSON file per reminder, written by the tool and updated only here.
It holds message text, so like bot-history it lives in the state directory and
never in git.

Usage:
    python3 bot/reminders.py             # one tick (what the timer runs)
    python3 bot/reminders.py --list      # everything pending, soonest first
    python3 bot/reminders.py --dry-run   # say what would fire, deliver nothing
"""

import argparse
import json
import os
import re
import sys
import tempfile
import time
import traceback
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config  # noqa: F401 — puts the repo root + scripts/ on sys.path, loads .env
from config import cfg

TZ = ZoneInfo(cfg().timezone)
DEFAULT_HOUR = 9          # a date with no time means "that morning"
LATE_AFTER = 30 * 60      # say "was due …" once delivery slips this far behind
KEEP_FIRED_DAYS = 30      # a fired one-off stays readable this long, then is pruned
MAX_ADVANCE = 500         # catch-up loop bound for a recurring reminder
REPEATS = ("daily", "weekdays", "weekly", "biweekly", "monthly", "yearly")

PREPARE_BRIEF = """[A scheduled reminder for {first} is firing right now ({when}), and
this is the moment before they read it. Do the lookups that make it immediately
actionable — contact details, when they last met, where the deal stands, whatever
this particular reminder implies — and reply with the reminder line itself followed
by AT MOST four "- " bullets of what you found. No preamble, no offers, no questions:
nobody is on the other end yet. You are fenced read-only here, so nothing you find
gets filed — if there is nothing genuinely useful to add, reply with the reminder
line alone rather than padding it.]

The reminder, in {first}'s own words: {text}"""


# ---------- store ----------

def state_dir():
    path = (os.environ.get("REMINDERS_STATE_DIR")
            or os.path.join(os.environ.get("CRM_STATE_DIR") or "/var/lib/crm", "reminders"))
    try:
        os.makedirs(path, exist_ok=True)
        return path
    except OSError:
        # dev box / tests: keep working somewhere writable rather than crash.
        fallback = os.path.join(tempfile.gettempdir(), "crm-reminders")
        os.makedirs(fallback, exist_ok=True)
        return fallback


def _path(rid):
    return os.path.join(state_dir(), re.sub(r"[^A-Za-z0-9_-]", "_", str(rid))[:64] + ".json")


def save(rec):
    path = _path(rec["id"])
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(rec, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)          # atomic: a crash mid-write can't corrupt the record
    return rec


def load_all(owner_email="", pending_only=False):
    """Every stored reminder, soonest first. `owner_email` narrows to one person —
    reminders are personal, and the tool always passes it."""
    want = (owner_email or "").strip().lower()
    out = []
    for name in sorted(os.listdir(state_dir())):
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(state_dir(), name)) as f:
                rec = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(rec, dict) or not rec.get("id") or not rec.get("due"):
            continue
        if want and (rec.get("owner_email") or "").strip().lower() != want:
            continue
        if pending_only and rec.get("done"):
            continue
        out.append(rec)
    return sorted(out, key=lambda r: r["due"])


def delete(rid):
    try:
        os.remove(_path(rid))
        return True
    except OSError:
        return False


def new_id():
    return f"{datetime.now(TZ):%Y%m%d-%H%M}-{uuid.uuid4().hex[:4]}"


# ---------- time ----------

def now_local():
    return datetime.now(TZ).replace(tzinfo=None, second=0, microsecond=0)


def _zone_labels():
    """What a person might append for the local zone: its standard and daylight
    abbreviations ("EST", "EDT") plus the short form of such a pair ("ET")."""
    year = datetime.now(TZ).year
    labels = {datetime(year, month, 1, tzinfo=TZ).strftime("%Z") for month in (1, 7)}
    std = {lab[0] for lab in labels if len(lab) == 3 and lab.endswith("ST")}
    dst = {lab[0] for lab in labels if len(lab) == 3 and lab.endswith("DT")}
    labels |= {first + "T" for first in std & dst}
    return {lab.upper() for lab in labels if lab.isalpha()}


_RELATIVE = re.compile(r"^(?:in\s+|\+)\s*(\d+)\s*(m|min|mins|minute|minutes|h|hr|hrs|hour|hours"
                       r"|d|day|days|w|week|weeks)$", re.I)
_UNIT = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}


def parse_when(when, base=None):
    """-> naive local datetime. Accepts an ISO datetime ("2026-09-22T09:00", with or
    without an offset), a bare date ("2026-09-22" — that morning at 9), or a relative
    span ("in 45m", "in 2h", "+3d"). Relative exists because the model knows today's
    date but not the clock: "remind me in two hours" is arithmetic only this side can
    do. Raises ValueError with something the model can act on."""
    raw = (when or "").strip()
    if not raw:
        raise ValueError("no time given — say when, e.g. '2026-09-22T09:00' or 'in 2h'")
    rel = _RELATIVE.match(raw)
    if rel:
        n, unit = int(rel.group(1)), rel.group(2).lower()[0]
        return ((base or now_local()) + timedelta(**{_UNIT[unit]: n})).replace(
            second=0, microsecond=0)
    text = raw
    label = re.search(r"\s*\b([A-Za-z]{2,5})\s*$", raw)
    if label and label.group(1).upper() in _zone_labels():  # "9:00 ET" is local time
        text = raw[:label.start()]
    text = text.strip().replace(" ", "T", 1)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(f"{when!r} isn't a time I can read — use YYYY-MM-DD, "
                         "YYYY-MM-DDTHH:MM, or a span like 'in 2h'") from None
    if dt.tzinfo:                       # an offset was given: land it in local time
        dt = dt.astimezone(TZ).replace(tzinfo=None)
    if len(text) <= 10:                 # date only
        dt = dt.replace(hour=DEFAULT_HOUR)
    return dt.replace(second=0, microsecond=0)


def describe(dt):
    """'Tue 22 Sep, 9:00am EDT': how a reminder's time is read back to a person."""
    zone = dt.replace(tzinfo=TZ).strftime("%Z")
    return f"{dt:%a %-d %b}, {dt:%-I:%M%p}".replace("AM", "am").replace("PM", "pm") + f" {zone}"


def _add_months(dt, months, day=None):
    month = dt.month - 1 + months
    year, month = dt.year + month // 12, month % 12 + 1
    day = day or dt.day
    while day > 28:                     # clamp: the 31st in a 30-day month is its last
        try:
            return dt.replace(year=year, month=month, day=day)
        except ValueError:
            day -= 1
    return dt.replace(year=year, month=month, day=day)


def next_occurrence(dt, repeat, anchor_day=None):
    """-> when a repeating reminder is next due after `dt`, or None if it's a one-off.

    `anchor_day` is the day of the month the person actually chose. Monthly clamps
    (the 31st in February is the 28th), and without the anchor that clamp is sticky:
    "the 31st of every month" would quietly become the 28th of every month after one
    February. Carried on the record so the clamp is per-occurrence, not permanent."""
    r = (repeat or "").strip().lower()
    if r == "daily":
        return dt + timedelta(days=1)
    if r == "weekdays":
        nxt = dt + timedelta(days=1)
        while nxt.weekday() >= 5:
            nxt += timedelta(days=1)
        return nxt
    if r == "weekly":
        return dt + timedelta(days=7)
    if r == "biweekly":
        return dt + timedelta(days=14)
    if r == "monthly":
        return _add_months(dt, 1, anchor_day)
    if r == "yearly":
        return _add_months(dt, 12, anchor_day)
    return None


# ---------- firing ----------

def _prepare(rec, when_text):
    """Run the agent over the reminder so it arrives with the legwork done. Read-only
    and solitary, like the deep-work runner — see the module docstring. Returns the
    prepared text, or "" if it couldn't (the plain reminder still goes out)."""
    import agent
    import crm_tools

    me = agent.person(rec.get("owner_email", ""))
    crm_tools.CONTEXT["read_only"] = True      # fence: a 9am reminder never edits the CRM
    crm_tools.CONTEXT["in_deep_worker"] = True  # and never dispatches a detached job
    try:
        return agent.respond([], PREPARE_BRIEF.format(first=me["first"], when=when_text,
                                                      text=rec["text"]),
                             owner_email=rec.get("owner_email", ""),
                             source=rec.get("source", "Telegram")).strip()
    except Exception:  # noqa: BLE001 — the reminder is the promise; the lookups are a bonus
        traceback.print_exc()
        return ""
    finally:
        crm_tools.CONTEXT["read_only"] = False
        crm_tools.CONTEXT["in_deep_worker"] = False


def message(rec, due, now, nxt=None):
    """The text delivered when `rec` fires. `nxt` is the already-caught-up next slot
    for a repeating one — computed by the caller, because a reminder delivered late
    must not promise a "next" that is itself in the past."""
    late = (now - due).total_seconds()
    head = f"\U000023f0 {rec['text']}"
    if late > LATE_AFTER:
        head += f"\n(was due {describe(due)})"
    if rec.get("prepare"):
        prepared = _prepare(rec, describe(due))
        if prepared:
            head = prepared if prepared.startswith("\U000023f0") else f"\U000023f0 {prepared}"
            if late > LATE_AFTER:
                head += f"\n\n(was due {describe(due)})"
    if nxt:
        head += (f"\n\n(repeats {rec['repeat']} — next {describe(nxt)}; "
                 "say \"stop reminding me\" to end it)")
    return head


def fire(rec, now=None, dry_run=False):
    """Deliver one due reminder and roll it forward. -> a one-line status.

    Raises on a delivery failure WITHOUT touching the record, so the next tick
    tries again: a reminder that silently didn't arrive is the whole failure this
    feature exists to prevent."""
    import deliver

    now = now or now_local()
    due = datetime.fromisoformat(rec["due"])
    anchor = rec.get("anchor_day")
    nxt = next_occurrence(due, rec.get("repeat"), anchor)
    if nxt:
        # Catch up rather than replay: a box that was down for a week owes one
        # message, not seven, so skip forward to the next slot that is still ahead.
        for _ in range(MAX_ADVANCE):
            if nxt > now:
                break
            nxt = next_occurrence(nxt, rec["repeat"], anchor)
    text = message(rec, due, now, nxt)
    if dry_run:
        return f"[dry-run] {rec['id']} -> {rec.get('owner_email')}: {text[:120]!r}"

    deliver.deliver(rec.get("reply_to"), text)
    deliver.remember(rec.get("reply_to"), rec.get("source", ""), text, label="reminder")

    rec["fires"] = int(rec.get("fires", 0)) + 1
    rec["last_fired"] = now.isoformat(timespec="minutes")
    if nxt:
        rec["due"] = nxt.isoformat(timespec="minutes")
        save(rec)
        return f"{rec['id']} delivered; next {describe(nxt)}"
    rec["done"] = True
    save(rec)
    return f"{rec['id']} delivered (one-off, closed)"


def prune():
    """Drop fired one-offs nobody will ask about any more."""
    cutoff = time.time() - KEEP_FIRED_DAYS * 86400
    dropped = 0
    for rec in load_all():
        if rec.get("done") and os.path.getmtime(_path(rec["id"])) < cutoff:
            dropped += delete(rec["id"])
    return dropped


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true",
                    help="say what would fire; deliver nothing, save nothing")
    ap.add_argument("--list", action="store_true", help="show pending reminders and exit")
    args = ap.parse_args()

    if args.list:
        pending = load_all(pending_only=True)
        for rec in pending:
            due = datetime.fromisoformat(rec["due"])
            print(f"{rec['id']}  {describe(due)}  {rec.get('owner_email', '?')}"
                  + (f"  [{rec['repeat']}]" if rec.get("repeat") else "")
                  + ("  [prepare]" if rec.get("prepare") else "")
                  + f"  {rec['text'][:80]!r}")
        print(f"{len(pending)} pending")
        return

    now = now_local()
    due = [r for r in load_all(pending_only=True)
           if datetime.fromisoformat(r["due"]) <= now]
    if not due:
        print(f"nothing due at {describe(now)}")
        prune()
        return

    failures = []
    for rec in due:
        try:
            print(fire(rec, now=now, dry_run=args.dry_run), flush=True)
        except Exception:  # noqa: BLE001 — one undelivered reminder must not skip the rest
            failures.append(rec["id"])
            traceback.print_exc()
    if not args.dry_run:
        prune()
    if failures:
        # Loud on purpose: an undelivered reminder is indistinguishable from one that
        # was never set, and the record is untouched, so the next tick retries.
        print(f"reminder delivery FAILED for: {', '.join(failures)}")
        sys.exit(1)


if __name__ == "__main__":
    main()
