#!/usr/bin/env python3
"""Duplicate detection + merge for the Notion masters (organizations, people).

Two halves, both used by the bots (`bot/crm_tools.py`) and by hand from the CLI:

  1. **Matching** (pure, top of the file). Notion's own filters only do exact and
     substring, so "Acme" and "Acme Industries" read as two companies and a
     second master gets created. `name_core` strips legal/generic suffixes and
     `verdict` grades a pair `same` / `maybe` / `distinct` with a reason. Every
     bot create runs `candidates()` first, so the duplicate isn't made at all;
     `maybe` pairs are reported, never silently collapsed.
  2. **Merge**. Notion has no merge API — collapsing two pages means moving
     everything off one and trashing it. `merge()` repoints inbound relations to
     the survivor (people, interactions, and every list entry — relation props are
     discovered from the live schema, so lists added later are covered), coalesces
     blank survivor fields from the loser (multi-selects and one-way relations are
     unioned), carries the loser's body notes over as an Interaction, files an
     audit Interaction, then archives the loser into Notion's trash. `--dry-run`
     (the default for the bot tool) reports exactly what would move, including
     every value that would be dropped, so nothing lossy happens without a human
     saying yes.
  3. **Sync hand-off**. The hourly bridge (`crm/notion_sync.py`) logs "N stale CRM
     IDs duplicate a live page (need a human Notion page-merge)" and names Postgres
     ids; `merge` wants Notion page ids. `stale_pair` bridges the two, pinning the
     stale row as the loser (see its docstring for why that direction is not a
     judgment call).
  4. **Unmerge**. The audit Interaction carries a machine-readable reversal record
     in its page body (`UNDO_MARKER`), so `unmerge()` can put it all back: the
     duplicate and any absorbed list entry come out of the trash, moved rows point
     at them again, copied values are cleared. Anything a human touched after the
     merge is left alone and reported — the merge is undone, later work is not.

Never written: the minted keys (`CRM ID`, `CRM Meeting ID`, written only by
`crm/notion_sync.py`), the meeting keys, or the Postgres-owned freshness fields
(FROZEN). A loser page carrying a CRM ID is known to Postgres, whose record this
does NOT touch: the plan says so, and Postgres-side canonicalization stays with
the dedupe pass (`crm/dedupe.py`).

Usage:
    python3 scripts/dupes.py scan [orgs|people] [--limit N]
    python3 scripts/dupes.py stale <crm_id>... [--type orgs|people]
    python3 scripts/dupes.py plan  <keep_id> <dup_id> [--type orgs|people]
    python3 scripts/dupes.py merge <keep_id> <dup_id> [--type orgs|people] [--force]
    python3 scripts/dupes.py unmerge <dup_id | audit_interaction_id> [--apply]
"""

import argparse
import json
import re
import unicodedata
from datetime import date

from crmlists import discover_lists
from notionlib import (INTERACTIONS_DB, ORGS_DB, PEOPLE_DB, api, query_all, read_prop,
                       rich, sel, title)
from sync_page_history import MARKER

# ---------- matching (pure: no Notion calls, unit-testable) ----------

# Tokens that don't distinguish two companies. Kept deliberately tight: words
# that DO distinguish firms (Ventures, Capital, Partners, Health, Bio, ...) stay
# out, so "Foobar Ventures" never collapses into "Foobar Capital".
GENERIC = {
    "inc", "incorporated", "llc", "lp", "llp", "ltd", "limited", "plc", "corp",
    "corporation", "co", "company", "companies", "gmbh", "ag", "sa", "sas", "sarl",
    "srl", "spa", "bv", "nv", "ab", "as", "oy", "pte", "pty", "kk",
    "industries", "technologies", "technology", "tech", "labs", "lab",
    "laboratories", "systems", "software", "solutions", "studio", "studios",
    "group", "holdings", "holding", "ai", "io", "hq",
}
_PUNCT = re.compile(r"[^\w\s]+", re.UNICODE)


def norm_name(s):
    """Lowercased, unaccented, punctuation-free, whitespace-collapsed name."""
    s = unicodedata.normalize("NFKD", (s or "")).encode("ascii", "ignore").decode()
    return " ".join(_PUNCT.sub(" ", s).lower().split())


def name_core(s):
    """`norm_name` minus a leading "the" and trailing generic tokens.
    "Acme Industries, Inc." -> "acme"; "The Example Company" -> "example"."""
    toks = norm_name(s).split()
    if toks[:1] == ["the"]:
        toks = toks[1:]
    while len(toks) > 1 and toks[-1] in GENERIC:
        toks.pop()
    return " ".join(toks)


def norm_domain(s):
    d = (s or "").strip().lower()
    for prefix in ("https://", "http://"):
        if d.startswith(prefix):
            d = d[len(prefix):]
    if d.startswith("www."):
        d = d[4:]
    return d.split("/")[0].strip()


def same_domain(a, b):
    """Equal, or one is a subdomain of the other (app.acme.com ~ acme.com)."""
    a, b = norm_domain(a), norm_domain(b)
    if not a or not b:
        return False
    return a == b or a.endswith("." + b) or b.endswith("." + a)


def _extends(a, b):
    """True if name core `b` starts with all of core `a`'s tokens (and is longer)."""
    ta, tb = a.split(), b.split()
    return len(tb) > len(ta) and tb[:len(ta)] == ta


def emails_of(rec):
    """Primary + other emails of a person record, normalized to a set."""
    raw = [rec.get("email") or ""] + re.split(r"[,;\s]+", rec.get("other_emails") or "")
    return {e.strip().lower() for e in raw if e.strip() and "@" in e}


def norm_linkedin(s):
    """A LinkedIn URL reduced to its profile slug, or "" if it isn't one.

    One human has one profile, so a shared slug is the strongest identity signal we
    hold — stronger than email, which changes with every job. Only /in/ profiles
    count: /company/ and /school/ URLs land on person rows by mistake and would
    collapse everyone at a firm into one page.
    """
    d = norm_domain(s)
    if not d.endswith("linkedin.com"):
        return ""
    path = (s or "").strip().lower().split("linkedin.com", 1)[-1]
    path = path.split("?")[0].split("#")[0].strip("/")
    if not path.startswith("in/"):
        return ""
    slug = path[3:].strip("/")
    return slug.split("/")[0]


# Given-name diminutives that are NOT prefixes of the formal name (prefix pairs —
# Dan/Daniel, Geoff/Geoffrey, Chris/Christopher — already agree via startswith below).
# Unambiguous classics only: an unlisted nickname just stays a non-agreement,
# which downstream means "maybe"/report, never a silent collapse.
NICKNAMES = {
    ("bill", "william"), ("bob", "robert"), ("chuck", "charles"),
    ("dick", "richard"), ("hank", "henry"), ("jack", "john"),
    ("jim", "james"), ("mike", "michael"), ("ned", "edward"),
    ("nick", "nicholas"), ("nick", "nicolas"), ("peggy", "margaret"),
    ("ted", "edward"), ("ted", "theodore"), ("tom", "thomas"),
    ("tony", "anthony"),
}


