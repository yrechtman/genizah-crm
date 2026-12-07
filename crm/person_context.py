"""Machine-written relationship context for people.

For each person with real contact (met in a meeting, or emailed by one of the
CRM's users), assemble what PG already knows and have Claude write 2-4 short
labeled lines:

    Works on: what they do, at which company, in what space
    How we know them: where/when the relationship started (event, intro, meeting)
    Why they matter: the thread they connect to, inferred from the interactions
    Last touch: the most recent substantive exchange

Stored on crm.persons.context. crm.embed folds it into the person vector
(this module NULLs the embedding on change so the next `embed backfill`
re-embeds), and crm.notion_sync pushes it to the All People "Context"
property.

Cost control: candidates are only people whose data moved since their last
context (or who have none); the model is called only when the assembled
inputs' hash changed; each run is capped by --limit people and --max-usd.

Usage:
    python -m crm.person_context run [--limit 400] [--max-usd 1.0] [--dry-run]
    python -m crm.person_context show PERSON_ID     # print inputs + current context
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

from dotenv import load_dotenv

from crm.config import cfg
from crm.db import connect
from crm.exclusions import EXCLUDED_EMAILS

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

MODEL = "claude-haiku-5-5"
PRICES = (0.10, 0.50)          # $/MTok in, out — same constants as the judges
PROMPT_VERSION = "v2"          # bump to regenerate everyone after a prompt change
MAX_CONTEXT_CHARS = 600        # whole lines only (_clean drops, never cuts mid-line)
MAX_LINE_CHARS = 170
LABELS = ("Works on:", "How we know them:", "Why they matter:", "Last touch:")
# A line whose value is a non-answer is dropped, not shown ("NONE", "not stated in
# the input"): the model sometimes writes those, and they embed as noise.
EMPTY_VALUE = re.compile(r"^(none|n/?a|unknown)\.?$|\b(not stated|not specified|not recorded|"
                         r"unclear|the input)\b", re.I)

SYSTEM = """You write a CRM context note about one person for the people who use \
this CRM (one person or a small team, often investors; contacts skew founders, \
investors and operators). It is read at a glance in a table and embedded for \
semantic search ("who works on payments infrastructure", "people from the \
offsite").

Up to four lines, in this order, each a terse fragment of at most 18 words:
Works on: <role, company, what it does in a few words>
  e.g. "Works on: CEO/co-founder, Acme (AI compliance tooling for banks)"
How we know them: <origin: event / intro (name the introducer) / inbound / meeting; \
month year; plus whose relationship it is when the input gives "whose">
  e.g. "How we know them: intro from Acme's CEO, Mar 2026"
Why they matter: <the thread they tie to, inferred only from the interactions>
  e.g. "Why they matter: portfolio CEO; board, GTM hiring, launch"
Last touch: <latest past exchange, month year>
  e.g. "Last touch: Dec 2026 email on launch blog post"

Rules:
- Facts from the data only; never guess.
- Don't repeat the person's name. No company boilerplate, founding years, HQ or \
adjectives.
- A line with no supporting fact is left out entirely. Never write NONE, unknown or \
"not stated", and never mention "the input" or "the data".
- Plain text, no markdown.
- If nothing useful can be said, answer exactly: NONE"""


# ---------------------------------------------------------------------------
# candidates + inputs
# ---------------------------------------------------------------------------

# Never written for "us" or for excluded people: a person is out when any of
# their addresses is a user's own (crm.config users + aliases + bot mailbox),
# sits on one of our domains (crm.config team_domains: colleagues who aren't
# CRM users), or is on the exclusion list (CRM_EXCLUDED_EMAILS). Parameters
# come from ineligible_params().
OURS_OR_EXCLUDED_SQL = """EXISTS (
    SELECT 1 FROM crm.contacts c WHERE c.person_id = p.id
       AND (lower(c.email) = ANY(%(team_emails)s::text[])
            OR split_part(lower(c.email), '@', 2) = ANY(%(team_domains)s::text[])
            OR lower(c.email) = ANY(%(excluded)s::text[])))"""

# Real contact = a non-private real meeting, or an email WE sent. Matches
# notion_sync's bar for creating an All People row, so "has a Notion row with
# real contact" and "eligible here" are the same set.
CANDIDATES_SQL = f"""
WITH engaged AS (
    SELECT person_id FROM crm.person_meeting_stats WHERE meeting_count > 0
    UNION
    SELECT ep.person_id FROM crm.email_participants ep
    JOIN crm.emails e ON e.id = ep.email_id
    WHERE e.direction = 'sent' AND ep.person_id IS NOT NULL AND ep.role <> 'from'
)
SELECT p.id
FROM engaged g
JOIN crm.persons p ON p.id = g.person_id
LEFT JOIN crm.person_meeting_stats ms ON ms.person_id = p.id
LEFT JOIN crm.person_email_stats   es ON es.person_id = p.id
WHERE NOT p.exclude_from_crm
  -- the team and colleagues are "us", not relationships; excluded stay out
  AND NOT {OURS_OR_EXCLUDED_SQL}
  AND (p.context_at IS NULL
       OR p.updated_at  > p.context_at + interval '1 minute'   -- enrichment, merges
       OR ms.last_met_at     > p.context_at
       OR es.last_emailed_at > p.context_at
       -- Granola notes land after the meeting (often a sync later)
       OR EXISTS (SELECT 1 FROM crm.attendees a
                  JOIN crm.meeting_notes mn ON mn.meeting_id = a.meeting_id
                  WHERE a.person_id = p.id AND mn.synced_at > p.context_at))
