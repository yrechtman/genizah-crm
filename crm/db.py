"""Tiny DB helpers for the writers. Everything flows through psycopg 3.

Read-only surfaces use crm.readonly instead.
"""
from __future__ import annotations

import os
import time
from contextlib import contextmanager

import psycopg

from crm import config  # noqa: F401  (loads .env)

DATABASE_URL = os.environ["DATABASE_URL"]

# A managed Postgres hostname can fail DNS resolution or refuse a connection
# transiently. Retry the connection attempt a few times on those errors so
# unattended (timer) runs don't fail spuriously.
CONNECT_RETRIES = 5
CONNECT_BACKOFF = 2.0  # seconds between retries


@contextmanager
def connect():
    """Yields a psycopg connection with autocommit off. Caller commits."""
    # Retry only the connection attempt. The loop used to wrap the `yield` too,
    # so an OperationalError raised mid-run by the caller's own query (a statement
    # timeout, a connection reset during DB maintenance) was caught here, a second
    # connection was opened, and contextlib reported "generator didn't stop after
    # throw()" in place of the real error.
    conn = None
    for attempt in range(CONNECT_RETRIES):
        try:
            conn = psycopg.connect(DATABASE_URL, connect_timeout=20)
            break
        except psycopg.OperationalError as e:
            msg = str(e).lower()
            transient = any(s in msg for s in (
                "failed to resolve host", "temporary failure in name resolution",
                "could not translate", "timeout", "connection refused",
                "connection reset",
            ))
            if not transient or attempt == CONNECT_RETRIES - 1:
                raise
            time.sleep(CONNECT_BACKOFF * (attempt + 1))
    with conn:  # commits or rolls back, then closes: same as `with psycopg.connect()`
        yield conn