def _given_agrees(fa, fb):
    if fa == fb or fa.startswith(fb) or fb.startswith(fa):
        return True
    return (fa, fb) in NICKNAMES or (fb, fa) in NICKNAMES


def _name_agrees(a, b):
    """Do two person names plausibly belong to the same human?

    Corroboration (for a shared LinkedIn slug) or a report trigger (in
    person_verdict), not evidence on its own: surnames must match — exactly, or
    one being the other's initial ("Jane D"/"Jane Doe") — and given names must
    not contradict, so "Dan Doe"/"Daniel Doe", "Tom Doe"/"Thomas Doe" and
    "Sam Doe"/"Samantha Doe" agree while "Anna Doe"/"Andrew Doe" (siblings,
    spouses, a mistyped profile URL) does not.
    """
    ta, tb = norm_name(a).split(), norm_name(b).split()
    if not ta or not tb:
        return False
    if ta == tb:
        return True
    sa, sb = ta[-1], tb[-1]
    if sa != sb and not (len(sa) == 1 and sb.startswith(sa)) \
            and not (len(sb) == 1 and sa.startswith(sb)):
        return False
    return _given_agrees(ta[0], tb[0])


def org_verdict(a, b):
    """Grade two org records {name, domain} -> (same|maybe|distinct, reason)."""
    da, db = norm_domain(a.get("domain")), norm_domain(b.get("domain"))
    na, nb = norm_name(a.get("name")), norm_name(b.get("name"))
    ca, cb = name_core(a.get("name")), name_core(b.get("name"))
    if da and db:
        if same_domain(da, db):
            return "same", f"same domain ({da})"
        if ca and ca == cb:
            return "maybe", f"same name core {ca!r} but different domains ({da} vs {db})"
        return "distinct", f"different domains ({da} vs {db})"
    if na and na == nb:
        return "same", f"identical name ({na})"
    if ca and ca == cb:
        # one side has no domain, so nothing contradicts the name match
        if len(ca) < 4:
            return "maybe", f"short name core {ca!r} — too generic to merge blind"
        return "same", f"same name core {ca!r}, no conflicting domain"
    if ca and cb and (_extends(ca, cb) or _extends(cb, ca)):
        return "maybe", f"{ca!r} vs {cb!r} — one name extends the other"
    return "distinct", "different names, no shared domain"


def person_verdict(a, b):
    """Grade two person records {name, email, other_emails, linkedin} -> (verdict, reason)."""
    ea, eb = emails_of(a), emails_of(b)
    shared = ea & eb
    if shared:
        return "same", f"shared email ({sorted(shared)[0]})"
    la, lb = norm_linkedin(a.get("linkedin")), norm_linkedin(b.get("linkedin"))
    if la and la == lb:
        # a profile belongs to one human, so the emails differing just means one of
        # them changed jobs — the case email-keyed matching cannot see at all
        if _name_agrees(a.get("name"), b.get("name")):
            return "same", f"same LinkedIn profile (in/{la})"
        return "maybe", (f"same LinkedIn (in/{la}) but the names disagree "
                         f"({norm_name(a.get('name'))!r} vs {norm_name(b.get('name'))!r}) "
                         "— one of these LinkedIn URLs is on the wrong person")
    na, nb = norm_name(a.get("name")), norm_name(b.get("name"))
    if na and na == nb and la and lb:
        return "maybe", f"identical name ({na}) but different LinkedIn profiles"
    if na and na == nb:
        if ea and eb:
            return "maybe", f"identical name ({na}) but no shared email"
        return "same", f"identical name ({na}), no conflicting email"
    if na and nb and (_extends(na, nb) or _extends(nb, na)):
        return "maybe", f"{na!r} vs {nb!r} — one name extends the other"
    if _name_agrees(a.get("name"), b.get("name")):
        # Chris/Christopher Doe, Tom/Thomas Doe: without this, a nickname variant
        # grades "distinct" and the bots would create the twin without even
        # reporting it (a nickname pair is almost always the same person).
        return "maybe", (f"{na!r} vs {nb!r} — same surname, nickname-variant "
                         "given names")
    return "distinct", "different names, no shared email"


# ---------- Notion plumbing ----------

KINDS = {  # entity kind -> (master db, label, verdict fn)
    "orgs": (ORGS_DB, "All Organizations", org_verdict),
    "people": (PEOPLE_DB, "All People", person_verdict),
}
ALIASES = {"org": "orgs", "organization": "orgs", "organizations": "orgs",
           "company": "orgs", "companies": "orgs", "person": "people",
           "persons": "people", "peoples": "people"}

# Writable property types a merge can carry across.
WRITABLE = {"title", "rich_text", "url", "email", "phone_number", "number", "select",
            "status", "multi_select", "date", "checkbox", "people", "relation"}
# Minted keys (written only by crm/notion_sync.py), meeting keys and the
# Postgres-owned freshness fields: never copied, never corrected by hand.
FROZEN = {"CRM ID", "CRM Meeting ID", "Google Event ID", "Granola ID",
          "Last Email", "Last Meeting", "Next Meeting", "Last Contact"}
SKIP_COPY = FROZEN | {"Name", "Source"}  # survivor keeps its own name + Source

UNDO_MARKER = "crm-merge reversal record (unmerge reads this):"

_SCHEMAS = {}


def kind_of(name):
    k = ALIASES.get((name or "").strip().lower(), (name or "").strip().lower())
    if k not in KINDS:
        raise ValueError(f"unknown entity type {name!r}; use 'orgs' or 'people'")
    return k


def _uid(db_id):
    d = (db_id or "").replace("-", "").lower()
    return f"{d[0:8]}-{d[8:12]}-{d[12:16]}-{d[16:20]}-{d[20:32]}" if len(d) == 32 else db_id


def _schema(db_id):
    if db_id not in _SCHEMAS:
        _SCHEMAS[db_id] = api("GET", f"/databases/{db_id}")["properties"]
    return _SCHEMAS[db_id]


def _query(db_id, flt=None, limit=200):
    payload = {"page_size": 100}
    if flt:
        payload["filter"] = flt
    out, cursor = [], None
    while len(out) < limit:
        if cursor:
            payload["start_cursor"] = cursor
        resp = api("POST", f"/databases/{db_id}/query", payload)
        out.extend(resp["results"])
        if not resp.get("has_more"):
            break
        cursor = resp["next_cursor"]
    return out[:limit]


def _val(raw):
    """Comparable value of a raw property object: `notionlib.read_prop`, but only for
    the types a merge can carry, and order-normalized so two values compare equal."""
    if (raw or {}).get("type") not in WRITABLE:
        return None
    value = read_prop(raw)
    if isinstance(value, list):
        return sorted(v for v in value if v is not None)
    return value.strip() if isinstance(value, str) else value


def _empty(v):
    return v is None or v == "" or v == [] or v is False


