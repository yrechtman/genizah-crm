#!/usr/bin/env python3
"""Heal list-entry <-> master consistency across all list databases.

Humans (and bots) add a list row without setting its master relation, or rename
an entity after entries mirrored its old name. The list invariants are: every
entry relates to exactly one master record, and the entry title mirrors the
master's name. This script restores both, and — so an entity can be added in ONE
gesture from the list without ever opening the master — promotes a captured
identity key onto the master.

A list may carry a writable capture field for its master's key (see CAPTURE):
org lists `Domain (set)` (url) → matched by domain; people lists `Email (set)`
(email) → matched by email (the master's primary `Email` plus any `Other
Emails`). The field is optional: a list without one is healed by title alone.
The human types name + key into one row; this script then:

  1. Orphaned entries (no master relation): match to a master by captured key
     first (the strongest key, and the one the hourly sync matches on), then by
     normalized-exact title. One match -> link. No match -> create the master
     (Source = Manual), seeding the key. Multiple matches -> leave it and report
     (a human / the dedupe pass decides).
  2. Key -> master promotion: coalesce-only (fills a blank master key, never
     clobbers), then clears the capture field so a non-empty capture doubles as a
     "not yet promoted" to-do marker. A capture that conflicts with an existing
     master key is left + reported.
  3. Title drift: entries whose title != master name get retitled (master wins).
  4. Untitled orphans with no capture can't be matched or created -> reported.

Key matching mirrors the sync's keys (crm/notion_sync.py matches orgs on domain,
people on email), so a hand-added row and the hourly sync converge on the SAME
master instead of racing to create two. Idempotent; safe on every run, by hand or
on a timer after the syncs.

Usage:
    python3 scripts/heal_lists.py [--dry-run]
"""

import argparse
import re

from crmlists import discover_lists
from notionlib import ORGS_DB, PEOPLE_DB, api, query_all, sel, title

# master_db -> how to capture/match an identity key on that master's list rows.
#   field:  writable capture property on the list entry (optional per list:
#           absent = nothing captured, the entry is matched by title)
#   master: the master property the key lives in (and gets promoted to)
#   kind:   "domain" | "email" — picks the normalizer + how the value is stored
#   extra:  additional master text props also indexed for matching (not written)
CAPTURE = {
    ORGS_DB:   {"field": "Domain (set)", "master": "Domain", "kind": "domain"},
    PEOPLE_DB: {"field": "Email (set)",  "master": "Email",  "kind": "email",
                "extra": ["Other Emails"]},
}


def norm(name):
    return " ".join((name or "").lower().split())


def norm_domain(s):
    """URL/domain -> bare host: lowercase, no scheme/www/path/port. '' if empty."""
    s = (s or "").strip().lower()
    if not s:
        return ""
    s = re.sub(r"^[a-z]+://", "", s)      # scheme
    s = s.split("/")[0].split("?")[0]     # path / query
    s = s.split("@")[-1].split(":")[0]    # userinfo / port
    if s.startswith("www."):
        s = s[4:]
    return s.strip(".")


def norm_key(kind, s):
    return norm_domain(s) if kind == "domain" else " ".join((s or "").lower().split())


def key_prop_value(kind, norm_val):
    return {"url": "https://" + norm_val} if kind == "domain" else {"email": norm_val}


def clear_prop_value(kind):
    return {"url": None} if kind == "domain" else {"email": None}


def page_title(page):
    return "".join(t.get("plain_text", "") for t in page["properties"]["Name"]["title"])


def prop_scalar(page, prop):
    """Read a url/email/phone/text/title property as a plain string ('' if absent)."""
    p = page["properties"].get(prop) or {}
    t = p.get("type")
    if t in ("url", "email", "phone_number"):
        return p.get(t) or ""
    if t in ("rich_text", "title"):
        return "".join(x.get("plain_text", "") for x in (p.get(t) or []))
    return ""


def master_keys(page, cap):
    """All normalized keys for a master: primary field + any `extra` text fields."""
    keys = set()
    v = norm_key(cap["kind"], prop_scalar(page, cap["master"]))
    if v:
        keys.add(v)
    for extra in cap.get("extra", []):
        for part in re.split(r"[,;\s]+", prop_scalar(page, extra) or ""):
            k = norm_key(cap["kind"], part)
            if k:
                keys.add(k)
    return keys


def master_index(db_id, cap=None):
    """-> (by_name{norm->[id]}, names{id->name}, by_key{key->[id]}, primary{id->key})."""
    by_name, names, by_key, primary = {}, {}, {}, {}
    for page in query_all(db_id):
        pid, name = page["id"], page_title(page)
        names[pid] = name
        if name.strip():
            by_name.setdefault(norm(name), []).append(pid)
        if cap:
            pv = norm_key(cap["kind"], prop_scalar(page, cap["master"]))
            if pv:
                primary[pid] = pv
            for k in master_keys(page, cap):
                by_key.setdefault(k, []).append(pid)
    return by_name, names, by_key, primary


