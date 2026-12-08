#!/usr/bin/env python3
"""Live Notion schema check: run it after setup, and before every push.

Notion property names are API contract: the sync bridge, the healer, the dedupe
merge and the bot all read and write them by name. This script verifies the live
workspace against that contract, so a rename in Notion without a code change fails
HERE instead of silently breaking a writer:

  1. Schemas: every contract property exists with the right type (a relation also
     with the right target) on All Organizations, All People, Interactions, Error
     Reports and, when `notion.dealflow_db` is set, the Dealflow list. Every
     discovered list (scripts/crmlists.py) has `Name` + `Source`, and its capture
     field (scripts/heal_lists.py CAPTURE), when it has one, has the type the
     healer reads and clears.
  2. Hygiene: `.env`, `crm.config.json`, `secrets/` and `data/` are gitignored, so
     secrets and personal data never land in git.

Exit 0 = contract holds; exit 1 = broken, fix before pushing.

Usage:
    python3 scripts/check_schema.py
"""

import subprocess
import sys

import notionlib as nl
from error_queue import REQUIRED_PROPS as ERRORS_PROPS

# The contract below is importable before any database id is configured (setup can
# build the databases from it); only check_schemas() needs the ids.

# property -> Notion type ("rich_text" is Notion's text). ("relation", key) is a
# relation whose target is the database at `notion.<key>` in crm.config.json.
# crm/notion_sync.py writes CRM ID, the freshness dates and blank identity fields;
# the bot, the healer and dupes.py read and write the rest.
ORGS_PROPS = {
    "Name": "title", "Domain": "url", "CRM ID": "number", "Description": "rich_text",
    "Industry": "rich_text", "Headcount": "number", "Location": "rich_text",
    "LinkedIn": "url", "Year Founded": "number", "Total Funding (USD)": "number",
    "Last Funding Date": "date", "Investors": "rich_text", "Deck": "url",
    "Last Meeting": "date", "Last Email": "date", "Next Meeting": "date",
    "Source": "select", "People": ("relation", "people_db"),
    "Interactions": ("relation", "interactions_db"),
}
PEOPLE_PROPS = {
    "Name": "title", "Email": "email", "Other Emails": "rich_text", "CRM ID": "number",
    "Context": "rich_text", "Affiliation": "rich_text", "Job Titles": "rich_text",
    "LinkedIn": "url", "Location": "rich_text", "Last Contact": "date",
    "Roles": "multi_select", "Source": "select",
    "Organizations": ("relation", "orgs_db"),
    "Interactions": ("relation", "interactions_db"),
}
# `Owner` + `Source` are attribution: the bot stamps them on every logged note and
# sync_granola on every row it creates, and sync_page_history reads `Owner`. Losing
# either silently un-attributes a shared log.
INTERACTION_PROPS = {
    "Title": "title", "Date": "date", "Type": "select", "Source": "select",
    "Summary": "rich_text", "CRM Meeting ID": "number", "Google Event ID": "rich_text",
    "Granola ID": "rich_text", "Note Key": "rich_text", "Owner": "people",
    "Organizations": ("relation", "orgs_db"), "People": ("relation", "people_db"),
}
# The one built-in list. `Organization` is its entity relation (what makes it a
# list); `Referred By` points at the other master as an annotation. Notion keeps no
# status history its API can reach, so `Status Changed` is the only record of when
# a deal last moved (the row's creation or last-edit time is a different fact).
DEALFLOW_PROPS = {
    "Name": "title", "Organization": ("relation", "orgs_db"), "Status": "select",
    "Status Changed": "date", "Priority": "select", "Owner": "people",
    "Lead Source": "select", "Pass Reason": "multi_select",
    "Referred By": ("relation", "people_db"), "Source": "select",
    "Domain": "rollup", "Description": "rollup", "Last Meeting": "rollup",
    "Next Meeting": "rollup", "Last Email": "rollup",
}
LIST_PROPS = {"Name": "title", "Source": "select"}
CAPTURE_TYPE = {"domain": "url", "email": "email"}  # capture kind -> Notion type

fails = []


def check(ok, msg):
    if not ok:
        fails.append(msg)
        print(f"  ! {msg}", flush=True)


def _bare(db_id):
    return (db_id or "").replace("-", "").lower()


def schema_of(label, db_id):
    """-> {property name: spec} of a live database, or None (a failure) if unreadable."""
    try:
        return nl.api("GET", f"/databases/{db_id}")["properties"]
    except RuntimeError as e:
        check(False, f"{label}: cannot read database {db_id} ({e}) — is the id right, "
                     "and is the database shared with the integration?")
        return None


def check_props(label, props, contract):
    targets = {"orgs_db": nl.ORGS_DB, "people_db": nl.PEOPLE_DB,
               "interactions_db": nl.INTERACTIONS_DB}
    for name, want in contract.items():
        spec = props.get(name) or {}
        have = spec.get("type")
        if isinstance(want, tuple):
            key = want[1]
            target = _bare((spec.get("relation") or {}).get("database_id"))
            check(have == "relation" and target == _bare(targets[key]),
                  f"{label}: {name!r} should be a relation to notion.{key}, is "
                  + (f"a relation to {target}" if have == "relation" else str(have)))
        else:
            check(have == want, f"{label}: {name!r} should be {want}, is {have}")


def check_schemas():
    from crmlists import discover_lists   # both resolve database ids on import
    from heal_lists import CAPTURE
    print("schemas:", flush=True)
    dbs = [("All Organizations", nl.ORGS_DB, ORGS_PROPS),
           ("All People", nl.PEOPLE_DB, PEOPLE_PROPS),
           ("Interactions", nl.INTERACTIONS_DB, INTERACTION_PROPS),
           ("Error Reports", nl.ERRORS_DB, ERRORS_PROPS)]  # error_queue.py's write contract
    if nl.DEALFLOW_DB:
        dbs.append(("Dealflow", nl.DEALFLOW_DB, DEALFLOW_PROPS))
    for label, db_id, contract in dbs:
        props = schema_of(label, db_id)
        if props is not None:
            check_props(label, props, contract)
    lists = discover_lists()
    for label, db_id, _rel_prop, master_db in lists:
        props = schema_of(label, db_id)
        if props is None:
            continue
        check_props(label, props, LIST_PROPS)
        cap = CAPTURE[master_db]
        if cap["field"] in props:   # optional: a list without one is healed by title
            want, have = CAPTURE_TYPE[cap["kind"]], props[cap["field"]].get("type")
            check(have == want, f"{label}: capture {cap['field']!r} should be {want}, "
                                f"is {have}")
    print(f"  {len(dbs)} databases + {len(lists)} lists checked", flush=True)


def check_hygiene():
    print("hygiene:", flush=True)
    # Directories keep their slash: their .gitignore patterns are directory-only, and
    # a fresh clone has no secrets/ or data/ yet, so a bare name would look unignored.
    paths = (".env", "crm.config.json", "secrets/", "data/")
    for path in paths:
        ok = subprocess.run(["git", "-c", f"safe.directory={nl.ROOT}", "-C", nl.ROOT, "check-ignore", "-q", path],
                            check=False).returncode == 0
        check(ok, f"{path} is NOT gitignored — secrets/personal data would land in git")
    print(f"  {len(paths)} paths checked: {', '.join(paths)}", flush=True)


def main():
    check_schemas()
    check_hygiene()
    if fails:
        print(f"SCHEMA CHECK FAILED: {len(fails)} failure(s)", flush=True)
        sys.exit(1)
    print("schema OK", flush=True)


if __name__ == "__main__":
    main()
