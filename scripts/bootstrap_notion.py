#!/usr/bin/env python3
"""Create the CRM's Notion databases and write their ids into crm.config.json.

Prerequisites:
  1. A Notion internal integration (notion.so/profile/integrations) with read,
     update and insert content + read user information (with email). Its secret
     goes in .env as NOTION_TOKEN.
  2. A page to hold the CRM (e.g. "CRM"), shared with the integration:
     page menu -> Connections -> your integration. Copy the page id from its URL.
  3. crm.config.json with at least one user (copy crm.config.example.json).

    python3 scripts/bootstrap_notion.py --parent <page id or URL>
    python3 scripts/bootstrap_notion.py            # parent = notion.home_page_id
    python3 scripts/bootstrap_notion.py --no-dealflow   # no deal pipeline

Creates All Organizations, All People, Interactions, Dealflow and Error Reports
with every property the code depends on (docs/NOTION_SCHEMA.md), wires the
two-way relations, fills each user's notion_user_id by matching emails, and
saves the ids. Idempotent: a database whose id is already in the config is left
alone. Views (boards, filters) are yours to make in the Notion UI.

Stdlib only.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from crm.config import config_path, load_env  # noqa: E402

load_env()
NOTION_VERSION = "2022-06-28"


def api(method: str, path: str, payload: dict | None = None, attempt: int = 0) -> dict:
    token = os.environ.get("NOTION_TOKEN") or sys.exit("NOTION_TOKEN missing from .env")
    req = urllib.request.Request(
        "https://api.notion.com/v1" + path, method=method,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Authorization": f"Bearer {token}", "Notion-Version": NOTION_VERSION,
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        if e.code in (409, 429) or (e.code >= 500 and method == "GET"):
            if attempt < 5:
                time.sleep(float(e.headers.get("Retry-After") or 2 ** attempt))
                return api(method, path, payload, attempt + 1)
        sys.exit(f"Notion {method} {path} -> {e.code}: {body[:400]}")


def page_id(raw: str) -> str:
    m = re.search(r"([0-9a-f]{32})", raw.replace("-", ""))
    if not m:
        sys.exit(f"not a Notion page id or URL: {raw!r}")
    h = m.group(1)
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


def opts(*names: str) -> list[dict]:
    return [{"name": n} for n in names]


TEXT = {"rich_text": {}}
URL = {"url": {}}
NUM = {"number": {"format": "number"}}
DATE = {"date": {}}
PEOPLE = {"people": {}}
SOURCE = {"select": {"options": opts("Manual", "Email", "Telegram", "Auto-sync")}}

ORGS = {
    "Name": {"title": {}}, "Domain": URL, "CRM ID": NUM, "Description": TEXT,
    "Industry": TEXT, "Headcount": NUM, "Location": TEXT, "LinkedIn": URL,
    "Year Founded": NUM, "Total Funding (USD)": {"number": {"format": "dollar"}},
    "Last Funding Date": DATE, "Investors": TEXT, "Deck": URL,
    "Last Meeting": DATE, "Last Email": DATE, "Next Meeting": DATE, "Source": SOURCE,
}
PEOPLE_PROPS = {
    "Name": {"title": {}}, "Email": {"email": {}}, "Other Emails": TEXT, "CRM ID": NUM,
    "Context": TEXT, "Affiliation": TEXT, "Job Titles": TEXT, "LinkedIn": URL,
    "Location": TEXT, "Last Contact": DATE,
    "Roles": {"multi_select": {"options": opts("Founder", "CEO", "Investor", "Contact")}},
    "Source": SOURCE,
}
INTERACTIONS = {
    "Title": {"title": {}}, "Date": DATE,
    "Type": {"select": {"options": opts("Meeting", "Note", "Email", "Telegram")}},
    "Source": {"select": {"options": opts("Telegram", "Email", "Manual", "Auto-sync",
                                          "Granola sync")}},
    "Summary": TEXT, "CRM Meeting ID": NUM, "Google Event ID": TEXT, "Granola ID": TEXT,
    "Note Key": TEXT, "Owner": PEOPLE,
}
DEALFLOW = {
    "Name": {"title": {}},
    "Status": {"select": {"options": opts(
        "On Radar", "First Meeting", "Second Meeting", "Diligence", "Committed",
        "Closing", "Portfolio", "Passed", "Lost", "Tracking")}},
    "Status Changed": DATE,
    "Priority": {"select": {"options": opts("High", "Medium", "Low")}},
    "Owner": PEOPLE,
    "Lead Source": {"select": {"options": opts("Inbound", "Intro", "Investor share",
                                               "Portfolio", "Outbound", "Event")}},
    "Pass Reason": {"multi_select": {"options": opts(
        "Team", "Product", "Market size", "Valuation", "Out of scope", "Stage",
        "Crowded market", "Conflict", "Timing")}},
    "Source": SOURCE,
}
ERRORS = {
    "Name": {"title": {}},
    "Status": {"select": {"options": opts("New", "Investigating", "Fixed", "Ignored")}},
    "Job": {"select": {"options": opts("pipeline", "notion-sync", "dedupe", "granola-notion",
                                       "reminders", "telegram-bot", "email-bot", "mcp")}},
    "Source": {"select": {"options": opts("systemd", "bot", "manual", "cron")}},
    "Error": TEXT, "Signature": TEXT, "Count": NUM, "First Seen": DATE, "Last Seen": DATE,
    "Host": TEXT, "Unit": TEXT,
}


def create_db(parent: str, title: str, props: dict) -> str:
    db = api("POST", "/databases", {
        "parent": {"type": "page_id", "page_id": parent},
        "title": [{"type": "text", "text": {"content": title}}],
        "properties": props})
    print(f"  created {title}: {db['id']}")
    return db["id"]


def relate(db_id: str, name: str, target: str, back_name: str | None) -> None:
    """Add relation `name` on db_id -> target. With back_name, make it two-way
    and rename the synced property Notion creates on the target."""
    spec = ({"database_id": target, "type": "dual_property", "dual_property": {}}
            if back_name else
            {"database_id": target, "type": "single_property", "single_property": {}})
    before = set(api("GET", f"/databases/{target}")["properties"]) if back_name else set()
    api("PATCH", f"/databases/{db_id}", {"properties": {name: {"relation": spec}}})
    if not back_name:
        return
    after = api("GET", f"/databases/{target}")["properties"]
    synced = [p for p in after if p not in before and after[p]["type"] == "relation"]
    if synced and synced[0] != back_name:
        api("PATCH", f"/databases/{target}", {"properties": {synced[0]: {"name": back_name}}})


def rollup(db_id: str, name: str, relation: str, prop: str) -> None:
    api("PATCH", f"/databases/{db_id}", {"properties": {name: {"rollup": {
        "relation_property_name": relation, "rollup_property_name": prop,
        "function": "show_original"}}}})


def exists(db_id: str) -> bool:
    """True if the configured id is a database the integration can see."""
    if not db_id:
        return False
    req = urllib.request.Request(
        f"https://api.notion.com/v1/databases/{db_id}",
        headers={"Authorization": f"Bearer {os.environ.get('NOTION_TOKEN', '')}",
                 "Notion-Version": NOTION_VERSION})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.load(resp).get("object") == "database"
    except urllib.error.HTTPError as e:
        if e.code in (400, 404):
            print(f"  ! configured id {db_id} not visible to the integration; creating a new one")
            return False
        raise


def fill_user_ids(conf: dict) -> None:
    by_email = {}
    cursor = None
    while True:
        resp = api("GET", "/users" + (f"?start_cursor={cursor}" if cursor else ""))
        for u in resp.get("results", []):
            email = ((u.get("person") or {}).get("email") or "").lower()
            if email:
                by_email[email] = u["id"]
        if not resp.get("has_more"):
            break
        cursor = resp.get("next_cursor")
    for user in conf.get("users", []):
        addrs = [user.get("email", "").lower(), *[a.lower() for a in user.get("aliases", [])]]
        hit = next((by_email[a] for a in addrs if a in by_email), None)
        if hit and not user.get("notion_user_id"):
            user["notion_user_id"] = hit
            print(f"  notion_user_id set for {user.get('email')}")
        elif not hit and not user.get("notion_user_id"):
            print(f"  ! no Notion member with {user.get('email')}: set notion_user_id by hand "
                  "(Owner fields stay empty for this user until you do)")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--parent", help="page id or URL to create the databases under")
    ap.add_argument("--no-dealflow", action="store_true",
                    help="skip the Dealflow pipeline list (the pipeline tools stay off)")
    args = ap.parse_args()

    path = config_path()
    if not path.exists():
        sys.exit(f"{path} missing: copy crm.config.example.json and add your user(s) first")
    conf = json.loads(path.read_text())
    notion = conf.setdefault("notion", {})
    parent = page_id(args.parent or notion.get("home_page_id") or
                     sys.exit("pass --parent <page id> (or set notion.home_page_id)"))
    notion["home_page_id"] = parent

    print("databases:")
    if not exists(notion.get("orgs_db", "")):
        notion["orgs_db"] = create_db(parent, "All Organizations", ORGS)
    if not exists(notion.get("people_db", "")):
        notion["people_db"] = create_db(parent, "All People", PEOPLE_PROPS)
        relate(notion["people_db"], "Organizations", notion["orgs_db"], "People")
    if not exists(notion.get("interactions_db", "")):
        notion["interactions_db"] = create_db(parent, "Interactions", INTERACTIONS)
        relate(notion["interactions_db"], "Organizations", notion["orgs_db"], "Interactions")
        relate(notion["interactions_db"], "People", notion["people_db"], "Interactions")
    if not args.no_dealflow and not exists(notion.get("dealflow_db", "")):
        notion["dealflow_db"] = create_db(parent, "Dealflow", DEALFLOW)
        relate(notion["dealflow_db"], "Organization", notion["orgs_db"], "Dealflow")
        relate(notion["dealflow_db"], "Referred By", notion["people_db"], None)
        for name, src in (("Domain", "Domain"), ("Description", "Description"),
                          ("Last Meeting", "Last Meeting"), ("Next Meeting", "Next Meeting"),
                          ("Last Email", "Last Email")):
            rollup(notion["dealflow_db"], name, "Organization", src)
    if not exists(notion.get("errors_db", "")):
        notion["errors_db"] = create_db(parent, "Error Reports", ERRORS)

    print("users:")
    fill_user_ids(conf)
    path.write_text(json.dumps(conf, indent=2) + "\n")
    print(f"saved ids to {path}. Check: scripts/check_schema.py (on the VM: crm-run scripts/check_schema.py)")


if __name__ == "__main__":
    main()
