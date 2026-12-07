"""Command-line tool for viewing and editing persons.

Examples:
    python -m crm.person view jane@example.com
    python -m crm.person view 101
    python -m crm.person set 101 name="Jane Doe" title="Partner" \\
        company_domain=example.com company_name="Example Corp"
    python -m crm.person tag 101 +friend +close +nyc -investor
    python -m crm.person note 101 "Met at a conference in March"
    python -m crm.person alias 101 jane.doe@example.org  # point email at person 101
    python -m crm.person merge 101 102                  # keep 101, drop 102
    python -m crm.person unmerge 102                     # undo: restore 102
    python -m crm.person search "acme"
    python -m crm.person who-at example.com
    python -m crm.person who-in "new york"

Merges are reversible. Every merge here (like the dedupe worker's) snapshots both
rows to crm.merge_log before crm.merge_persons folds the drop row into the keep
row, and `unmerge` puts the drop row back from that snapshot.
"""
from __future__ import annotations

import argparse
import sys
from textwrap import fill
from typing import Any

from psycopg.types.json import Jsonb

from crm.db import connect

# ---------------------------------------------------------------------------
# lookup helpers
# ---------------------------------------------------------------------------
def resolve_person_id(cur, ref: str) -> int | None:
    """Accept either an id (int) or an email; return person id."""
    ref = ref.strip()
    if ref.isdigit():
        cur.execute("SELECT id FROM crm.persons WHERE id = %s", (int(ref),))
    else:
        cur.execute("SELECT person_id FROM crm.contacts WHERE email = %s", (ref.lower(),))
    row = cur.fetchone()
    return row[0] if row else None


def must_resolve(cur, ref: str) -> int:
    pid = resolve_person_id(cur, ref)
    if pid is None:
        sys.exit(f"No person found for {ref!r}")
    return pid


# ---------------------------------------------------------------------------
# view
# ---------------------------------------------------------------------------
VIEW_SQL = """
SELECT id, name, title, company_name, company_domain,
       location_city, location_region, location_country,
       linkedin_url, twitter_handle, github_handle, website, phone,
       bio, tags, notes, enriched_at, enrichment_source,
       emails, meeting_count, last_met_at, first_seen_at
FROM crm.people WHERE id = %s
"""

def cmd_view(args):
    with connect() as conn, conn.cursor() as cur:
        pid = must_resolve(cur, args.who)
        cur.execute(VIEW_SQL, (pid,))
        r = cur.fetchone()
        cols = [d.name for d in cur.description]
        d = dict(zip(cols, r))
        print(f"\n[person {d['id']}]  {d['name'] or '(no name)'}")
        if d["title"] or d["company_name"]:
            print(f"  {d['title'] or ''}" + (" @ " if d["title"] and d["company_name"] else "") + (d["company_name"] or ""))
        loc = ", ".join(x for x in [d["location_city"], d["location_region"], d["location_country"]] if x)
        if loc: print(f"  location:     {loc}")
        if d["emails"]:  print(f"  emails:       {', '.join(d['emails'])}")
        if d["linkedin_url"]:  print(f"  linkedin:     {d['linkedin_url']}")
        if d["twitter_handle"]: print(f"  twitter:      @{d['twitter_handle']}")
        if d["github_handle"]:  print(f"  github:       {d['github_handle']}")
        if d["website"]:        print(f"  website:      {d['website']}")
        if d["phone"]:          print(f"  phone:        {d['phone']}")
        if d["tags"]:           print(f"  tags:         {', '.join(d['tags'])}")
        print(f"  meetings:     {d['meeting_count']} (last met {d['last_met_at']})")
        if d["enriched_at"]:
            print(f"  enriched:     {d['enriched_at']:%Y-%m-%d} via {d['enrichment_source']}")
        else:
            print("  enriched:     never")
        if d["bio"]:
            print("  bio:")
            print(fill(d["bio"], width=80, initial_indent="    ", subsequent_indent="    "))
        if d["notes"]:
            print("  notes:")
            for line in d["notes"].splitlines():
                print("    " + line)
        print()


