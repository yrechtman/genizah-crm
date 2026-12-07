"""AgentCash (Minerva) profile enrichment — fill gaps on `crm.persons`.

The waterfall's first rung. Pay-per-call enrichment out of the operator's
AgentCash wallet, no subscription. Provider is Minerva (a large US identity
graph) at $0.05 per CALL, batched up to 500 records per call. Called from
Python through the agentcash CLI as a subprocess (crm/agentcash_cli.py), so
the wallet's x402/MPP payment handling is reused as-is.

Key properties:
  * One paid CALL per batch of up to 500 persons. At a typical batch size
    of 100 we pay $0.05 per 100 persons attempted, regardless of whether
    they matched.
  * COALESCE-only writes — manual and earlier fields always win. Minerva
    only fills NULL slots.
  * `agentcash_attempted_at` is stamped for both matches and misses so
    next runs skip already-tried persons.
  * Selection is **interacted-only** (met, or we sent them mail) — the
    waterfall's universal bar. `--min-meetings` tightens on top of that;
    it cannot widen past it.
  * Enrichment_source becomes 'agentcash_minerva' on match (preserving
    prior source as a `+`-joined suffix if applicable).

Calibration notes:
  * Misses cluster on personal-email-only, international and very junior
    contacts; people met more than once match best.
  * When Minerva matches it returns rich, current data — dated work
    history and verified professional emails.

Usage:
    python -m crm.enrich_agentcash --dry-run          # preview selection
    python -m crm.enrich_agentcash --limit 10         # try 10 persons
    python -m crm.enrich_agentcash                    # sweep all gaps
    python -m crm.enrich_agentcash --refresh-days 90  # re-attempt stale
    python -m crm.enrich_agentcash --min-meetings 0   # incl. emailed-not-met
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from dotenv import load_dotenv
from psycopg.types.json import Jsonb

from crm import normalize as N
from crm.config import cfg
from crm.db import connect
from crm.agentcash_cli import AGENTCASH

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

MINERVA_URL = "https://stableenrich.dev/api/minerva/enrich"
MAX_BATCH = 500          # Minerva hard cap per call
# Pricing is $0.05/call regardless of batch size, so larger is cheaper
# per record. The previous 64KB truncation issue was solved by switching
# the subprocess to write to a tempfile (Node truncates pipe writes to
# stdout at exactly 64KB but writes unlimited bytes to a file). Defaulting
# to 200 to keep responses readable without hitting Minerva's 500 cap.
DEFAULT_BATCH = 200
COST_PER_CALL = 0.05     # USD, fixed
SUBPROCESS_TIMEOUT = 180  # generous; agentcash spins up node + payment

# Only ask for fields we use, to keep responses small.
RETURN_FIELDS = [
    "full_name", "first_name", "last_name",
    "linkedin_url", "linkedin_title",
    "work_experience",
    "personal_emails", "professional_emails",
    "twitter_url", "facebook_url",
]


# ---------------------------------------------------------------------------
# selection
# ---------------------------------------------------------------------------
# Role-inbox patterns we never want to send to Minerva — they aren't
# tied to a single human. Persons whose only email matches these are
# skipped (Minerva can't resolve them and we'd waste a record slot).
ROLE_EMAIL_REGEX = (
    r'^(team|hello|hi|info|contact|finance|admin|support|help|sales|'
    r'press|jobs|careers|hiring|hr|legal|security|abuse|noreply|no-reply|'
    r'donotreply|do-not-reply|bounce|bounces|mailer-daemon|postmaster|'
    r'newsletter|notifications?|alerts?|updates?|reply|replies|reminders?|'
    r'calendar|calendar-invite|invite|invites|meetings?|booking|bookings|'
    r'scheduling|inbox|mail|webmaster|root|hostmaster|abuse|hq|hq-.*)@|'
    r'@(lu\.ma|google\.com|googlemail\.com|email\.lu\.ma)$|'
    r'^(office|the[+_-]?office|hq|home|house)@'
)

SELECT_SQL = f"""
SELECT
    p.id,
    p.name,
    p.given_name,
    p.family_name,
    p.title,
    p.linkedin_url,
    p.company_domain,
    (SELECT c.email FROM crm.contacts c
     WHERE c.person_id = p.id
       AND c.email !~* '{ROLE_EMAIL_REGEX}'
     ORDER BY
       -- Personal-domain emails sort LAST so work emails (which Minerva
       -- can resolve more reliably) lead.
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
  -- Don't bother with single-token / generic-name persons — usually role
  -- accounts that slipped past contact dedup.
  AND p.name ~ ' '
  AND p.name NOT IN ('the office', 'office', 'team', 'hq')
  -- Skip colleagues (our own domains, crm.config team_domains) — we already
  -- know everything about them.
  AND NOT (COALESCE(p.company_domain, '') = ANY(%(team_domains)s::text[]))
  AND (
        (p.title IS NULL OR p.title = '')
     OR p.linkedin_url IS NULL OR p.linkedin_url = ''
     OR p.company_domain IS NULL OR p.company_domain = ''
  )
  AND {{attempted_clause}}
  AND (
       -- Interacted-with only, the waterfall's universal bar (the same one
       -- notion_sync uses to mint Notion rows). Without this the rung points
       -- at the full persons table, and every address ever seen on a
       -- calendar invite or a CC line becomes a paid lookup.
       COALESCE(ms.meeting_count, 0) > 0
       OR EXISTS (
         SELECT 1 FROM crm.email_participants ep
         JOIN crm.emails e ON e.id = ep.email_id
         WHERE ep.person_id = p.id AND e.direction = 'sent'
       )
  )
  AND (
       -- Must have at least one non-role email OR a linkedin_url —
       -- otherwise Minerva has nothing to resolve against.
       EXISTS (
         SELECT 1 FROM crm.contacts c
         WHERE c.person_id = p.id AND c.email !~* '{ROLE_EMAIL_REGEX}'
       )
       OR (p.linkedin_url IS NOT NULL AND p.linkedin_url <> '')
  )
