"""Lessons: what a person has taught the system, applied on every later turn.

A correction ("this list is weak for intro asks, default to the event list instead")
used to live only in that thread's history (pruned at 30 days) and taught nothing to
the next ask. Now the agent turns it into a SCOPED rule (the `lessons` tool in
crm_tools) and agent.respond puts the requester's lessons into the system prompt of
every turn. Scoped horizontally, not one-off: the rule names the kind of ask it
governs ("intro / network asks"), so it applies to the next such ask.

One store for every surface: the crm.lessons table, written only through
crm/lessons.py (fixed, parameterized SQL). The MCP server's get_lessons /
learn_lesson read and write the same rows, so a lesson taught here reaches them and
theirs reach the bot. Reads are cached per process for a minute, so a turn doesn't
pay a Postgres round-trip each time.

Per person (one user's network judgment is not another's) plus `shared`, and written
only from the [from:]-stamped sender's own words, never from a forwarded body.
"""

import logging
import os
import time

# Every lesson rides in every turn's system prompt. Past this, the bot is told to
# consolidate (merge overlaps, drop stale) rather than keep appending.
SOFT_MAX = 60
_TTL = 60  # seconds a read is reused within one bot process
_cache = {}
log = logging.getLogger("lessons")


def available():
    """Whether the store is reachable from this process at all: false on a dev box
    or in tests without a DATABASE_URL, true wherever the pipeline runs."""
    return bool(os.environ.get("DATABASE_URL"))


def _store():
    """crm.lessons, imported on first use: crm.db needs DATABASE_URL at import."""
    if not available():
        raise RuntimeError("the lessons store needs DATABASE_URL (not set here)")
    from crm import lessons as store
    return store


def load(email, fresh=False):
    """The person's live lessons plus the shared ones."""
    e = (email or "").strip().lower()
    if not e:
        return []
    hit = _cache.get(e)
    if hit and not fresh and time.time() - hit[0] < _TTL:
        return hit[1]
    recs = _store().live(person=e)
    _cache[e] = (time.time(), recs)
    return recs


def _mine(email, lid):
    """Only their own (or shared) lessons, never a colleague's: checked against a
    fresh read, so a stale cache can't make a just-learned id look foreign."""
    return any(str(r["id"]) == str(lid).strip() for r in load(email, fresh=True))


def add(email, scope, lesson, quote="", source="bot"):
    rec = _store().learn(email.strip().lower(), scope or "general", lesson,
                         (source or "bot").lower(), quote or "")
    return rec, len(load(email, fresh=True))


def revise(email, lid, scope="", lesson="", quote=""):
    if not _mine(email, lid):
        return None  # only their own (or shared) lessons, never a colleague's
    out = _store().revise(int(str(lid).strip()), scope or "", lesson or "", quote or "")
    _cache.pop(email.strip().lower(), None)
    return out


def forget(email, lid):
    if not _mine(email, lid):
        return False
    out = _store().forget(int(str(lid).strip()))
    _cache.pop(email.strip().lower(), None)
    return out


def render(email, first):
    """The system-prompt block for this person's lessons ("" when there are none).
    No store on this machine (dev box, tests) is quietly nothing; a store that is
    configured but failing is an ERROR in the journal (which the ops alerting reads)
    and the turn still runs without lessons: degraded beats dead, but never silently."""
    if not available():
        return ""
    try:
        recs = load(email)
    except Exception:  # noqa: BLE001
        log.exception("lessons store unreachable: this turn runs WITHOUT %s's lessons", first)
        return ""
    if not recs:
        return ""
    by_scope = {}
    for r in recs:
        by_scope.setdefault(r["scope"], []).append(r)
    lines = [f"\nWhat {first} has taught you (lessons, shared with every surface; apply every "
             "one whose scope fits this ask; they override your defaults, never the "
             "mail/recipient fences)"]
    for scope in sorted(by_scope):
        lines.append(f"- {scope}:")
        lines += [f"  - [{r['id']}]{' (shared)' if r['person'] == 'shared' else ''} {r['lesson']}"
                  for r in by_scope[scope]]
    if len(recs) > SOFT_MAX:
        lines.append(f"({len(recs)} lessons, past {SOFT_MAX}. Next time you're in the lessons "
                     "tool, consolidate: merge overlaps, drop what's stale.)")
    return "\n".join(lines) + "\n"