# ---------------------------------------------------------------------------
# set fields
# ---------------------------------------------------------------------------
SETTABLE = {
    "name", "given_name", "family_name", "title", "company_name", "company_domain",
    "location_city", "location_region", "location_country",
    "linkedin_url", "twitter_handle", "github_handle", "website", "phone", "bio",
}

def cmd_set(args):
    with connect() as conn, conn.cursor() as cur:
        pid = must_resolve(cur, args.who)
        updates: dict[str, Any] = {}
        for kv in args.kv:
            if "=" not in kv:
                sys.exit(f"expected field=value, got: {kv!r}")
            k, v = kv.split("=", 1)
            k = k.strip()
            if k not in SETTABLE:
                sys.exit(f"{k!r} is not a settable field. Allowed: {sorted(SETTABLE)}")
            updates[k] = v.strip() or None
        if not updates:
            sys.exit("nothing to set")
        sets = ", ".join(f"{k} = %({k})s" for k in updates)
        updates["_id"] = pid
        cur.execute(f"UPDATE crm.persons SET {sets} WHERE id = %(_id)s", updates)
        conn.commit()
        print(f"updated person {pid}:", ", ".join(updates.keys() - {"_id"}))


# ---------------------------------------------------------------------------
# tags (+/-)
# ---------------------------------------------------------------------------
def cmd_tag(args):
    with connect() as conn, conn.cursor() as cur:
        pid = must_resolve(cur, args.who)
        add, rem = [], []
        for t in args.tags:
            if t.startswith("+"): add.append(t[1:])
            elif t.startswith("-"): rem.append(t[1:])
            else: add.append(t)
        cur.execute(
            """UPDATE crm.persons
               SET tags = (SELECT array_agg(DISTINCT x)
                           FROM unnest((COALESCE(tags, '{}') || %s::text[])) x
                           WHERE x <> ALL(%s::text[]))
               WHERE id = %s""",
            (add, rem, pid))
        conn.commit()
        cur.execute("SELECT tags FROM crm.persons WHERE id = %s", (pid,))
        print(f"tags now: {cur.fetchone()[0]}")


# ---------------------------------------------------------------------------
# note (append)
# ---------------------------------------------------------------------------
def cmd_note(args):
    with connect() as conn, conn.cursor() as cur:
        pid = must_resolve(cur, args.who)
        cur.execute(
            """UPDATE crm.persons
               SET notes = CASE WHEN notes IS NULL OR notes = '' THEN %s
                                ELSE notes || E'\n' || %s END
               WHERE id = %s""",
            (args.text, args.text, pid))
        conn.commit()
        print(f"note appended to person {pid}")


# ---------------------------------------------------------------------------
# alias: repoint an email at a person
# ---------------------------------------------------------------------------
def cmd_alias(args):
    from crm.exclusions import is_excluded

    with connect() as conn, conn.cursor() as cur:
        pid = must_resolve(cur, args.who)
        email = args.email.strip().lower()
        if is_excluded(email):
            sys.exit(f"{email} is on CRM_EXCLUDED_EMAILS (privacy filter) — "
                     f"it must never become a CRM contact.")
        cur.execute("SELECT person_id FROM crm.contacts WHERE email = %s", (email,))
        row = cur.fetchone()
        if not row:
            # email doesn't exist yet: create the contact pointing directly at pid.
            cur.execute(
                "INSERT INTO crm.contacts (email, person_id) VALUES (%s, %s)",
                (email, pid))
            conn.commit()
            print(f"created contact {email} -> person {pid}")
            return
        current_pid = row[0]
        if current_pid == pid:
            print(f"{email} already points to person {pid}")
            return
        # Repoint the email. Then merge the old person (if it has no other
        # emails) into this one so we don't leak dangling persons.
        cur.execute("UPDATE crm.contacts SET person_id = %s WHERE email = %s", (pid, email))
        # Attendees should follow
        cur.execute(
            "UPDATE crm.attendees SET person_id = %s WHERE contact_email = %s",
            (pid, email))
        cur.execute(
            "SELECT count(*) FROM crm.contacts WHERE person_id = %s", (current_pid,))
        if cur.fetchone()[0] == 0:
            merge_logged(cur, pid, current_pid, "person_alias")
            print(f"repointed {email} -> person {pid}; merged empty old person {current_pid}")
        else:
            print(f"repointed {email} -> person {pid}; old person {current_pid} kept (still has other emails)")
        conn.commit()