ORDER BY (p.context_at IS NULL) DESC,
         GREATEST(ms.last_met_at, es.last_emailed_at) DESC NULLS LAST
LIMIT %(limit)s
"""

# Excluded people and colleagues lose any note they got before they left the
# set. embedding = NULL re-embeds without it; notion_sync clears the Notion
# "Context" once PG has none.
DROP_INELIGIBLE_SQL = f"""
UPDATE crm.persons p
SET context = NULL, context_inputs_hash = NULL, embedding = NULL
WHERE p.context IS NOT NULL
  AND (p.exclude_from_crm OR {OURS_OR_EXCLUDED_SQL})
"""


def ineligible_params() -> dict:
    """The address and domain sets OURS_OR_EXCLUDED_SQL filters on."""
    c = cfg()
    return {"team_emails": sorted(c.team_emails),
            "team_domains": sorted(c.team_domains),
            "excluded": sorted(EXCLUDED_EMAILS)}


def _rows(cur, sql, params):
    cur.execute(sql, params)
    cols = [d.name for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def _d(ts) -> str | None:
    return ts.strftime("%Y-%m-%d") if ts else None


def _clip(s, n):
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[:n].rsplit(" ", 1)[0] + "…"


def gather(cur, pid: int) -> dict | None:
    """Everything PG knows about one person that bears on context. Ordered and
    trimmed deterministically so the hash only moves when the facts do."""
    person = _rows(cur, """
        SELECT p.id, p.name, p.title, p.company_name, p.company_domain, p.bio,
               p.past_companies, p.location_city, p.location_country,
               co.industry, co.description,
               p.context, p.context_inputs_hash
        FROM crm.persons p
        LEFT JOIN crm.companies co ON co.domain = p.company_domain
        WHERE p.id = %s AND NOT p.exclude_from_crm""", (pid,))
    if not person:
        return None
    p = person[0]

    meetings = _rows(cur, """
        SELECT m.id, m.title, m.start_ts, m.category, m.source, m.owner_email,
               (SELECT count(*) FROM crm.attendees x
                 WHERE x.meeting_id = m.id AND NOT x.is_self) AS n_attendees
        FROM crm.attendees a
        JOIN crm.meetings m ON m.id = a.meeting_id
        WHERE a.person_id = %s AND NOT a.is_self
          AND m.has_external_attendee
          AND m.status     IS DISTINCT FROM 'cancelled'
          AND m.visibility IS DISTINCT FROM 'private'
          AND m.start_ts <= now()
        ORDER BY m.start_ts DESC
        LIMIT 10""", (pid,))
    span = _rows(cur, """
        SELECT count(*) FILTER (WHERE m.start_ts <= now()) AS n_past,
               min(m.start_ts) FILTER (WHERE m.start_ts <= now()) AS first_ts,
               min(m.start_ts) FILTER (WHERE m.start_ts >  now()) AS next_ts
        FROM crm.attendees a
        JOIN crm.meetings m ON m.id = a.meeting_id
        WHERE a.person_id = %s AND NOT a.is_self
          AND m.has_external_attendee
          AND m.status     IS DISTINCT FROM 'cancelled'
          AND m.visibility IS DISTINCT FROM 'private'""", (pid,))[0]

    notes = _rows(cur, """
        SELECT DISTINCT ON (mn.id) mn.id,
               COALESCE(m.title, mn.title) AS title,
               COALESCE(m.start_ts, mn.created_at) AS ts,
               COALESCE(NULLIF(mn.summary, ''), NULLIF(mn.overview, ''), mn.notes_plain) AS body
        FROM crm.meeting_notes mn
        LEFT JOIN crm.meetings m ON m.id = mn.meeting_id
        WHERE (m.visibility IS DISTINCT FROM 'private')
          AND (mn.id::text IN (SELECT note_id::text FROM crm.note_links WHERE person_id = %s)
               OR mn.meeting_id IN (SELECT meeting_id FROM crm.attendees
                                     WHERE person_id = %s AND NOT is_self))
        ORDER BY mn.id""", (pid, pid))
    notes.sort(key=lambda n: (n["ts"] is None, n["ts"]), reverse=True)
    notes = [n for n in notes if n["ts"]][:4] + [n for n in notes if not n["ts"]][:1]

    emails = _rows(cur, """
        SELECT e.subject, e.sent_at, e.direction, e.owner_email, ep.role,
               (SELECT string_agg(DISTINCT COALESCE(op.name, o.email_address), ', ')
                  FROM crm.email_participants o
                  LEFT JOIN crm.persons op ON op.id = o.person_id
                 WHERE o.email_id = e.id AND o.email_address <> ALL(%s)
                   AND (o.person_id IS DISTINCT FROM %s)) AS others
        FROM crm.email_participants ep
        JOIN crm.emails e ON e.id = ep.email_id
        WHERE ep.person_id = %s
        ORDER BY e.sent_at DESC
        LIMIT 60""", (sorted(cfg().team_emails), pid, pid))
    # one line per thread subject, newest first; keep the oldest too (origin)
    seen, threads = set(), []
    for e in emails:
        key = (e["subject"] or "").lower().removeprefix("re: ").removeprefix("fwd: ").strip()
        if key in seen:
            continue
        seen.add(key)
        threads.append(e)
    first_email = emails[-1] if emails else None

    inputs = {
        "person": {
            "name": p["name"], "title": p["title"], "company": p["company_name"],
            "domain": p["company_domain"], "industry": p["industry"],
            "company_description": _clip(p["description"], 400),
            "bio": _clip(p["bio"], 500),
            "past_companies": (p["past_companies"] or [])[:5],
            "location": ", ".join(x for x in [p["location_city"], p["location_country"]] if x),
        },
        "meetings": {
            "count": span["n_past"],
            "first": _d(span["first_ts"]),
            "next_scheduled": _d(span["next_ts"]),
            "recent": [{
                "date": _d(m["start_ts"]), "title": _clip(m["title"], 120),
                "kind": m["source"], "category": m["category"], "whose": _whose(m["owner_email"]),
                "group_size": m["n_attendees"],
            } for m in meetings],
        },
        "notes": [{"date": _d(n["ts"]), "title": _clip(n["title"], 120),
                   "body": _clip(n["body"], 1200)} for n in notes],
        "emails": {
            "count": len(emails),
            "first": ({"date": _d(first_email["sent_at"]), "subject": _clip(first_email["subject"], 120),
                       "direction": first_email["direction"], "their_role": first_email["role"],
                       "others_on_it": _clip(first_email["others"], 160)} if first_email else None),
            "recent_threads": [{"date": _d(e["sent_at"]), "subject": _clip(e["subject"], 120),
                                "direction": e["direction"], "whose": _whose(e["owner_email"]),
                                "their_role": e["role"], "others_on_it": _clip(e["others"], 160)}
                               for e in threads[:12]],
        },
    }
    return {"person": p, "inputs": prune(inputs)}


def _whose(owner: str | None) -> str | None:
    """Which user's calendar or mailbox a meeting or email came from, by first
    name (or the raw address of an account that isn't a configured user). Left
    out with a single user, where it would be the same name on every line."""
    c = cfg()
    if len(c.users) < 2:
        return None
    u = c.user(owner)
    return u.first if u else (owner or "?")


def prune(x):
    """Drop empty values so the model sees (and the hash keys on) facts only."""
    if isinstance(x, dict):
        return {k: v for k, v in ((k, prune(v)) for k, v in x.items())
                if v not in (None, "", [], {})}
    if isinstance(x, list):
        return [v for v in (prune(i) for i in x) if v not in (None, "", [], {})]
    return x


def inputs_hash(inputs: dict) -> str:
    blob = json.dumps({"v": PROMPT_VERSION, "model": MODEL, "in": inputs},
                      sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


def too_thin(inputs: dict) -> bool:
    """Nothing beyond a name: a model call would only restate it (or invent)."""
    pi = inputs.get("person", {})
    return not (pi.get("title") or pi.get("company") or pi.get("bio")
                or inputs.get("meetings", {}).get("count") or inputs.get("notes")
                or inputs.get("emails", {}).get("count"))


# ---------------------------------------------------------------------------
# model
# ---------------------------------------------------------------------------

class Writer:
    def __init__(self, max_usd: float):
        self.max_usd, self.spent, self.calls = max_usd, 0.0, 0
        import anthropic
        self.client = anthropic.Anthropic()

    def budget_left(self) -> bool:
        return self.spent < self.max_usd

    def write(self, inputs: dict) -> str | None:
        resp = self.client.messages.create(
            model=MODEL, max_tokens=220,
            thinking={"type": "disabled"},  # one-shot summary; haiku-5-5 thinks by default
            system=SYSTEM,
            messages=[{"role": "user", "content": json.dumps(inputs, default=str, indent=1)}],
        )
        self.calls += 1
        pin, pout = PRICES
        self.spent += resp.usage.input_tokens / 1e6 * pin + resp.usage.output_tokens / 1e6 * pout
        return _clean(next((b.text for b in resp.content if b.type == "text"), ""))


def _clean(text: str) -> str | None:
    """Labelled lines only, non-answers dropped, each line clipped at a word, and
    whole lines dropped from the end to fit — never a note cut mid-word."""
    text = (text or "").strip()
    if not text or text.upper().startswith("NONE"):
        return None
    out = {}
    for ln in text.splitlines():
        ln = ln.replace("**", "").strip().lstrip("-*• ").strip()
        label = next((lb for lb in LABELS if ln.lower().startswith(lb.lower())), None)
        if not label or label in out:
            continue
        value = ln[len(label):].strip()
        if not value or EMPTY_VALUE.search(value):
            continue
        out[label] = f"{label} {_clip(value, MAX_LINE_CHARS)}"
    lines = [out[lb] for lb in LABELS if lb in out]
    while lines and len("\n".join(lines)) > MAX_CONTEXT_CHARS:
        lines.pop()
    return "\n".join(lines) or None


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------

def _save(cur, pid, context, h):
    # Embedding NULLed only when the text actually changed: the next
    # `crm.embed backfill` (same sync run) re-embeds with the new context.
    cur.execute("""
        UPDATE crm.persons
           SET context = %s, context_inputs_hash = %s, context_at = now(),
               embedding = CASE WHEN context IS DISTINCT FROM %s THEN NULL ELSE embedding END
         WHERE id = %s""", (context, h, context, pid))


def run(limit: int, max_usd: float, dry_run: bool) -> int:
    stats = {"dropped": 0, "candidates": 0, "unchanged": 0, "thin": 0, "written": 0, "none": 0, "errors": 0}
    params = ineligible_params()
    with connect() as conn, conn.cursor() as cur:
        if not dry_run:  # people who left the eligible set keep no stale note
            cur.execute(DROP_INELIGIBLE_SQL, params)
            stats["dropped"] = cur.rowcount
            conn.commit()
        cur.execute(CANDIDATES_SQL, params | {"limit": limit})
        ids = [r[0] for r in cur.fetchall()]
        stats["candidates"] = len(ids)
        writer = None
        for pid in ids:
            g = gather(cur, pid)
            if g is None:
                continue
            inputs, p = g["inputs"], g["person"]
            h = inputs_hash(inputs)
            if h == p["context_inputs_hash"]:
                stats["unchanged"] += 1
                if not dry_run:  # stamp so it leaves the candidate set
                    cur.execute("UPDATE crm.persons SET context_at = now() WHERE id = %s", (pid,))
                continue
            if too_thin(inputs):
                stats["thin"] += 1
                if not dry_run:
                    _save(cur, pid, None, h)
                continue
            if dry_run:
                stats["written"] += 1
                continue
            if writer is None:
                if not os.environ.get("ANTHROPIC_API_KEY"):
                    print("person_context: ANTHROPIC_API_KEY not set; stopping")
                    break
                writer = Writer(max_usd)
            if not writer.budget_left():
                print(f"person_context: spend cap ${max_usd:.2f} reached; stopping")
                break
            try:
                ctx = writer.write(inputs)
            except Exception as e:  # one bad call never sinks the batch
                stats["errors"] += 1
                print(f"person_context: person {pid} failed: {type(e).__name__}: {e}")
                continue
            _save(cur, pid, ctx, h)
            stats["written" if ctx else "none"] += 1
            conn.commit()
        conn.commit()
    spent = f"${writer.spent:.3f} over {writer.calls} calls" if writer else "$0"
    print(f"person_context: {stats} spent {spent}{' (dry run)' if dry_run else ''}")
    return 1 if stats["errors"] and not stats["written"] else 0


def show(pid: int) -> None:
    with connect() as conn, conn.cursor() as cur:
        g = gather(cur, pid)
        if g is None:
            print("no such (non-excluded) person")
            return
        print(json.dumps(g["inputs"], default=str, indent=1))
        print("\ncurrent context:\n" + (g["person"].get("context") or "(none)"))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--limit", type=int, default=int(os.environ.get("CRM_CONTEXT_LIMIT", 400)))
    r.add_argument("--max-usd", type=float, default=float(os.environ.get("CRM_CONTEXT_MAX_USD", 1.0)))
    r.add_argument("--dry-run", action="store_true")
    s = sub.add_parser("show")
    s.add_argument("person_id", type=int)
    a = ap.parse_args()
    if a.cmd == "run":
        sys.exit(run(a.limit, a.max_usd, a.dry_run))
    show(a.person_id)


if __name__ == "__main__":
    main()
