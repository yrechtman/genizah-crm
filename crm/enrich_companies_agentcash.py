"""AgentCash (CompanyEnrich org-enrich) company enrichment.

Sister module to crm.enrich_agentcash, but for the companies table: the
waterfall's company-firmographics rung. CompanyEnrich takes a single domain
per call and returns firmographics: industry, description, employee/revenue
ranges, socials, funding. $0.06 per call, paid out of the operator's
AgentCash USDC wallet (crm/agentcash_cli.py).

Description quality is site-scrape based, so even weeks-old stealth domains
resolve well; employees/funding are often null for them. Known upstream
quirks (per the endpoint docs): a few well-known domains resolve to the
wrong entity; a domain with no record returns 404 — treated here as a
normal miss, stamped, not billed as an error.

COALESCE-only writes — manual and earlier fields always win; CompanyEnrich
only fills NULL slots. agentcash_attempted_at is stamped on every attempt
(matches and misses).

Usage:
    python -m crm.enrich_companies_agentcash --dry-run         # preview
    python -m crm.enrich_companies_agentcash --limit 10        # try top 10
    python -m crm.enrich_companies_agentcash --max-cost-usd 5  # ~$5 cap
    python -m crm.enrich_companies_agentcash --min-meetings 5  # 5+ tier
    python -m crm.enrich_companies_agentcash --dealflow        # Dealflow list gaps
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from dotenv import load_dotenv
from psycopg.types.json import Jsonb

from crm import normalize as N
from crm.config import cfg
from crm.db import connect
from crm.agentcash_cli import AGENTCASH

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

ENDPOINT_URL = "https://stableenrich.dev/api/companyenrich/org-enrich"
COST_PER_CALL = 0.06
SUBPROCESS_TIMEOUT = 90
MAX_CONSECUTIVE_ERRORS = 3   # bail out of a run instead of burning the cap


# ---------------------------------------------------------------------------
# selection
# ---------------------------------------------------------------------------
SELECT_SQL = """
SELECT
    c.domain,
    c.name,
    (SELECT MAX(p.meeting_count)
     FROM crm.people p WHERE p.company_domain = c.domain) AS max_meetings,
    (SELECT COUNT(DISTINCT p.id)
     FROM crm.people p
     WHERE p.company_domain = c.domain AND p.meeting_count > 0) AS met_persons
FROM crm.companies c
WHERE c.industry IS NULL
  AND c.domain IS NOT NULL AND c.domain <> ''
  -- Selector skips role / public-domain / personal-email-provider
  -- "companies" — these aren't real organizations.
  AND c.domain NOT IN (
      'gmail.com','yahoo.com','hotmail.com','outlook.com','icloud.com',
      'me.com','mac.com','aol.com','protonmail.com','proton.me','pm.me',
      'fastmail.com','duck.com','hey.com','msn.com','live.com','mail.com',
      'gmx.com','comcast.net','verizon.net','att.net','sbcglobal.net',
      'lu.ma','google.com','googlemail.com','example.com','test.com',
      'localhost'
  )
  AND {attempted_clause}
"""


def select_companies(cur, limit: int | None, refresh_days: int | None,
                     min_meetings: int) -> list[dict]:
    if refresh_days is None:
        attempted_clause = "c.agentcash_attempted_at IS NULL"
    else:
        attempted_clause = (
            f"(c.agentcash_attempted_at IS NULL "
            f"OR c.agentcash_attempted_at < now() - interval '{int(refresh_days)} days')"
        )
    sql = SELECT_SQL.format(attempted_clause=attempted_clause)
    cur.execute(sql)
    rows = cur.fetchall()
    out = []
    for (domain, name, max_meetings, met_persons) in rows:
        mm = max_meetings or 0
        mp = met_persons or 0
        if mm < min_meetings:
            continue
        out.append({
            "domain": domain,
            "name": name,
            "max_meetings": mm,
            "met_persons": mp,
        })
    # Highest-leverage first: company with the most-met person.
    out.sort(key=lambda r: (r["max_meetings"], r["met_persons"]), reverse=True)
    if limit:
        out = out[:limit]
    return out


# ---------------------------------------------------------------------------
# dealflow selection — Dealflow list membership lives only in Notion (no PG
# mirror), so pull the domains live and enrich the gaps. Ignores the
# min-meetings gate: an On-Radar company with no meeting yet still needs
# firmographics for search. Fills industry OR description gaps (the write is
# COALESCE-only, so a call that only fills description is still useful).
# ---------------------------------------------------------------------------
DEALFLOW_SELECT_SQL = """
SELECT
    c.domain,
    c.name,
    (SELECT MAX(p.meeting_count)
     FROM crm.people p WHERE p.company_domain = c.domain) AS max_meetings,
    (SELECT COUNT(DISTINCT p.id)
     FROM crm.people p
     WHERE p.company_domain = c.domain AND p.meeting_count > 0) AS met_persons