def _write(raw):
    """Raw read property -> write payload. Most types round-trip as read; people
    values do not — reads carry full user objects (name, avatar_url, person),
    which the write API rejects. Only {id} may be sent back."""
    t = raw["type"]
    if t == "people":
        return {"people": [{"id": u["id"]} for u in raw["people"]]}
    return {t: raw[t]}


def brief(page, kind):
    """Compact record used by the verdict functions and by tool output."""
    props = page["properties"]
    out = {"id": page["id"], "name": _val(props.get("Name")) or ""}
    if kind == "orgs":
        out["domain"] = _val(props.get("Domain")) or ""
    else:
        out["email"] = _val(props.get("Email")) or ""
        out["other_emails"] = _val(props.get("Other Emails")) or ""
        out["linkedin"] = _val(props.get("LinkedIn")) or ""
    return out


def richness(page, kind):
    """How much a page would cost to lose: filled fields + related rows."""
    filled = rels = 0
    for name, raw in page["properties"].items():
        if name in ("Name", "Source") or _empty(_val(raw)):
            continue
        if raw.get("type") == "relation":
            rels += len(raw["relation"])
        elif raw.get("type") in WRITABLE:
            filled += 1
    return {"score": filled + 2 * rels, "fields": filled, "related_rows": rels,
            "keys": [k for k in ("CRM ID",)
                     if not _empty(_val(page["properties"].get(k)))]}


def _ref_targets(master_db):
    """-> [(label, db_id, rel_prop, is_list)] for every place rows point at the
    master. Schema-driven, so a list created later needs no code change here.
    is_list only for a list's own entity relation; a list's relation to the OTHER
    master (the Dealflow's `Referred By` → People) is a plain reference, repointed."""
    found = discover_lists()
    labels = {db_id: label for label, db_id, _rel, _m in found}
    entity = {(db_id, rel) for _label, db_id, rel, m in found if m == master_db}
    dbs = [("All Organizations", ORGS_DB), ("All People", PEOPLE_DB),
           ("Interactions", INTERACTIONS_DB)] + sorted(
        ((label, db_id) for db_id, label in labels.items()))
    out = []
    for label, db_id in dbs:
        for prop, spec in _schema(db_id).items():
            if spec.get("type") != "relation":
                continue
            if _uid((spec["relation"] or {}).get("database_id")) == master_db:
                out.append((label, db_id, prop, (db_id, prop) in entity))
    return out


def _chunks(text, size=1900):
    return [text[i:i + size] for i in range(0, len(text), size)] or [""]


def _para(text):
    return {"type": "paragraph",
            "paragraph": {"rich_text": [{"type": "text", "text": {"content": text[:1900]}}]}}


def _body_text_all(page_id):
    """Every line of text in a page body, code blocks included."""
    lines = []
    for b in _blocks(page_id):
        text = "".join(t.get("plain_text", "")
                       for t in (b.get(b["type"], {}) or {}).get("rich_text") or [])
        if text:
            lines.append(text)
    return "\n".join(lines)


def _body_text(page_id):
    """Human body text of a page: everything ABOVE the machine-owned marker."""
    lines = []
    for b in _blocks(page_id):
        data = b.get(b["type"], {})
        text = "".join(t.get("plain_text", "") for t in data.get("rich_text") or [])
        if b["type"] == "heading_2" and text.strip() == MARKER:
            break
        if text.strip():
            lines.append(text)
    return "\n".join(lines).strip()


def _blocks(block_id):
    out, cursor = [], None
    while True:
        path = f"/blocks/{block_id}/children?page_size=100"
        if cursor:
            path += f"&start_cursor={cursor}"
        resp = api("GET", path)
        out.extend(resp["results"])
        if not resp.get("has_more"):
            return out
        cursor = resp["next_cursor"]


# ---------- detection ----------

def _candidate_pages(kind, name="", domain="", email="", linkedin=""):
    """Rows worth grading against a record: keyed lookups (domain / email / LinkedIn)
    plus a name-core substring sweep — a handful of targeted queries, not a table scan."""
    db, _label, _verdict = KINDS[kind]
    dom, name = norm_domain(domain), (name or "").strip()
    if kind == "orgs" and not name and dom:
        name = dom.split(".")[0]
    core = name_core(name)

    seen, pages = set(), []
    def add(rows):
        for pg in rows:
            if pg["id"] not in seen and not pg.get("archived"):
                seen.add(pg["id"])
                pages.append(pg)

    if kind == "orgs":
        if dom:
            add(_query(db, {"property": "Domain", "url": {"contains": dom}}, limit=5))
        if name:
            add(_query(db, {"property": "Name", "title": {"equals": name}}, limit=5))
        if core:
            add(_query(db, {"property": "Name", "title": {"contains": core.split()[0]}},
                       limit=25))
    else:
        addr = (email or "").strip().lower()
        if addr:
            add(_query(db, {"or": [{"property": "Email", "email": {"equals": addr}},
                                   {"property": "Other Emails", "rich_text": {"contains": addr}}]},
                       limit=5))
        slug = norm_linkedin(linkedin)
        if slug:
            # substring, because the stored URLs vary (www., trailing slash) — the
            # verdict re-checks the slug exactly, so a loose match here is harmless
            add(_query(db, {"property": "LinkedIn", "url": {"contains": f"/in/{slug}"}}, limit=5))
        if name:
            add(_query(db, {"property": "Name", "title": {"equals": name}}, limit=5))
            add(_query(db, {"property": "Name", "title": {"contains": norm_name(name).split()[-1]}},
                       limit=25))
    return pages


def candidates(kind, name="", domain="", email="", linkedin=""):
    """Duplicate lookup for a would-be new record, before it's created.

    -> (match_page | None, [(page, verdict, reason), ...]) — `match` is the page
    the record IS (verdict "same"); the list holds extra "same" pages (the master
    itself is duplicated — merge them) ahead of `maybe` pairs for a human to judge.
    """
    kind = kind_of(kind)
    _db, _label, verdict = KINDS[kind]
    pages = _candidate_pages(kind, name, domain, email, linkedin)
    want = {"name": (name or "").strip(), "domain": norm_domain(domain),
            "email": email, "other_emails": "", "linkedin": linkedin}
    if kind == "orgs" and not want["name"] and want["domain"]:
        want["name"] = want["domain"].split(".")[0]
    match, maybes, sames = None, [], []
    for pg in pages:
        v, reason = verdict(want, brief(pg, kind))
        if v == "same":
            # prefer the record whose key (domain/email) matched, then the richest
            if match is None or richness(pg, kind)["score"] > richness(match, kind)["score"]:
                match, match_reason = pg, reason
            sames.append(pg)
        elif v == "maybe":
            maybes.append((pg, v, reason))
    if match is not None:
        match["_match_reason"] = match_reason
    # A second "same" page means the master itself is duplicated. Losing twins
    # used to be dropped here, so a write landed on whichever page won the
    # richness tiebreak while the other kept its stale state in every view.
    # Lead with them: the caller must offer the merge, not deepen the split.
    dups = [(pg, "same", "duplicate of the matched record (same master) — needs a page-merge")
            for pg in sames if pg is not match]
    return match, (dups + maybes)[:5]