# ---------------------------------------------------------------------------
# merge / unmerge (crm.merge_persons + crm.merge_log)
# ---------------------------------------------------------------------------
# Same snapshot shape as the dedupe worker's (crm/dedupe.py apply), so `unmerge`
# reverses either kind of merge.
MERGE_LOG_SQL = """
INSERT INTO crm.merge_log
    (keep_id, drop_id, keep_snapshot, drop_snapshot, drop_contacts, merged_by)
SELECT %(keep)s, %(drop)s,
       (SELECT row_to_json(p) FROM crm.persons p WHERE p.id = %(keep)s),
       (SELECT row_to_json(p) FROM crm.persons p WHERE p.id = %(drop)s),
       (SELECT json_agg(json_build_object('email', c.email, 'name', c.name))
          FROM crm.contacts c WHERE c.person_id = %(drop)s),
       %(by)s
RETURNING id
"""

# The fields crm.merge_persons copies onto the keep row from the drop row only
# where keep had none (COALESCE). Unmerge clears exactly those, and only while
# they still hold the drop row's value, so edits made since the merge survive.
COALESCED = ("name", "given_name", "family_name", "title", "company_domain",
             "company_name", "location_city", "location_region", "location_country",
             "linkedin_url", "twitter_handle", "github_handle", "website", "bio",
             "phone", "enrichment_source", "raw")

# Undo merge_persons on the keep row: the COALESCEd fields above, the tags it
# only got from drop, the notes concatenation and the enriched_at bump (each
# only while unchanged since the merge). Runs before the drop row is re-inserted:
# that releases a linkedin_url keep inherited (unique index).
UNDO_KEEP_SQL = """
WITH k AS (SELECT * FROM jsonb_populate_record(NULL::crm.persons, %(keep_snapshot)s)),
     d AS (SELECT * FROM jsonb_populate_record(NULL::crm.persons, %(drop_snapshot)s))
UPDATE crm.persons p SET
    {coalesced},
    tags = COALESCE((SELECT array_agg(t) FROM unnest(p.tags) t
                      WHERE t = ANY(COALESCE(k.tags, '{{}}'))
                         OR t <> ALL(COALESCE(d.tags, '{{}}'))), '{{}}'),
    notes = CASE WHEN p.notes IS NOT DISTINCT FROM
                      (CASE WHEN k.notes IS NULL THEN d.notes
                            WHEN d.notes IS NULL THEN k.notes
                            ELSE k.notes || E'\\n\\n---\\n' || d.notes END)
                 THEN k.notes ELSE p.notes END,
    enriched_at = CASE WHEN p.enriched_at IS NOT DISTINCT FROM
                            GREATEST(k.enriched_at, d.enriched_at)
                       THEN k.enriched_at ELSE p.enriched_at END
FROM k, d
WHERE p.id = %(keep)s
""".format(coalesced=",\n    ".join(
    f"{c} = CASE WHEN k.{c} IS NULL AND p.{c} IS NOT DISTINCT FROM d.{c} "
    f"THEN NULL ELSE p.{c} END" for c in COALESCED))


def merge_logged(cur, keep: int, drop: int, by: str) -> int:
    """Snapshot both rows to crm.merge_log, then fold drop into keep. The
    snapshot is what makes the merge reversible. Returns the merge_log id."""
    cur.execute(MERGE_LOG_SQL, {"keep": keep, "drop": drop, "by": by})
    log_id = cur.fetchone()[0]
    cur.execute("SELECT crm.merge_persons(%s, %s)", (keep, drop))
    return log_id


