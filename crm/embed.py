"""Semantic search via OpenAI embeddings + pgvector.

Embeds people, meeting notes and companies into 1536-d vectors using
text-embedding-3-small, stored in Postgres via pgvector.

Usage:
    python -m crm.embed backfill              # embed all un-embedded rows
    python -m crm.embed backfill-people       # people only
    python -m crm.embed backfill-notes        # notes only
    python -m crm.embed backfill-companies    # companies only
    python -m crm.embed search-people "fintech founders in NYC"
    python -m crm.embed search-notes "hiring plans"
    python -m crm.embed search-companies "developer tools for AI agents"
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from pathlib import Path

import psycopg
from dotenv import load_dotenv
from openai import OpenAI

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

log = logging.getLogger("crm.embed")

MODEL = "text-embedding-3-small"
DIMS = 1536
BATCH_SIZE = 100  # OpenAI allows up to 2048 inputs per call

_client: OpenAI | None = None


def _openai() -> OpenAI:
    global _client
    if _client is None:
        _client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])
    return _client


# ---------------------------------------------------------------------------
# text builders — what we embed for each entity
# ---------------------------------------------------------------------------

def person_text(row: dict) -> str:
    """Build the text representation of a person for embedding."""
    parts: list[str] = []
    if row.get("name"):
        parts.append(row["name"])
    if row.get("title") and row.get("company_name"):
        parts.append(f"{row['title']} at {row['company_name']}")
    elif row.get("title"):
        parts.append(row["title"])
    elif row.get("company_name"):
        parts.append(row["company_name"])
    if row.get("company_domain"):
        parts.append(f"({row['company_domain']})")

    loc = ", ".join(
        x for x in [row.get("location_city"), row.get("location_region"),
                     row.get("location_country")] if x
    )
    if loc:
        parts.append(f"Located in {loc}.")

    # Company context — what the person's company actually does. Pulled from
    # crm.companies (industry + description). This is what lets a query like
    # "founders building AI code-review tooling" match people whose *company*
    # does that even when their title/bio doesn't say so. Bounded so one
    # person's company blurb can't dominate their vector.
    if row.get("company_industry"):
        parts.append(f"Company industry: {row['company_industry']}.")
    if row.get("company_description"):
        parts.append(f"About {row.get('company_name') or 'the company'}: "
                     f"{row['company_description'][:500]}")

    # Relationship context (crm.person_context): what they work on, how we
    # know them, why they matter, last touch — the part of a person no
    # enrichment field carries ("people from the offsite").
    if row.get("context"):
        parts.append(" ".join(row["context"].split())[:700])

    cats = row.get("categories")
    if cats:
        parts.append(f"Categories: {', '.join(cats)}.")

    tags = row.get("tags")
    if tags:
        parts.append(f"Tags: {', '.join(tags)}.")

    bio = row.get("bio")
    if bio:
        parts.append(bio[:1000])

    return " ".join(parts)


def company_text(row: dict) -> str:
    """Build the text representation of a company for embedding.

    Firmographic identity — what the org *is* and *does* — from the
    company-enrichment fields. This is the counterpart to who_at
    (exact domain): it makes orgs findable by description, e.g.
    "developer tools for AI agents" or "vertical SaaS for construction".
    Stealth/early companies with thin firmographics get a weak vector;
    "what was discussed" about them is still reachable via note search.
    """
    parts: list[str] = []
    if row.get("name"):
        parts.append(row["name"])
    if row.get("industry"):
        parts.append(f"Industry: {row['industry']}.")
    if row.get("description"):
        parts.append(row["description"][:2000])
    if row.get("location"):
        parts.append(f"Located in {row['location']}.")
    return " ".join(parts)


def note_text(row: dict) -> str:
    """Build the text representation of a meeting note for embedding."""
    parts: list[str] = []
    if row.get("title"):
        parts.append(f"Meeting: {row['title']}")
    if row.get("start_date"):
        parts.append(f"Date: {row['start_date']}")
    if row.get("attendees"):
        parts.append(f"Attendees: {row['attendees']}")
    if row.get("summary"):
        parts.append(f"Summary: {row['summary']}")
    elif row.get("overview"):
        parts.append(f"Overview: {row['overview']}")
    if row.get("notes_plain"):
        parts.append(row["notes_plain"][:6000])
    return " ".join(parts)


# ---------------------------------------------------------------------------
# embedding core
# ---------------------------------------------------------------------------

def _vec_literal(vec: list[float]) -> str:
    """Format a vector as a Postgres literal: '[0.1,0.2,...]'."""
    return "[" + ",".join(f"{v:.8f}" for v in vec) + "]"


EMPTY_PLACEHOLDER = "(no profile data)"


def embed_texts(texts: list[str]) -> list[list[float]]:
    """Call OpenAI to embed a batch of texts. Returns list of vectors.

    OpenAI rejects empty strings with a 400. Substitute a placeholder so
    the batch doesn't fail on a single malformed row (e.g. a person with
    no name/title/company/bio yet). The resulting embedding is low-signal
    but the row gets marked embedded and the pipeline moves forward.
    """
    if not texts:
        return []
    safe_texts = [t if (t and t.strip()) else EMPTY_PLACEHOLDER for t in texts]
    n_empty = sum(1 for t in texts if not (t and t.strip()))
    if n_empty:
        log.warning("%d/%d inputs were empty; substituted placeholder", n_empty, len(texts))
    for attempt in range(5):
        try:
            resp = _openai().embeddings.create(model=MODEL, input=safe_texts)
            return [d.embedding for d in resp.data]
        except Exception as e:
            if "429" in str(e) and "insufficient_quota" not in str(e):
                wait = 2 ** attempt
                log.warning("rate limited, retrying in %ds...", wait)
                time.sleep(wait)
                continue
            raise


def embed_one(text: str) -> list[float]:
    """Embed a single text string. Returns a 1536-d vector."""
    return embed_texts([text])[0]


# ---------------------------------------------------------------------------
# backfill
# ---------------------------------------------------------------------------

PEOPLE_SELECT = """
SELECT p.id, p.name, p.title, p.company_name, p.company_domain,
       p.location_city, p.location_region, p.location_country,
       p.tags, p.bio, p.context,
       co.industry    AS company_industry,
       co.description AS company_description,
       (SELECT array_agg(DISTINCT m.category)
        FROM crm.attendees a
        JOIN crm.real_meetings m ON m.id = a.meeting_id
        WHERE a.person_id = p.id) AS categories
