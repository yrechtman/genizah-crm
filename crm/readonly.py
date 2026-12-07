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
