"""Refresh the per-person stats matviews (schema/001_schema.sql).

- `crm.person_meeting_stats` (meeting_count, last_met_at, categories,
  primary_category) — backs `crm.people`'s meeting aggregates.

- `crm.person_email_stats` (email_count, last_emailed_at) — backs
  `crm.people`'s email aggregates.

Run after each ingest pass so the matviews track the underlying meetings +
emails on the same cadence as ingest. Each refresh is fast (sub-second at
personal-CRM scale).

CONCURRENT refresh keeps reads unblocked during the rebuild, so a query
that lands mid-refresh still answers. Both matviews have a UNIQUE INDEX on
person_id, which is what Postgres requires for
`REFRESH MATERIALIZED VIEW CONCURRENTLY`.
"""
from __future__ import annotations

import logging
import sys
import time

from crm.db import connect

log = logging.getLogger("crm.refresh_stats")

MATVIEWS = (
    "crm.person_meeting_stats",
    "crm.person_email_stats",
)


def refresh_all() -> None:
    """Refresh every matview in `MATVIEWS` concurrently. Logs per-view
    timing.

    REFRESH MATERIALIZED VIEW CONCURRENTLY cannot run inside a multi-
    statement transaction, so each one gets its own autocommit
    connection.
    """
    for name in MATVIEWS:
        t0 = time.perf_counter()
        with connect() as conn:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute(f"REFRESH MATERIALIZED VIEW CONCURRENTLY {name}")
        dt = time.perf_counter() - t0
        log.info("refreshed %s in %.0fms", name, dt * 1000)
        print(f"refreshed {name} in {dt*1000:.0f}ms", flush=True)


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        refresh_all()
        return 0
    except Exception as e:  # noqa: BLE001
        log.exception("refresh_all failed: %s", e)
        return 1


if __name__ == "__main__":
    sys.exit(main())