FROM crm.persons p
LEFT JOIN crm.companies co ON co.domain = p.company_domain
WHERE {where}
ORDER BY COALESCE(
    (SELECT max(m.start_ts) FROM crm.attendees a
     JOIN crm.meetings m ON m.id = a.meeting_id
     WHERE a.person_id = p.id),
    p.created_at) DESC
LIMIT %s
"""

# COALESCE, because not every note hangs off a meeting: a note written straight
# onto a record (a Notion Interactions row of Type Note, source 'notion') never
# will. Reading title and date off the meeting alone embedded those as a bare
# body with no subject line and no date attached.
NOTES_SELECT = """
SELECT mn.id, COALESCE(m.title, mn.title) AS title,
       COALESCE(m.start_ts::date, mn.created_at::date) AS start_date,
       mn.summary, mn.overview, mn.notes_plain,
       (SELECT string_agg(DISTINCT pe.name, ', ')
        FROM crm.attendees a
        JOIN crm.persons pe ON pe.id = a.person_id
        WHERE a.meeting_id = mn.meeting_id
          AND NOT a.is_self) AS attendees
FROM crm.meeting_notes mn
LEFT JOIN crm.meetings m ON m.id = mn.meeting_id
WHERE {where}
ORDER BY m.start_ts DESC NULLS LAST
LIMIT %s
"""

# Companies with firmographic substance (industry or description). Bare
# name-only shells are skipped — a vector of just a name is noise. Ordered
# by enriched_at so the most recently enriched (incl. the dealflow pass)
# embed first.
COMPANIES_SELECT = """
SELECT c.domain, c.name, c.industry, c.description, c.location
FROM crm.companies c
WHERE c.domain IS NOT NULL AND c.domain <> ''
  AND (c.description IS NOT NULL OR c.industry IS NOT NULL)
  AND ({where})
