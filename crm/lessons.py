"""Lessons: what the users have taught the system, one store for every surface.

Table crm.lessons. `person` is a user's email or 'shared'; `scope` names the kind
of ask a lesson governs. Readers: the bot (every turn, the requester's + shared
lessons in its system prompt) and the MCP server. Writers go through this module
only — fixed, parameterized SQL on the writer connection — so no surface writes
lessons with free-form SQL.

CLI:
    python -m crm.lessons list   [--person P] [--scope-prefix S]
    python -m crm.lessons learn  --person P --scope S --lesson L [--quote Q] --source SRC
    python -m crm.lessons revise --id N [--scope S] [--lesson L] [--quote Q]
    python -m crm.lessons forget --id N
    python -m crm.lessons import-file PATH --person P --source SRC [--apply]
Every command prints JSON.
"""
from __future__ import annotations

import argparse
import json
import sys

from crm.db import connect

SHARED = "shared"
_COLS = "id, person, scope, lesson, quote, source, created_at, updated_at"


def _rows(cur):
    names = [d.name for d in cur.description]
    out = []
    for r in cur.fetchall():
        d = dict(zip(names, r))
        for k in ("created_at", "updated_at"):
            d[k] = d[k].isoformat(timespec="minutes") if d.get(k) else None
        out.append(d)
    return out


def live(person: str = "", scope_prefix: str = "") -> list[dict]:
    """Live lessons for `person` plus the shared ones (all of them when person is
    empty), optionally only scopes starting with `scope_prefix`."""
    where, args = ["retired_at IS NULL"], []
    if person:
        where.append("person IN (%s, %s)")
        args += [person.strip().lower(), SHARED]
    if scope_prefix:
        where.append("scope LIKE %s")
        args.append(scope_prefix.strip().lower() + "%")
    with connect() as conn, conn.cursor() as cur:
        cur.execute(f"SELECT {_COLS} FROM crm.lessons WHERE {' AND '.join(where)} "
                    "ORDER BY scope, id", args)
        return _rows(cur)


def learn(person: str, scope: str, lesson: str, source: str, quote: str = "") -> dict:
    if not (lesson or "").strip():
        raise ValueError("empty lesson")
    if not (source or "").strip():
        raise ValueError("source (the surface writing it) is required")
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            f"INSERT INTO crm.lessons (person, scope, lesson, quote, source) "
            f"VALUES (%s, %s, %s, %s, %s) RETURNING {_COLS}",
            [person.strip().lower(), (scope or "general").strip().lower()[:80],
             lesson.strip()[:1000], (quote or "").strip()[:600] or None, source.strip()])
        row = _rows(cur)[0]
        conn.commit()
        return row


def revise(lid: int, scope: str = "", lesson: str = "", quote: str = "") -> dict | None:
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            f"UPDATE crm.lessons SET scope = COALESCE(NULLIF(%s, ''), scope), "
            f"lesson = COALESCE(NULLIF(%s, ''), lesson), quote = COALESCE(NULLIF(%s, ''), quote), "
            f"updated_at = now() WHERE id = %s AND retired_at IS NULL RETURNING {_COLS}",
            [(scope or "").strip().lower()[:80], (lesson or "").strip()[:1000],
             (quote or "").strip()[:600], int(lid)])
        rows = _rows(cur)
        conn.commit()
        return rows[0] if rows else None


def forget(lid: int) -> bool:
    with connect() as conn, conn.cursor() as cur:
        cur.execute("UPDATE crm.lessons SET retired_at = now(), updated_at = now() "
                    "WHERE id = %s AND retired_at IS NULL", [int(lid)])
        hit = cur.rowcount == 1
        conn.commit()
        return hit


def import_file(path: str, person: str, source: str, apply: bool = False) -> dict:
    """Load lessons from a JSON file ({"lessons": [{scope, lesson, quote}]}, the
    shape `list` prints), e.g. to carry them into another deployment. Dry run
    unless apply; skips a lesson whose exact text is already live for that
    person, so a re-run adds nothing."""
    data = json.load(open(path))
    existing = {r["lesson"] for r in live(person)}
    todo = []
    for r in data.get("lessons", []):
        text = (r.get("lesson") or "").strip()
        if not text or text in existing:
            continue
        todo.append({"scope": (r.get("scope") or "general").strip().lower(),
                     "lesson": text, "quote": r.get("quote") or ""})
    if apply:
        for t in todo:
            learn(person, t["scope"], t["lesson"], source, t["quote"])
    return {"would_add" if not apply else "added": len(todo), "lessons": todo}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="crm.lessons")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("list"); p.add_argument("--person", default=""); p.add_argument("--scope-prefix", default="")
    p = sub.add_parser("learn")
    for a in ("--person", "--scope", "--lesson", "--source"):
        p.add_argument(a, required=a != "--scope", default="general" if a == "--scope" else None)
    p.add_argument("--quote", default="")
    p = sub.add_parser("revise"); p.add_argument("--id", type=int, required=True)
    for a in ("--scope", "--lesson", "--quote"):
        p.add_argument(a, default="")
    p = sub.add_parser("forget"); p.add_argument("--id", type=int, required=True)
    p = sub.add_parser("import-file"); p.add_argument("path")
    p.add_argument("--person", required=True); p.add_argument("--source", required=True)
    p.add_argument("--apply", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "list":
        out = {"lessons": live(a.person, a.scope_prefix)}
    elif a.cmd == "learn":
        out = {"learned": learn(a.person, a.scope, a.lesson, a.source, a.quote)}
    elif a.cmd == "revise":
        rec = revise(a.id, a.scope, a.lesson, a.quote)
        out = {"revised": rec} if rec else {"error": f"no live lesson {a.id}"}
    elif a.cmd == "forget":
        out = {"forgotten": forget(a.id)}
    else:
        out = import_file(a.path, a.person, a.source, a.apply)
    print(json.dumps(out, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
