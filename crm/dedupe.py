"""Dedupe worker: the "AI cleanup" layer over crm.merge_persons.

Finds person rows that are probably one human, judges each pair with an LLM,
and merges the confident ones reversibly. Routing of everything the first pass
leaves open lives in crm/dedupe_reroute.py: confident duplicates merge,
confident non-duplicates are rejected, and only a pair that is both uncertain
and important waits for a human.

Pipeline (generate / judge / report work on a local JSON artifact; persist,
notify and apply touch crm.merge_candidates / crm.merge_log):

  1. generate   Tiered candidate generation (read-only SQL):
                  T1 near-certain: two live person rows on one LinkedIn slug.
                  T2 strong: same normalized name + company_domain; same name
                     + shared meeting attendance; nickname variant + company.
                  T3 fuzzy: same name + overlapping title/affiliation tokens.
  2. judge      Batch pairs through the Anthropic API (JUDGE_MODEL; the
                ambiguous slice escalated to ESCALATE_MODEL). Hard cost cap.
                Output per pair: same_human yes/no/unsure + confidence +
                one-line reason.
  3. report     Dry-run report (markdown): counts per tier, verdict
                distribution, top examples, projected auto vs proposed.
  4. persist    Upsert candidates + verdicts into crm.merge_candidates
                (rows already decided keep their status).
  5. notify     Telegram message to the ops chat for status=proposed pairs
                (one pair per message, with the merge command to run). Requires
                --send; a no-op when TELEGRAM_BOT_TOKEN / CRM_OPS_CHAT_ID
                are unset.
  6. apply      Execute crm.merge_persons for status=auto/approved rows,
                snapshotting both rows to crm.merge_log first.
                Requires --execute; default is a dry-run plan.

The weekly job (deploy/dedupe.sh) runs generate --skip-existing, judge,
persist, `python -m crm.dedupe_reroute --execute`, then apply --execute.

Usage (from the repo root). Artifacts hold names and email addresses, so they
default to the machine state dir ($CRM_STATE_DIR/dedupe, i.e.
/var/lib/crm/dedupe), never the repo:
    python -m crm.dedupe generate [--skip-existing] [--out PATH]
    python -m crm.dedupe judge    --tiers T1,T2 --sample-t2 800 --cost-cap 5.0
    python -m crm.dedupe report
    python -m crm.dedupe persist
    python -m crm.dedupe notify   --limit 20 [--send]
    python -m crm.dedupe apply    [--execute]

Thresholds (tune after the first dry run):
    AUTO_CONFIDENCE   — T1 + judge yes >= this (+ _auto_safe) → status=auto
    PROPOSE_CONFIDENCE — judge yes >= this (any tier) → status=proposed
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from crm import config  # noqa: F401  (importing it loads .env)
from crm.db import connect

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

JUDGE_MODEL = "claude-haiku-5-5"
ESCALATE_MODEL = "claude-sonnet-5-5"
# USD per million tokens (input, output)
MODEL_PRICES = {
    JUDGE_MODEL: (0.10, 0.50),
    ESCALATE_MODEL: (3.00, 15.00),
}
PAIRS_PER_REQUEST = 16
JUDGE_MAX_TOKENS = 4096
DEFAULT_COST_CAP = 5.0
ESCALATE_BELOW = 0.70      # haiku yes/no under this confidence, or any unsure
ESCALATE_MAX_PAIRS = 250   # small ambiguous slice only

AUTO_CONFIDENCE = 0.90     # T1 + yes >= this → auto
PROPOSE_CONFIDENCE = 0.60  # yes >= this (or T1 yes < auto) → proposed

MAX_GROUP = 12             # skip name groups bigger than this (junk names)

PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "dedupe_judge.md"

# Candidate artifacts carry names and addresses: machine state dir, never the repo.
DEDUPE_DIR = Path(os.environ.get("CRM_STATE_DIR", "/var/lib/crm")) / "dedupe"
CANDIDATES = DEDUPE_DIR / "candidates.json"

# ---------------------------------------------------------------------------
# Nickname table — canonical groups; any two first names in the same group
# are treated as variants of one name.
# ---------------------------------------------------------------------------

NICKNAME_GROUPS: list[set[str]] = [s for s in (
    {"sam", "samuel", "sammy"},
    {"dan", "daniel", "danny"},
    {"dave", "david"},
    {"mike", "michael", "mickey"},
    {"matt", "matthew"},
    {"chris", "christopher"},
    {"rob", "robert", "bob", "bobby", "robbie"},
    {"will", "william", "bill", "billy", "liam"},
    {"liz", "elizabeth", "beth", "eliza", "lizzy", "lisa"},
    {"kate", "katherine", "catherine", "kathryn", "katie", "cathy", "kat"},
    {"jim", "james", "jamie", "jimmy"},
    {"joe", "joseph", "joey"},
    {"tom", "thomas", "tommy"},
    {"tony", "anthony"},
    {"andy", "andrew", "drew"},
    {"alex", "alexander", "alexandra", "sasha", "lex"},
    {"ben", "benjamin", "benny"},
    {"jake", "jacob"},
    {"josh", "joshua"},
    {"nick", "nicholas", "nico"},
    {"nate", "nathan", "nathaniel"},
    {"zach", "zachary", "zack"},
    {"steve", "steven", "stephen"},
    {"greg", "gregory"},
    {"jeff", "jeffrey", "geoff", "geoffrey"},
    {"ed", "edward", "eddie", "ted", "teddy", "ned"},
    {"rich", "richard", "rick", "ricky", "dick"},
    {"ken", "kenneth", "kenny"},
    {"jon", "jonathan", "jonny"},
    {"john", "johnny", "jack"},
    {"pat", "patrick"},
    {"jen", "jennifer", "jenny"},
    {"jess", "jessica"},
    {"becca", "rebecca", "becky"},
    {"abby", "abigail"},
    {"gabe", "gabriel"},
    {"max", "maxwell", "maximilian"},
    {"charlie", "charles", "chuck", "chas"},
    {"hank", "henry", "harry"},
    {"peggy", "margaret", "maggie", "meg"},
    {"sue", "susan", "susie", "suzanne"},
    {"vicky", "victoria", "tori"},
    {"phil", "philip", "phillip"},
    {"fred", "frederick", "freddie"},
    {"ray", "raymond"},
    {"ron", "ronald", "ronnie"},
    {"don", "donald", "donny"},
    {"tim", "timothy"},
    {"terry", "terence", "theresa", "teresa"},
    {"larry", "lawrence"},
    {"jerry", "gerald", "gerry"},
    {"walt", "walter"},
    {"art", "arthur"},
    {"al", "albert", "alberto", "alfred"},
    {"sol", "solomon", "shlomo"},
    {"avi", "avraham", "abraham", "abe"},
    {"misha", "mikhail"},
    {"kolya", "nikolai"},
    {"dima", "dmitri", "dmitry"},
) ]

_NICK_INDEX: dict[str, int] = {}
for _i, _grp in enumerate(NICKNAME_GROUPS):
    for _n in _grp:
        _NICK_INDEX[_n] = _i


def canon_first(first: str) -> str:
    """Canonical token for a first name: its nickname-group id, else itself."""
    idx = _NICK_INDEX.get(first)
    return f"grp{idx}" if idx is not None else first


# ---------------------------------------------------------------------------
# Normalization helpers
# ---------------------------------------------------------------------------

def norm_name(name: str | None) -> str | None:
    """lowercase, strip accents/punctuation, collapse whitespace."""
    if not name:
        return None
    s = unicodedata.normalize("NFKD", name)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.lower()
    s = re.sub(r"[^a-z\s\-']", " ", s)
    s = re.sub(r"[\-']", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s or None


def name_tokens(name: str | None) -> list[str]:
    n = norm_name(name)
    return n.split(" ") if n else []


_STOPWORDS = {"the", "of", "at", "and", "a", "an", "in", "inc", "llc", "co",
              "corp", "ltd", "&"}


def word_set(*texts: str | None) -> set[str]:
    out: set[str] = set()
    for t in texts:
        if not t:
            continue
        for w in re.split(r"[^a-z0-9]+", t.lower()):
            if len(w) >= 3 and w not in _STOPWORDS:
                out.add(w)
    return out


def norm_linkedin(url: str | None) -> str | None:
    """`/in/<slug>` lowercased, scheme/www/trailing slash stripped; None if no slug."""
    if not url:
        return None
    m = re.search(r"/in/([^/?#]+)", url.lower())
    return m.group(1).rstrip("/") if m else None


def pair_key(a: int, b: int) -> tuple[int, int]:
    return (a, b) if a < b else (b, a)


# ---------------------------------------------------------------------------
# DB pulls (all read-only)
# ---------------------------------------------------------------------------

def _read_only(cur) -> None:
    cur.execute("SET TRANSACTION READ ONLY")


def pull_persons(cur) -> dict[int, dict]:
    cur.execute("""
        SELECT id, name, given_name, family_name, title, company_domain,
               company_name, location_city, location_country, linkedin_url,
               enrichment_source, bio IS NOT NULL AS has_bio,
               created_at::date::text AS created
        FROM crm.persons
    """)
    cols = [d[0] for d in cur.description]
    return {row[0]: dict(zip(cols, row)) for row in cur.fetchall()}


def pull_contacts(cur) -> dict[int, list[str]]:
    cur.execute("""
        SELECT person_id, email FROM crm.contacts
        WHERE person_id IS NOT NULL
        ORDER BY person_id, first_seen_at
    """)
    out: dict[int, list[str]] = defaultdict(list)
    for pid, email in cur.fetchall():
        out[pid].append(email)
    return out


def pull_meeting_stats(cur) -> dict[int, tuple[int, str | None]]:
    cur.execute("""
        SELECT person_id, meeting_count, last_met_at::date::text
        FROM crm.person_meeting_stats
    """)
    return {pid: (mc, lm) for pid, mc, lm in cur.fetchall()}


def pull_attendance(cur, person_ids: list[int]) -> dict[int, set[int]]:
    if not person_ids:
        return {}
    cur.execute("""
        SELECT person_id, array_agg(DISTINCT meeting_id)
        FROM crm.attendees
        WHERE person_id = ANY(%s) AND NOT is_self
        GROUP BY person_id
    """, (person_ids,))
    return {pid: set(mids) for pid, mids in cur.fetchall()}


# ---------------------------------------------------------------------------
# Candidate generation
# ---------------------------------------------------------------------------

class CandidateSet:
    """pair -> candidate dict; higher tiers win, signals merge."""

    TIER_RANK = {"T1": 3, "T2": 2, "T3": 1}

    def __init__(self) -> None:
        self.pairs: dict[tuple[int, int], dict] = {}

    def add(self, a: int, b: int, tier: str, signal: str, detail: Any,
            score: float) -> None:
        if a == b:
            return
        key = pair_key(a, b)
        cur = self.pairs.get(key)
        if cur is None:
            cur = {"person_a": key[0], "person_b": key[1], "tier": tier,
                   "signals": {}, "score": 0.0}
            self.pairs[key] = cur
        if self.TIER_RANK[tier] > self.TIER_RANK[cur["tier"]]:
            cur["tier"] = tier
        cur["signals"][signal] = detail
        cur["score"] = max(cur["score"], score)
        # small boost for corroborating signals
        if len(cur["signals"]) > 1:
            cur["score"] = min(1.0, cur["score"] + 0.03 * (len(cur["signals"]) - 1))


def generate(out_path: Path, skip_existing: bool = False) -> None:
    cands = CandidateSet()
    with connect() as conn, conn.cursor() as cur:
        _read_only(cur)
        t0 = time.time()
        persons = pull_persons(cur)
        contacts = pull_contacts(cur)
        stats = pull_meeting_stats(cur)
        print(f"db: {len(persons):,} persons, "
              f"{sum(len(v) for v in contacts.values()):,} contacts, "
              f"{len(stats):,} meeting-stat rows ({time.time()-t0:.0f}s)")

        # ---- T1: the same LinkedIn slug on two live person rows ----
        # crm.persons.linkedin_url is unique, but one profile can still reach
        # two rows under two spellings (a country subdomain, a trailing path, a
        # hand-entered URL); the slug catches them. Without this signal such a
        # pair only meets on name (T3), which the scheduled judge run skips.
        # `_auto_safe` still requires the names to agree before a LinkedIn-only
        # pair auto-merges. (A first-name-only signal for NAMELESS calendar
        # stubs was tried and dropped: nearly all its candidates were different
        # people who happen to share a first name — noise the judge would have
        # elevated.)
        by_slug: dict[str, list[int]] = defaultdict(list)
        for pid, p in persons.items():
            slug = norm_linkedin(p["linkedin_url"])
            if slug:
                by_slug[slug].append(pid)
        for slug, pids in by_slug.items():
            if len(pids) < 2 or len(pids) > MAX_GROUP:
                continue
            pids = sorted(pids)
            for other in pids[1:]:
                cands.add(pids[0], other, "T1", "linkedin_pg", slug, 0.95)

        # ---- Name groups (basis for T2/T3) ----
        by_name: dict[str, list[int]] = defaultdict(list)
        by_nick: dict[tuple[str, str, str], list[int]] = defaultdict(list)
        for pid, p in persons.items():
            toks = name_tokens(p["name"])
            if len(toks) < 2:
                continue
            nn = " ".join(toks)
            by_name[nn].append(pid)
            if p["company_domain"]:
                by_nick[(canon_first(toks[0]), toks[-1],
                         p["company_domain"])].append(pid)

        # T2a: same normalized name + same company_domain
        # T3 : same normalized name + overlapping title/affiliation tokens
        same_name_multi: list[list[int]] = []
        for nn, ids in by_name.items():
            if len(ids) < 2 or len(ids) > MAX_GROUP:
                continue
            same_name_multi.append(ids)
            for i, a in enumerate(ids):
                for b in ids[i + 1:]:
                    pa, pb = persons[a], persons[b]
                    if pa["company_domain"] and \
                            pa["company_domain"] == pb["company_domain"]:
                        cands.add(a, b, "T2", "same_name_same_domain",
                                  pa["company_domain"], 0.75)
                    else:
                        overlap = word_set(pa["title"], pa["company_name"]) & \
                                  word_set(pb["title"], pb["company_name"])
                        if overlap:
                            cands.add(a, b, "T3", "same_name_title_overlap",
                                      sorted(overlap)[:6], 0.50)

        # T2c: nickname variant + same company (exact-name pairs excluded —
        # they're already covered by T2a)
        for (cf, last, domain), ids in by_nick.items():
            if len(ids) < 2 or len(ids) > MAX_GROUP:
                continue
            for i, a in enumerate(ids):
                for b in ids[i + 1:]:
                    if norm_name(persons[a]["name"]) == norm_name(persons[b]["name"]):
                        continue
                    cands.add(a, b, "T2", "nickname_same_domain",
                              {"first_a": persons[a]["given_name"],
                               "first_b": persons[b]["given_name"],
                               "domain": domain}, 0.70)

        # T2b: same name + shared meeting attendance — only fetch attendance
        # for people in multi-person name groups that have any meetings.
        met_ids = [pid for grp in same_name_multi for pid in grp
                   if pid in stats]
        attendance = pull_attendance(cur, met_ids)
        for grp in same_name_multi:
            with_meet = [pid for pid in grp if attendance.get(pid)]
            for i, a in enumerate(with_meet):
                for b in with_meet[i + 1:]:
                    shared = attendance[a] & attendance[b]
                    if shared:
                        cands.add(a, b, "T2", "same_name_shared_meetings",
                                  len(shared), 0.78)

    # ---- drop pairs already known to crm.merge_candidates (incremental runs) ----
    if skip_existing:
        with connect() as conn, conn.cursor() as cur:
            _read_only(cur)
            cur.execute("SELECT person_a, person_b FROM crm.merge_candidates")
            known = {(a, b) for a, b in cur.fetchall()}  # already (min, max)
        before = len(cands.pairs)
        for key in [k for k in cands.pairs if k in known]:
            del cands.pairs[key]
        print(f"skip-existing: dropped {before - len(cands.pairs):,} known pairs, "
              f"{len(cands.pairs):,} new")

    # ---- assemble artifact, embedding judge context per pair ----
    out = []
    for (a, b), c in sorted(cands.pairs.items()):
        c["pair_id"] = f"{a}-{b}"
        c["context"] = {
            "a": _person_context(a, persons, contacts, stats),
            "b": _person_context(b, persons, contacts, stats),
        }
        if "same_name_shared_meetings" in c["signals"]:
            c["context"]["shared_meetings"] = c["signals"]["same_name_shared_meetings"]
        c["judge"] = None
        out.append(c)

    tiers = defaultdict(int)
    for c in out:
        tiers[c["tier"]] += 1
    print(f"candidates: {len(out):,} pairs "
          f"(T1={tiers['T1']:,} T2={tiers['T2']:,} T3={tiers['T3']:,})")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    artifact = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "tier_counts": dict(tiers),
        "candidates": out,
    }
    out_path.write_text(json.dumps(artifact, indent=1, default=str))
    print(f"wrote {out_path}")


def _person_context(pid: int, persons: dict, contacts: dict, stats: dict) -> dict:
    p = persons[pid]
    mc, lm = stats.get(pid, (0, None))
    return {
        "id": pid,
        "name": p["name"],
        "title": p["title"],
        "company": p["company_name"],
        "company_domain": p["company_domain"],
        "location": ", ".join(x for x in [p["location_city"],
                                          p["location_country"]] if x) or None,
        "linkedin": p["linkedin_url"],
        "emails": contacts.get(pid, [])[:8],
        "meeting_count": mc,
        "last_met": lm,
        "source": p["enrichment_source"],
        "created": p["created"],
    }


# ---------------------------------------------------------------------------
# LLM judge
# ---------------------------------------------------------------------------

JUDGE_SCHEMA = {
    "type": "object",
    "properties": {
        "verdicts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "pair_id": {"type": "string"},
                    "same_human": {"type": "string",
                                   "enum": ["yes", "no", "unsure"]},
                    "confidence": {"type": "number"},
                    "reason": {"type": "string"},
                },
                "required": ["pair_id", "same_human", "confidence", "reason"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["verdicts"],
    "additionalProperties": False,
}


class CostCap(Exception):
    ...


class JudgeRunner:
    def __init__(self, cost_cap: float) -> None:
        import threading
        import anthropic
        self.client = anthropic.Anthropic()
        self.cost_cap = cost_cap
        self.spent = 0.0
        self.requests = 0
        self._lock = threading.Lock()

    def _record(self, model: str, usage) -> None:
        pin, pout = MODEL_PRICES[model]
        with self._lock:
            self.spent += usage.input_tokens / 1e6 * pin \
                + usage.output_tokens / 1e6 * pout
            self.requests += 1

    def judge_batch(self, model: str, batch: list[dict]) -> dict[str, dict]:
        """batch: candidate dicts. Returns pair_id -> verdict dict."""
        if self.spent >= self.cost_cap:
            raise CostCap()
        lines = []
        for c in batch:
            ctx = dict(c["context"])
            shared = ctx.pop("shared_meetings", None)
            entry = {
                "pair_id": c["pair_id"],
                "signals": c["signals"],
                "record_a": ctx["a"],
                "record_b": ctx["b"],
            }
            if shared:
                entry["shared_meetings"] = shared
            lines.append(json.dumps(entry, default=str))
        user_msg = ("Judge the following candidate duplicate pairs "
                    "(one JSON object per line):\n\n" + "\n".join(lines))
        output_config = {"format": {"type": "json_schema",
                                    "schema": JUDGE_SCHEMA}}
        # haiku-5-5 thinks by default; the first pass stays a plain judge
        # (escalation keeps the escalate model's own default)
        extra = {"thinking": {"type": "disabled"}} if model == JUDGE_MODEL else {}
        try:
            resp = self.client.messages.create(
                model=model,
                max_tokens=JUDGE_MAX_TOKENS,
                system=PROMPT_PATH.read_text(),
                output_config=output_config,
                messages=[{"role": "user", "content": user_msg}],
                **extra,
            )
        except TypeError:
            # older SDK without the typed output_config kwarg — send raw
            resp = self.client.messages.create(
                model=model,
                max_tokens=JUDGE_MAX_TOKENS,
                system=PROMPT_PATH.read_text(),
                messages=[{"role": "user", "content": user_msg}],
                extra_body={"output_config": output_config, **extra},
            )
        self._record(model, resp.usage)
        text = next((b.text for b in resp.content if b.type == "text"), "")
        try:
            verdicts = json.loads(text)["verdicts"]
        except (json.JSONDecodeError, KeyError):
            print(f"  !! unparseable judge response ({len(text)} chars); "
                  f"skipping batch")
            return {}
        out = {}
        for v in verdicts:
            conf = max(0.0, min(1.0, float(v.get("confidence", 0.0))))
            out[v["pair_id"]] = {
                "same_human": v["same_human"],
                "confidence": conf,
                "reason": (v.get("reason") or "")[:300],
                "model": model,
            }
        return out


def _chunk(items: list, n: int) -> Iterable[list]:
    for i in range(0, len(items), n):
        yield items[i:i + n]


def _run_batches(runner: JudgeRunner, model: str, todo: list[dict],
                 by_id: dict, artifact: dict, path: Path,
                 concurrency: int, demote_haiku: bool = False) -> int:
    """Judge `todo` through `model` with a thread pool; checkpoint as
    futures complete. Returns pairs judged."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    judged = 0
    batches = list(_chunk(todo, PAIRS_PER_REQUEST))
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = {pool.submit(runner.judge_batch, model, b): b
                   for b in batches}
        done_ct = 0
        capped = False
        for fut in as_completed(futures):
            done_ct += 1
            try:
                verdicts = fut.result()
            except CostCap:
                if not capped:
                    print(f"  cost cap ${runner.cost_cap:.2f} reached — "
                          "draining remaining batches")
                    capped = True
                continue
            except Exception as e:  # noqa: BLE001 — keep the run going
                print(f"  !! batch error: {type(e).__name__}: {e}")
                continue
            for pid_, v in verdicts.items():
                if pid_ in by_id:
                    if demote_haiku:
                        by_id[pid_]["judge_haiku"] = by_id[pid_]["judge"]
                    by_id[pid_]["judge"] = v
                    judged += 1
            if done_ct % 5 == 0:
                _save(artifact, path)
                print(f"  ... {done_ct}/{len(batches)} batches, "
                      f"${runner.spent:.2f} spent", flush=True)
    _save(artifact, path)
    return judged