ORDER BY c.enriched_at DESC NULLS LAST
LIMIT %s
"""


def _connect():
    from crm.db import connect
    return connect()


def backfill_people(limit: int = 5000, dry_run: bool = False,
                    reembed: bool = False) -> int:
    """Embed persons without an embedding — or ALL persons, when reembed=True
    (needed once after person_text changes, e.g. adding company context)."""
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(PEOPLE_SELECT.format(
            where="TRUE" if reembed else "p.embedding IS NULL"), (limit,))
        cols = [d.name for d in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]

    if not rows:
        log.info("all people already embedded")
        return 0

    log.info("embedding %d people", len(rows))
    texts = [person_text(r) for r in rows]
    embedded = 0

    for i in range(0, len(texts), BATCH_SIZE):
        batch_texts = texts[i:i + BATCH_SIZE]
        batch_rows = rows[i:i + BATCH_SIZE]
        vecs = embed_texts(batch_texts)

        if dry_run:
            embedded += len(vecs)
            continue

        with _connect() as conn, conn.cursor() as cur:
            for row, vec in zip(batch_rows, vecs):
                cur.execute(
                    """UPDATE crm.persons
                       SET embedding = %s::vector, embedded_at = now()
                       WHERE id = %s""",
                    (_vec_literal(vec), row["id"]))
            conn.commit()
        embedded += len(vecs)
        log.info("  batch %d-%d done", i, i + len(batch_texts))
        if i + BATCH_SIZE < len(texts):
            time.sleep(1)  # gentle on rate limits

    log.info("embedded %d people", embedded)
    return embedded


def backfill_notes(limit: int = 5000, dry_run: bool = False,
                   reembed: bool = False) -> int:
    """Embed meeting notes without an embedding (or all, if reembed)."""
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(NOTES_SELECT.format(
            where="TRUE" if reembed else "mn.embedding IS NULL"), (limit,))
        cols = [d.name for d in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]

    if not rows:
        log.info("all notes already embedded")
        return 0

    log.info("embedding %d notes", len(rows))
    texts = [note_text(r) for r in rows]
    embedded = 0

    for i in range(0, len(texts), BATCH_SIZE):
        batch_texts = texts[i:i + BATCH_SIZE]
        batch_rows = rows[i:i + BATCH_SIZE]
        vecs = embed_texts(batch_texts)

        if dry_run:
            embedded += len(vecs)
            continue

        with _connect() as conn, conn.cursor() as cur:
            for row, vec in zip(batch_rows, vecs):
                cur.execute(
                    """UPDATE crm.meeting_notes
                       SET embedding = %s::vector, embedded_at = now()
                       WHERE id = %s""",
                    (_vec_literal(vec), row["id"]))
            conn.commit()
        embedded += len(vecs)
        log.info("  batch %d-%d done", i, i + len(batch_texts))
        if i + BATCH_SIZE < len(texts):
            time.sleep(1)

    log.info("embedded %d notes", embedded)
    return embedded


def backfill_companies(limit: int = 5000, dry_run: bool = False,
                       reembed: bool = False) -> int:
    """Embed companies with firmographic text. Incremental by default
    (embedding IS NULL); reembed=True re-embeds all (after company_text
    changes, or to refresh after a big enrichment pass). PK is domain."""
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(COMPANIES_SELECT.format(
            where="TRUE" if reembed else "c.embedding IS NULL"), (limit,))
        cols = [d.name for d in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]

    if not rows:
        log.info("all companies already embedded")
        return 0

    log.info("embedding %d companies", len(rows))
    texts = [company_text(r) for r in rows]
    embedded = 0

    for i in range(0, len(texts), BATCH_SIZE):
        batch_texts = texts[i:i + BATCH_SIZE]
        batch_rows = rows[i:i + BATCH_SIZE]
        vecs = embed_texts(batch_texts)

        if dry_run:
            embedded += len(vecs)
            continue

        with _connect() as conn, conn.cursor() as cur:
            for row, vec in zip(batch_rows, vecs):
                cur.execute(
                    """UPDATE crm.companies
                       SET embedding = %s::vector, embedded_at = now()
                       WHERE domain = %s""",
                    (_vec_literal(vec), row["domain"]))
            conn.commit()
        embedded += len(vecs)
        log.info("  batch %d-%d done", i, i + len(batch_texts))
        if i + BATCH_SIZE < len(texts):
            time.sleep(1)

    log.info("embedded %d companies", embedded)
    return embedded


# ---------------------------------------------------------------------------
# search
# ---------------------------------------------------------------------------

SEARCH_PEOPLE_SQL = """
SELECT p.id, p.name, p.title, p.company_name, p.company_domain,
       p.location_city, p.context,
       (SELECT count(*) FROM crm.attendees a
        JOIN crm.real_meetings rm ON rm.id = a.meeting_id
        WHERE a.person_id = p.id) AS meeting_count,
       (SELECT max(rm.start_ts)::date FROM crm.attendees a
        JOIN crm.real_meetings rm ON rm.id = a.meeting_id
        WHERE a.person_id = p.id) AS last_met_at,
       round((1 - (p.embedding <=> %s::vector))::numeric, 3) AS similarity