ORDER BY meeting_count DESC NULLS LAST, p.id
{{limit_clause}}
"""


def team_domains() -> list[str]:
    """Our own organization's domains (crm.config `team_domains`): the people
    on them are colleagues, never enrichment targets."""
    return list(cfg().team_domains)


def select_persons(cur, limit: int | None, refresh_days: int | None,
                   min_meetings: int) -> list[dict]:
    if refresh_days is None:
        attempted_clause = "p.agentcash_attempted_at IS NULL"
    else:
        attempted_clause = (
            f"(p.agentcash_attempted_at IS NULL "
            f"OR p.agentcash_attempted_at < now() - interval '{int(refresh_days)} days')"
        )
    limit_clause = f"LIMIT {int(limit)}" if limit else ""
    sql = SELECT_SQL.format(attempted_clause=attempted_clause,
                            limit_clause=limit_clause)
    cur.execute(sql, {"team_domains": team_domains()})
    rows = cur.fetchall()
    out = []
    for (pid, name, gn, fn, title, li, dom, email, mc) in rows:
        if mc < min_meetings:
            continue
        out.append({
            "person_id": pid,
            "name": name,
            "given_name": gn,
            "family_name": fn,
            "linkedin_url": li,
            "email": email,
            "meeting_count": mc,
        })
    return out


# ---------------------------------------------------------------------------
# Minerva via AgentCash subprocess
# ---------------------------------------------------------------------------
def _to_minerva_record(row: dict) -> dict:
    rec: dict = {"record_id": str(row["person_id"])}
    if row.get("given_name"):
        rec["first_name"] = row["given_name"]
    if row.get("family_name"):
        rec["last_name"] = row["family_name"]
    if not (row.get("given_name") or row.get("family_name")) and row.get("name"):
        rec["full_name"] = row["name"]
    if row.get("email"):
        rec["emails"] = [row["email"]]
    if row.get("linkedin_url"):
        # Minerva accepts a full LinkedIn URL; our DB stores normalized
        # ("linkedin.com/in/foo"), so prepend the scheme.
        url = row["linkedin_url"]
        if not url.startswith("http"):
            url = "https://www." + url if not url.startswith("www.") else "https://" + url
        rec["linkedin_url"] = url
    return rec


def call_minerva(records: list[dict]) -> dict:
    body = json.dumps({"records": records, "return_fields": RETURN_FIELDS})
    # The agentcash CLI (Node) truncates stdout PIPE writes at exactly 64KB —
    # confirmed empirically: the same call written to a tempfile returns the
    # whole payload, to a subprocess pipe 65536 bytes. Workaround: redirect
    # stdout to a tempfile and read back. (subprocess.run with
    # stdout=file_handle bypasses the pipe entirely.)
    out_fd, out_path = tempfile.mkstemp(suffix=".json", prefix="agentcash_")
    err_fd, err_path = tempfile.mkstemp(suffix=".log", prefix="agentcash_")
    try:
        with os.fdopen(out_fd, "wb") as out_f, os.fdopen(err_fd, "wb") as err_f:
            result = subprocess.run(
                [*AGENTCASH, "fetch", MINERVA_URL,
                 "--method", "POST", "--body", body],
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
    # CLI wraps the upstream response: { success, data: {...}, metadata: {...} }
    # The Minerva payload lives in `data`.
    parsed = json.loads(stdout_text.strip())
    if not parsed.get("success"):
        raise RuntimeError(f"agentcash CLI returned failure: {parsed}")
    return parsed.get("data", {})


def _first_json_object(s: str) -> str:
    """Extract the first balanced JSON object from a string."""
    depth = 0
    start = -1
    in_str = False
    esc = False
    for i, ch in enumerate(s):
        if esc:
            esc = False
            continue
        if ch == "\\":
            esc = True
            continue
        if ch == '"':
            in_str = not in_str
            continue
        if in_str:
            continue
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and start >= 0:
                return s[start : i + 1]
    raise ValueError(f"no balanced JSON object found in:\n{s[:300]}")


# ---------------------------------------------------------------------------
# mapping Minerva -> normalized persons / companies columns
# ---------------------------------------------------------------------------
# Titles that signal a part-time / advisory / membership role rather than
# someone's primary employment. Drop these when picking the canonical job.
NON_PRIMARY_TITLES = {
    "member", "board member", "advisor", "advisory board member",
    "angel investor", "investor", "mentor", "guest lecturer", "volunteer",
    "fellow", "ambassador",
}


def _parse_linkedin_title(s: str | None) -> tuple[str | None, str | None]:
    """Split LinkedIn headline into (title, company).

    Only `" at "` is a reliable separator. `" of "` is ambiguous because
    real titles contain "of" (e.g. "VP of Engineering", "Head of Product").

    Truncates the company at the first comma — Minerva returns the whole
    LinkedIn tagline (e.g. "Acme, the first AI-native widget maker") and we
    only want the company name.
    """
    if not s:
        return None, None
    if " at " not in s:
        return None, None
    title, _, rest = s.partition(" at ")
    company = rest.split(",", 1)[0].strip()
    return (title.strip() or None), (company or None)


def _current_work(match: dict, hint_company: str | None) -> dict | None:
    """Pick the canonical current job from work_experience.

    Heuristic, in order:
      1. Filter to entries with work_status='current'.
      2. Drop generic membership titles (board seats, advisory roles).
      3. Prefer Full-Time / Self-Employed over Part-Time.
      4. If a hint_company was provided (parsed from linkedin_title),
         prefer entries whose company name matches.
      5. Among the survivors, pick the one with the latest start_date.
    """
    we = match.get("work_experience") or []
    current = [e for e in we if e.get("work_status") == "current"]
    if not current:
        return None

    def _is_primary(e: dict) -> bool:
        t = (e.get("work_title") or "").strip().lower()
        return t not in NON_PRIMARY_TITLES

    def _is_main_employment(e: dict) -> bool:
        et = e.get("work_employment_type")
        # null employment_type usually means LinkedIn entry without a typed
        # role; keep it (not Part-Time, so probably real).
        return et in (None, "Full-Time", "Self-Employed")

    pool = [e for e in current if _is_primary(e) and _is_main_employment(e)]
    if not pool:
        # Everything was filtered out — fall back to all current entries
        # rather than returning nothing.
        pool = current

    if hint_company:
        h = hint_company.lower()
        matched = [
            e for e in pool
            if (e.get("work_company_name") or "").lower().startswith(h)
            or h in (e.get("work_company_name") or "").lower()
        ]
        if matched:
            pool = matched

    pool.sort(key=lambda e: e.get("work_start_date") or "", reverse=True)
    return pool[0]


def map_person(match: dict) -> dict:
    li_title, li_company = _parse_linkedin_title(match.get("linkedin_title"))
    work = _current_work(match, li_company) or {}

    # title: linkedin_title parse > work_experience.work_title
    title = li_title or work.get("work_title")
    # company: linkedin_title parse > work_experience.work_company_name (comma-truncated)
    company_name = li_company or (
        (work.get("work_company_name") or "").split(",", 1)[0].strip() or None
    )
    company_domain = N.domain_from_site(work.get("work_company_website"))
    return {
        "name":             match.get("full_name"),
        "given_name":       match.get("first_name"),
        "family_name":      match.get("last_name"),
        "title":            title,
        "company_name":     company_name,
        "company_domain":   company_domain,
        "location_city":    work.get("work_city"),
        "location_region":  work.get("work_state"),
        "location_country": work.get("work_country"),
        "linkedin_url":     N.linkedin_url(match.get("linkedin_url")),
        "twitter_handle":   N.twitter_handle(match.get("twitter_url")),
    }


def map_company(match: dict) -> dict | None:
    _, li_company = _parse_linkedin_title(match.get("linkedin_title"))
    work = _current_work(match, li_company)
    if not work:
        return None
    domain = N.domain_from_site(work.get("work_company_website"))
    if not domain:
        return None
    return {
        "domain":       domain,
        "name":         work.get("work_company_name"),
        "industry":     work.get("work_company_industry"),
        "website":      N.website(work.get("work_company_website")),
        "linkedin_url": N.linkedin_url(work.get("work_company_linkedin_url")),
    }


# ---------------------------------------------------------------------------
# write-back
# ---------------------------------------------------------------------------
UPDATE_PERSON_SQL = """
UPDATE crm.persons SET
    name             = COALESCE(name,             %(name)s),
    given_name       = COALESCE(given_name,       %(given_name)s),
    family_name      = COALESCE(family_name,      %(family_name)s),
    title            = COALESCE(title,            %(title)s),
    company_domain   = COALESCE(company_domain,   %(company_domain)s),
    company_name     = COALESCE(company_name,     %(company_name)s),
    location_city    = COALESCE(location_city,    %(location_city)s),
    location_region  = COALESCE(location_region,  %(location_region)s),
    location_country = COALESCE(location_country, %(location_country)s),
    linkedin_url     = COALESCE(linkedin_url,     %(linkedin_url)s),
    twitter_handle   = COALESCE(twitter_handle,   %(twitter_handle)s),
    enriched_at      = COALESCE(enriched_at, now()),
    enrichment_source = CASE
        WHEN enrichment_source IS NULL THEN 'agentcash_minerva'
        WHEN enrichment_source LIKE '%%agentcash_minerva%%' THEN enrichment_source
        ELSE enrichment_source || '+agentcash_minerva'
    END,
    agentcash_attempted_at = now(),
    raw = COALESCE(raw, '{}'::jsonb) || jsonb_build_object('agentcash_minerva', %(raw_match)s::jsonb)
