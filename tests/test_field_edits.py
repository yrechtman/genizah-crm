#!/usr/bin/env python3
"""The Notion -> Postgres override gate: which shared fields count as edited.

Pins the two ways the old page-level rule (who last touched the page) lost a
correction, and the cases that must NOT read as an edit. No network, no database.

    python3 tests/test_field_edits.py
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from import_all import ROOT, fixture_env  # noqa: E402

fixture_env(Path(tempfile.mkdtemp()))
sys.path.insert(0, str(ROOT))
from crm import notion_sync as ns  # noqa: E402

PERSON, BOT = "person-user-id", "bot-user-id"
ns._EDITOR_KIND.update({PERSON: "person", BOT: "bot"})
CURSOR = "2026-12-01T10:00:00+00:00"
LATER = "2026-12-01T10:30:00.000Z"

fails = 0


def check(label, got, want):
    global fails
    ok = got == want
    fails += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label}" + ("" if ok else f": got {got}, want {want}"))


def person(**kw):
    row = {"page_id": "p1", "name": "Jon Smith", "email": "jon@example.com",
           "linkedin": "https://www.linkedin.com/in/jonsmith",
           "last_edited": "2026-12-01T09:00:00.000Z", "last_editor": PERSON}
    row.update(kw)
    return row


def after_poll(*rows, kind="person"):
    """The baselines one poll leaves behind, having read these rows."""
    state = {}
    ns.record_baselines(state, kind, list(rows))
    return state["field_baselines"][kind]


base = after_poll(person())

# The two lost corrections.
check("a person's edit survives a later bridge write to the page",
      ns.changed_fields("person", person(name="Jonathan Smith", last_edited=LATER,
                                         last_editor=BOT), base, CURSOR), {"name"})
check("a correction made through the bot counts",
      ns.changed_fields("person", person(linkedin="https://www.linkedin.com/in/jsmith2",
                                         last_edited=LATER, last_editor=BOT), base, CURSOR),
      {"linkedin"})

# Nothing edited, whatever touched the page.
check("bridge stamping Last Contact is not an edit",
      ns.changed_fields("person", person(last_edited=LATER, last_editor=BOT), base, CURSOR),
      set())
check("a person editing some other property is not a shared-field edit",
      ns.changed_fields("person", person(last_edited=LATER, last_editor=PERSON), base, CURSOR),
      set())
check("only the field that changed",
      ns.changed_fields("person", person(email="jon@example.org"), base, CURSOR), {"email"})
check("clearing a field is a change (poll writes nothing for an empty value)",
      ns.changed_fields("person", person(linkedin=None), base, CURSOR), {"linkedin"})

# A baseline is consumed: the next poll sees no change.
edited = person(name="Jonathan Smith", last_edited=LATER, last_editor=BOT)
check("an edit counts once",
      ns.changed_fields("person", edited, after_poll(edited), LATER), set())

# Pages with no baseline fall back to the page-level rule.
check("no baseline, a person edited since the cursor: all fields",
      ns.changed_fields("person", person(last_edited=LATER), {}, CURSOR),
      {"name", "email", "linkedin"})
check("no baseline, a bot edited since the cursor: none",
      ns.changed_fields("person", person(last_edited=LATER, last_editor=BOT), {}, CURSOR),
      set())
check("no baseline, edited before the cursor: none",
      ns.changed_fields("person", person(), {}, CURSOR), set())
check("no baseline and no cursor (first run ever): none",
      ns.changed_fields("person", person(last_edited=LATER), {}, None), set())

# Orgs: Name only.
org = {"page_id": "o1", "name": "Acme", "domain": "acme.com",
       "last_edited": LATER, "last_editor": BOT}
obase = after_poll(org, kind="org")
check("org rename through the bot counts",
      ns.changed_fields("org", dict(org, name="Acme Robotics"), obase, CURSOR), {"name"})
check("org page touched, name unchanged: none",
      ns.changed_fields("org", org, obase, CURSOR), set())

# Baselines never hold the values themselves (the state file is not a copy of the CRM).
check("baselines hold hashes, not names or addresses",
      any(v in str(base) for v in ("Jon", "example", "linkedin")), False)
check("a page deleted from Notion drops out of the baselines",
      list(after_poll(person(page_id="p2"))), ["p2"])

print(f"test_field_edits: {'clean' if not fails else f'{fails} failed'}")
sys.exit(1 if fails else 0)