def judge(candidates_path: Path, tiers: set[str], sample_t2: int | None,
          cost_cap: float, escalate: bool, concurrency: int) -> None:
    artifact = json.loads(candidates_path.read_text())
    cands = artifact["candidates"]
    by_id = {c["pair_id"]: c for c in cands}

    todo = [c for c in cands if c["tier"] == "T1" and c["judge"] is None
            and "T1" in tiers]
    t2 = [c for c in cands if c["tier"] == "T2" and c["judge"] is None
          and "T2" in tiers]
    if sample_t2 is not None and len(t2) > sample_t2:
        rng = random.Random(42)
        t2 = rng.sample(t2, sample_t2)
    todo += sorted(t2, key=lambda c: c["pair_id"])
    if "T3" in tiers:
        todo += [c for c in cands if c["tier"] == "T3" and c["judge"] is None]

    print(f"judging {len(todo):,} pairs "
          f"(model={JUDGE_MODEL}, cap=${cost_cap:.2f}, "
          f"concurrency={concurrency})", flush=True)
    runner = JudgeRunner(cost_cap)
    judged = 0
    try:
        judged = _run_batches(runner, JUDGE_MODEL, todo, by_id,
                              artifact, candidates_path, concurrency)

        # ---- escalation: ambiguous slice -> sonnet ----
        if escalate and runner.spent < cost_cap:
            amb = [c for c in cands if c["judge"]
                   and c["judge"]["model"] == JUDGE_MODEL
                   and (c["judge"]["same_human"] == "unsure"
                        or c["judge"]["confidence"] < ESCALATE_BELOW)]
            amb = amb[:ESCALATE_MAX_PAIRS]
            if amb:
                print(f"escalating {len(amb):,} ambiguous pairs to "
                      f"{ESCALATE_MODEL}", flush=True)
                _run_batches(runner, ESCALATE_MODEL, amb, by_id,
                             artifact, candidates_path, concurrency,
                             demote_haiku=True)
    finally:
        _save(artifact, candidates_path)
    print(f"done: {judged:,} pairs judged, {runner.requests} requests, "
          f"${runner.spent:.4f} spent")
    artifact["judge_spend_usd"] = round(
        artifact.get("judge_spend_usd", 0.0) + runner.spent, 4)
    _save(artifact, candidates_path)


