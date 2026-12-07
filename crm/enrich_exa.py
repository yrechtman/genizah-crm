"""Exa person enrichment with an LLM judge — the waterfall's second rung.

Why this exists:
  * Identity-graph providers (the first rung, crm.enrich_agentcash) miss
    many of the people an investor meets most — young founders at fresh
    domains, whose work email resolves to nothing yet.
  * Exa's person index is a fresh LinkedIn crawl searched by name+context
    (not by email), so it finds those profiles: linkedin_url, location,
    title and work history, at $0.01/search via AgentCash (stableenrich).

Why the judge:
  * Exa returns *candidates*, and same-name / same-company-name collisions
    are real (e.g. acme-ai.com vs acmeai.com vs an unrelated "Acme AI" in
    another city — three different entities). A small Claude call validates
    the candidate against what the CRM knows before anything is written.
  * Judge rules live in crm/prompts/enrich_exa_judge.md. Two hard rules:
    person-identity and company-identity are separate claims, and company
    facts transfer only on an EXACT domain match.

Mechanics (mirrors crm.enrich_agentcash):
  * COALESCE-only writes — manual and earlier-rung fields win; Exa only
    fills NULL slots. Human overrides are never clobbered.
  * Attempts are stamped in raw->'exa_judge'->>'attempted_at' (matches
    AND misses) so runs never re-spend; --refresh-days re-opens old
    attempts. No DDL needed — the stamp lives in persons.raw.
  * Selection = interacted persons only (met, or we wrote to them — the
    same bar notion_sync uses to create Notion rows), non-excluded, not a
    colleague (crm.config team_domains), with a resolvable email or a known
    linkedin_url, and a real gap in linkedin_url / title / location.
  * If the judged linkedin_url already belongs to another person row, the
    rows are merged via crm.merge_persons (same as the Minerva path).
  * Paid from the operator's AgentCash wallet (agentcash CLI subprocess,
    tempfile stdout capture — the 64KB pipe truncation applies here too).

Usage:
    python -m crm.enrich_exa --smoke                 # live judge, canned Exa data, no DB/spend
    python -m crm.enrich_exa --dry-run               # preview selection, no calls
    python -m crm.enrich_exa --limit 10              # calibration run
    python -m crm.enrich_exa --person-id 123         # one person, even if attempted
    python -m crm.enrich_exa --min-meetings 0 --max-cost-usd 0.50 --judge-cap-usd 0.25
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from dotenv import load_dotenv
from psycopg.types.json import Jsonb

from crm import normalize as N
from crm.db import connect
from crm.enrich_agentcash import ROLE_EMAIL_REGEX, find_linkedin_twin, team_domains
from crm.agentcash_cli import AGENTCASH

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

EXA_URL = "https://stableenrich.dev/api/exa/search"
COST_PER_SEARCH = 0.01          # USD, fixed per Exa search
SUBPROCESS_TIMEOUT = 120

JUDGE_MODEL = "claude-haiku-5-5"
JUDGE_MAX_TOKENS = 1024
MODEL_PRICES = {JUDGE_MODEL: (0.10, 0.50)}   # $/MTok in, out
PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "enrich_exa_judge.md"

JUDGE_SCHEMA = {
    "type": "object",
    "properties": {
        "person_match":       {"type": "boolean"},
        "confidence":         {"type": "number"},
        "matched_url":        {"type": ["string", "null"]},
        "title":              {"type": ["string", "null"]},
        "company_name":       {"type": ["string", "null"]},
        "location_city":      {"type": ["string", "null"]},
        "location_region":    {"type": ["string", "null"]},
        "location_country":   {"type": ["string", "null"]},
        "company_verified":   {"type": "boolean"},
        "needs_domain_check": {"type": "boolean"},
        "not_a_human":        {"type": "boolean"},
        "reason":             {"type": "string"},
    },
    "required": [
        "person_match", "confidence", "matched_url", "title", "company_name",
        "location_city", "location_region", "location_country",
        "company_verified", "needs_domain_check", "not_a_human", "reason",
    ],
    "additionalProperties": False,
}


# ---------------------------------------------------------------------------
# selection
# ---------------------------------------------------------------------------
# Interacted persons only: a real meeting, or an email WE sent that includes
# them — the same bar notion_sync uses before creating a Notion row. The
# meeting count comes from the person_meeting_stats matview (refreshed at the
# end of each sync cycle, so a brand-new person can lag one cycle — the
# engaged-email EXISTS catches most of those, the rest are picked up next run).
SELECT_SQL = f"""
SELECT
    p.id,
    p.name,
    p.title,
    p.company_domain,
    p.company_name,
    p.linkedin_url,
    (SELECT c.email FROM crm.contacts c
     WHERE c.person_id = p.id
       AND c.email !~* '{ROLE_EMAIL_REGEX}'
     ORDER BY
       CASE WHEN c.email ~ '@(gmail|yahoo|hotmail|outlook|icloud|me|mac|aol|proton.?|pm|fastmail|hey|duck)\\.com$'
            THEN 1 ELSE 0 END,
       c.last_seen_at DESC NULLS LAST,
       c.email
     LIMIT 1) AS best_email,
    COALESCE(ms.meeting_count, 0) AS meeting_count