WHERE id = %(person_id)s
"""

UPSERT_COMPANY_SQL = """
INSERT INTO crm.companies (domain, name, industry, website, linkedin_url)
VALUES (%(domain)s, %(name)s, %(industry)s, %(website)s, %(linkedin_url)s)
ON CONFLICT (domain) DO UPDATE SET
    name         = COALESCE(crm.companies.name,         EXCLUDED.name),
    industry     = COALESCE(crm.companies.industry,     EXCLUDED.industry),
    website      = COALESCE(crm.companies.website,      EXCLUDED.website),
    linkedin_url = COALESCE(crm.companies.linkedin_url, EXCLUDED.linkedin_url),
    enriched_at  = COALESCE(crm.companies.enriched_at, now())
"""

MARK_UNMATCHED_SQL = """
UPDATE crm.persons SET agentcash_attempted_at = now() WHERE id = %s
"""


def find_linkedin_twin(cur, linkedin: str, exclude_person_id: int) -> int | None:
    cur.execute(
        "SELECT id FROM crm.persons WHERE linkedin_url = %s AND id <> %s LIMIT 1",
        (linkedin, exclude_person_id),
    )
    row = cur.fetchone()
    return row[0] if row else None


def write_match(cur, person_id: int, match: dict) -> int:
    """Apply a Minerva match. Returns final person_id (may differ if merged)."""
    pdict = map_person(match) | {
        "person_id": person_id,
        "raw_match": Jsonb(match),
    }
    li = pdict["linkedin_url"]
    final_id = person_id
    if li:
        twin = find_linkedin_twin(cur, li, person_id)
        if twin is not None:
            cur.execute("SELECT crm.merge_persons(%s, %s)", (twin, person_id))
            final_id = twin
            pdict["person_id"] = twin
    comp = map_company(match)
    if comp:
        cur.execute(UPSERT_COMPANY_SQL, comp)
    cur.execute(UPDATE_PERSON_SQL, pdict)
    return final_id


def write_batch(cur, batch: list[dict], response: dict) -> tuple[int, int]:
    matched = unmatched = 0
    by_id = {str(r["person_id"]): r for r in batch}
    seen_ids: set[str] = set()
    for result in response.get("results", []):
        rec_id = result.get("record_id")
        row = by_id.get(rec_id)
        if not row:
            continue
        seen_ids.add(rec_id)
        if result.get("is_match"):
            write_match(cur, row["person_id"], result)
            matched += 1
        else:
            cur.execute(MARK_UNMATCHED_SQL, (row["person_id"],))
            unmatched += 1
    # Anything we sent but didn't get a result for: leave agentcash_attempted_at
    # NULL so the next run retries. (Avoids stamping persons we never resolved.)
    missing = set(by_id) - seen_ids
    if missing:
        print(f"    (warning: {len(missing)} records sent but no result returned)")
    return matched, unmatched


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--limit", type=int, default=None,
                   help="Cap total persons. Omit to process everyone with gaps.")
    p.add_argument("--batch-size", type=int, default=DEFAULT_BATCH,
                   help=f"Records per Minerva call (max {MAX_BATCH}).")
    p.add_argument("--refresh-days", type=int, default=None,
                   help="Re-attempt persons last tried > N days ago.")
    p.add_argument("--min-meetings", type=int, default=1,
                   help="Skip persons with fewer than N meetings (default 1; pass 0 to "
                        "include people we emailed but never met). Selection is "
                        "interacted-only regardless — 0 does not reach non-interacted rows.")
    p.add_argument("--max-cost-usd", type=float, default=None,
                   help="Hard cap on spend. Aborts BEFORE the next batch when the next call would push cumulative cost over the limit.")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()

    if args.batch_size > MAX_BATCH:
        sys.exit(f"--batch-size cannot exceed {MAX_BATCH}")

    with connect() as conn, conn.cursor() as cur:
        todo = select_persons(cur, args.limit, args.refresh_days, args.min_meetings)
        n_calls = (len(todo) + args.batch_size - 1) // args.batch_size
        cost = n_calls * COST_PER_CALL
        print(f"Selected {len(todo):,} persons → {n_calls} call(s) × ${COST_PER_CALL:.2f} = ${cost:.2f}")
        if args.max_cost_usd is not None:
            max_calls = int(args.max_cost_usd / COST_PER_CALL)
            print(f"Cost cap: ${args.max_cost_usd:.2f} → max {max_calls} calls "
                  f"(~{max_calls * args.batch_size:,} persons this run)")
        if args.dry_run:
            for row in todo[:25]:
                print(f"  p={row['person_id']:>5}  met={row['meeting_count']:>3}  "
                      f"{row['name']!r}  email={row.get('email')}  li={row.get('linkedin_url')}")
            if len(todo) > 25:
                print(f"  ... and {len(todo)-25} more")
            return
        if not todo:
            return

        total_matched = total_unmatched = 0
        spent_usd = 0.0
        for i in range(0, len(todo), args.batch_size):
            # Cost-cap pre-flight: stop BEFORE incurring the next call.
            if args.max_cost_usd is not None and spent_usd + COST_PER_CALL > args.max_cost_usd:
                print(f"\nReached cost cap (${spent_usd:.2f} spent, "
                      f"${args.max_cost_usd:.2f} limit). Stopping cleanly.")
                break
            batch = todo[i : i + args.batch_size]
            records = [_to_minerva_record(r) for r in batch]
            print(f"  batch {i // args.batch_size + 1}/{n_calls}: "
                  f"{len(records)} persons ...", end=" ", flush=True)
            try:
                response = call_minerva(records)
            except (RuntimeError, json.JSONDecodeError) as e:
                print(f"\n    ERROR: {e}\n  Skipping batch, continuing.")
                # Still counts toward spend — the call was charged even on
                # a parse failure (proven empirically on the truncation bug).
                spent_usd += COST_PER_CALL
                continue
            spent_usd += COST_PER_CALL
            m, u = write_batch(cur, batch, response)
            total_matched += m
            total_unmatched += u
            conn.commit()
            print(f"matched {m}, unmatched {u}  "
                  f"(cum {total_matched}/{total_matched + total_unmatched}, ${spent_usd:.2f})")
        print(f"\nDone. matched={total_matched:,}  unmatched={total_unmatched:,}  "
              f"hit_rate={(total_matched / max(1, total_matched + total_unmatched)):.1%}  "
              f"spent=${spent_usd:.2f}")


if __name__ == "__main__":
    main()
