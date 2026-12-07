"""MCP server exposing read-only SQL access to the CRM database.

Designed for Claude to drive. Offers:
  * `query` tool   — run an arbitrary SELECT/SHOW/EXPLAIN statement
  * `schema` tool  — list tables, columns, and the project's canonical views
                     (saves Claude from having to rediscover the schema
                     every turn)
  * lookups        — `who_at`, `who_in`, `who_at_in`, `search_person`
  * vector search  — `semantic_search_people` / `_companies` / `_notes`
  * lessons        — `get_lessons` / `learn_lesson`, the store every surface
                     shares (crm/lessons.py)

Connection: uses CRM_READ_ONLY_URL (a role with SELECT-only grants), falling
back to DATABASE_URL. Every session is also forced READ ONLY as defense in
depth. The one write is `learn_lesson`, through crm.lessons' fixed SQL.

Two transports:
  - stdio (default) — local Claude Code via .mcp.json.
    Run:  python -m crm.mcp_server
  - streamable-http — remote access from a claude.ai custom connector.
    Run:  python -m crm.mcp_server --http
    Requires CRM_MCP_TOKEN (>=32 chars random hex) in env. The token
    becomes a URL path prefix: the server listens at /<token>/mcp, so
    only a caller who knows the token can reach it. It binds to
    CRM_MCP_HOST:CRM_MCP_PORT (default 127.0.0.1:8089); publish it through a
    TLS reverse proxy at CRM_MCP_PUBLIC_HOST, ideally with an IP allowlist
    of your MCP client's egress ranges layered on top.
"""
from __future__ import annotations

import functools
import json
import logging
import os
import re
import time
from contextlib import contextmanager

import psycopg
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from openai import OpenAI
from psycopg_pool import ConnectionPool

from crm.config import cfg, config_path  # importing crm.config loads .env

# Logs go to stderr: under systemd that lands in the journal; under stdio,
# Claude Code shows it in the MCP pane (stdout is the protocol channel).
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
_log = logging.getLogger("crm.mcp")


def _log_tool(fn):
    """Per-tool call logging so we can audit what each model actually
    invokes. Lets us diagnose "Claude gave the wrong answer" by
    checking: did it call the right tool? with sane args? did the
    tool return empty? Without this, everything downstream is guesswork.
    """
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        t0 = time.perf_counter()
        arg_repr = ", ".join(repr(a)[:120] for a in args)
        kw_repr = ", ".join(f"{k}={v!r}"[:120] for k, v in kwargs.items())
        sig = ", ".join(s for s in (arg_repr, kw_repr) if s)
        try:
            result = fn(*args, **kwargs)
            ms = int((time.perf_counter() - t0) * 1000)
            # Cheap result fingerprint: first line (column header) + row count.
            if isinstance(result, str):
                first_line = result.split("\n", 1)[0][:120]
                rows = max(0, result.count("\n"))
                _log.info(
                    "tool=%s args=(%s) ms=%d rows=%d head=%r",
                    fn.__name__, sig, ms, rows, first_line,
                )
            else:
                _log.info("tool=%s args=(%s) ms=%d result_type=%s",
                          fn.__name__, sig, ms, type(result).__name__)
            return result
        except Exception as e:
            ms = int((time.perf_counter() - t0) * 1000)
            _log.exception("tool=%s args=(%s) ms=%d ERROR", fn.__name__, sig, ms)
            raise
    return wrapper

READ_URL = os.environ.get("CRM_READ_ONLY_URL") or os.environ["DATABASE_URL"]
ROW_LIMIT = 200    # cap per query to protect context window
FETCH_TIMEOUT_MS = 10_000
EMBEDDING_MODEL = "text-embedding-3-small"   # must match crm/embed.py

_MCP_TOKEN = os.environ.get("CRM_MCP_TOKEN", "").strip()
_MCP_HOST = os.environ.get("CRM_MCP_HOST", "127.0.0.1")
_MCP_PORT = int(os.environ.get("CRM_MCP_PORT", "8089"))
_MCP_PATH = f"/{_MCP_TOKEN}/mcp" if _MCP_TOKEN else "/mcp"
# Public hostname that reaches us through the reverse proxy. When set, we
# extend FastMCP's DNS-rebinding-protection allowlist to accept it — otherwise
# every POST from claude.ai returns 421 Misdirected Request, because
# FastMCP's default only accepts Host: 127.0.0.1/localhost/[::1].
_MCP_PUBLIC_HOST = os.environ.get("CRM_MCP_PUBLIC_HOST", "").strip()