def _save(artifact: dict, path: Path) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(artifact, indent=1, default=str))
    tmp.replace(path)


# ---------------------------------------------------------------------------
# Status projection — shared by report / persist
# ---------------------------------------------------------------------------

def _auto_safe(c: dict) -> bool:
    """AUTO-merge guard: a high-confidence T1 (shared-LinkedIn) pair is only
    safe to auto-merge when the two records' names agree, or a second hard
    signal (shared email / same company domain) corroborates the match.
    Prevents a bogus shared LinkedIn URL from fusing genuinely different people.

    Two of those corroborators are worthless when a shared LinkedIn URL is the
    *only* hard signal, because that is exactly the shape of enrichment
    mis-stamping: a provider hands the principal's profile to their assistant,
    a shared inbox or a colleague at the same firm. So same-company is where the
    false pairs live rather than evidence for them, and a shared family name is
    how a spouse gets through. LinkedIn alone therefore needs the given names to
    line up too; anything weaker becomes a proposal for a human.
    """
    a = c["context"]["a"]
    b = c["context"]["b"]
    signals = c.get("signals") or {}
    # The shared slug is T1's only source and brings no second hard signal of
    # its own, so for it the name / address checks below are the corroboration.
    linkedin_only = "linkedin_pg" in signals
    na, nb = norm_name(a.get("name")), norm_name(b.get("name"))
    if na and nb:
        if na == nb:
            return True
        ta, tb = name_tokens(a.get("name")), name_tokens(b.get("name"))
        if ta and tb:
            if sorted(ta) == sorted(tb):
                return True
            if ta[-1] == tb[-1] and (not linkedin_only
                                     or canon_first(ta[0]) == canon_first(tb[0])):
                return True
    ea = {e.lower() for e in (a.get("emails") or []) if e}
    eb = {e.lower() for e in (b.get("emails") or []) if e}
    if ea & eb:
        return True
    da = (a.get("company_domain") or "").lower().strip()
    db = (b.get("company_domain") or "").lower().strip()
    if da and da == db and not linkedin_only:
        return True
    return False