FROM crm.persons p
WHERE p.embedding IS NOT NULL
ORDER BY p.embedding <=> %s::vector
LIMIT %s
"""

# `owner_email` is selected so a result can say WHOSE note it is: one meeting can carry a
# note per owner, and on a shared Granola workspace both keys often see the same note
# object. search_notes() collapses those to one row per meeting — see there for why the
# dedup is in Python and not a DISTINCT ON.
# Same COALESCE as NOTES_SELECT, and for a sharper reason on the read side: a
# meeting-less note would come back with a NULL title AND a NULL date AND —
# where nothing had written a summary — nothing else either, so it spent a slot
# in the top-k and told the caller nothing. That is every note written onto a
# record.
SEARCH_NOTES_SQL = """
SELECT mn.id, mn.meeting_id, COALESCE(m.title, mn.title) AS title,
       COALESCE(m.start_ts::date, mn.created_at::date) AS meeting_date,
       COALESCE(NULLIF(mn.summary, ''), left(mn.notes_plain, 400)) AS summary,
       mn.source, mn.url, mn.owner_email,
       1 - (mn.embedding <=> %s::vector) AS similarity,
       (SELECT string_agg(DISTINCT pe.name, ', ')
        FROM crm.attendees a
        JOIN crm.persons pe ON pe.id = a.person_id
        WHERE a.meeting_id = mn.meeting_id
          AND NOT a.is_self) AS attendees