_transport_security = None
if _MCP_PUBLIC_HOST:
    _transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[
            "127.0.0.1", "127.0.0.1:*",
            "localhost",  "localhost:*",
            "[::1]",      "[::1]:*",
            _MCP_PUBLIC_HOST, f"{_MCP_PUBLIC_HOST}:*",
        ],
        allowed_origins=[
            "http://127.0.0.1", "http://127.0.0.1:*",
            "http://localhost", "http://localhost:*",
            f"https://{_MCP_PUBLIC_HOST}",
            f"http://{_MCP_PUBLIC_HOST}",
        ],
    )


def _who() -> str:
    """Whose CRM this is, from crm.config.json (generic until it exists)."""
    if not config_path().exists():
        return "A personal relationship CRM."
    names = [u.name or u.email for u in cfg().users]
    if len(names) == 1:
        return f"The personal relationship CRM of {names[0]}."
    team = ", ".join(names[:-1]) + " and " + names[-1]
    return (f"The shared relationship CRM of {team} — one network, everyone's\n"
            "calendars and mail feeding it. One connector token serves all of\n"
            "them, so you do NOT know which of them is asking: say \"we know\" /\n"
            "\"the network has\", never \"you met\", and don't attribute a\n"
            "relationship or a meeting note to whoever is on the other end.")


# Server-level instructions. The MCP spec lets a server ship a
# "who I am and how to use me" string; compatible clients surface it
# to the model. Claude.ai forwards this to the model so it doesn't have
# to guess at context. Keep short — it's on every turn.
_INSTRUCTIONS = _who() + """
Data comes from Google Calendar meetings, Gmail metadata (never bodies),
Granola meeting notes and notes written in Notion, enriched with public
profile and company data.

Interpreting queries:
- Resolve shorthand or an abbreviation to the organization the network
  most likely means; check search_person / semantic_search_companies
  when unsure.
- "NYC" / "New York" includes Manhattan, Brooklyn, Queens, Bronx,
  Staten Island, Jersey City. Don't limit to exact string match.
- "SF Bay" includes San Francisco, Oakland, Berkeley, Palo Alto,
  Mountain View, Menlo Park.
- primary_category values are the categories in crm.category_map
  (meetings categorized by calendar color), plus 'default'.

Tool selection:
- Exact company: who_at(domain) — e.g. who_at("example.com").
- Free-form location: who_in(location).
- Company + location combined: who_at_in(company, location) — best
  for "who do I know at X in Y".
- Name / fuzzy / email / tag lookup: search_person(q).
- Natural-language over people profiles: semantic_search_people.
- Natural-language over meeting notes: semantic_search_notes.
- Natural-language over companies/orgs (what a company does — e.g.
  dealflow or network by space/sector): semantic_search_companies.
- Lessons — what the users have taught the system, shared with the
  Telegram/email bot: get_lessons before a judgment ask (who to
  introduce or ask, how to write something) and apply what fits;
  learn_lesson whenever they correct you (ask who's teaching if unclear).
- Anything the specialized tools don't cover: query(sql) — read-only
  SQL, see `schema()` for the data model.

When a tool returns no rows, say "I don't know anyone there / matching"
plainly — do NOT guess, invent names, or fall back to general knowledge.
An empty result is a valid, useful answer."""

mcp = FastMCP(
    # Server name. Give the claude.ai connector the same name, so "use the
    # crm MCP" gives the model a clear anchor.
    "crm",
    instructions=_INSTRUCTIONS,
    host=_MCP_HOST,
    port=_MCP_PORT,
    streamable_http_path=_MCP_PATH,
    transport_security=_transport_security,
)

_openai: OpenAI | None = None

def _get_openai() -> OpenAI:
    global _openai
    if _openai is None:
        _openai = OpenAI(api_key=os.environ.get("OPENAI_API_KEY"))
    return _openai


def _embed_query(text: str) -> str:
    """Embed a query string, return Postgres vector literal."""
    resp = _get_openai().embeddings.create(model=EMBEDDING_MODEL, input=text)
    vec = resp.data[0].embedding
    return "[" + ",".join(f"{v:.8f}" for v in vec) + "]"


_pool: ConnectionPool | None = None