def project_status(c: dict) -> str:
    j = c.get("judge")
    if not j:
        return "pending"
    if j["same_human"] == "no" and j["confidence"] >= 0.7:
        return "rejected"
    if j["same_human"] == "yes":
        if c["tier"] == "T1" and j["confidence"] >= AUTO_CONFIDENCE and _auto_safe(c):
            return "auto"
        if j["confidence"] >= PROPOSE_CONFIDENCE:
            return "proposed"
    return "proposed" if j["same_human"] == "yes" else "pending"


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def report(candidates_path: Path, out_path: Path, top_n: int = 20) -> None:
    artifact = json.loads(candidates_path.read_text())
    cands = artifact["candidates"]
    judged = [c for c in cands if c.get("judge")]

    tier_counts = defaultdict(int)
    signal_counts = defaultdict(int)
    for c in cands:
        tier_counts[c["tier"]] += 1
        for s in c["signals"]:
            signal_counts[s] += 1
    verdicts = defaultdict(lambda: defaultdict(int))
    statuses = defaultdict(int)
    for c in judged:
        verdicts[c["tier"]][c["judge"]["same_human"]] += 1
    for c in cands:
        statuses[project_status(c)] += 1

    tops = sorted(
        (c for c in judged if c["judge"]["same_human"] == "yes"),
        key=lambda c: (-c["judge"]["confidence"], -c["score"]))[:top_n]

    lines = [
        "# Dedupe dry-run report",
        f"\ngenerated: {datetime.now(timezone.utc).isoformat()}",
        f"artifact: `{candidates_path}`",
        f"judge spend: ${artifact.get('judge_spend_usd', 0):.2f}",
        "\n## Candidate counts per tier\n",
        "| tier | pairs | judged |", "|---|---|---|",
    ]
    for t in ("T1", "T2", "T3"):
        jn = sum(1 for c in judged if c["tier"] == t)
        lines.append(f"| {t} | {tier_counts[t]:,} | {jn:,} |")
    lines += ["\n## Signal counts\n", "| signal | pairs |", "|---|---|"]
    for s, n in sorted(signal_counts.items(), key=lambda kv: -kv[1]):
        lines.append(f"| {s} | {n:,} |")
    lines += ["\n## Judge verdicts\n",
              "| tier | yes | no | unsure |", "|---|---|---|---|"]
    for t in ("T1", "T2", "T3"):
        v = verdicts[t]
        lines.append(f"| {t} | {v['yes']:,} | {v['no']:,} | {v['unsure']:,} |")
    lines += [
        "\n## Projected actions\n",
        f"(auto = T1 + judge yes >= {AUTO_CONFIDENCE}; "
        f"proposed = judge yes >= {PROPOSE_CONFIDENCE})\n",
        "| status | pairs |", "|---|---|",
    ]
    for s in ("auto", "proposed", "rejected", "pending"):
        lines.append(f"| {s} | {statuses[s]:,} |")
    lines.append(f"\n## Top {len(tops)} example pairs\n")
    for c in tops:
        a, b = c["context"]["a"], c["context"]["b"]
        j = c["judge"]
        lines.append(
            f"- **{c['pair_id']}** [{c['tier']}] "
            f"{a['name']} (id {a['id']}, {a['emails'][:2]}, "
            f"{a['company'] or a['company_domain'] or '-'}) ⇄ "
            f"{b['name']} (id {b['id']}, {b['emails'][:2]}, "
            f"{b['company'] or b['company_domain'] or '-'}) — "
            f"signals: {', '.join(c['signals'])}; "
            f"judge: {j['same_human']} ({j['confidence']:.2f}) — {j['reason']}")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n")
    print(f"wrote {out_path}")