def duplicates_of(kind, page):
    """Grade the rows around an EXISTING record against it (the "is Acme
    duplicated?" question) -> [(page, verdict, reason)], `distinct` dropped."""
    kind = kind_of(kind)
    _db, _label, verdict = KINDS[kind]
    rec = brief(page, kind)
    pages = _candidate_pages(kind, name=rec["name"], domain=rec.get("domain", ""),
                             email=rec.get("email", ""), linkedin=rec.get("linkedin", ""))
    out = []
    for pg in pages:
        if pg["id"] == page["id"]:
            continue
        v, reason = verdict(rec, brief(pg, kind))
        if v != "distinct":
            out.append((pg, v, reason))
    out.sort(key=lambda t: (t[1] != "same", -richness(t[0], kind)["score"]))
    return out[:10]


def scan(kind, limit=25, pages=None):
    """Sweep a whole master for duplicate clusters -> [cluster], richest first.

    Clusters orgs on domain then name core, people on email then LinkedIn slug then
    name; a cluster whose members carry different domains is graded `maybe`, never
    `same`. Pass `pages` when the caller already holds the master's rows to skip
    re-reading them.

    `clusters` is truncated to `limit` for display, so the counts callers report from
    (`cluster_total`, `ready`, `eyeball`) are all computed over the full sweep first —
    a caller that counts the truncated list reports `limit` as the answer forever.
    """
    kind = kind_of(kind)
    db, _label, verdict = KINDS[kind]
    if pages is None:
        pages = query_all(db)
    pages = [pg for pg in pages if not pg.get("archived")]
    buckets = {}
    for pg in pages:
        rec = brief(pg, kind)
        keys = set()
        if kind == "orgs":
            if rec["domain"]:
                keys.add(("domain", norm_domain(rec["domain"])))
            if name_core(rec["name"]):
                keys.add(("name", name_core(rec["name"])))
        else:
            for e in emails_of(rec):
                keys.add(("email", e))
            if norm_linkedin(rec.get("linkedin")):
                keys.add(("linkedin", norm_linkedin(rec["linkedin"])))
            if norm_name(rec["name"]):
                keys.add(("name", norm_name(rec["name"])))
        for k in keys:
            buckets.setdefault(k, []).append(pg)

    clusters, seen_pairs = [], set()
    for (_kind_of_key, key), members in buckets.items():
        if len(members) < 2:
            continue
        ids = tuple(sorted(pg["id"] for pg in members))
        if ids in seen_pairs:
            continue
        seen_pairs.add(ids)
        members = sorted(members, key=lambda pg: -richness(pg, kind)["score"])
        keep = members[0]
        rows, grade = [], "same"
        for pg in members[1:]:
            v, reason = verdict(brief(keep, kind), brief(pg, kind))
            if v == "distinct":
                grade = "distinct"
            elif v == "maybe" and grade == "same":
                grade = "maybe"
            rows.append({**brief(pg, kind), **richness(pg, kind), "verdict": v, "why": reason})
        if grade == "distinct" and len(members) == 2:
            continue  # the key collided but the records disagree — not a duplicate
        clusters.append({
            "key": key, "verdict": grade,
            "keep": {**brief(keep, kind), **richness(keep, kind)},
            "duplicates": rows,
        })
    clusters.sort(key=lambda c: (c["verdict"] != "same", -c["keep"]["score"]))
    ready = sum(1 for c in clusters if c["verdict"] == "same")
    return {"entity": kind, "scanned": len(pages), "clusters": clusters[:limit],
            "cluster_total": len(clusters), "ready": ready,
            "eyeball": len(clusters) - ready}


# ---------- sync hand-off: stale CRM IDs ----------

def page_by_crm_id(kind, crm_id):
    """The live master row stamped with `crm_id`, or None. Filtered, not a scan."""
    kind = kind_of(kind)
    db, _label, _verdict = KINDS[kind]
    rows = _query(db, {"property": "CRM ID", "number": {"equals": int(crm_id)}}, limit=5)
    rows = [pg for pg in rows if not pg.get("archived")]
    return rows[0] if rows else None


def find_by_crm_id(crm_id, kind=None):
    """-> (kind, page, note). `notion_sync` logs bare numbers and the two masters mint
    from separate Postgres sequences, so the same number is a valid `CRM ID` in both.
    With no `kind` given, look in both and refuse a guess when both answer."""
    if kind:
        k = kind_of(kind)
        return k, page_by_crm_id(k, crm_id), ""
    hits = [(k, pg) for k in ("people", "orgs") for pg in [page_by_crm_id(k, crm_id)] if pg]
    if len(hits) > 1:
        return None, None, (f"CRM ID {crm_id} is stamped in both masters "
                            f"({', '.join(k for k, _pg in hits)}) — pass --type to say which")
    return (hits[0][0], hits[0][1], "") if hits else (None, None, "")


def stale_pair(crm_id, kind=None):
    """Turn one `notion_sync` "stale CRM ID duplicates a live page" line into a merge.

    The bridge (`crm/notion_sync.py`) restamps a Notion row whose `CRM ID` no longer
    resolves in Postgres — unless re-resolving by email lands on a Postgres record
    already stamped on a *different* Notion row. Restamping would then put one CRM ID
    on two pages, so the poller declines, logs the stale number and asks for a human
    page-merge. It hands over a Postgres id; `merge` wants two Notion page ids, and
    without this nothing bridges the two, so the request goes unworked.

    The stale page is pinned as the LOSER; richness never gets a vote on it. It is by
    definition the row Postgres has stopped writing to, so merging the other way would
    archive the live page, and the next hourly poll — finding no row for a CRM ID it
    still holds — would mint the duplicate straight back, leaving the survivor holding
    a dead id. `CRM ID` is in FROZEN, so the survivor keeps its own live number.

    -> {crm_id, kind, duplicate, keep, verdict, why, command, others, problem}
    """
    out = {"crm_id": int(crm_id), "kind": None, "duplicate": None, "keep": None,
           "verdict": None, "why": "", "command": "", "others": [], "problem": ""}
    kind, page, note = find_by_crm_id(crm_id, kind)
    if note or page is None:
        out["problem"] = note or (f"no live row carries CRM ID {crm_id} — already merged "
                                  "by hand, or archived; the poller will stop naming it")
        return out
    out["kind"] = kind
    out["duplicate"] = {**brief(page, kind), **richness(page, kind)}

    ranked = sorted(
        duplicates_of(kind, page),
        # the row the poller collided with is a stamped one, so prefer a CRM ID over a
        # richer unstamped near-match; then a graded `same` over a `maybe`
        key=lambda t: (not richness(t[0], kind)["keys"], t[1] != "same",
                       -richness(t[0], kind)["score"]))
    if not ranked:
        out["problem"] = ("nothing here reads as its duplicate — the collision is "
                          "Postgres-side (two humans fused onto one record), which a "
                          "page-merge cannot fix; split them in Postgres instead")
        return out

    keep, verdict, why = ranked[0]
    out["keep"] = {**brief(keep, kind), **richness(keep, kind)}
    out["verdict"], out["why"] = verdict, why
    # a `maybe` gets a dry run first — this file never collapses one on its own say-so
    verb = "merge" if verdict == "same" else "plan"
    out["command"] = f"python3 scripts/dupes.py {verb} {keep['id']} {page['id']} --type {kind}"
    out["others"] = [{**brief(pg, kind), "verdict": v, "why": w} for pg, v, w in ranked[1:]]
    return out