def heal_list(label, db_id, rel_prop, master_db, index, cap, dry_run):
    by_name, names, by_key, primary = index
    n = dict(linked=0, linked_key=0, created=0, promoted=0, retitled=0,
             ambiguous=0, conflict=0, untitled=0)

    def settle_capture(entry_id, master_id, cap_val):
        """Coalesce the captured key onto the master, then clear it (or report a conflict)."""
        if not cap_val:
            return
        have = primary.get(master_id, "")
        if have and have != cap_val:
            n["conflict"] += 1
            print(f"  ! {label}: {names.get(master_id, master_id)!r} has "
                  f"{cap['master']} {have!r} but entry captured {cap_val!r} — left "
                  "for a human", flush=True)
            return
        if not dry_run:
            if not have:
                api("PATCH", f"/pages/{master_id}",
                    {"properties": {cap["master"]: key_prop_value(cap["kind"], cap_val)}})
            api("PATCH", f"/pages/{entry_id}",
                {"properties": {cap["field"]: clear_prop_value(cap["kind"])}})
        if not have:
            by_key.setdefault(cap_val, []).append(master_id)
            primary[master_id] = cap_val
            n["promoted"] += 1

    for page in query_all(db_id):
        entry_id, entry_title = page["id"], page_title(page)
        rel = (page["properties"].get(rel_prop) or {}).get("relation", [])
        cap_val = norm_key(cap["kind"], prop_scalar(page, cap["field"])) if cap else ""

        if rel:  # already linked: mirror title from master, promote any capture
            master_id = rel[0]["id"]
            master_name = names.get(master_id)
            if master_name and master_name.strip() and entry_title != master_name:
                if not dry_run:
                    api("PATCH", f"/pages/{entry_id}",
                        {"properties": {"Name": title(master_name)}})
                n["retitled"] += 1
            settle_capture(entry_id, master_id, cap_val)
            continue

        # orphaned entry: find its master by key, else title, else create one
        if not entry_title.strip() and not cap_val:
            n["untitled"] += 1
            print(f"  ! {label}: untitled orphan entry {entry_id} — needs a human", flush=True)
            continue

        master_id = None
        if cap_val:
            kmatches = by_key.get(cap_val, [])
            if len(kmatches) > 1:
                n["ambiguous"] += 1
                print(f"  ! {label}: {cap['kind']} {cap_val!r} matches {len(kmatches)} "
                      "masters — needs a human/dedupe pass", flush=True)
                continue
            if kmatches:
                master_id = kmatches[0]
                n["linked_key"] += 1
        if master_id is None and entry_title.strip():
            nmatches = by_name.get(norm(entry_title), [])
            if len(nmatches) > 1:
                n["ambiguous"] += 1
                print(f"  ! {label}: {entry_title!r} matches {len(nmatches)} master rows — "
                      "needs a human/dedupe pass", flush=True)
                continue
            if nmatches:
                master_id = nmatches[0]
                n["linked"] += 1
        if master_id is None:
            n["created"] += 1
            if dry_run:
                continue
            props = {"Name": title(entry_title or cap_val), "Source": sel("Manual")}
            if cap_val:
                props[cap["master"]] = key_prop_value(cap["kind"], cap_val)
            master_id = api("POST", "/pages",
                            {"parent": {"database_id": master_db}, "properties": props})["id"]
            names[master_id] = entry_title or cap_val
            if entry_title.strip():
                by_name.setdefault(norm(entry_title), []).append(master_id)
            if cap_val:
                by_key.setdefault(cap_val, []).append(master_id)
                primary[master_id] = cap_val

        if not dry_run:
            api("PATCH", f"/pages/{entry_id}",
                {"properties": {rel_prop: {"relation": [{"id": master_id}]}}})
        settle_capture(entry_id, master_id, cap_val)

    print(f"{label}: linked {n['linked']} (by key {n['linked_key']}), "
          f"masters created {n['created']}, keys promoted {n['promoted']}, "
          f"retitled {n['retitled']}, ambiguous {n['ambiguous']}, "
          f"conflicts {n['conflict']}, untitled {n['untitled']}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    lists = discover_lists()
    print(f"lists discovered: {', '.join(l[0] for l in lists)}", flush=True)
    indexes = {db: master_index(db, CAPTURE.get(db)) for db in (ORGS_DB, PEOPLE_DB)}
    print(f"masters indexed: {len(indexes[ORGS_DB][1])} orgs, "
          f"{len(indexes[PEOPLE_DB][1])} people", flush=True)
    for label, db_id, rel_prop, master_db in lists:
        heal_list(label, db_id, rel_prop, master_db, indexes[master_db],
                  CAPTURE.get(master_db), args.dry_run)
    print("done.", flush=True)


if __name__ == "__main__":
    main()