def _configure_conn(conn: psycopg.Connection) -> None:
    """Per-connection setup. Runs once when the pool creates a new
    physical connection; persists for the connection's lifetime even
    as it's checked out and returned. `default_transaction_read_only`
    makes every future transaction on this session READ ONLY by
    default — defense in depth alongside the SELECT-only grants.

    The commit() at the end is mandatory: psycopg 3 connections are
    not autocommit by default, so running any SQL (including SET)
    implicitly opens a transaction. If configure returns with an open
    tx, psycopg_pool discards the connection ("connection left in
    status INTRANS"). Both SETs are session-level, so committing
    them doesn't undo them.
    """
    conn.execute(f"SET statement_timeout = {FETCH_TIMEOUT_MS}")
    conn.execute("SET default_transaction_read_only = on")
    conn.commit()


def _reset_conn(conn: psycopg.Connection) -> None:
    """On every return to the pool: drop whatever session state the last call left
    (settings, prepared statements, temp objects) and re-apply the read-only
    defaults, so nothing one query does can carry into the next."""
    conn.execute("DISCARD ALL")
    _configure_conn(conn)


def _get_pool() -> ConnectionPool:
    """Lazy-init a small pool. When the database is remote (managed
    Postgres, often in another region), a fresh TCP+TLS+auth handshake
    on every tool call is the biggest server-side latency cost; reusing
    pooled connections avoids it.
    """
    global _pool
    if _pool is None:
        _pool = ConnectionPool(
            conninfo=READ_URL,
            min_size=1,
            max_size=4,
            timeout=20,           # max wait for a free conn
            max_idle=300,         # reap idle conns after 5 min
            configure=_configure_conn,
            reset=_reset_conn,
            open=True,
        )
    return _pool


@contextmanager
def _connect():
    """Check a connection out of the pool. Context-manager protocol
    matches the old signature so call sites stay identical:
        with _connect() as conn, conn.cursor() as cur: ...
    """
    with _get_pool().connection() as conn:
        yield conn


def _format_rows(cur, rows: list[tuple]) -> str:
    """Render rows as a compact TSV-ish block for LLM consumption."""
    if not cur.description:
        return "(no rows)"
    cols = [d.name for d in cur.description]
    if not rows:
        return f"(no rows; columns: {', '.join(cols)})"
    lines = ["\t".join(cols)]
    for r in rows:
        lines.append("\t".join("" if v is None else str(v) for v in r))
    return "\n".join(lines)


from crm.readonly import check_read_only_sql  # noqa: E402 (the shared read-only guard)


@mcp.tool()
@_log_tool
def query(sql: str) -> str:
    """Run a read-only SQL query against the CRM database.

    Rules:
      - One statement per call.
      - SELECT / WITH / EXPLAIN / SHOW only. No data modification.
      - Results capped at 200 rows. Use LIMIT if you only need a preview.
      - Always qualify tables with schema: `crm.persons`, `crm.people`, etc.

    Common schemas the caller should know:
      crm.persons     — one row per human (canonical)
      crm.contacts    — email addresses; each points to a person_id
      crm.companies   — keyed on domain
      crm.meetings    — calendar events (source='gcal')
      crm.real_meetings — VIEW: excludes cancelled + self-only blocks
      crm.attendees   — meeting <-> person many-to-many (is_self = one of us)
      crm.people      — VIEW: persons + aggregated email list + meeting_count

    When several people share this CRM, `owner_email` is how you answer "which
    of them knows this person": it's on crm.meetings, crm.emails and
    crm.meeting_notes (whose calendar, mailbox or notes the row came from). It
    is NOT on crm.persons / crm.contacts / crm.companies — the entity registry
    is shared on purpose, so ownership is a property of interactions, not of
    people.
    """
    err = check_read_only_sql(sql)
    if err:
        return err
    sql_stripped = sql.strip().rstrip(";")
    try:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(sql_stripped)
            rows = cur.fetchmany(ROW_LIMIT)
            extra = cur.fetchone()  # probe for truncation
            formatted = _format_rows(cur, rows)
            if extra is not None:
                formatted += f"\n... (truncated at {ROW_LIMIT} rows; add LIMIT to see more)"
            return formatted
    except psycopg.Error as e:
        return f"SQL error: {e}"