FROM crm.persons p
LEFT JOIN crm.person_meeting_stats ms ON ms.person_id = p.id
WHERE COALESCE(p.exclude_from_crm, FALSE) = FALSE
  AND p.name IS NOT NULL AND p.name <> ''
  AND p.name ~ ' '
  AND p.name NOT IN ('the office', 'office', 'team', 'hq')
  AND NOT (COALESCE(p.company_domain, '') = ANY(%(team_domains)s::text[]))
  AND (
        p.linkedin_url IS NULL OR p.linkedin_url = ''
     OR p.title IS NULL OR p.title = ''
     OR (p.location_city IS NULL AND p.location_region IS NULL
         AND p.location_country IS NULL)
  )
  AND {{attempted_clause}}
  AND (
       COALESCE(ms.meeting_count, 0) > 0
       OR EXISTS (
         SELECT 1 FROM crm.email_participants ep
         JOIN crm.emails e ON e.id = ep.email_id
         WHERE ep.person_id = p.id AND e.direction = 'sent'
       )
  )
  AND (
       EXISTS (
         SELECT 1 FROM crm.contacts c
         WHERE c.person_id = p.id AND c.email !~* '{ROLE_EMAIL_REGEX}'
       )
       OR (p.linkedin_url IS NOT NULL AND p.linkedin_url <> '')
  )
ORDER BY COALESCE(ms.meeting_count, 0) DESC, p.id
{{limit_clause}}
"""

SELECT_ONE_SQL = """
SELECT p.id, p.name, p.title, p.company_domain, p.company_name, p.linkedin_url,
       (SELECT c.email FROM crm.contacts c WHERE c.person_id = p.id
        ORDER BY c.last_seen_at DESC NULLS LAST LIMIT 1) AS best_email,
       COALESCE(ms.meeting_count, 0) AS meeting_count