def stale_report(crm_ids, kind=None):
    """`stale_pair` over the whole list the poller logged -> (results, rendered text)."""
    results = [stale_pair(cid, kind) for cid in crm_ids]
    lines = []
    for r in results:
        head = f"CRM ID {r['crm_id']}"
        if r["problem"]:
            lines.append(f"{head}: {r['problem']}")
            continue
        d, k = r["duplicate"], r["keep"]
        lines.append(f"{head} [{r['kind']}] {d['name']!r} — {r['verdict']}: {r['why']}")
        lines.append(f"  keep {k['name']!r} score={k['score']} keys={','.join(k['keys']) or '-'}")
        lines.append(f"  drop {d['name']!r} score={d['score']} (the stale row)")
        for o in r["others"]:
            lines.append(f"  also {o['name']!r} ({o['verdict']}) — {o['why']}")
        lines.append(f"    {r['command']}")
    return results, "\n".join(lines)


# ---------- merge ----------

def _split_emails(s):
    """Address list out of an `Other Emails` cell, order preserved."""
    return [e.strip() for e in re.split(r"[,;\s]+", s or "") if e.strip() and "@" in e]


def _fold_emails(keep, dup, plan, ops):
    """Carry every one of the loser's addresses onto the survivor.

    The survivor's primary `Email` is never displaced — it is what the rest of the CRM
    matches on — but each address the loser held lands in `Other Emails`, so a merged
    person stays findable by the address that identified them and the email-keyed
    importers can no longer re-create the row we just collapsed.
    """
    kp = (_val(keep["properties"].get("Email")) or "").strip()
    dp = (_val(dup["properties"].get("Email")) or "").strip()
    if not kp and dp:
        ops["props"]["Email"] = {"email": dp}
        plan["field_copies"]["Email"] = dp
        ops["undo"]["fields"].append({"prop": "Email", "mode": "copy",
                                      "type": "email", "value": dp})
    primary = kp or dp

    before = (_val(keep["properties"].get("Other Emails")) or "").strip()
    others, seen = [], {primary.lower()} if primary else set()
    for addr in (_split_emails(before) + [dp]
                 + _split_emails(_val(dup["properties"].get("Other Emails")))):
        if addr and addr.lower() not in seen:
            seen.add(addr.lower())
            others.append(addr)
    after = ", ".join(others)
    if after == before:
        return
    ops["props"]["Other Emails"] = rich(after)
    added = [a for a in others if a.lower() not in {e.lower() for e in _split_emails(before)}]
    plan["field_copies"]["Other Emails"] = f"+{', '.join(added)}" if before else after
    ops["undo"]["fields"].append({"prop": "Other Emails", "mode": "text_union",
                                  "type": "rich_text", "before": before, "after": after})


