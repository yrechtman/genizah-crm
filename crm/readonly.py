"""Read-only SQL for surfaces that only look: the bot's `query_network` /
`semantic_search` tools, digests, the MCP server.

Connects with CRM_READ_ONLY_URL (a Postgres role with SELECT grants only; see
docs/SETUP.md) and also marks the session read-only, so a model-written query
cannot write even if the role is misconfigured. Falls back to DATABASE_URL only
when CRM_READ_ONLY_URL is unset, and still forces the session read-only.

    from crm.readonly import rows
    rows("SELECT name FROM crm.people WHERE last_met_at > %(since)s", {"since": "2026-01-01"})
"""
from __future__ import annotations

import os
import re

import psycopg
from psycopg.rows import dict_row

from crm import config  # noqa: F401  (loads .env)

STATEMENT_TIMEOUT_MS = int(os.environ.get("CRM_READ_TIMEOUT_MS", "20000"))


def _url() -> str:
    url = os.environ.get("CRM_READ_ONLY_URL") or os.environ.get("DATABASE_URL")
    if not url:
        raise SystemExit("set CRM_READ_ONLY_URL (preferred) or DATABASE_URL in .env")
    return url


def connect():
    conn = psycopg.connect(_url(), connect_timeout=20, row_factory=dict_row)
    conn.read_only = True
    with conn.cursor() as cur:
        cur.execute(f"SET statement_timeout = {STATEMENT_TIMEOUT_MS}")
    return conn


def rows(sql: str, params: dict | tuple | None = None) -> list[dict]:
    with connect() as conn:
        return conn.execute(sql, params).fetchall()


# The read-only guard for model-written SQL. Defense in depth on top of the
# SELECT-only role and READ ONLY sessions: it decides on a skeleton of the
# statement with string literals, quoted identifiers and comments blanked in ONE
# pass (so a comment can't hide a quote and a quote can't hide a comment), then
# requires one statement that starts with a read keyword and names nothing that
# changes state, session settings included (a SET on a pooled connection would
# outlive the call).
_READ_START = ("select", "with", "explain", "show", "values", "table")
_FORBIDDEN_SQL = re.compile(
    r"\b(insert|update|delete|merge|truncate|drop|alter|create|grant|revoke|vacuum|"
    r"reindex|cluster|copy|call|do|set|reset|discard|lock|listen|unlisten|notify|"
    r"prepare|execute|deallocate|refresh|comment|security|import|load|into|checkpoint|"
    r"pg_sleep\w*|pg_read_\w+|pg_ls_\w+|pg_stat_file|lo_\w+|dblink\w*|set_config|"
    r"pg_terminate_backend|pg_cancel_backend|pg_reload_conf|pg_advisory\w*|"
    r"query_to_xml\w*|table_to_xml\w*|cursor_to_xml\w*)\b",
    re.IGNORECASE,
)


def _sql_skeleton(sql: str) -> str:
    """`sql` with '...' literals, "..." identifiers and comments blanked, in one pass.
    An E'..\\'..' string is cut short here, which only ever makes the check stricter."""
    out, i, n = [], 0, len(sql)
    while i < n:
        c = sql[i]
        if c == "'":
            j = i + 1
            while j < n and not (sql[j] == "'" and not sql.startswith("''", j)):
                j += 2 if sql.startswith("''", j) else 1
            out.append("''")
            i = j + 1
        elif c == '"':
            j = sql.find('"', i + 1)
            out.append('""')
            i = n if j < 0 else j + 1
        elif sql.startswith("--", i):
            j = sql.find("\n", i)
            out.append(" ")
            i = n if j < 0 else j
        elif sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            out.append(" ")
            i = n if j < 0 else j + 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def check_read_only_sql(sql: str) -> str | None:
    """None if `sql` is one read-only statement; else the error to return."""
    bare = _sql_skeleton(sql or "").strip().rstrip(";").strip()
    if not bare:
        return "Error: empty query."
    if ";" in bare:
        return "Error: multiple statements are not allowed; run one query at a time."
    if re.search(r"\$\w*\$", bare):
        return "Error: dollar-quoted strings are not allowed here."
    if bare.split(None, 1)[0].lower() not in _READ_START:
        return ("Error: this tool is read-only. Only SELECT/WITH/EXPLAIN/SHOW "
                "statements are accepted.")
    hit = _FORBIDDEN_SQL.search(bare)
    if hit:
        return (f"Error: this tool is read-only; `{hit.group(0)}` is not allowed. "
                "Only plain SELECT/WITH/EXPLAIN/SHOW statements are accepted.")
    return None