FROM crm.persons p
LEFT JOIN crm.person_meeting_stats ms ON ms.person_id = p.id
WHERE p.id = %s
"""

ATTEMPTED_PATH_SQL = "(p.raw #>> '{exa_judge,attempted_at}')"


def _row_to_dict(row) -> dict:
    (pid, name, title, dom, comp, li, email, mc) = row
    return {
        "person_id": pid, "name": name, "title": title,
        "company_domain": dom, "company_name": comp, "linkedin_url": li,
        "email": email, "meeting_count": mc,
    }


def select_persons(cur, limit: int | None, refresh_days: int | None,
                   min_meetings: int) -> list[dict]:
    if refresh_days is None:
        attempted_clause = f"{ATTEMPTED_PATH_SQL} IS NULL"
    else:
        attempted_clause = (
            f"({ATTEMPTED_PATH_SQL} IS NULL OR "
            f"{ATTEMPTED_PATH_SQL}::timestamptz < now() - interval '{int(refresh_days)} days')"
        )
    limit_clause = f"LIMIT {int(limit)}" if limit else ""
    cur.execute(SELECT_SQL.format(attempted_clause=attempted_clause,
                                  limit_clause=limit_clause),
                {"team_domains": team_domains()})
    return [d for d in map(_row_to_dict, cur.fetchall())
            if d["meeting_count"] >= min_meetings]


# ---------------------------------------------------------------------------
# Exa via AgentCash subprocess
# ---------------------------------------------------------------------------
def _agentcash_fetch(url: str, body: dict) -> dict:
    """POST via the agentcash CLI — stdout to a tempfile (64KB pipe truncation)."""
    out_fd, out_path = tempfile.mkstemp(suffix=".json", prefix="agentcash_")
    err_fd, err_path = tempfile.mkstemp(suffix=".log", prefix="agentcash_")
    try:
        with os.fdopen(out_fd, "wb") as out_f, os.fdopen(err_fd, "wb") as err_f:
            result = subprocess.run(
                [*AGENTCASH, "fetch", url,
                 "--method", "POST", "--body", json.dumps(body)],
                stdout=out_f, stderr=err_f, timeout=SUBPROCESS_TIMEOUT,
            )
        with open(out_path, "rb") as f:
            stdout_text = f.read().decode("utf-8", errors="replace")
        if result.returncode != 0:
            with open(err_path, "rb") as f:
                stderr_text = f.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                f"agentcash CLI failed (rc={result.returncode}):\n"
                f"STDOUT: {stdout_text[:500]}\nSTDERR: {stderr_text[:500]}"
            )
    finally:
        for path in (out_path, err_path):
            try:
                os.unlink(path)
            except OSError:
                pass
    parsed = json.loads(stdout_text.strip())
    if not parsed.get("success"):
        raise RuntimeError(f"agentcash CLI returned failure: {parsed}")
    return parsed.get("data", {})


FREEMAIL_RE = re.compile(
    r"@(gmail|yahoo|hotmail|outlook|icloud|me|mac|aol|protonmail|proton|pm|"
    r"fastmail|hey|duck|gmx|msn|live|mail)\.\w+$", re.I)


def _person_query(row: dict) -> str:
    context = ""
    li = row.get("linkedin_url")
    if li:
        context = li  # exact profile — used to fill location/title gaps
    elif row.get("company_domain"):
        context = row["company_domain"]
    elif row.get("company_name"):
        context = row["company_name"]
    elif row.get("email") and "@" in (row.get("email") or ""):
        dom = row["email"].split("@", 1)[1]
        if not FREEMAIL_RE.search("@" + dom):
            context = dom
    return f'"{row["name"]}" {context} LinkedIn'.replace("  ", " ")


def exa_person_search(row: dict) -> dict:
    return _agentcash_fetch(EXA_URL, {
        "query": _person_query(row),
        "numResults": 5,
        "category": "people",
    })


def exa_domain_search(domain: str) -> dict:
    return _agentcash_fetch(EXA_URL, {
        "query": f"{domain} company founders team",
        "numResults": 4,
    })


def condense_results(data: dict, max_chars: int = 7000) -> list[dict]:
    """Shrink Exa results to what the judge needs."""
    out = []
    for r in (data.get("results") or [])[:6]:
        item: dict = {"url": r.get("url"), "title": r.get("title")}
        ents = r.get("entities") or []
        props = (ents[0].get("properties") if ents else None) or {}
        if props:
            item["name"] = props.get("name")
            item["location"] = props.get("location")
            item["work_history"] = [
                {
                    "title": w.get("title"),
                    "company": (w.get("company") or {}).get("name"),
                    "from": (w.get("dates") or {}).get("from"),
                    "to": (w.get("dates") or {}).get("to"),
                    "location": w.get("location"),
                }
                for w in (props.get("workHistory") or [])[:4]
            ]
            item["education"] = [
                (e.get("institution") or {}).get("name")
                for e in (props.get("educationHistory") or [])[:2]
            ]
        out.append(item)
    # crude size guard — drop trailing candidates rather than truncating JSON
    while out and len(json.dumps(out)) > max_chars:
        out.pop()
    return out


# ---------------------------------------------------------------------------
# judge
# ---------------------------------------------------------------------------
class JudgeCap(Exception):
    ...


class Judge:
    def __init__(self, cap_usd: float | None) -> None:
        import anthropic
        self.client = anthropic.Anthropic()
        self.cap_usd = cap_usd
        self.spent = 0.0
        self.calls = 0

    def verdict(self, known: dict, person_results: list[dict],
                domain_results: list[dict] | None) -> dict:
        if self.cap_usd is not None and self.spent >= self.cap_usd:
            raise JudgeCap()
        payload = {"known": known, "exa_person_results": person_results}
        if domain_results is not None:
            payload["exa_domain_results"] = domain_results
        output_config = {"format": {"type": "json_schema", "schema": JUDGE_SCHEMA}}
        kwargs = dict(
            model=JUDGE_MODEL,
            max_tokens=JUDGE_MAX_TOKENS,
            thinking={"type": "disabled"},  # haiku-5-5 thinks by default; these are one-shot judges
            system=PROMPT_PATH.read_text(),
            messages=[{"role": "user",
                       "content": json.dumps(payload, ensure_ascii=False, default=str)}],
        )
        try:
            resp = self.client.messages.create(output_config=output_config, **kwargs)
        except TypeError:  # older SDK without typed kwarg
            resp = self.client.messages.create(extra_body={"output_config": output_config},
                                               **kwargs)
        pin, pout = MODEL_PRICES[JUDGE_MODEL]
        self.spent += resp.usage.input_tokens / 1e6 * pin \
            + resp.usage.output_tokens / 1e6 * pout
        self.calls += 1
        text = next((b.text for b in resp.content if b.type == "text"), "")
        return json.loads(text)


# ---------------------------------------------------------------------------
# write-back (COALESCE-only; mirrors crm.enrich_agentcash)
# ---------------------------------------------------------------------------
UPDATE_PERSON_SQL = """
UPDATE crm.persons SET
    title            = COALESCE(title,            %(title)s),
    company_name     = COALESCE(company_name,     %(company_name)s),
    location_city    = COALESCE(location_city,    %(location_city)s),
    location_region  = COALESCE(location_region,  %(location_region)s),
    location_country = COALESCE(location_country, %(location_country)s),
    linkedin_url     = COALESCE(linkedin_url,     %(linkedin_url)s),
    enriched_at      = COALESCE(enriched_at, now()),
    enrichment_source = CASE
        WHEN enrichment_source IS NULL THEN 'exa_judge'
        WHEN enrichment_source LIKE '%%exa_judge%%' THEN enrichment_source
        ELSE enrichment_source || '+exa_judge'
    END,
    raw = COALESCE(raw, '{}'::jsonb) || jsonb_build_object('exa_judge', %(stamp)s::jsonb)