def _plan(kind, keep_id, dup_id, force=False):
    """-> (plan, ops). `ops` are the fetched rows/patches `_apply` replays."""
    db, label, verdict = KINDS[kind]
    keep = api("GET", f"/pages/{keep_id}")
    dup = api("GET", f"/pages/{dup_id}")
    plan = {"entity": kind, "master": label, "applied": False,
            "keep": {**brief(keep, kind), **richness(keep, kind)},
            "duplicate": {**brief(dup, kind), **richness(dup, kind)},
            "field_copies": {}, "conflicts": [], "relations": [], "list_entries": [],
            "notes_carried": 0, "blockers": []}
    # `undo` is the machine-readable reversal record; _audit writes it into the audit
    # Interaction's body so `unmerge` can put everything back (see UNDO_MARKER).
    ops = {"props": {}, "repoint": [], "absorb": [], "notes": "", "affiliation": [],
           "undo": {"crm_unmerge": 1, "entity": kind, "keep": keep_id, "duplicate": dup_id,
                    "fields": [], "repoint": [], "absorb": [], "affiliation": []}}

    for page, what in ((keep, "keep"), (dup, "duplicate")):
        parent = _uid((page.get("parent") or {}).get("database_id"))
        if parent != db:
            plan["blockers"].append(f"{what} page {page['id']} is not a row of {label}")
    if _uid(keep_id) == _uid(dup_id):
        plan["blockers"].append("keep and duplicate are the same page")
    if plan["blockers"]:
        return plan, ops

    v, reason = verdict(brief(keep, kind), brief(dup, kind))
    plan["verdict"], plan["why"] = v, reason
    if v == "distinct" and not force:
        plan["blockers"].append(
            f"these look like two different records ({reason}) — pass force to merge anyway")

    keep_schema = _schema(db)
    # A person's two email props are one value together, folded below: taken field by
    # field, the loser's address is a plain conflict and gets dropped, which throws away
    # the very key that identifies them and lets any email-keyed pass mint the
    # duplicate right back.
    email_props = {"Email", "Other Emails"} if kind == "people" else set()
    for prop, raw in dup["properties"].items():
        if prop in SKIP_COPY or prop in email_props or raw.get("type") not in WRITABLE:
            continue
        dv = _val(raw)
        if _empty(dv):
            continue
        kraw = keep["properties"].get(prop)
        kv = _val(kraw) if kraw else None
        if raw["type"] == "relation":
            # two-way relations are handled by repointing the other side
            if (keep_schema.get(prop, {}).get("relation") or {}).get("type") != "single_property":
                continue
            extra = [i for i in dv if i not in (kv or [])]
            if extra:
                ops["props"][prop] = {"relation": [{"id": i} for i in (kv or []) + extra]}
                plan["field_copies"][prop] = f"+{len(extra)} linked row(s)"
                ops["undo"]["fields"].append({"prop": prop, "mode": "union", "type": "relation",
                                              "added": extra})
        elif _empty(kv):
            ops["props"][prop] = _write(raw)
            plan["field_copies"][prop] = dv
            ops["undo"]["fields"].append({"prop": prop, "mode": "copy",
                                          "type": raw["type"], "value": dv})
        elif raw["type"] == "multi_select":
            extra = [o for o in dv if o not in kv]
            if extra:
                ops["props"][prop] = {"multi_select": [{"name": o} for o in kv + extra]}
                plan["field_copies"][prop] = f"+{', '.join(extra)}"
                ops["undo"]["fields"].append({"prop": prop, "mode": "union",
                                              "type": "multi_select", "added": extra})
        elif raw["type"] == "people":
            # Owner-style props hold co-owners, so two sides' people union like a
            # multi-select: each attribution is real, and "keep wins" would silently
            # reassign whose row it is.
            extra = [i for i in dv if i not in kv]
            if extra:
                ops["props"][prop] = {"people": [{"id": i} for i in kv + extra]}
                plan["field_copies"][prop] = f"+{len(extra)} person(s)"
                ops["undo"]["fields"].append({"prop": prop, "mode": "union",
                                              "type": "people", "added": extra})
        elif kv != dv:
            plan["conflicts"].append({"field": prop, "kept": kv, "dropped": dv})

    if email_props:
        _fold_emails(keep, dup, plan, ops)

    dup_name = plan["duplicate"]["name"]
    keep_name = plan["keep"]["name"]
    for lbl, db_id, prop, is_list in _ref_targets(db):
        rows = [r for r in _query(db_id, {"property": prop, "relation": {"contains": dup_id}}, limit=1000)
                if r["id"] not in (keep_id, dup_id)]
        if not rows:
            continue
        if is_list:
            mine = _query(db_id, {"property": prop, "relation": {"contains": keep_id}}, limit=1)
            for row in rows:
                if mine:
                    copies, clashes, values = {}, [], {}
                    for pr, raw in row["properties"].items():
                        if pr in SKIP_COPY or raw.get("type") not in WRITABLE or pr == prop:
                            continue
                        dv = _val(raw)
                        if _empty(dv):
                            continue
                        kv = _val(mine[0]["properties"].get(pr)) if pr in mine[0]["properties"] else None
                        if _empty(kv):
                            copies[pr] = _write(raw)
                            values[pr] = {"type": raw["type"], "value": dv}
                        elif raw["type"] == "people":
                            # both entries owned: the fold unions Owners (one row, two
                            # owners — the same rule as the master loop above)
                            extra = [i for i in dv if i not in kv]
                            if extra:
                                copies[pr] = {"people": [{"id": i} for i in kv + extra]}
                                values[pr] = {"type": "people", "mode": "union", "added": extra}
                        elif kv != dv:
                            clashes.append({"field": f"{lbl}.{pr}", "kept": kv, "dropped": dv})
                    ops["absorb"].append({"into": mine[0]["id"], "entry": row["id"], "props": copies})
                    ops["undo"]["absorb"].append({"entry": row["id"], "into": mine[0]["id"],
                                                  "list": lbl, "fields": values})
                    plan["conflicts"].extend(clashes)
                    plan["list_entries"].append({
                        "list": lbl, "action": "absorbed into the surviving entry (then trashed)",
                        "fields_copied": sorted(copies)})
                else:
                    old = [r["id"] for r in row["properties"][prop]["relation"]]
                    ops["repoint"].append({"row": row["id"], "prop": prop, "ids": [keep_id],
                                           "retitle": keep_name})
                    ops["undo"]["repoint"].append({"row": row["id"], "prop": prop, "old_ids": old,
                                                   "old_title": _val(row["properties"].get("Name"))})
                    plan["list_entries"].append({"list": lbl, "action": "repointed to the survivor"})
        else:
            for row in rows:
                old = [r["id"] for r in row["properties"][prop]["relation"]]
                ids = [i for i in old if i != dup_id]
                if not any(_uid(i) == _uid(keep_id) for i in ids):
                    ids.append(keep_id)
                ops["repoint"].append({"row": row["id"], "prop": prop, "ids": ids})
                ops["undo"]["repoint"].append({"row": row["id"], "prop": prop, "old_ids": old})
                if kind == "orgs" and db_id == PEOPLE_DB and \
                        _val(row["properties"].get("Affiliation")) == dup_name:
                    ops["affiliation"].append(row["id"])
                    ops["undo"]["affiliation"].append({"row": row["id"], "was": dup_name,
                                                       "set_to": keep_name})
            plan["relations"].append({"where": f"{lbl}.{prop}", "rows": len(rows),
                                      "action": "repointed to the survivor"})

    # a merge is one Notion write per moved row; a huge one belongs in a shell on the
    # server, not in a chat turn that would sit there for minutes
    if len(ops["repoint"]) + len(ops["absorb"]) > 250 and not force:
        plan["blockers"].append(
            f"{len(ops['repoint']) + len(ops['absorb'])} rows to move — too long for a chat "
            f"turn; run `python3 scripts/dupes.py merge {keep_id} {dup_id} --type {kind}` "
            "from a shell (or pass force)")

    ops["notes"] = _body_text(dup_id)
    plan["notes_carried"] = len(ops["notes"])
    keys = plan["duplicate"]["keys"]
    if keys:
        plan["pg_note"] = (f"the duplicate carries {', '.join(keys)} — its Postgres record is "
                           "NOT merged here; Postgres-side canonicalization is the dedupe "
                           "pass's job (crm/dedupe.py)")
    plan["lossless"] = bool(v == "same" and not plan["conflicts"])
    plan["reversible"] = (f"undo with unmerge({dup_id}) — the audit interaction carries the "
                          "reversal record, and the page waits in Notion's trash for 30 days")
    return plan, ops


def _apply(kind, plan, ops):
    db, _label, _v = KINDS[kind]
    keep_id, dup_id = plan["keep"]["id"], plan["duplicate"]["id"]
    # The audit Interaction — and with it the reversal record — is filed BEFORE
    # anything moves. Written last, a merge dying mid-apply (one 400 on one
    # property is enough) would leave half a merge and no record of what had
    # moved: the undo data would exist only in memory. Filed first, the
    # record covers however far the apply gets — undoing an op that never ran
    # is a no-op (copy-undo clears a still-empty field, repoint-undo rewrites
    # the current value), so a partial merge stays cleanly reversible, and
    # re-running the merge completes it (_plan recomputes from live state).
    audit = _audit(kind, plan, ops)
    try:
        if ops["props"]:
            api("PATCH", f"/pages/{keep_id}", {"properties": ops["props"]})
        for r in ops["repoint"]:
            props = {r["prop"]: {"relation": [{"id": i} for i in r["ids"]]}}
            if r.get("retitle"):
                props["Name"] = title(r["retitle"])
            api("PATCH", f"/pages/{r['row']}", {"properties": props})
        for row_id in ops["affiliation"]:
            api("PATCH", f"/pages/{row_id}",
                {"properties": {"Affiliation": rich(plan["keep"]["name"])}})
        for a in ops["absorb"]:
            if a["props"]:
                api("PATCH", f"/pages/{a['into']}", {"properties": a["props"]})
            api("PATCH", f"/pages/{a['entry']}", {"archived": True})
        api("PATCH", f"/pages/{dup_id}", {"archived": True})
    except BaseException as e:
        try:  # best-effort: mark the record so the failure is visible in Notion
            api("PATCH", f"/pages/{audit}", {"properties": {
                "Title": title(f"FAILED merge (partial): {plan['duplicate']['name']}")}})
            api("PATCH", f"/blocks/{audit}/children", {"children": [_para(
                f"APPLY FAILED after this record was filed: {e}. Some moves may not "
                "have happened. Re-run the merge to complete it (already-moved "
                "pieces are no-ops), or `unmerge` this record's id to reverse "
                "whatever did move. A completing re-run files its own audit row; "
                "this one keeps the earlier attempt's reversal record.")]})
        except Exception:
            pass
        raise
    plan["applied"] = True
    plan["audit_interaction_id"] = audit
    return plan