# ---------------------------------------------------------------------------
# Persist
# ---------------------------------------------------------------------------

def persist(candidates_path: Path) -> None:
    artifact = json.loads(candidates_path.read_text())
    with connect() as conn, conn.cursor() as cur:
        from psycopg.types.json import Jsonb
        n = 0
        for c in artifact["candidates"]:
            j = c.get("judge") or {}
            cur.execute("""
                INSERT INTO crm.merge_candidates
                    (person_a, person_b, tier, signals, score, status,
                     judge_verdict, judge_confidence, judge_reason, judge_model)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (person_a, person_b) DO UPDATE SET
                    tier = EXCLUDED.tier,
                    signals = EXCLUDED.signals,
                    score = EXCLUDED.score,
                    judge_verdict = EXCLUDED.judge_verdict,
                    judge_confidence = EXCLUDED.judge_confidence,
                    judge_reason = EXCLUDED.judge_reason,
                    judge_model = EXCLUDED.judge_model,
                    status = CASE WHEN crm.merge_candidates.status
                                       IN ('pending', 'auto', 'proposed')
                                  THEN EXCLUDED.status
                                  ELSE crm.merge_candidates.status END
            """, (c["person_a"], c["person_b"], c["tier"],
                  Jsonb(c["signals"]), c["score"], project_status(c),
                  j.get("same_human"), j.get("confidence"),
                  j.get("reason"), j.get("model")))
            n += 1
        conn.commit()
        print(f"persisted {n:,} candidates to crm.merge_candidates")