def cmd_merge(args):
    with connect() as conn, conn.cursor() as cur:
        keep = must_resolve(cur, args.keep)
        drop = must_resolve(cur, args.drop)
        if keep == drop:
            sys.exit("same person on both sides; nothing to do")
        log_id = merge_logged(cur, keep, drop, "person_cli")
        conn.commit()
        print(f"merged person {drop} into {keep} (merge_log #{log_id}; "
              f"undo: python -m crm.person unmerge {drop})")


def _restore_person(cur, snapshot: dict) -> None:
    """Re-insert a person row, same id, from its merge_log snapshot: the columns
    that exist now and are in the snapshot; any others take their defaults."""
    cur.execute("SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'crm' AND table_name = 'persons'")
    cols = ", ".join(f'"{c}"' for (c,) in cur.fetchall() if c in snapshot)
    cur.execute(f"INSERT INTO crm.persons ({cols}) SELECT {cols} "
                "FROM jsonb_populate_record(NULL::crm.persons, %s)", (Jsonb(snapshot),))


def cmd_unmerge(args):
    """Reverse the latest merge that dropped this person id: restore the row, move
    its addresses (and their attendee / email-participant rows) back, and clear
    what the keep row only had from it. Note links merge_persons moved onto the
    keep row stay there (the snapshot doesn't record them)."""
    drop = args.person
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT id, keep_id, keep_snapshot, drop_snapshot, drop_contacts, candidate_id
               FROM crm.merge_log WHERE drop_id = %s ORDER BY id DESC LIMIT 1""", (drop,))
        row = cur.fetchone()
        if not row:
            cur.execute("SELECT drop_id FROM crm.merge_log WHERE keep_id = %s ORDER BY id",
                        (drop,))
            absorbed = [str(r[0]) for r in cur.fetchall()]
            sys.exit(f"no merge on record that dropped person {drop}"
                     + (f" (it absorbed {', '.join(absorbed)}: unmerge one of those)"
                        if absorbed else ""))
        log_id, keep, keep_snap, drop_snap, contacts, candidate_id = row
        cur.execute("SELECT id FROM crm.persons WHERE id = ANY(%s)", ([keep, drop],))
        present = {r[0] for r in cur.fetchall()}
        if drop in present:
            sys.exit(f"person {drop} exists; nothing to restore")
        if keep not in present:
            sys.exit(f"person {keep}, which absorbed {drop}, was itself merged away "
                     f"later: unmerge {keep} first")

        cur.execute(UNDO_KEEP_SQL, {"keep_snapshot": Jsonb(keep_snap),
                                    "drop_snapshot": Jsonb(drop_snap), "keep": keep})
        _restore_person(cur, drop_snap)
        emails = [c["email"] for c in contacts or [] if c.get("email")]
        cur.execute("UPDATE crm.contacts SET person_id = %s "
                    "WHERE email = ANY(%s::text[]) AND person_id = %s", (drop, emails, keep))
        moved = cur.rowcount
        cur.execute("UPDATE crm.attendees SET person_id = %s "
                    "WHERE contact_email = ANY(%s::text[]) AND person_id = %s",
                    (drop, emails, keep))
        cur.execute("UPDATE crm.email_participants SET person_id = %s "
                    "WHERE email_address = ANY(%s::text[]) AND person_id = %s",
                    (drop, emails, keep))
        # The dedupe worker and the Notion sync both follow merge_log from drop to
        # keep; a log row left behind would keep routing the restored person to keep.
        cur.execute("DELETE FROM crm.merge_log WHERE id = %s", (log_id,))
        if candidate_id is not None:
            # A human said these are two people: the dedupe worker must not re-merge them.
            cur.execute("UPDATE crm.merge_candidates SET status = 'rejected', "
                        "decided_at = now() WHERE id = %s", (candidate_id,))
        conn.commit()
        print(f"restored person {drop} (merge_log #{log_id} reversed): {moved} "
              f"address(es) moved back from person {keep}; note links stay on {keep}")


# ---------------------------------------------------------------------------
# search
# ---------------------------------------------------------------------------
def cmd_search(args):
    q = args.query.lower().strip()
    like = f"%{q}%"
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT id, name, title, company_name, meeting_count, emails
               FROM crm.people
               WHERE lower(coalesce(name,'')) LIKE %s
                  OR lower(coalesce(company_name,'')) LIKE %s
                  OR EXISTS (SELECT 1 FROM unnest(emails) e WHERE lower(e) LIKE %s)
                  OR EXISTS (SELECT 1 FROM unnest(tags) t WHERE lower(t) LIKE %s)
               ORDER BY meeting_count DESC NULLS LAST
               LIMIT 40""",
            (like, like, like, like))
        rows = cur.fetchall()
        print(f"{len(rows)} result(s) for {q!r}:")
        for r in rows:
            pid, name, title, company, n, emails = r
            line = f"  {pid:>5}  {name or '(no name)':35}  {title or '':35}  {company or '':25}  met={n}  {emails[:2] if emails else []}"
            print(line[:250])