@mcp.tool()
@_log_tool
def schema() -> str:
    """Return the CRM schema: tables, columns, and the canonical views.

    Call this first in any session to orient yourself to the data model.
    Cheap to call.
    """
    out: list[str] = []
    try:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT c.table_name, c.column_name, c.data_type, c.is_nullable,
                       d.description
                FROM information_schema.columns c
                LEFT JOIN pg_catalog.pg_statio_all_tables t
                       ON t.schemaname = c.table_schema AND t.relname = c.table_name
                LEFT JOIN pg_catalog.pg_description d
                       ON d.objoid = t.relid AND d.objsubid = c.ordinal_position
                WHERE c.table_schema = 'crm'
                ORDER BY c.table_name, c.ordinal_position
                """
            )
            current = None
            for tbl, col, typ, nullable, desc in cur.fetchall():
                if tbl != current:
                    out.append(f"\n## crm.{tbl}")
                    current = tbl
                line = f"  {col}: {typ}" + (" NOT NULL" if nullable == "NO" else "")
                if desc:
                    line += f"   -- {desc}"
                out.append(line)

            # Also enumerate views
            cur.execute(
                """SELECT table_name FROM information_schema.views
                   WHERE table_schema = 'crm' ORDER BY 1"""
            )
            views = [r[0] for r in cur.fetchall()]
            if views:
                out.append("\n## views (defined in crm): " + ", ".join(views))
    except psycopg.Error as e:
        return f"schema query failed: {e}"
    return "\n".join(out)


@mcp.tool()
@_log_tool
def who_at(domain: str) -> str:
    """Who the team knows at a given company, from the shared CRM / network. domain is the email domain, e.g. 'example.com'. Use this (not email / calendar search) for "who do I know at X" questions."""
    return query(
        f"""SELECT id, name, title, location_city, meeting_count,
                   array_to_string(emails, ', ') AS emails
            FROM crm.people
            WHERE company_domain = '{domain.lower().replace("'", "''")}'
            ORDER BY meeting_count DESC NULLS LAST
            LIMIT 50"""
    )


@mcp.tool()
@_log_tool
def who_in(location: str) -> str:
    """Who the team knows in a given city/region/country, from the shared CRM / network. Use this (not email / calendar search) for "who do I know in X" questions."""
    loc = location.lower().replace("'", "''")
    return query(
        f"""SELECT id, name, title, company_name, location_city,
                   location_region, meeting_count
            FROM crm.people
            WHERE meeting_count > 0
              AND (lower(coalesce(location_city,'')) LIKE '%{loc}%'
                   OR lower(coalesce(location_region,'')) LIKE '%{loc}%'
                   OR lower(coalesce(location_country,'')) LIKE '%{loc}%')
            ORDER BY meeting_count DESC NULLS LAST
            LIMIT 50"""
    )


@mcp.tool()
@_log_tool
def who_at_in(company: str, location: str) -> str:
    """Who the team knows at <company> based in <location>, from the shared CRM / network. Use this (not email / calendar search) for "who do I know at X in Y" questions.

    Designed for "who at Acme in NY?" type queries — a single
    tool call instead of forcing the model to chain who_at + filter.

    - company: a domain (e.g. "example.com") OR a free-form name
      (e.g. "Acme"). Matches company_domain exactly AND
      company_name ILIKE '%<company>%'.
    - location: a city/region/country substring. NYC / New York
      expanded to boroughs + Jersey City; SF / Bay Area expanded to
      SF-peninsula cities. Other locations are substring-matched as-is.
    """
    c = (company or "").strip().lower().replace("'", "''")
    l = (location or "").strip().lower()
    if not c or not l:
        return "Error: both company and location are required."

    # Expand common location synonyms. Keep the bare term too so
    # substring matching still hits non-canonical strings.
    nyc = ("new york", "nyc", "manhattan", "brooklyn", "queens",
           "bronx", "staten island", "jersey city")
    sfbay = ("san francisco", "sf", "bay area", "oakland", "berkeley",
             "palo alto", "mountain view", "menlo park")
    if l in nyc or l.startswith("nyc") or l.startswith("new york"):
        loc_terms = nyc
    elif l in sfbay or l.startswith("sf") or l.startswith("bay area"):
        loc_terms = sfbay
    else:
        loc_terms = (l,)

    loc_predicates = " OR ".join(
        [f"lower(coalesce(location_city,'')) LIKE '%{t}%'"
         f" OR lower(coalesce(location_region,'')) LIKE '%{t}%'"
         f" OR lower(coalesce(location_country,'')) LIKE '%{t}%'"
         for t in loc_terms]
    )

    sql = f"""
      SELECT id, name, title, company_name, location_city,
             location_region, meeting_count,
             array_to_string(emails, ', ') AS emails
      FROM crm.people
      WHERE (
          lower(coalesce(company_domain,'')) = '{c}'
          OR lower(coalesce(company_name,'')) LIKE '%{c}%'
      )
      AND ({loc_predicates})
      ORDER BY meeting_count DESC NULLS LAST
      LIMIT 50
    """
    return query(sql)


@mcp.tool()
@_log_tool
def search_person(q: str) -> str:
    """Fuzzy search the shared CRM / network by name / company / tag / email. Use this (not email / calendar search) to look up people the team knows."""
    like = f"%{q.lower().replace(chr(39), chr(39)+chr(39))}%"
    sql = f"""
      SELECT id, name, title, company_name, location_city, meeting_count,
             array_to_string(emails, ', ') AS emails
      FROM crm.people
      WHERE lower(coalesce(name, '')) LIKE '{like}'
         OR lower(coalesce(company_name,'')) LIKE '{like}'
         OR EXISTS (SELECT 1 FROM unnest(emails) e WHERE lower(e) LIKE '{like}')
         OR EXISTS (SELECT 1 FROM unnest(tags)   t WHERE lower(t) LIKE '{like}')
      ORDER BY meeting_count DESC NULLS LAST
      LIMIT 40
    """
    return query(sql)


@mcp.tool()
@_log_tool
def semantic_search_people(query: str, limit: int = 20) -> str:
    """Search people by natural-language description using vector similarity.

    Examples:
      - "fintech founders in New York"
      - "VCs focused on climate tech"
      - "engineers at large tech companies"
      - "people I met at conferences"

    Returns the most semantically similar people, ranked by cosine
    similarity. Unlike keyword search, this understands meaning:
    "startup CEOs" will match founders even if their title is "Co-Founder".
    """
    if limit < 1 or limit > 50:
        return "Error: limit must be between 1 and 50."
    try:
        vec = _embed_query(query)
    except Exception as e:
        return f"Embedding error: {e}"
    sql = """
        SELECT p.id, p.name, p.title, p.company_name, p.company_domain,
               p.location_city, p.context AS context,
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
    try:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(sql, (vec, vec, limit))
            rows = cur.fetchall()
            return _format_rows(cur, rows)
    except psycopg.Error as e:
        return f"SQL error: {e}"


