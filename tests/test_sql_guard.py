#!/usr/bin/env python3
"""The read-only guard for model-written SQL (crm/readonly.py), against bypass
attempts and ordinary reads. Defense in depth: the database role is SELECT-only
and sessions are READ ONLY regardless; this keeps writes, session changes and
expensive side effects from ever being sent.

    python3 tests/test_sql_guard.py
"""
import ast
import re
import sys
from pathlib import Path

SRC = (Path(__file__).resolve().parent.parent / "crm" / "readonly.py").read_text()
ns = {"re": re}
for node in ast.parse(SRC).body:
    names = ({node.name} if isinstance(node, ast.FunctionDef)
             else {t.id for t in getattr(node, "targets", []) if isinstance(t, ast.Name)})
    if names & {"_READ_START", "_FORBIDDEN_SQL", "_sql_skeleton", "check_read_only_sql"}:
        exec(compile(ast.Module([node], []), "readonly", "exec"), ns)
check = ns["check_read_only_sql"]

ok_q = ["select count(*) from crm.people", "SELECT name FROM crm.people WHERE title ILIKE '%update%'",
        "with x as (select 1) select * from x", "explain select 1", "select 'a--b', \"set\" from t",
        "select * from crm.meetings order by start_ts desc limit 5 offset 10;", "show timezone",
        "SELECT p.name -- comment with ; and delete\nFROM crm.persons p", "select 'it''s' as a"]
bad_q = ["set statement_timeout=0", "reset all", "do $$begin execute 'del'||'ete from x'; end$$",
         "merge into t using s on true when matched then delete", "select * into newt from crm.persons",
         "with d as (delete from crm.lessons returning *) select * from d", "select set_config('statement_timeout','0',false)",
         "select pg_sleep(100)", "select pg_read_file('/etc/passwd')", "copy crm.persons to stdout",
         "select 1; delete from crm.lessons", "select '--' ; delete from crm.lessons",
         "select 1 /* ' */ ; delete from x", "select query_to_xml('delete from x', true, true, '')",
         "SeLeCt 1;\nDeLeTe from x", "/* x */ update crm.persons set name='x'", "select lo_import('/etc/passwd')",
         "select * from dblink('host=x', 'select 1')", "call p()", "select pg_advisory_lock(1)"]


def main() -> int:
    fail = 0
    for q in ok_q:
        err = check(q)
        fail += err is not None
        print(("ok   " if err is None else "FAIL ") + "allowed:", q[:70].replace("\n", " "))
    for q in bad_q:
        err = check(q)
        fail += err is None
        print(("ok   " if err else "FAIL ") + "blocked:", q[:70].replace("\n", " "))
    total = len(ok_q) + len(bad_q)
    print(f"\n{total - fail}/{total} passed")
    return 1 if fail else 0


if __name__ == "__main__":
    sys.exit(main())