def _audit(kind, plan, ops):
    """File the merge as an Interaction on the survivor; carry body notes into it."""
    rel_prop = next((p for p, spec in _schema(INTERACTIONS_DB).items()
                     if spec.get("type") == "relation"
                     and _uid((spec["relation"] or {}).get("database_id")) == KINDS[kind][0]), None)
    lines = [f"Merged duplicate {plan['duplicate']['name']!r} (page {plan['duplicate']['id']}) "
             f"into {plan['keep']['name']!r}."]
    if plan["field_copies"]:
        lines.append("Fields filled: " + ", ".join(sorted(plan["field_copies"])) + ".")
    for r in plan["relations"]:
        lines.append(f"{r['where']}: {r['rows']} row(s) repointed.")
    for e in plan["list_entries"]:
        lines.append(f"{e['list']} entry {e['action']}.")
    for c in plan["conflicts"]:
        lines.append(f"Dropped {c['field']}={c['dropped']!r} (kept {c['kept']!r}).")
    if plan.get("pg_note"):
        lines.append(plan["pg_note"] + ".")
    lines.append(f"Reversible: `dupes.py unmerge {plan['duplicate']['id']}` while the "
                 "duplicate page is still in Notion's trash (30 days).")
    props = {"Title": title(f"Merged duplicate: {plan['duplicate']['name']}"),
             "Summary": rich("\n".join(lines)), "Type": sel("Note"),
             "Date": {"date": {"start": date.today().isoformat()}}}
    if rel_prop:
        props[rel_prop] = {"relation": [{"id": plan["keep"]["id"]}]}
    page = api("POST", "/pages", {"parent": {"database_id": INTERACTIONS_DB},
                                  "properties": props})
    blocks = []
    if ops["notes"]:
        text = f"Body notes carried over from the merged duplicate " \
               f"{plan['duplicate']['name']!r}:\n{ops['notes']}"
        blocks += [_para(c) for c in _chunks(text)[:10]]
    # the reversal record: unmerge reads this back, so it has to be exact
    blocks += [_para(UNDO_MARKER),
               {"type": "code", "code": {"language": "json", "rich_text": [
                   {"type": "text", "text": {"content": c}}
                   for c in _chunks(json.dumps(ops["undo"], default=str))[:90]]}}]
    api("PATCH", f"/blocks/{page['id']}/children", {"children": blocks})
    return page["id"]


def merge(kind, keep_id, dup_id, dry_run=True, force=False):
    """Collapse `dup_id` into `keep_id`. Returns the plan; with dry_run=False (and
    no blockers) the plan is executed first and comes back with applied=True."""
    kind = kind_of(kind)
    plan, ops = _plan(kind, keep_id, dup_id, force=force)
    if dry_run or plan["blockers"]:
        plan["dry_run"] = True
        return plan
    return _apply(kind, plan, ops)


# ---------- unmerge ----------

def _find_audit(page_id):
    """-> (audit page, record). Accepts the audit Interaction's id or the merged-away
    page's id (the audit row names it, so the newest merge of that page wins)."""
    page = api("GET", f"/pages/{page_id}")
    candidates = [page]
    if _uid((page.get("parent") or {}).get("database_id")) != INTERACTIONS_DB:
        candidates = _query(INTERACTIONS_DB,
                            {"property": "Summary", "rich_text": {"contains": page_id}}, limit=25)
        candidates.sort(key=lambda r: r.get("created_time", ""), reverse=True)
        if not candidates:
            raise ValueError(f"no merge on record for page {page_id} — nothing to unmerge "
                             "(pass the audit interaction's id if you have it)")
    body = ""
    for candidate in candidates:
        body = _body_text_all(candidate["id"])
        if UNDO_MARKER in body:
            page = candidate
            break
    else:
        raise ValueError(f"no reversal record found for {page_id} — not a merge audit row "
                         "(every merge files one, carrying the record)")
    blob = body.split(UNDO_MARKER, 1)[1].strip()
    try:
        record = json.loads(blob[blob.index("{"):blob.rindex("}") + 1])
    except (ValueError, KeyError) as e:
        raise ValueError(f"reversal record on {page['id']} is unreadable: {e}")
    if record.get("crm_unmerge") != 1:
        raise ValueError(f"unsupported reversal record version on {page['id']}")
    return page, record


def _clear(prop_type):
    """Write payload that empties a property of this type."""
    return {"rich_text": {"rich_text": []}, "title": {"title": []},
            "multi_select": {"multi_select": []}, "relation": {"relation": []},
            "people": {"people": []}, "date": {"date": None}, "select": {"select": None},
            "status": {"status": None}, "url": {"url": None}, "email": {"email": None},
            "phone_number": {"phone_number": None}, "number": {"number": None},
            "checkbox": {"checkbox": False}}.get(prop_type)