FROM crm.companies c
WHERE c.domain = ANY(%s)
  AND (c.industry IS NULL OR c.description IS NULL)
  AND {attempted_clause}
"""


def _rollup_urls(prop: dict | None) -> list[str]:
    """The values of a show-original rollup over a url property."""
    roll = (prop or {}).get("rollup") or {}
    return [item.get("url") for item in roll.get("array") or []
            if item.get("type") == "url" and item.get("url")]


def dealflow_domains() -> list[str]:
    """Domains of the orgs on the Dealflow list, live from Notion: the list's
    `Domain` rollup, which mirrors its Organization's Domain. Empty when the
    list isn't configured (crm.config.json notion.dealflow_db: feature off).
    Reuses notion_sync's REST client (needs NOTION_TOKEN in .env)."""
    db_id = cfg().notion.get("dealflow_db")
    if not db_id:
        print("Dealflow list not configured (crm.config.json notion.dealflow_db)")
        return []
    from crm.notion_sync import query_all
    doms = set()
    for page in query_all(db_id):
        for url in _rollup_urls(page["properties"].get("Domain")):
            d = N.domain_from_site(url)
            if d:
                doms.add(d)
    return sorted(doms)


def select_dealflow(cur, limit: int | None, refresh_days: int | None) -> list[dict]:
    doms = dealflow_domains()
    print(f"Dealflow: {len(doms)} orgs with a domain in Notion")
    if not doms:
        return []
    if refresh_days is None:
        attempted_clause = "c.agentcash_attempted_at IS NULL"
    else:
        attempted_clause = (
            f"(c.agentcash_attempted_at IS NULL "
            f"OR c.agentcash_attempted_at < now() - interval '{int(refresh_days)} days')"
        )
    sql = DEALFLOW_SELECT_SQL.format(attempted_clause=attempted_clause)
    cur.execute(sql, (doms,))
    out = [{"domain": d, "name": n, "max_meetings": mm or 0, "met_persons": mp or 0}
           for (d, n, mm, mp) in cur.fetchall()]
    # Highest-leverage first: the dealflow org with the most-met person.
    out.sort(key=lambda r: (r["max_meetings"], r["met_persons"]), reverse=True)
    if limit:
        out = out[:limit]
    return out


# ---------------------------------------------------------------------------
# CompanyEnrich org-enrich via AgentCash
# ---------------------------------------------------------------------------
class WalletRoutingError(RuntimeError):
    """agentcash tried to pay over a network where the wallet holds 0 (it can
    route a call to an unfunded network while another network holds a
    balance). Transient — the caller retries next run: no stamp, no spend."""


def _cli_error_json(stdout_text: str) -> dict | None:
    """The agentcash CLI exits non-zero on HTTP/payment errors but still
    prints its structured error JSON on stdout. Parse it, or None."""
    try:
        parsed = json.loads(stdout_text.strip())
    except (json.JSONDecodeError, ValueError):
        return None
    err = parsed.get("error")
    return err if isinstance(err, dict) else None


