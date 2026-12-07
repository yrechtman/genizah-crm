#!/usr/bin/env python3
"""Surface each entity's interaction history in the Notion UI.

Notion's API cannot create per-page filtered views (relation filters are dropped
by the view DSL), and bare relation chips don't show dates. So this script writes
a "Relationship history" section into the page body of every Organization and
Person that has Interactions (and every list entry whose master has some): one
line per interaction, newest first —
    YYYY-MM-DD · Meeting · <owner's first name> · @Interaction-page-mention
The mention opens the Interaction page, which carries the Granola notes. The name is
the interaction's `Owner` — whose meeting or note it was — and is omitted when the row
has none.

Idempotent and re-runnable: the section is found by its heading text and fully
rebuilt each run (safe to run after every calendar/Granola sync; only pages whose
history changed are touched). Everything after the marker heading is owned by
this script — human notes belong above it.

Usage:
    python3 scripts/sync_page_history.py [--orgs-only | --people-only | --lists-only]
                                         [--dry-run] [--limit N]
"""

import argparse

from crmlists import discover_lists
from notionlib import (INTERACTIONS_DB, NOTION_ID_TO_USER, ORGS_DB, PEOPLE_DB, api,
                       query_all)

MARKER = "Relationship history"
MAX_ROWS = 50  # newest N interactions shown per page


def collect_interactions():
    """-> {org_page_id: [(date, type, owner, interaction_page_id)]}, same for people."""
    by_org, by_person = {}, {}
    for page in query_all(INTERACTIONS_DB):
        p = page["properties"]
        date = ((p.get("Date") or {}).get("date") or {}).get("start") or ""
        itype = ((p.get("Type") or {}).get("select") or {}).get("name") or ""
        owner = ", ".join(
            NOTION_ID_TO_USER[u["id"]]["first"] for u in (p.get("Owner") or {}).get("people", [])
            if u.get("id") in NOTION_ID_TO_USER)
        rec = (date, itype, owner, page["id"])
        for r in (p.get("Organizations") or {}).get("relation", []):
            by_org.setdefault(r["id"], []).append(rec)
        for r in (p.get("People") or {}).get("relation", []):
            by_person.setdefault(r["id"], []).append(rec)
    for m in (by_org, by_person):
        for k in m:
            m[k].sort(reverse=True)
    return by_org, by_person


def _prefix(date, itype, owner):
    """The text before the page mention. ONE definition: `wanted_lines` compares against
    what `history_blocks` wrote, so a format change in one place only must not be possible."""
    return f"{date[:10]} · {itype or 'Interaction'} · " + (f"{owner} · " if owner else "")


def history_blocks(recs):
    blocks = [{"type": "heading_2",
               "heading_2": {"rich_text": [{"type": "text", "text": {"content": MARKER}}]}}]
    for date, itype, owner, page_id in recs[:MAX_ROWS]:
        # with several users the log is shared, so say whose interaction this was
        prefix = _prefix(date, itype, owner)
        blocks.append({"type": "bulleted_list_item", "bulleted_list_item": {"rich_text": [
            {"type": "text", "text": {"content": prefix}},
            {"type": "mention", "mention": {"page": {"id": page_id}}},
        ]}})
    if len(recs) > MAX_ROWS:
        blocks.append({"type": "paragraph", "paragraph": {"rich_text": [{"type": "text",
                       "text": {"content": f"… and {len(recs) - MAX_ROWS} older — see the Interactions relation."}}]}})
    return blocks


def page_children(page_id):
    out, cursor = [], None
    while True:
        path = f"/blocks/{page_id}/children?page_size=100"
        if cursor:
            path += f"&start_cursor={cursor}"
        r = api("GET", path)
        out += r["results"]
        if not r.get("has_more"):
            return out
        cursor = r["next_cursor"]


def current_section(children):
    """-> (blocks from marker heading to end, or None if no marker)."""
    for i, b in enumerate(children):
        if b["type"] == "heading_2":
            txt = "".join(t.get("plain_text", "") for t in b["heading_2"]["rich_text"])
            if txt.strip() == MARKER:
                return children[i:]
    return None


def section_lines(blocks):
    """Existing section rendered to comparable lines: 'prefix|mention_page_id'."""
    lines = []
    for b in blocks:
        if b["type"] != "bulleted_list_item":
            continue
        prefix = mention = ""
        for t in b["bulleted_list_item"]["rich_text"]:
            if t["type"] == "text":
                prefix += t["text"]["content"]
            elif t["type"] == "mention" and t["mention"].get("page"):
                mention = t["mention"]["page"]["id"]
        lines.append(f"{prefix}|{mention}")
    return lines


def wanted_lines(recs):
    return [f"{_prefix(d, t, o)}|{pid}" for d, t, o, pid in recs[:MAX_ROWS]]


def rebuild(page_id, recs, dry_run):
    """Replace (or create) the history section; skip if content already matches."""
    children = page_children(page_id)
    section = current_section(children)
    if section is not None and section_lines(section) == wanted_lines(recs):
        return "unchanged"
    if dry_run:
        return "would-update"
    if section is not None:
        for b in section:
            api("DELETE", f"/blocks/{b['id']}")
    blocks = history_blocks(recs)
    for i in range(0, len(blocks), 90):
        api("PATCH", f"/blocks/{page_id}/children", {"children": blocks[i:i + 90]})
    return "updated"


def run(db_label, mapping, args):
    updated = unchanged = 0
    items = list(mapping.items())[: args.limit] if args.limit else list(mapping.items())
    for i, (page_id, recs) in enumerate(items, 1):
        state = rebuild(page_id, recs, args.dry_run)
        updated += state != "unchanged"
        unchanged += state == "unchanged"
        if i % 50 == 0:
            print(f"  {db_label} {i}/{len(items)}", flush=True)
    print(f"{db_label}: {updated} updated, {unchanged} unchanged", flush=True)


def list_entry_mapping(by_org, by_person):
    """{list entry page id: master's recs} for every entry whose master has history."""
    out = {}
    for label, db_id, rel_prop, master_db in discover_lists():
        master = by_org if master_db == ORGS_DB else by_person
        for page in query_all(db_id):
            rel = (page["properties"].get(rel_prop) or {}).get("relation", [])
            recs = master.get(rel[0]["id"]) if rel else None
            if recs:
                out[page["id"]] = recs
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--orgs-only", action="store_true")
    ap.add_argument("--people-only", action="store_true")
    ap.add_argument("--lists-only", action="store_true")
    args = ap.parse_args()

    by_org, by_person = collect_interactions()
    print(f"orgs with history: {len(by_org)} | people with history: {len(by_person)}", flush=True)
    if not (args.people_only or args.lists_only):
        run("orgs", by_org, args)
    if not (args.orgs_only or args.lists_only):
        run("people", by_person, args)
    if not (args.orgs_only or args.people_only):
        entries = list_entry_mapping(by_org, by_person)
        print(f"list entries with history: {len(entries)}", flush=True)
        run("list entries", entries, args)
    print("done.", flush=True)


if __name__ == "__main__":
    main()