@mcp.tool()
@_log_tool
def semantic_search_companies(query: str, limit: int = 20) -> str:
    """Search companies/organizations by natural-language description using
    vector similarity — the semantic counterpart to who_at (which needs an
    exact domain). Matches on what a company *does*, from enriched
    firmographics (industry + description).

    Examples:
      - "developer tools for AI agents"
      - "vertical SaaS for logistics"
      - "consumer social apps"
      - "climate / carbon-removal startups"

    Ranked by cosine similarity. Best for "which companies in my network /
    dealflow are in <space>". Pair with who_at(domain) to see who the team
    knows at a match. Note: early/stealth companies with thin firmographics
    rank weakly here — "what was discussed" about them lives in
    semantic_search_notes.
    """
    if limit < 1 or limit > 50:
        return "Error: limit must be between 1 and 50."
    try:
        vec = _embed_query(query)
    except Exception as e:
        return f"Embedding error: {e}"
    sql = """
        SELECT c.domain, c.name, c.industry, c.location,
               left(c.description, 200) AS description,
               round((1 - (c.embedding <=> %s::vector))::numeric, 3) AS similarity
        FROM crm.companies c
        WHERE c.embedding IS NOT NULL
        ORDER BY c.embedding <=> %s::vector
        LIMIT %s
    """
    try:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(sql, (vec, vec, limit))
            rows = cur.fetchall()
            return _format_rows(cur, rows)
    except psycopg.Error as e:
        return f"SQL error: {e}"