def cmd_who_at(args):
    domain = args.domain.lower()
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT id, name, title, meeting_count, emails
               FROM crm.people WHERE company_domain = %s
               ORDER BY meeting_count DESC NULLS LAST""",
            (domain,))
        for r in cur.fetchall():
            pid, name, title, n, emails = r
            print(f"  {pid:>5}  {name or '(no name)':35}  {title or '':40}  met={n}  {emails[:1] if emails else []}")


def cmd_who_in(args):
    loc = args.location.lower()
    like = f"%{loc}%"
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT id, name, title, company_name, meeting_count, emails,
                      location_city, location_region, location_country
               FROM crm.people
               WHERE lower(coalesce(location_city,'')) LIKE %s
                  OR lower(coalesce(location_region,'')) LIKE %s
                  OR lower(coalesce(location_country,'')) LIKE %s
               ORDER BY meeting_count DESC NULLS LAST
               LIMIT 80""",
            (like, like, like))
        for r in cur.fetchall():
            pid, name, title, company, n, emails, city, region, country = r
            loc_s = ", ".join(x for x in [city, region, country] if x)
            print(f"  {pid:>5}  {name or '(no name)':30}  {title or '':30}  {company or '':20}  [{loc_s}]  met={n}")


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def main() -> None:
    p = argparse.ArgumentParser(prog="person")
    sub = p.add_subparsers(dest="cmd", required=True)

    pv = sub.add_parser("view"); pv.add_argument("who"); pv.set_defaults(fn=cmd_view)
    ps = sub.add_parser("set"); ps.add_argument("who"); ps.add_argument("kv", nargs="+"); ps.set_defaults(fn=cmd_set)
    pt = sub.add_parser("tag"); pt.add_argument("who"); pt.add_argument("tags", nargs="+"); pt.set_defaults(fn=cmd_tag)
    pn = sub.add_parser("note"); pn.add_argument("who"); pn.add_argument("text"); pn.set_defaults(fn=cmd_note)
    pa = sub.add_parser("alias"); pa.add_argument("who"); pa.add_argument("email"); pa.set_defaults(fn=cmd_alias)
    pm = sub.add_parser("merge"); pm.add_argument("keep"); pm.add_argument("drop"); pm.set_defaults(fn=cmd_merge)
    pu = sub.add_parser("unmerge", help="restore a person id a merge dropped")
    pu.add_argument("person", type=int); pu.set_defaults(fn=cmd_unmerge)
    pq = sub.add_parser("search"); pq.add_argument("query"); pq.set_defaults(fn=cmd_search)
    pw = sub.add_parser("who-at"); pw.add_argument("domain"); pw.set_defaults(fn=cmd_who_at)
    pi = sub.add_parser("who-in"); pi.add_argument("location"); pi.set_defaults(fn=cmd_who_in)

    args = p.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