# ---------------------------------------------------------------------------
# Telegram notify — plain api.telegram.org sendMessage with the bot's
# TELEGRAM_BOT_TOKEN, to the ops chat CRM_OPS_CHAT_ID (both in .env). Optional:
# with either unset, sending is a no-op.
# ---------------------------------------------------------------------------

def _tg_configured() -> bool:
    return bool(os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
                and os.environ.get("CRM_OPS_CHAT_ID", "").strip())


def _tg_send(text: str) -> bool:
    """Send `text` to the ops chat. Returns False, sending nothing, when
    TELEGRAM_BOT_TOKEN or CRM_OPS_CHAT_ID is unset (alerts are optional)."""
    if not _tg_configured():
        return False
    token = os.environ["TELEGRAM_BOT_TOKEN"].strip()
    chat_id = os.environ["CRM_OPS_CHAT_ID"].strip()
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode()
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage", data=data)
    # Retry transient failures (429, a 5xx from the Telegram edge, a dropped
    # connection) instead of failing the run: a repeated proposal in the ops
    # chat is cheaper than losing the run that computed it.
    for attempt in range(4):
        last = attempt == 3
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                json.load(resp)
            return True
        except urllib.error.HTTPError as e:
            if (e.code == 429 or e.code >= 500) and not last:
                time.sleep(2 ** attempt)
                continue
            raise RuntimeError(f"telegram sendMessage -> {e.code}: {e.read()[:200]}") from None
        except OSError as e:  # URLError, timeouts, conn resets
            if last:
                raise RuntimeError(f"telegram sendMessage failed after retries: {e!r}") from None
            time.sleep(2 ** attempt)