def call_companyenrich(domain: str) -> dict | None:
    """Returns the org dict, or None when CompanyEnrich has no record (404)."""
    body = json.dumps({"domain": domain})
    out_fd, out_path = tempfile.mkstemp(suffix=".json", prefix="agentcash_")
    err_fd, err_path = tempfile.mkstemp(suffix=".log", prefix="agentcash_")
    try:
        with os.fdopen(out_fd, "wb") as out_f, os.fdopen(err_fd, "wb") as err_f:
            result = subprocess.run(
                [*AGENTCASH, "fetch", ENDPOINT_URL,
                 "--method", "POST", "--body", body],
                stdout=out_f, stderr=err_f, timeout=SUBPROCESS_TIMEOUT,
            )
        with open(out_path, "rb") as f:
            stdout_text = f.read().decode("utf-8", errors="replace")
        if result.returncode != 0:
            # The CLI exits non-zero on HTTP errors (rc=3 on 404, rc=2 on
            # payment failures), so the success:false JSON path below never
            # sees them — classify from stdout here or 404 misses are never
            # stamped and get re-bought every run.
            err = _cli_error_json(stdout_text)
            if err:
                status = err.get("statusCode") or (err.get("details") or {}).get("statusCode")
                if status == 404:
                    return None                      # normal miss — caller stamps
                if err.get("cause") == "insufficient_balance":
                    raise WalletRoutingError(err.get("message", "")[:200])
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
        # A domain CompanyEnrich doesn't know returns HTTP 404 — that's a
        # normal miss, not an error. Anything else stays fatal.
        if "404" in json.dumps(parsed.get("error", parsed)):
            return None
        raise RuntimeError(f"agentcash CLI returned failure: {parsed}")
    return parsed.get("data", {})


# ---------------------------------------------------------------------------
# mapping CompanyEnrich org -> companies columns
# ---------------------------------------------------------------------------
def _text(v) -> str | None:
    """CompanyEnrich field values are inconsistently shaped — location
    parts arrive as plain strings OR as dicts like
    {"code": "US", "name": "United States", "latitude": ...}. Reduce
    anything to a clean string or None."""
    if isinstance(v, dict):
        v = v.get("name")
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def map_company(org: dict) -> dict:
    loc = org.get("location") or {}
    location_parts = [_text(loc.get(k)) for k in ("city", "state", "country")]
    location = ", ".join(p for p in location_parts if p) or None
    socials = org.get("socials") or {}
    return {
        "name":         _text(org.get("name")),
        "industry":     _text(org.get("industry")),
        # employees is a range string ("11-50"); keep it verbatim.
        "size":         _text(org.get("employees")),
        "location":     location,
        "website":      N.website(_text(org.get("website")) or _text(org.get("domain"))),
        "linkedin_url": N.linkedin_url(_text(socials.get("linkedin_url"))),
        "description":  _text(org.get("description")) or _text(org.get("seo_description")),
    }


# ---------------------------------------------------------------------------
# write-back
# ---------------------------------------------------------------------------
UPDATE_SQL = """
UPDATE crm.companies SET
    name         = COALESCE(name,         %(name)s),
    industry     = COALESCE(industry,     %(industry)s),
    size         = COALESCE(size,         %(size)s),
    location     = COALESCE(location,     %(location)s),
    website      = COALESCE(website,      %(website)s),
    linkedin_url = COALESCE(linkedin_url, %(linkedin_url)s),
    description  = COALESCE(description,  %(description)s),
    enriched_at  = COALESCE(enriched_at, now()),
    agentcash_attempted_at = now(),
    raw          = COALESCE(raw, '{}'::jsonb)
                   || jsonb_build_object('companyenrich', %(raw_match)s::jsonb)
WHERE domain = %(domain)s
"""

MARK_UNMATCHED_SQL = """
UPDATE crm.companies SET agentcash_attempted_at = now() WHERE domain = %s
"""