def unmerge(page_id, dry_run=True):
    """Reverse a merge from its audit record: the duplicate page (and any absorbed list
    entry) comes back out of the trash, moved rows point at it again, and values copied
    onto the survivor are removed.

    Anything a human changed after the merge is left alone and reported under `skipped`
    — the merge is undone, later work is not. Report has applied=False on a dry run.
    """
    audit, rec = _find_audit(page_id)
    kind = kind_of(rec.get("entity", "orgs"))
    keep_id, dup_id = rec["keep"], rec["duplicate"]
    out = {"audit_interaction_id": audit["id"], "entity": kind, "keep": keep_id,
           "duplicate": dup_id, "restore": [], "skipped": [], "applied": False,
           "already_unmerged": (_val(audit["properties"].get("Title")) or "").startswith("Unmerged")}
    if out["already_unmerged"]:
        out["skipped"].append({"what": "everything", "why": "this merge was already unmerged"})
        return out

    keep = api("GET", f"/pages/{keep_id}")
    dup = api("GET", f"/pages/{dup_id}")
    out["keep_name"], out["duplicate_name"] = brief(keep, kind)["name"], brief(dup, kind)["name"]

    # 1. values copied onto the survivor — only if they're still what we wrote
    props = {}
    for field in rec.get("fields", []):
        name, current = field["prop"], _val(keep["properties"].get(field["prop"]))
        if field["mode"] == "copy":
            if current != field["value"]:
                out["skipped"].append({"what": f"{name} on the survivor",
                                       "why": f"changed since the merge (now {current!r})"})
                continue
            payload = _clear(field["type"])
            if payload is None:
                out["skipped"].append({"what": name, "why": f"cannot clear a {field['type']}"})
                continue
            props[name] = payload
            out["restore"].append(f"cleared {name} on {out['keep_name']}")
        elif field["mode"] == "text_union":  # folded emails: back to the exact old cell
            if (current or "") != field["after"]:
                out["skipped"].append({"what": f"{name} on the survivor",
                                       "why": f"changed since the merge (now {current!r})"})
                continue
            props[name] = rich(field["before"])
            out["restore"].append(f"{name} back to {field['before']!r} on {out['keep_name']}")
        else:  # union: take back only what the merge added
            kept = [v for v in (current or []) if v not in field["added"]]
            if kept == (current or []):
                out["skipped"].append({"what": name, "why": "merged values already gone"})
                continue
            props[name] = ({"multi_select": [{"name": v} for v in kept]}
                           if field["type"] == "multi_select"
                           else {"people": [{"id": v} for v in kept]}
                           if field["type"] == "people"
                           else {"relation": [{"id": v} for v in kept]})
            out["restore"].append(f"removed {len(field['added'])} merged value(s) from {name}")

    # 2. rows that were moved point back at the duplicate
    repoints = []
    for move in rec.get("repoint", []):
        try:
            row = api("GET", f"/pages/{move['row']}")
        except RuntimeError:
            out["skipped"].append({"what": f"row {move['row']}", "why": "gone"})
            continue
        current = [r["id"] for r in (row["properties"].get(move["prop"]) or {}).get("relation", [])]
        ids = [i for i in current if i != keep_id or keep_id in move["old_ids"]]
        if dup_id not in ids and dup_id in move["old_ids"]:
            ids.append(dup_id)
        if ids == current and not move.get("old_title"):
            out["skipped"].append({"what": f"{move['prop']} on row {move['row']}",
                                   "why": "already points where it should"})
            continue
        repoints.append({"row": move["row"], "prop": move["prop"], "ids": ids,
                         "retitle": move.get("old_title")})
    if repoints:
        out["restore"].append(f"{len(repoints)} moved row(s) point back at {out['duplicate_name']}")

    # 3. absorbed list entries come back, and what they donated is cleared
    absorb = []
    for item in rec.get("absorb", []):
        target = api("GET", f"/pages/{item['into']}")
        clears = {}
        for name, spec in (item.get("fields") or {}).items():
            current = _val(target["properties"].get(name))
            if spec.get("mode") == "union":  # people fold: take back only what was added
                kept = [v for v in (current or []) if v not in spec["added"]]
                if kept == (current or []):
                    out["skipped"].append({"what": f"{item.get('list', 'list')}.{name}",
                                           "why": "merged values already gone"})
                    continue
                clears[name] = {"people": [{"id": v} for v in kept]}
                continue
            if current != spec["value"]:
                out["skipped"].append({"what": f"{item.get('list', 'list')}.{name}",
                                       "why": "changed since the merge"})
                continue
            payload = _clear(spec["type"])
            if payload:
                clears[name] = payload
        absorb.append({"entry": item["entry"], "into": item["into"], "clears": clears})
        out["restore"].append(f"restored the {item.get('list', 'list')} entry "
                              f"(and cleared {len(clears)} field(s) it donated)")

    affiliation = []
    for item in rec.get("affiliation", []):
        row = api("GET", f"/pages/{item['row']}")
        if _val(row["properties"].get("Affiliation")) == item["set_to"]:
            affiliation.append(item)
    if affiliation:
        out["restore"].append(f"Affiliation back to {affiliation[0]['was']!r} "
                              f"on {len(affiliation)} person row(s)")

    out["restore"].insert(0, f"{out['duplicate_name']} comes back out of the trash")
    if dry_run:
        out["dry_run"] = True
        return out

    api("PATCH", f"/pages/{dup_id}", {"archived": False})
    if props:
        api("PATCH", f"/pages/{keep_id}", {"properties": props})
    for move in repoints:
        patch = {move["prop"]: {"relation": [{"id": i} for i in move["ids"]]}}
        if move.get("retitle"):
            patch["Name"] = title(move["retitle"])
        api("PATCH", f"/pages/{move['row']}", {"properties": patch})
    for item in absorb:
        api("PATCH", f"/pages/{item['entry']}", {"archived": False})
        if item["clears"]:
            api("PATCH", f"/pages/{item['into']}", {"properties": item["clears"]})
    for item in affiliation:
        api("PATCH", f"/pages/{item['row']}", {"properties": {"Affiliation": rich(item["was"])}})

    api("PATCH", f"/pages/{audit['id']}", {"properties": {
        "Title": title(f"Unmerged: {out['duplicate_name']} (was merged into {out['keep_name']})")}})
    api("PATCH", f"/blocks/{audit['id']}/children", {"children": [
        _para(f"Unmerged {date.today().isoformat()}: "
              + "; ".join(out["restore"])
              + ("" if not out["skipped"] else
                 " — left alone: " + "; ".join(f"{s['what']} ({s['why']})" for s in out["skipped"])))]})
    out["applied"] = True
    return out


# ---------- CLI ----------

def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan", help="sweep a master for duplicate clusters")
    s.add_argument("entity", nargs="?", default="orgs")
    s.add_argument("--limit", type=int, default=25)
    for name in ("plan", "merge"):
        m = sub.add_parser(name, help=f"{name} a merge of two master pages")
        m.add_argument("keep_id")
        m.add_argument("dup_id")
        m.add_argument("--type", default="orgs")
        m.add_argument("--force", action="store_true")
    u = sub.add_parser("unmerge", help="reverse a merge from its audit record")
    u.add_argument("page_id", help="the merged-away page id, or the audit interaction's id")
    u.add_argument("--apply", action="store_true", help="without this it's a dry run")
    st = sub.add_parser("stale", help="resolve the CRM IDs notion-sync asked a human to merge")
    st.add_argument("crm_ids", nargs="+", type=int, help="the ids from the poller's dup line")
    st.add_argument("--type", default=None, help="people|orgs (default: look in both)")
    args = ap.parse_args()

    if args.cmd == "scan":
        res = scan(args.entity, args.limit)
        print(f"{res['scanned']} rows, {res['cluster_total']} duplicate cluster(s)")
        for c in res["clusters"]:
            print(f"\n[{c['verdict']}] {c['key']}")
            print(f"  keep {c['keep']['name']!r} ({c['keep']['id']}) score={c['keep']['score']}")
            for d in c["duplicates"]:
                print(f"  dup  {d['name']!r} ({d['id']}) score={d['score']} — {d['why']}")
        return
    if args.cmd == "stale":
        _res, text = stale_report(args.crm_ids, args.type)
        print(text or "nothing to merge")
        return
    if args.cmd == "unmerge":
        res = unmerge(args.page_id, dry_run=not args.apply)
    else:
        res = merge(args.type, args.keep_id, args.dup_id,
                    dry_run=(args.cmd == "plan"), force=args.force)
    print(json.dumps(res, indent=2, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