WHERE id = %(person_id)s
"""

STAMP_ONLY_SQL = """
UPDATE crm.persons
SET raw = COALESCE(raw, '{}'::jsonb) || jsonb_build_object('exa_judge', %s::jsonb)
WHERE id = %s
"""


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def write_result(cur, row: dict, verdict: dict | None, accepted: bool,
                 searches: int, judge_calls: int) -> int:
    """Write a judged result (or a miss). Returns final person id."""
    stamp = {
        "attempted_at": _now_iso(),
        "person_match": bool(verdict and verdict.get("person_match")),
        "accepted": accepted,
        "confidence": (verdict or {}).get("confidence"),
        "matched_url": (verdict or {}).get("matched_url"),
        "reason": ((verdict or {}).get("reason") or "")[:300],
        "searches": searches,
        "judge_calls": judge_calls,
    }
    final_id = row["person_id"]
    if not accepted:
        cur.execute(STAMP_ONLY_SQL, (Jsonb(stamp), final_id))
        return final_id

    li = N.linkedin_url(verdict.get("matched_url"))
    if li:
        twin = find_linkedin_twin(cur, li, final_id)
        if twin is not None:
            cur.execute("SELECT crm.merge_persons(%s, %s)", (twin, final_id))
            final_id = twin
    company_name = verdict.get("company_name") if verdict.get("company_verified") else None
    cur.execute(UPDATE_PERSON_SQL, {
        "person_id": final_id,
        "title": verdict.get("title"),
        "company_name": company_name,
        "location_city": verdict.get("location_city"),
        "location_region": verdict.get("location_region"),
        "location_country": verdict.get("location_country"),
        "linkedin_url": li,
        "stamp": Jsonb(stamp | {"verdict": {
            k: verdict.get(k) for k in ("title", "company_name", "company_verified")
        }}),
    })
    return final_id


# ---------------------------------------------------------------------------
# per-person pipeline
# ---------------------------------------------------------------------------
def enrich_one(row: dict, judge: Judge, spend_state: dict,
               max_cost_usd: float | None, confidence: float,
               verbose: bool = False) -> tuple[str, dict | None, int, int]:
    """Returns (outcome, verdict, searches, judge_calls).
    outcome ∈ accepted | rejected | no_results | cost_capped"""
    if max_cost_usd is not None and spend_state["usd"] + COST_PER_SEARCH > max_cost_usd:
        return "cost_capped", None, 0, 0
    data = exa_person_search(row)
    spend_state["usd"] += COST_PER_SEARCH
    searches, judge_calls = 1, 0
    person_results = condense_results(data)
    if not person_results:
        return "no_results", None, searches, judge_calls

    known = {
        "name": row["name"], "emails": [e for e in [row.get("email")] if e],
        "company_domain": row.get("company_domain"),
        "company_name": row.get("company_name"),
        "linkedin_url": row.get("linkedin_url"),
        "meeting_count": row.get("meeting_count"),
    }
    verdict = judge.verdict(known, person_results, None)
    judge_calls += 1
    if verbose:
        print(f"      judge: match={verdict.get('person_match')} "
              f"conf={verdict.get('confidence')} {verdict.get('reason','')[:80]}")

    if (verdict.get("needs_domain_check") and row.get("company_domain")
            and not verdict.get("not_a_human")):
        if max_cost_usd is None or spend_state["usd"] + COST_PER_SEARCH <= max_cost_usd:
            ddata = exa_domain_search(row["company_domain"])
            spend_state["usd"] += COST_PER_SEARCH
            searches += 1
            verdict = judge.verdict(known, person_results, condense_results(ddata))
            judge_calls += 1
            if verbose:
                print(f"      judge2: match={verdict.get('person_match')} "
                      f"conf={verdict.get('confidence')} {verdict.get('reason','')[:80]}")

    accepted = bool(verdict.get("person_match")) \
        and float(verdict.get("confidence") or 0) >= confidence \
        and not verdict.get("not_a_human")
    return ("accepted" if accepted else "rejected"), verdict, searches, judge_calls


# ---------------------------------------------------------------------------
# smoke test — live judge on canned Exa data; no DB, no Exa spend
# ---------------------------------------------------------------------------
# Fictional people and companies; the shapes mirror real Exa results.
SMOKE_CASES = [
    {
        # A clear match: the work-email domain's company is the candidate's
        # current employer. The same-surname profile abroad is a distractor.
        "row": {"person_id": 0, "name": "Jane Sample", "title": None,
                "company_domain": "example.com", "company_name": None,
                "linkedin_url": None, "email": "jane@example.com", "meeting_count": 1},
        "results": [
            {"url": "https://linkedin.com/in/jane-sample-example", "title": "Jane Sample",
             "name": "Jane Sample", "location": "New York, New York, United States",
             "work_history": [
                 {"title": "Product Manager", "company": "Example Corp",
                  "from": "2023-02-01", "to": None, "location": "New York City Metropolitan Area"},
                 {"title": "Analyst", "company": "Acme Consulting",
                  "from": "2020-08-01", "to": "2023-02-01", "location": None}],
             "education": ["Example State University", "Example Business School"]},
            {"url": "https://linkedin.com/in/janet-sample-example", "title": "Janet Sample",
             "name": "Janet Sample", "location": "Greater Manchester",
             "work_history": [{"title": "Consultant", "company": "Sample Talent Partners",
                               "from": "2015-05-01", "to": None, "location": None}],
             "education": ["Example University"]},
        ],
        "expect_match": True,
    },
    {
        # The calibration trap: same-name confusion + near-miss company names.
        # Correct behavior: match the person only with plausible corroboration,
        # and do NOT claim the other city's "Acme AI" for an acme-ai.ca domain.
        "row": {"person_id": 0, "name": "Jordan Sample", "title": None,
                "company_domain": "acme-ai.ca", "company_name": None,
                "linkedin_url": None, "email": None, "meeting_count": 0},
        "results": [
            {"url": "https://linkedin.com/in/jordan-sample-example", "title": "Jordan Sample",
             "name": "Jordan Sample", "location": "Toronto, Ontario, Canada",
             "work_history": [{"title": "Owner", "company": "Example Bakery",
                               "from": "2018-04-01", "to": None, "location": None}],
             "education": ["Example University"]},
            {"url": "https://linkedin.com/in/jordan-example", "title": "Jordan Example",
             "name": "Jordan Example", "location": "Austin, Texas, United States",
             "work_history": [{"title": "Co-Founder and CTO", "company": "Acme AI",
                               "from": "2022-01-01", "to": None, "location": "Austin"}],
             "education": ["Example Institute of Technology"]},
        ],
        "expect_match": None,  # either verdict defensible; company_verified must be False
        "company_must_be_unverified": True,
    },
]


def run_smoke() -> None:
    judge = Judge(cap_usd=0.10)
    failures = 0
    for case in SMOKE_CASES:
        row = case["row"]
        known = {"name": row["name"], "emails": [e for e in [row.get("email")] if e],
                 "company_domain": row["company_domain"], "company_name": None,
                 "linkedin_url": None, "meeting_count": row["meeting_count"]}
        v = judge.verdict(known, case["results"], None)
        print(f"  {row['name']:<20} match={v['person_match']} conf={v['confidence']:.2f} "
              f"company_verified={v['company_verified']} url={v['matched_url']}")
        print(f"      reason: {v['reason'][:120]}")
        if case["expect_match"] is True and not v["person_match"]:
            print("      !! expected a match here"); failures += 1
        if case.get("company_must_be_unverified") and v["company_verified"]:
            print("      !! company_verified must be False on the near-miss domain"); failures += 1
    print(f"\nSmoke done. judge_calls={judge.calls} judge_spend=${judge.spent:.4f} "
          f"failures={failures}")
    sys.exit(1 if failures else 0)


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--min-meetings", type=int, default=1,
                   help="Skip persons with fewer than N meetings (0 = everyone "
                        "we interacted with; selection already requires met-or-wrote-to).")
    p.add_argument("--refresh-days", type=int, default=None)
    p.add_argument("--max-cost-usd", type=float, default=None,
                   help="Hard cap on Exa spend this run (judge spend capped separately).")
    p.add_argument("--judge-cap-usd", type=float, default=0.50,
                   help="Hard cap on judge (Claude) spend this run.")
    p.add_argument("--confidence", type=float, default=0.8)
    p.add_argument("--person-id", type=int, default=None,
                   help="Enrich one person by id, ignoring gaps/attempt stamps.")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--smoke", action="store_true",
                   help="Live judge on canned Exa fixtures; no DB, no Exa spend.")
    p.add_argument("--verbose", action="store_true")
    args = p.parse_args()

    if args.smoke:
        run_smoke()
        return
    if not os.environ.get("ANTHROPIC_API_KEY"):
        sys.exit("ANTHROPIC_API_KEY missing — the judge can't run.")

    with connect() as conn, conn.cursor() as cur:
        if args.person_id is not None:
            cur.execute(SELECT_ONE_SQL, (args.person_id,))
            r = cur.fetchone()
            if not r:
                sys.exit(f"person {args.person_id} not found")
            todo = [_row_to_dict(r)]
        else:
            todo = select_persons(cur, args.limit, args.refresh_days,
                                  args.min_meetings)
        est = len(todo) * COST_PER_SEARCH
        print(f"Selected {len(todo):,} persons "
              f"(≥ ${est:.2f} Exa @ ${COST_PER_SEARCH:.2f}/search + judge)")
        if args.dry_run:
            for row in todo[:25]:
                print(f"  p={row['person_id']:>6}  met={row['meeting_count']:>3}  "
                      f"{row['name']!r}  email={row.get('email')}  "
                      f"li={row.get('linkedin_url')}")
            if len(todo) > 25:
                print(f"  ... and {len(todo)-25} more")
            return
        if not todo:
            return

        judge = Judge(cap_usd=args.judge_cap_usd)
        spend = {"usd": 0.0}
        counts = {"accepted": 0, "rejected": 0, "no_results": 0, "errors": 0}
        consecutive_errors = 0
        for i, row in enumerate(todo, start=1):
            print(f"  [{i:>3}/{len(todo)}] {row['name']} "
                  f"({row.get('email') or row.get('linkedin_url')}) ...",
                  end=" ", flush=True)
            try:
                outcome, verdict, searches, jcalls = enrich_one(
                    row, judge, spend, args.max_cost_usd, args.confidence,
                    args.verbose)
                consecutive_errors = 0
            except JudgeCap:
                print(f"\nJudge cap reached (${judge.spent:.2f}). Stopping cleanly.")
                break
            except Exception as e:
                # No stamp — next run retries (errors here are usually
                # transient). The consecutive bound keeps a deterministic
                # failure from burning the whole cost cap in one run.
                counts["errors"] += 1
                consecutive_errors += 1
                print(f"\n    ERROR: {str(e)[:300]}\n  Continuing.")
                if consecutive_errors >= 3:
                    print("3 consecutive errors — aborting run.")
                    break
                continue
            if outcome == "cost_capped":
                print(f"\nExa cost cap reached (${spend['usd']:.2f}). Stopping cleanly.")
                break
            write_result(cur, row, verdict, outcome == "accepted",
                         searches, jcalls)
            conn.commit()
            counts[outcome] += 1
            v = verdict or {}
            print(f"{outcome}"
                  + (f"  → {v.get('matched_url')}" if outcome == "accepted" else "")
                  + f"  (exa ${spend['usd']:.2f}, judge ${judge.spent:.3f})")
        print(f"\nDone. accepted={counts['accepted']} rejected={counts['rejected']} "
              f"no_results={counts['no_results']} errors={counts['errors']}  "
              f"exa=${spend['usd']:.2f} judge=${judge.spent:.3f} "
              f"({judge.calls} calls)")


if __name__ == "__main__":
    main()