def _proposal_text(row_id: int, c: dict) -> str:
    a, b = c["context"]["a"], c["context"]["b"]
    j = c.get("judge") or {}
    def fmt(p):
        bits = [p["name"] or "?"]
        if p["emails"]:
            bits.append(p["emails"][0])
        if p["company"] or p["company_domain"]:
            bits.append(p["company"] or p["company_domain"])
        bits.append(f"{p['meeting_count']} mtgs")
        return " · ".join(str(x) for x in bits) + f" (id {p['id']})"
    return (f"Same person? #{row_id}\n"
            f"A: {fmt(a)}\n"
            f"B: {fmt(b)}\n"
            f"signals: {', '.join(c['signals'])}"
            + (f"\njudge: {j.get('same_human')} "
               f"({j.get('confidence', 0):.2f}) — {j.get('reason')}" if j else "")
            + f"\nto merge: python -m crm.person merge {a['id']} {b['id']}")


def notify(limit: int, send: bool) -> None:
    """Post the pairs worth a human's attention to the ops chat: status='proposed'
    (still uncertain after routing) AND important (either person has at least
    dedupe_reroute.IMPORTANT_MEETINGS meetings). Parked low-signal pairs are never
    sent, and a pair is sent once (ids remembered in DEDUPE_DIR/notified.json)."""
    from crm.dedupe_reroute import IMPORTANT_MEETINGS
    sent_path = DEDUPE_DIR / "notified.json"
    try:
        already = set(json.loads(sent_path.read_text()))
    except (OSError, ValueError):
        already = set()
    if send and not _tg_configured():
        print("TELEGRAM_BOT_TOKEN / CRM_OPS_CHAT_ID not set: nothing will be "
              "sent, printing the proposals instead")
        send = False
    with connect() as conn, conn.cursor() as cur:
        _read_only(cur)
        cur.execute("""
            SELECT id, person_a, person_b, tier, signals,
                   judge_verdict, judge_confidence, judge_reason
            FROM crm.merge_candidates
            WHERE status = 'proposed'
            ORDER BY judge_confidence DESC NULLS LAST, id
        """)
        rows = cur.fetchall()
        persons = pull_persons(cur)
        contacts = pull_contacts(cur)
        stats = pull_meeting_stats(cur)
    picked = 0
    for rid, a, b, tier, signals, jv, jc, jr in rows:
        if picked >= limit:
            break
        if rid in already:
            continue
        ctx_a = _person_context(a, persons, contacts, stats)
        ctx_b = _person_context(b, persons, contacts, stats)
        if max(ctx_a.get("meeting_count") or 0, ctx_b.get("meeting_count") or 0) < IMPORTANT_MEETINGS:
            continue  # parked: not important enough to interrupt anyone
        picked += 1
        c = {"context": {"a": ctx_a, "b": ctx_b},
             "signals": signals,
             "judge": {"same_human": jv, "confidence": jc or 0,
                       "reason": jr} if jv else None}
        text = _proposal_text(rid, c)
        if send:
            _tg_send(text)
            already.add(rid)
            sent_path.parent.mkdir(parents=True, exist_ok=True)
            sent_path.write_text(json.dumps(sorted(already)))
            time.sleep(1.1)  # stay under Telegram's per-chat rate limit
            print(f"sent #{rid}")
        else:
            print(text + "\n" + "-" * 60)
    if not send:
        print(f"[dry-run] {picked} proposals printed; re-run with --send")


# ---------------------------------------------------------------------------
# Apply — merge queue execution (gated: dry-run unless --execute)
# ---------------------------------------------------------------------------

def choose_keep(pa: dict, pb: dict, stats: dict) -> tuple[int, int]:
    """keep = the row with more data; tie -> more meetings -> older id."""
    def richness(p):
        fields = ("name", "given_name", "family_name", "title",
                  "company_domain", "company_name", "location_city",
                  "location_country", "linkedin_url", "enrichment_source")
        return sum(1 for f in fields if p.get(f)) + (1 if p.get("has_bio") else 0)
    ra, rb = richness(pa), richness(pb)
    ma = stats.get(pa["id"], (0, None))[0]
    mb = stats.get(pb["id"], (0, None))[0]
    ka = (richness(pa), ma, -pa["id"])
    kb = (richness(pb), mb, -pb["id"])
    return (pa["id"], pb["id"]) if ka >= kb else (pb["id"], pa["id"])


