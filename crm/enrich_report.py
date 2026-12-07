"""Enrichment telemetry — success / efficiency / cost, computed live.

No new tables: every number is derived from the stamps the enrichment
modules already write —
  * Minerva:  persons.agentcash_attempted_at + enrichment_source LIKE
              '%agentcash_minerva%'. Batch boundaries aren't stored, so
              window cost is estimated as ceil(attempts/200) × $0.05.
              (A person re-attempted later who matched in an EARLIER run
              counts as a window match — rare, refresh runs only.)
  * Exa:      persons.raw->'exa_judge' (attempted_at, accepted, searches,
              judge_calls) — exact per-person outcomes and Exa spend.
  * Company:  companies.agentcash_attempted_at + raw ? 'companyenrich'
              ($0.06 per attempt — matches the module's conservative
              accounting).
  * Wallet:   `agentcash balance` (authoritative — but a near-zero read
              against a healthy prior snapshot is retried and, if it
              persists, flagged as suspect rather than "wallet low").
Judge (Claude) spend is estimated at $0.0035/call from calibration; the
per-person judge_calls counts are exact.

Backlog numbers reuse the modules' own selectors, so "backlog" always
means exactly what the next scheduled run would do.

Modes:
    python -m crm.enrich_report                  # human-readable report
    python -m crm.enrich_report --json           # one JSON object
    python -m crm.enrich_report --daily PATH     # append JSON to PATH,
                                                 # print a Telegram-sized
                                                 # digest to stdout
Meant to run once a day from the sync; the snapshots accumulate in the
JSONL file for week-over-week trends.

`--daily` exits FLAGGED_EXIT (10) when the digest carries flags and 0 when it
is all-green, so the caller can route the two differently without parsing the
text — e.g. a healthy digest goes to Telegram only and only a flagged one
also gets an email. Any other non-zero is a real failure.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import subprocess
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

from crm.db import connect
from crm import enrich_agentcash, enrich_exa
from crm.enrich_companies_agentcash import select_companies
from crm.agentcash_cli import AGENTCASH

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

ALL_TIME = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)   # the lifetime window
COST_EXA_SEARCH = 0.01
COST_JUDGE_CALL_EST = 0.0035
COST_MINERVA_CALL = 0.05
MINERVA_BATCH = 200
COST_COMPANY_CALL = 0.06

# The "do I need to improve the system?" thresholds. Sample-size guarded —
# flags only fire once a window has enough attempts to mean something.
FLAG_MIN_ATTEMPTS = 25
FLAG_EXA_ACCEPT_LOW = 0.40
FLAG_NO_RESULTS_HIGH = 0.25

# A near-zero balance read against a healthy prior snapshot is more likely an
# API misread than a real drain (a steady-state sync spends little per day, and
# the balance endpoint has been seen to return a false $0 for a funded wallet).
# Retry once, and if it persists flag "balance read suspect" instead of
# "wallet low".
BAL_NEAR_ZERO = 1.00
BAL_PLAUSIBLE_PRIOR = 10.00
BAL_RETRY_SEC = 30

# `--daily` exit code meaning "the digest has flags" — see the module docstring.
FLAGGED_EXIT = 10


UNIVERSE_SQL = """
WITH universe AS (
    SELECT p.id, p.linkedin_url, p.title,
           COALESCE(p.location_city, p.location_region, p.location_country) AS loc
    FROM crm.persons p
    LEFT JOIN crm.person_meeting_stats ms ON ms.person_id = p.id
    WHERE COALESCE(p.exclude_from_crm, FALSE) = FALSE
      AND (
           COALESCE(ms.meeting_count, 0) > 0
           OR EXISTS (SELECT 1 FROM crm.email_participants ep
                      JOIN crm.emails e ON e.id = ep.email_id
                      WHERE ep.person_id = p.id AND e.direction = 'sent')
      )
)
SELECT count(*),
       count(linkedin_url) FILTER (WHERE linkedin_url <> ''),
       count(loc),
       count(title) FILTER (WHERE title <> '')