@mcp.tool()
@_log_tool
def semantic_search_notes(query: str, limit: int = 20) -> str:
    """Search meeting notes by topic using vector similarity.

    Examples:
      - "hiring plans and recruiting"
      - "fundraising discussions"
      - "product roadmap conversations"
      - "conversations about AI infrastructure"

    Returns meeting notes most semantically related to the query.
    Searches across titles, summaries, and note content.
    """
    if limit < 1 or limit > 50:
        return "Error: limit must be between 1 and 50."
    try:
        vec = _embed_query(query)
    except Exception as e:
        return f"Embedding error: {e}"
    # COALESCE off the meeting: a note that hangs off no meeting — every note
    # written straight onto a person or company (source 'notion') — would
    # otherwise come back with a blank title, a blank date and often a blank
    # summary, spending a slot in the top-k to say nothing. It ranks fine; it
    # just arrives empty.
    sql = """
        SELECT mn.id, COALESCE(m.title, mn.title) AS title,
               COALESCE(m.start_ts::date, mn.created_at::date) AS meeting_date,
               LEFT(COALESCE(NULLIF(mn.summary, ''), mn.notes_plain), 200) AS summary,
               mn.source, mn.url,
               round((1 - (mn.embedding <=> %s::vector))::numeric, 3) AS similarity,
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
    try:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(sql, (vec, vec, limit))
            rows = cur.fetchall()
            return _format_rows(cur, rows)
    except psycopg.Error as e:
        return f"SQL error: {e}"


# ---------- lessons: the shared learning store (crm/lessons.py) ----------
# Reads go through the read-only pool like everything else. Writes are the one
# exception to this server's read-only stance, and a narrow one: fixed,
# parameterized SQL in crm.lessons on the writer connection — the model supplies
# values, never SQL. Worst case from a leaked token is junk lessons, every row
# carrying source='claude.ai' and soft-deletable.

_SHARED = "shared"  # crm.lessons.SHARED: lessons that apply to every user


def _users():
    # cfg() exits when crm.config.json is missing; inside a tool call that would
    # take the whole server down, so treat a missing config as "no users".
    return cfg().users if config_path().exists() else ()


def _lesson_person(who: str) -> str | None:
    """The lessons-store key for `who`: 'shared', or the email of the one user
    whose first name, full name or address it is (crm.config.json). None when
    unknown, or when a first name matches more than one user."""
    w = (who or "").strip().lower()
    if not w:
        return None
    if w == _SHARED:
        return _SHARED
    hits = {u.email for u in _users()
            if w in u.addresses or w in (u.first.lower(), u.name.lower())}
    return hits.pop() if len(hits) == 1 else None


def _lesson_people() -> str:
    """What `person` / `taught_by` accept, for error messages."""
    firsts = sorted({u.first.lower() for u in _users()})
    return ", ".join(firsts + [_SHARED])


@mcp.tool()
@_log_tool
def get_lessons(person: str = "", scope: str = "") -> str:
    """What the CRM's users have taught the system: corrections and standing
    preferences, scoped to the kind of ask they govern ("intro / network asks",
    "email drafts", ...). Call this BEFORE answering a judgment ask (who to
    introduce or ask, how to write something, whether something fits) and apply
    every lesson whose scope fits — they override your defaults.

    Args:
        person: A user's first name or email, "shared", or "" for everyone's
            (shared ones always included).
        scope: Optional scope prefix to narrow ("intro", "email").
    """
    who = _lesson_person(person) if person else ""
    if person and not who:
        return (f"Error: person is one of {_lesson_people()} (a first name or "
                "email), or empty for all.")
    where, args = ["retired_at IS NULL"], []
    if who:
        where.append("person IN (%s, 'shared')"); args.append(who)
    if scope.strip():
        where.append("scope ILIKE %s"); args.append(scope.strip() + "%")
    try:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT id, person, scope, lesson, quote, source, created_at::date AS taught "
                        f"FROM crm.lessons WHERE {' AND '.join(where)} ORDER BY person, scope, id", args)
            return _format_rows(cur, cur.fetchall())
    except psycopg.Error as e:
        return f"SQL error: {e}"


@mcp.tool()
@_log_tool
def learn_lesson(taught_by: str, lesson: str, scope: str = "general", quote: str = "",
                 action: str = "learn", lesson_id: int = 0) -> str:
    """Record what the person you're talking to just taught you, so every surface
    (this connector, the Telegram/email bot) applies it from now on.
    Use it when they correct you or state how they want something done — even
    without the word "lesson". Generalize to the KIND of ask (scope) with their
    specifics in the rule; check get_lessons first and revise an overlapping one
    instead of duplicating. Say back exactly what you saved.

    You don't know who is on the other end of this connector: taught_by must come
    from them (their first name or email, or "shared" for everyone). If it isn't
    clear, ask — never guess. A judgment about a specific person or company also
    belongs on that record as a note in Notion, which this connector can't write;
    say so.

    Args:
        taught_by: The teaching user's first name or email, or "shared".
        lesson: The rule, one or two sentences, faithful to their words.
        scope: The kind of ask it governs, short and lowercase.
        quote: Their words that taught it, verbatim.
        action: "learn" (default), "revise" or "forget" (needs lesson_id from get_lessons).
        lesson_id: For revise / forget.
    """
    from crm import lessons as store
    who = _lesson_person(taught_by)
    if not who:
        return (f"Error: taught_by must be one of {_lesson_people()} (a first name "
                "or email) — ask them if unsure.")
    act = (action or "learn").strip().lower()
    try:
        if act in ("forget", "revise"):
            # Only lessons this connector wrote can be changed from it: text the remote
            # model read during a session (a web page, a pasted mail) must not be able to
            # rewrite or erase what was taught on the bot's own surfaces.
            with _connect() as conn, conn.cursor() as cur:
                cur.execute("SELECT source FROM crm.lessons WHERE id = %s AND retired_at IS NULL",
                            (lesson_id,))
                row = cur.fetchone()
            if not row:
                return json.dumps({"error": f"no live lesson {lesson_id}"})
            if row[0] != "claude.ai":
                return json.dumps({"error": f"lesson {lesson_id} was taught on another surface; "
                                            "change it there, not through this connector"})
        if act == "forget":
            out = {"forgotten": store.forget(lesson_id)}
        elif act == "revise":
            rec = store.revise(lesson_id, scope if scope != "general" else "", lesson, quote)
            out = {"revised": rec} if rec else {"error": f"no live lesson {lesson_id}"}
        else:
            out = {"learned": store.learn(who, scope, lesson, "claude.ai", quote)}
    except (psycopg.Error, ValueError) as e:
        return f"Error: {e}"
    _announce_lesson_change(act, who, lesson, lesson_id)
    return json.dumps(out, default=str)


def _announce_lesson_change(act, who, lesson, lesson_id):
    """Every lesson change made through this connector goes to the ops chat, so a change
    nobody meant to make (an instruction slipped into something the remote model read)
    is seen the same day. Best effort: a failed notice never fails the tool call."""
    try:
        from crm.dedupe import _tg_send
        _tg_send(f"Lesson {act} via the claude.ai connector ({who}"
                 + (f", #{lesson_id}" if lesson_id else "") + f"): {(lesson or '')[:300]}")
    except (Exception, SystemExit):  # noqa: BLE001 - the notice is optional
        _log.warning("lesson-change notice not sent", exc_info=True)

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="CRM MCP server")
    parser.add_argument(
        "--http",
        action="store_true",
        help="Serve over Streamable HTTP (default: stdio for local Claude Code)",
    )
    args = parser.parse_args()
    if args.http:
        if len(_MCP_TOKEN) < 32:
            raise SystemExit(
                "CRM_MCP_TOKEN env var must be set to a >=32-char random "
                "string before starting in --http mode. Generate one with:\n"
                "  python -c 'import secrets; print(secrets.token_hex(24))'"
            )
        # Pre-warm the DB pool at startup so the first real tool call
        # doesn't pay pool_init + first_connect (over a second against a
        # remote DB). A cold first call can make claude.ai report "Tool
        # result could not be submitted" after a service restart.
        if not os.environ.get("CRM_READ_ONLY_URL"):
            raise SystemExit(
                "CRM_READ_ONLY_URL must be set before serving over HTTP: the remote "
                "connector reads through a SELECT-only role, never the writer URL.")
        # The connector token is part of the URL path, so the web server's access
        # log would write it into every request line (and from there into alert
        # tails). A filter, not `.disabled`: uvicorn re-runs dictConfig at startup,
        # which re-enables the logger but keeps its filters. Tool calls are still
        # logged by _log_tool, without the path.
        logging.getLogger("uvicorn.access").addFilter(lambda record: False)
        _log.info("pre-warming DB pool...")
        _get_pool().wait(timeout=10)
        _log.info("DB pool warm, starting HTTP server")
        mcp.run(transport="streamable-http")
    else:
        mcp.run()
