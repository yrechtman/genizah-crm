"""Auto-discovery of list databases, so new lists get every list behavior
(healer, page history, schema check) with zero code changes.

A "list" is any database the integration can see that has a relation property
targeting a master registry (All Organizations or All People): its rows are
entries, each related to one master record by a relation conventionally named
`Organization` or `Person`. Masters and the Interactions log are excluded by ID.
If a database has master-targeting relations but doesn't fit the pattern (e.g. two
different masters with no single `Organization`/`Person` entity relation), it's
skipped with a warning rather than guessed at.
"""

from notionlib import INTERACTIONS_DB, ORGS_DB, PEOPLE_DB, api

_EXCLUDE = {ORGS_DB, PEOPLE_DB, INTERACTIONS_DB}


def _norm(db_id):
    d = (db_id or "").replace("-", "").lower()
    return f"{d[0:8]}-{d[8:12]}-{d[12:16]}-{d[16:20]}-{d[20:32]}" if len(d) == 32 else db_id


def discover_lists():
    """-> [(label, db_id, relation_prop_name, master_db_id)] for every list DB."""
    lists, cursor = [], None
    while True:
        payload = {"filter": {"value": "database", "property": "object"}, "page_size": 100}
        if cursor:
            payload["start_cursor"] = cursor
        resp = api("POST", "/search", payload)
        for db in resp["results"]:
            db_id = _norm(db["id"])
            if db_id in _EXCLUDE or db.get("archived"):
                continue
            label = "".join(t.get("plain_text", "") for t in db.get("title", [])) or db_id
            rels = [(name, _norm((spec.get("relation") or {}).get("database_id")))
                    for name, spec in (db.get("properties") or {}).items()
                    if spec.get("type") == "relation"]
            masters = [(name, target) for name, target in rels
                       if target in (ORGS_DB, PEOPLE_DB)]
            if not masters:
                continue
            targets = {t for _, t in masters}
            if len(targets) > 1:
                # A list may also point at the other master as an annotation (the
                # Dealflow's `Referred By` → People). The conventionally named entity
                # relation decides what the list is of; without exactly one, guessing
                # would heal the wrong relation, so skip.
                entity = [m for m in masters if m[0] in ("Organization", "Person")]
                if len(entity) != 1:
                    print(f"  ! {label}: relations to BOTH masters and no single "
                          "`Organization`/`Person` relation — not a list, skipped",
                          flush=True)
                    continue
                masters = entity
            # prefer the conventional name if several props point at the master
            masters.sort(key=lambda m: m[0] not in ("Organization", "Person"))
            lists.append((label, db_id, masters[0][0], masters[0][1]))
        if not resp.get("has_more"):
            return sorted(lists)
        cursor = resp["next_cursor"]