FROM universe
"""

EXA_WINDOW_SQL = """
SELECT
    count(*)                                            AS attempts,
    count(*) FILTER (WHERE (raw #>> '{exa_judge,accepted}')::boolean) AS accepted,
    -- judge_calls = 0 means Exa returned nothing to judge (the module's
    -- "no_results" outcome).
    count(*) FILTER (WHERE (raw #>> '{exa_judge,judge_calls}')::int = 0) AS no_results,
    COALESCE(sum((raw #>> '{exa_judge,searches}')::int), 0)    AS searches,
    COALESCE(sum((raw #>> '{exa_judge,judge_calls}')::int), 0) AS judge_calls
FROM crm.persons
WHERE raw ? 'exa_judge'
  AND (raw #>> '{exa_judge,attempted_at}')::timestamptz >= %s
"""

MINERVA_WINDOW_SQL = """
SELECT count(*),
       count(*) FILTER (WHERE enrichment_source LIKE '%%agentcash_minerva%%')
FROM crm.persons
WHERE agentcash_attempted_at >= %s
"""

COMPANY_WINDOW_SQL = """
SELECT count(*),
       count(*) FILTER (WHERE raw ? 'companyenrich')
FROM crm.companies
WHERE agentcash_attempted_at >= %s
"""


def wallet_balance() -> float | None:
    try:
        out = subprocess.run(
            [*AGENTCASH, "balance"],
            capture_output=True, timeout=90,
        )
        data = json.loads(out.stdout.decode("utf-8", errors="replace").strip())
        return float(data["data"]["balance"])
    except Exception:
        return None


def last_wallet(path: Path) -> float | None:
    """wallet_usd from the newest snapshot in the metrics file, if any."""
    try:
        with path.open("rb") as f:
            return json.loads(f.readlines()[-1]).get("wallet_usd")
    except Exception:
        return None


def _window(cur, since: dt.datetime) -> dict:
    cur.execute(EXA_WINDOW_SQL, (since,))
    ea, eacc, enores, esearch, ejudge = cur.fetchone()
    cur.execute(MINERVA_WINDOW_SQL, (since,))
    ma, mm = cur.fetchone()
    cur.execute(COMPANY_WINDOW_SQL, (since,))
    ca, cm = cur.fetchone()
    exa_cost = esearch * COST_EXA_SEARCH
    judge_cost = ejudge * COST_JUDGE_CALL_EST
    minerva_cost = math.ceil(ma / MINERVA_BATCH) * COST_MINERVA_CALL if ma else 0.0
    company_cost = ca * COST_COMPANY_CALL
    fills = eacc + mm          # accepted person-fills (companies tracked apart)
    person_spend = exa_cost + judge_cost + minerva_cost
    spend = person_spend + company_cost
    return {
        "exa": {"attempts": ea, "accepted": eacc, "no_results": enores,
                "searches": esearch, "judge_calls": ejudge,
                "accept_rate": round(eacc / ea, 3) if ea else None,
                "cost_usd": round(exa_cost + judge_cost, 3)},
        "minerva": {"attempts": ma, "matched": mm,
                    "match_rate": round(mm / ma, 3) if ma else None,
                    "cost_usd_est": round(minerva_cost, 3)},
        "companies": {"attempts": ca, "matched": cm,
                      "match_rate": round(cm / ca, 3) if ca else None,
                      "cost_usd": round(company_cost, 3)},
        "spend_usd_est": round(spend, 3),
        "person_fills": fills,
        "usd_per_person_fill": round(person_spend / fills, 4) if fills else None,
    }


def collect(prev_balance: float | None = None) -> dict:
    now = dt.datetime.now(dt.timezone.utc)
    with connect() as conn, conn.cursor() as cur:
        cur.execute(UNIVERSE_SQL)
        total, with_li, with_loc, with_title = cur.fetchone()
        windows = {
            "d1": _window(cur, now - dt.timedelta(days=1)),
            "d7": _window(cur, now - dt.timedelta(days=7)),
            "all_time": _window(cur, ALL_TIME),
        }
        backlog = {
            "exa": len(enrich_exa.select_persons(cur, None, None, 0)),
            "minerva": len(enrich_agentcash.select_persons(cur, None, None, 0)),
            "companies": len(select_companies(cur, None, None, 1)),
        }
    bal = wallet_balance()
    bal_suspect = False
    if (bal is not None and bal <= BAL_NEAR_ZERO
            and (prev_balance or 0) >= BAL_PLAUSIBLE_PRIOR):
        time.sleep(BAL_RETRY_SEC)
        reread = wallet_balance()
        if reread is not None:
            bal = reread
        bal_suspect = bal <= BAL_NEAR_ZERO
    burn7 = windows["d7"]["spend_usd_est"]
    runway_days = round(bal / (burn7 / 7)) if bal and burn7 else None

    # Flag text is written to be read on a phone by someone who does not hold
    # the rung names in their head: name the symptom and the gesture, never
    # the provider. Nothing parses these strings.
    flags = []
    d7 = windows["d7"]["exa"]
    if d7["attempts"] >= FLAG_MIN_ATTEMPTS:
        if (d7["accept_rate"] or 0) < FLAG_EXA_ACCEPT_LOW:
            flags.append(
                f"Only {d7['accept_rate']:.0%} of LinkedIn searches found their "
                f"person this week (want {FLAG_EXA_ACCEPT_LOW:.0%}+) — the "
                f"search queries or the judge need tuning")
        if d7["attempts"] and d7["no_results"] / d7["attempts"] > FLAG_NO_RESULTS_HIGH:
            flags.append(
                f"{d7['no_results'] / d7['attempts']:.0%} of LinkedIn searches "
                f"came back with nothing at all this week (want under "
                f"{FLAG_NO_RESULTS_HIGH:.0%}) — the queries are probably wrong")
    if bal is not None and bal < 3:
        if bal_suspect:
            flags.append(
                f"The wallet reads ${bal:.2f} but held ${prev_balance:.2f} "
                f"yesterday — almost certainly a bad read from the payment "
                f"service, not a real drain. Check before topping up")
        else:
            flags.append(
                f"The enrichment wallet is down to ${bal:.2f} — top it up or "
                f"the paid lookups stop running")

    def pct(n: int) -> float:     # a fresh install has no one to cover yet
        return round(100 * n / total, 1) if total else 0.0

    return {
        "ts": now.isoformat(timespec="seconds"),
        "coverage": {
            "universe": total,
            "linkedin": with_li, "linkedin_pct": pct(with_li),
            "location": with_loc, "location_pct": pct(with_loc),
            "title": with_title, "title_pct": pct(with_title),
        },
        "windows": windows,
        "backlog": backlog,
        "wallet_usd": bal,
        "runway_days_est": runway_days,
        "flags": flags,
    }


# ---------------------------------------------------------------------------
# rendering
# ---------------------------------------------------------------------------
def render_text(m: dict) -> str:
    c, out = m["coverage"], []
    out.append(f"Enrichment report — {m['ts']}")
    out.append(f"coverage: {c['universe']:,} interacted people | "
               f"linkedin {c['linkedin_pct']}% | location {c['location_pct']}% | "
               f"title {c['title_pct']}%")
    for label, w in (("24h", m["windows"]["d1"]), ("7d", m["windows"]["d7"]),
                     ("all time", m["windows"]["all_time"])):
        e, mv, co = w["exa"], w["minerva"], w["companies"]
        out.append(
            f"{label:>9}: exa {e['accepted']}/{e['attempts']} acc"
            + (f" ({e['accept_rate']:.0%})" if e["accept_rate"] is not None else "")
            + f", minerva {mv['matched']}/{mv['attempts']}"
            + f", companies {co['matched']}/{co['attempts']}"
            + f" | ${w['spend_usd_est']:.2f}"
            + (f" | ${w['usd_per_person_fill']:.3f}/fill"
               if w["usd_per_person_fill"] else "")
        )
    b = m["backlog"]
    out.append(f"backlog: exa {b['exa']}, "
               f"minerva {b['minerva']}, companies {b['companies']}")
    bal = m["wallet_usd"]
    out.append(f"wallet: {'$%.2f' % bal if bal is not None else 'unknown'}"
               + (f" (~{m['runway_days_est']}d runway at 7d burn)"
                  if m["runway_days_est"] else ""))
    for f in m["flags"]:
        out.append(f"⚠ {f}")
    if not m["flags"]:
        out.append("no flags — system healthy")
    return "\n".join(out)


def _hit_rate(matched: int, attempts: int, noun: str, verb: str) -> str:
    """"5 of 12 searches found their person" — or "no searches run" on a day
    with none, because a bare "0/0" reads as a failure when it isn't."""
    return (f"{matched} of {attempts} {noun} {verb}" if attempts
            else f"no {noun} run")


def render_digest(m: dict) -> str:
    """The daily Telegram digest, for a phone screen and a reader who doesn't
    hold the rung names in their head (to most readers only the dollar figure
    and the days left mean anything at a glance). Verdict first, money
    second — those are the two lines that ever change a decision — then the
    working numbers under labels that say what each rung does rather than which
    provider does it. `render_text` stays the technical view for a session.
    """
    c, d1, b = m["coverage"], m["windows"]["d1"], m["backlog"]
    e, mv, co = d1["exa"], d1["minerva"], d1["companies"]
    bal, days = m["wallet_usd"], m["runway_days_est"]

    money = f"Money: ${d1['spend_usd_est']:.2f} spent in the last 24h · wallet "
    money += f"${bal:.2f}" if bal is not None else "balance unknown"
    if days:
        money += f", about {days} days left at that rate"

    lines = ["✅ Enrichment is healthy — nothing here needs you."] if not m["flags"] else (
        [f"⚠️ Enrichment — {len(m['flags'])} thing"
         f"{'' if len(m['flags']) == 1 else 's'} to look at:"]
        + [f"• {f}." for f in m["flags"]]
    )
    lines += [
        "",
        money,
        "Last 24h: "
        + _hit_rate(e["accepted"], e["attempts"],
                    "LinkedIn searches", "found their person")
        + " · " + _hit_rate(mv["matched"], mv["attempts"],
                            "paid lookups", "matched a person")
        + " · " + _hit_rate(co["matched"], co["attempts"],
                            "company lookups", "matched"),
        f"Still queued: {b['exa']:,} needing a LinkedIn search · "
        f"{b['minerva']:,} needing a paid lookup · {b['companies']:,} companies",
        f"How filled-in the CRM is, across the {c['universe']:,} people we've "
        f"met or emailed: {c['linkedin_pct']:.0f}% have a LinkedIn, "
        f"{c['location_pct']:.0f}% a location, {c['title_pct']:.0f}% a job title",
    ]
    return "\n".join(lines)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--json", action="store_true", help="print one JSON object")
    p.add_argument("--daily", metavar="JSONL",
                   help="append JSON snapshot to this file, print the digest")
    args = p.parse_args()

    m = collect(prev_balance=last_wallet(Path(args.daily)) if args.daily else None)
    if args.daily:
        path = Path(args.daily)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as f:
            f.write(json.dumps(m) + "\n")
        print(render_digest(m))
        if m["flags"]:
            sys.exit(FLAGGED_EXIT)
    elif args.json:
        print(json.dumps(m, indent=2))
    else:
        print(render_text(m))


if __name__ == "__main__":
    main()