def write_match(cur, domain: str, org: dict) -> None:
    payload = map_company(org) | {"domain": domain, "raw_match": Jsonb(org)}
    cur.execute(UPDATE_SQL, payload)


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--limit", type=int, default=None,
                   help="Cap total companies. Omit to process every gap.")
    p.add_argument("--min-meetings", type=int, default=2,
                   help="Skip companies whose most-met person has fewer than N "
                        "meetings (default 2 — focuses on actively-engaged orgs).")
    p.add_argument("--refresh-days", type=int, default=None)
    p.add_argument("--dealflow", action="store_true",
                   help="Enrich only Dealflow list orgs (pulled live from Notion) "
                        "missing industry or description; ignores --min-meetings.")
    p.add_argument("--max-cost-usd", type=float, default=None,
                   help="Hard cap on spend. Stops BEFORE the next call.")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()

    with connect() as conn, conn.cursor() as cur:
        if args.dealflow:
            todo = select_dealflow(cur, args.limit, args.refresh_days)
        else:
            todo = select_companies(cur, args.limit, args.refresh_days, args.min_meetings)
        cost = len(todo) * COST_PER_CALL
        print(f"Selected {len(todo):,} companies → {len(todo)} call(s) "
              f"× ${COST_PER_CALL:.2f} = ${cost:.2f}")
        if args.max_cost_usd is not None:
            max_calls = int(args.max_cost_usd / COST_PER_CALL)
            print(f"Cost cap: ${args.max_cost_usd:.2f} → max {max_calls} calls")
        if args.dry_run:
            for r in todo[:25]:
                print(f"  {r['domain']:<40}  met-max={r['max_meetings']:>3}  "
                      f"met-persons={r['met_persons']:>2}  {r['name'] or ''}")
            if len(todo) > 25:
                print(f"  ... and {len(todo)-25} more")
            return
        if not todo:
            return

        matched = unmatched = errors = consecutive_errors = 0
        spent_usd = 0.0
        for i, row in enumerate(todo, start=1):
            if args.max_cost_usd is not None and spent_usd + COST_PER_CALL > args.max_cost_usd:
                print(f"\nReached cost cap (${spent_usd:.2f} spent, "
                      f"${args.max_cost_usd:.2f} limit). Stopping.")
                break
            domain = row["domain"]
            print(f"  [{i:>3}/{len(todo)}] {domain} ...", end=" ", flush=True)
            try:
                org = call_companyenrich(domain)
            except WalletRoutingError as e:
                # No HTTP call was paid for — don't count spend, don't stamp
                # (retries next run). Still counts toward the abort threshold
                # so a genuinely empty wallet stops the run fast.
                print(f"\n    WALLET: {e}\n  Skipping (will retry next run).")
                consecutive_errors += 1
                if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                    print(f"{MAX_CONSECUTIVE_ERRORS} consecutive errors — aborting run.")
                    break
                continue
            except (RuntimeError, json.JSONDecodeError) as e:
                print(f"\n    ERROR: {e}\n  Skipping, continuing.")
                spent_usd += COST_PER_CALL
                consecutive_errors += 1
                if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                    print(f"{MAX_CONSECUTIVE_ERRORS} consecutive errors — aborting run.")
                    break
                continue
            # Count spend on every attempt — whether the upstream bills a
            # 404 miss is unverified, so the cap assumes it does.
            spent_usd += COST_PER_CALL
            try:
                # CompanyEnrich resolves fuzzily — a short domain can come back
                # as a longer, different company's. Same rule as the person
                # judge: facts never transfer across domains. Mismatch = miss.
                resolved = N.domain_from_site(_text((org or {}).get("domain")))
                if org and resolved and resolved != domain.lower():
                    cur.execute(MARK_UNMATCHED_SQL, (domain,))
                    unmatched += 1
                    print(f"resolved to different domain ({resolved}) — skipped  "
                          f"(cum {matched}/{matched+unmatched}, ${spent_usd:.2f})")
                elif org and (org.get("name") or org.get("description")):
                    write_match(cur, domain, org)
                    matched += 1
                    ind = _text(org.get("industry")) or "?"
                    emp = _text(org.get("employees")) or "?"
                    print(f"matched  industry={ind}  employees={emp}  (cum {matched}/{matched+unmatched}, ${spent_usd:.2f})")
                else:
                    cur.execute(MARK_UNMATCHED_SQL, (domain,))
                    unmatched += 1
                    print(f"unmatched  (cum {matched}/{matched+unmatched}, ${spent_usd:.2f})")
            except Exception as e:
                # The call was already paid for — stamp so we never re-buy a
                # record that deterministically crashes the write path (left
                # unstamped, it is bought again every cycle).
                conn.rollback()
                cur.execute(MARK_UNMATCHED_SQL, (domain,))
                conn.commit()
                errors += 1
                consecutive_errors += 1
                print(f"\n    WRITE ERROR on {domain}: {e!r}\n"
                      f"    stamped attempted (paid, unusable) — raw NOT stored.")
                if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                    print(f"{MAX_CONSECUTIVE_ERRORS} consecutive errors — aborting run.")
                    break
                continue
            consecutive_errors = 0
            conn.commit()
        print(f"\nDone. matched={matched:,}  unmatched={unmatched:,}  "
              f"errors={errors}  "
              f"hit_rate={(matched / max(1, matched + unmatched)):.1%}  "
              f"spent=${spent_usd:.2f}")
        if errors:
            sys.exit(1)   # surface write errors to the sync's step alerting


if __name__ == "__main__":
    main()