FROM crm.meeting_notes mn
LEFT JOIN crm.meetings m ON m.id = mn.meeting_id
WHERE mn.embedding IS NOT NULL
ORDER BY mn.embedding <=> %s::vector
LIMIT %s
"""


def search_people(query: str, limit: int = 20, conn=None) -> list[dict]:
    """Semantic search over people. Returns ranked results."""
    vec = _vec_literal(embed_one(query))
    close = conn is None
    if conn is None:
        conn = psycopg.connect(
            os.environ.get("CRM_READ_ONLY_URL") or os.environ["DATABASE_URL"],
            connect_timeout=20,
        )
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(SEARCH_PEOPLE_SQL, (vec, vec, limit))
            cols = [d.name for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]
    finally:
        if close:
            conn.close()


def dedupe_notes_by_meeting(rows: list[dict]) -> list[dict]:
    """Collapse notes that describe the SAME meeting, keeping the best-ranked one.

    Two owners can each hold a note for one meeting, and on a shared Granola workspace
    the two keys often ingest the same note object — so an un-deduped search spends its
    top-k on one meeting repeated and crowds out everything else. Rows arrive ordered by
    similarity, so the first hit per meeting is the best one; the losers' owners are kept
    on `also_noted_by` rather than dropped silently, since "the other person also has a
    note on this" is useful. Notes with no meeting link (a note written onto a record,
    or a Granola note with no calendar event behind it) can't be deduped by meeting and
    each stand alone.
    """
    out: list[dict] = []
    seen: dict[int, dict] = {}
    for r in rows:
        mid = r.get("meeting_id") if "meeting_id" in r else None
        key = mid if mid else None
        if key is not None and key in seen:
            owner = r.get("owner_email")
            if owner and owner != seen[key].get("owner_email"):
                seen[key].setdefault("also_noted_by", []).append(owner)
            continue
        if key is not None:
            seen[key] = r
        out.append(r)
    return out


def search_notes(query: str, limit: int = 20, conn=None) -> list[dict]:
    """Semantic search over meeting notes. Returns ranked results, one per meeting."""
    vec = _vec_literal(embed_one(query))
    close = conn is None
    if conn is None:
        conn = psycopg.connect(
            os.environ.get("CRM_READ_ONLY_URL") or os.environ["DATABASE_URL"],
            connect_timeout=20,
        )
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            # Overfetch, then collapse per meeting: the dedup can only remove rows, so
            # asking for `limit` would return fewer than `limit` meetings. Kept in Python
            # rather than a DISTINCT ON because the vector ORDER BY has to lead the sort
            # for the index to give top-k — a DISTINCT ON key would have to lead it
            # instead, and then LIMIT would slice by meeting id rather than by relevance.
            cur.execute(SEARCH_NOTES_SQL, (vec, vec, max(limit * 3, limit + 10)))
            cols = [d.name for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
            return dedupe_notes_by_meeting(rows)[:limit]
    finally:
        if close:
            conn.close()


SEARCH_COMPANIES_SQL = """
SELECT c.domain, c.name, c.industry, c.location,
       left(c.description, 180) AS description,
       round((1 - (c.embedding <=> %s::vector))::numeric, 3) AS similarity