def apply_merges(execute: bool, limit: int | None) -> None:
    with connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT id, person_a, person_b FROM crm.merge_candidates
            WHERE status IN ('auto', 'approved')
            ORDER BY id
        """ + (f" LIMIT {int(limit)}" if limit else ""))
        rows = cur.fetchall()
        persons = pull_persons(cur)
        stats = pull_meeting_stats(cur)
        # Chain resolution: a person already dropped by an earlier merge
        # resolves to its survivor (follow merge_log transitively).
        cur.execute("SELECT drop_id, keep_id FROM crm.merge_log")
        absorbed = dict(cur.fetchall())

        def resolve(pid):
            seen = set()
            while pid in absorbed and pid not in seen:
                seen.add(pid)
                pid = absorbed[pid]
            return pid

        plan = []
        for rid, a, b in rows:
            a, b = resolve(a), resolve(b)
            if a == b:
                cur.execute(
                    "UPDATE crm.merge_candidates SET status = 'merged', "
                    "decided_at = now() WHERE id = %s", (rid,))
                conn.commit()
                print(f"#{rid}: already same person after chain resolution")
                continue
            if a not in persons or b not in persons:
                print(f"#{rid}: person {a} or {b} gone — skipping")
                continue
            keep, drop = choose_keep(persons[a], persons[b], stats)
            plan.append((rid, keep, drop))
            print(f"#{rid}: merge_persons(keep={keep} "
                  f"[{persons[keep]['name']}], drop={drop} "
                  f"[{persons[drop]['name']}])")
        if not execute:
            print(f"\n[dry-run] {len(plan)} merges planned; "
                  "re-run with --execute to merge")
            return
        for rid, keep, drop in plan:
            # Re-resolve at execute time: earlier merges in THIS run may have
            # absorbed either side (absorbed is updated after every merge).
            keep, drop = resolve(keep), resolve(drop)
            if keep == drop:
                cur.execute(
                    "UPDATE crm.merge_candidates SET status = 'merged', "
                    "decided_at = now() WHERE id = %s", (rid,))
                conn.commit()
                print(f"#{rid}: collapsed mid-batch — already same person")
                continue
            cur.execute("""
                INSERT INTO crm.merge_log
                    (candidate_id, keep_id, drop_id,
                     keep_snapshot, drop_snapshot, drop_contacts)
                SELECT %s, %s, %s,
                       (SELECT row_to_json(p) FROM crm.persons p WHERE p.id = %s),
                       (SELECT row_to_json(p) FROM crm.persons p WHERE p.id = %s),
                       (SELECT json_agg(json_build_object(
                            'email', c.email, 'name', c.name))
                          FROM crm.contacts c WHERE c.person_id = %s)
            """, (rid, keep, drop, keep, drop, drop))
            cur.execute("SELECT crm.merge_persons(%s, %s)", (keep, drop))
            cur.execute("""
                UPDATE crm.merge_candidates
                SET status = 'merged', decided_at = now() WHERE id = %s
            """, (rid,))
            conn.commit()
            absorbed[drop] = keep
            print(f"#{rid}: merged {drop} -> {keep}")


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    g = sub.add_parser("generate")
    g.add_argument("--out", type=Path, default=CANDIDATES)
    g.add_argument("--skip-existing", action="store_true",
                   help="omit pairs already in crm.merge_candidates (incremental "
                        "detection for the recurring maintenance job)")

    j = sub.add_parser("judge")
    j.add_argument("--candidates", type=Path, default=CANDIDATES)
    j.add_argument("--tiers", default="T1,T2")
    j.add_argument("--sample-t2", type=int, default=None)
    j.add_argument("--cost-cap", type=float, default=DEFAULT_COST_CAP)
    j.add_argument("--no-escalate", action="store_true")
    j.add_argument("--concurrency", type=int, default=4)

    r = sub.add_parser("report")
    r.add_argument("--candidates", type=Path, default=CANDIDATES)
    r.add_argument("--out", type=Path, default=DEDUPE_DIR / "report.md")

    pe = sub.add_parser("persist")
    pe.add_argument("--candidates", type=Path, default=CANDIDATES)

    no = sub.add_parser("notify")
    no.add_argument("--limit", type=int, default=10)
    no.add_argument("--send", action="store_true",
                    help="Actually send Telegram messages (default: print)")

    ap = sub.add_parser("apply")
    ap.add_argument("--execute", action="store_true",
                    help="Actually run crm.merge_persons (default: dry-run)")
    ap.add_argument("--limit", type=int, default=None)

    args = p.parse_args()
    if args.cmd == "generate":
        generate(args.out, args.skip_existing)
    elif args.cmd == "judge":
        judge(args.candidates, {t.strip() for t in args.tiers.split(",")},
              args.sample_t2, args.cost_cap, not args.no_escalate,
              args.concurrency)
    elif args.cmd == "report":
        report(args.candidates, args.out)
    elif args.cmd == "persist":
        persist(args.candidates)
    elif args.cmd == "notify":
        notify(args.limit, args.send)
    elif args.cmd == "apply":
        apply_merges(args.execute, args.limit)


if __name__ == "__main__":
    main()