FROM crm.companies c
WHERE c.embedding IS NOT NULL
ORDER BY c.embedding <=> %s::vector
LIMIT %s
"""


def search_companies(query: str, limit: int = 20, conn=None) -> list[dict]:
    """Semantic search over companies/orgs. Returns ranked results."""
    vec = _vec_literal(embed_one(query))
    close = conn is None
    if conn is None:
        conn = psycopg.connect(
            os.environ.get("CRM_READ_ONLY_URL") or os.environ["DATABASE_URL"],
            connect_timeout=20,
        )
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(SEARCH_COMPANIES_SQL, (vec, vec, limit))
            cols = [d.name for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]
    finally:
        if close:
            conn.close()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _fmt_people(results: list[dict]) -> str:
    lines = [f"{'id':>5}  {'similarity':>5}  {'name':35}  {'title':30}  {'company':25}  met  last_met"]
    lines.append("-" * 140)
    for r in results:
        sim = f"{r['similarity']:.2f}"
        last = str(r.get("last_met_at") or "never")[:10]
        lines.append(
            f"{r['id']:>5}  {sim:>5}  {(r['name'] or ''):35}  "
            f"{(r['title'] or ''):30}  {(r['company_name'] or ''):25}  "
            f"{r.get('meeting_count', 0):<4} {last}"
        )
        if r.get("context"):
            lines.append("       " + " ".join(r["context"].split())[:200])
    return "\n".join(lines)


def _fmt_notes(results: list[dict]) -> str:
    lines = [f"{'sim':>5}  {'date':10}  {'title':50}  attendees"]
    lines.append("-" * 120)
    for r in results:
        sim = f"{r['similarity']:.2f}"
        date = str(r.get("meeting_date") or "")[:10]
        title = (r.get("title") or "")[:50]
        att = (r.get("attendees") or "")[:40]
        lines.append(f"{sim:>5}  {date:10}  {title:50}  {att}")
    return "\n".join(lines)


def _fmt_companies(results: list[dict]) -> str:
    lines = [f"{'sim':>5}  {'domain':28}  {'industry':22}  {'name':22}  description"]
    lines.append("-" * 140)
    for r in results:
        sim = f"{r['similarity']:.2f}"
        dom = (r.get("domain") or "")[:28]
        ind = (r.get("industry") or "")[:22]
        name = (r.get("name") or "")[:22]
        desc = (r.get("description") or "")[:45]
        lines.append(f"{sim:>5}  {dom:28}  {ind:22}  {name:22}  {desc}")
    return "\n".join(lines)


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    p = argparse.ArgumentParser(prog="embed",
                                description="Semantic search: embed & query")
    sub = p.add_subparsers(dest="cmd", required=True)

    bp = sub.add_parser("backfill", help="Embed un-embedded people + notes + companies")
    bp.add_argument("--limit", type=int, default=5000)
    bp.add_argument("--dry-run", action="store_true")
    bp.add_argument("--reembed", action="store_true",
                    help="Re-embed ALL rows, not just un-embedded ones "
                         "(use after a text-builder change).")

    bpp = sub.add_parser("backfill-people", help="Embed people only")
    bpp.add_argument("--limit", type=int, default=5000)
    bpp.add_argument("--dry-run", action="store_true")
    bpp.add_argument("--reembed", action="store_true")

    bpn = sub.add_parser("backfill-notes", help="Embed notes only")
    bpn.add_argument("--limit", type=int, default=5000)
    bpn.add_argument("--dry-run", action="store_true")
    bpn.add_argument("--reembed", action="store_true")

    bpc = sub.add_parser("backfill-companies", help="Embed companies only")
    bpc.add_argument("--limit", type=int, default=5000)
    bpc.add_argument("--dry-run", action="store_true")
    bpc.add_argument("--reembed", action="store_true")

    sp = sub.add_parser("search-people", help="Semantic search over people")
    sp.add_argument("query")
    sp.add_argument("--limit", type=int, default=20)

    sn = sub.add_parser("search-notes", help="Semantic search over meeting notes")
    sn.add_argument("query")
    sn.add_argument("--limit", type=int, default=20)

    sc = sub.add_parser("search-companies", help="Semantic search over companies")
    sc.add_argument("query")
    sc.add_argument("--limit", type=int, default=20)

    args = p.parse_args()

    if args.cmd == "backfill":
        n = backfill_people(limit=args.limit, dry_run=args.dry_run, reembed=args.reembed)
        n += backfill_notes(limit=args.limit, dry_run=args.dry_run, reembed=args.reembed)
        n += backfill_companies(limit=args.limit, dry_run=args.dry_run, reembed=args.reembed)
        print(f"done — {n} total rows embedded")
    elif args.cmd == "backfill-people":
        n = backfill_people(limit=args.limit, dry_run=args.dry_run, reembed=args.reembed)
        print(f"done — {n} people embedded")
    elif args.cmd == "backfill-notes":
        n = backfill_notes(limit=args.limit, dry_run=args.dry_run, reembed=args.reembed)
        print(f"done — {n} notes embedded")
    elif args.cmd == "backfill-companies":
        n = backfill_companies(limit=args.limit, dry_run=args.dry_run, reembed=args.reembed)
        print(f"done — {n} companies embedded")
    elif args.cmd == "search-people":
        results = search_people(args.query, limit=args.limit)
        print(_fmt_people(results))
    elif args.cmd == "search-notes":
        results = search_notes(args.query, limit=args.limit)
        print(_fmt_notes(results))
    elif args.cmd == "search-companies":
        results = search_companies(args.query, limit=args.limit)
        print(_fmt_companies(results))


if __name__ == "__main__":
    main()
