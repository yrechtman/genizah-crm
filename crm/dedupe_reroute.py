"""Route the open `proposed` merge candidates on the standing policy.

crm/dedupe.py leaves a pair at status='proposed' when the judge said "yes" but
the auto guard (T1 shared-LinkedIn + conf >= 0.90 + `_auto_safe`) held it back.
Two facts shape how those are cleared without a manual sweep:

  1. The auto guard keys on the LEAST reliable signal. A sizable share of
     shared-LinkedIn "near-certain" pairs turn out to be different people,
     while T2 same-name-same-domain — a stronger signal — can never
     auto-merge (auto is gated to tier T1).
  2. Most open pairs are long-tail rows nobody has met; only a pair touching
     people the users actually deal with is worth a human's attention.

So routing is signal-based, not tier-based. A skeptical second-pass judge
(REJUDGE_MODEL, richer evidence, prompts/dedupe_rejudge.md) re-reads every pair
that isn't already structurally certain, and the policy trusts it (it gets
job-changers right and catches same-firm namesakes). It does NOT gate merges on
whether a pair touches the network; importance only decides what is elevated:

  - MERGE  : structural (names agree AND same domain/email + first-pass yes) OR
             skeptic "yes" >= MERGE_YES_CONF. -> status='auto'
  - REJECT : skeptic "no" >= REJECT_NO_CONF. -> status='rejected'
  - ELEVATE: a pair that is BOTH genuinely uncertain AND important (>=
             IMPORTANT_MEETINGS meetings) — the only thing surfaced to a human.
  - PARK   : everything else (low-signal + uncertain) — left 'proposed',
             never surfaced. Unimportant things don't get elevated: they are
             auto-handled or parked silently.

This module NEVER merges. MERGE rows flow through the existing, reversible
`dedupe.py apply` (which snapshots both rows to crm.merge_log first). Dry-run by
default; --execute writes only the status/verdict columns of crm.merge_candidates.

Usage (from the repo root):
    python -m crm.dedupe_reroute                 # dry-run: 2nd-pass judge + report
    python -m crm.dedupe_reroute --execute       # write status changes (gated)
    python -m crm.dedupe_reroute --no-rejudge    # structural routing only, no 2nd pass
    python -m crm.dedupe_reroute --from-artifact # replay the last run's verdicts

Then, after reading the report (reroute_report.md in the dedupe state dir,
$CRM_STATE_DIR/dedupe):
    python -m crm.dedupe apply --execute         # merge the AUTO rows (reversible)
    python -m crm.dedupe notify --send           # post the proposed queue to the ops chat
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from crm.db import connect
from crm.dedupe import (
    DEDUPE_DIR, JUDGE_SCHEMA, MODEL_PRICES, PROMPT_PATH,
    canon_first, name_tokens,
    pull_persons, pull_contacts, pull_meeting_stats, _person_context,
)

# ---------------------------------------------------------------------------
# Config (tune after the first dry-run)
# ---------------------------------------------------------------------------

MIN_AUTO_CONF = 0.80        # structural first-pass "yes" -> auto (name+domain agree)
MERGE_YES_CONF = 0.75       # skeptic (2nd-pass) "yes" at/above this -> auto, even
                            # uncorroborated. The rich-evidence skeptic is trusted:
                            # it gets job-changers right and catches same-firm
                            # namesakes. Reversible.
MERGE_YES_CORROB_CONF = 0.70  # skeptic "yes" + corroborated -> auto
REJECT_NO_CONF = 0.70       # skeptic "no" at/above this -> rejected
# Elevation is importance-gated: a pair only reaches a human when it is BOTH
# genuinely uncertain AND central to the network. Low-signal pairs are handled or
# parked silently — never elevated: if something isn't really important, it
# shouldn't take a human's attention.
IMPORTANT_MEETINGS = 10
REJUDGE_MODEL = "claude-sonnet-5-5"
PAIRS_PER_REQUEST = 12      # smaller than the first pass — richer per-pair payload
JUDGE_MAX_TOKENS = 4096
DEFAULT_COST_CAP = 8.0
CONCURRENCY = 4

REJUDGE_PROMPT = Path(__file__).resolve().parent / "prompts" / "dedupe_rejudge.md"
# Same state dir as crm.dedupe's candidates (names and addresses: never the repo).
ARTIFACT = DEDUPE_DIR / "reroute.json"
REPORT = DEDUPE_DIR / "reroute_report.md"


# ---------------------------------------------------------------------------
# Guards
# ---------------------------------------------------------------------------

def _name_agrees(a: dict, b: dict) -> bool:
    ta, tb = name_tokens(a.get("name")), name_tokens(b.get("name"))
    if not (ta and tb):
        return False
    if sorted(ta) == sorted(tb):
        return True
    # same last name + nickname-equivalent first name (Bill/William, Steve/Steven)
    return ta[-1] == tb[-1] and canon_first(ta[0]) == canon_first(tb[0])


def _corroborated(a: dict, b: dict) -> bool:
    """Name agreement AND a second hard signal (same company domain OR shared
    email). Stricter than dedupe._auto_safe (which ORs the signals): this is the
    bar for a structural auto-merge with no model re-judgement."""
    if not _name_agrees(a, b):
        return False
    da = (a.get("company_domain") or "").lower().strip()
    db = (b.get("company_domain") or "").lower().strip()
    if da and da == db:
        return True
    ea = {e.lower() for e in (a.get("emails") or []) if e}
    eb = {e.lower() for e in (b.get("emails") or []) if e}
    return bool(ea & eb)


# ---------------------------------------------------------------------------
# Richer person context for the skeptical second pass
# ---------------------------------------------------------------------------

def _rich_fields(cur, pids: list[int]) -> dict[int, dict]:
    if not pids:
        return {}
    cur.execute("""
        SELECT id, location_region, twitter_handle, github_handle, website,
               past_companies, left(bio, 400) AS bio
        FROM crm.persons WHERE id = ANY(%s)
    """, (pids,))
    cols = [d[0] for d in cur.description]
    return {r[0]: dict(zip(cols, r)) for r in cur.fetchall()}


def _rich_context(base: dict, extra: dict) -> dict:
    ctx = dict(base)
    for k in ("location_region", "twitter_handle", "github_handle", "website",
              "past_companies", "bio"):
        v = extra.get(k)
        if v:
            ctx[k] = v
    return ctx


# ---------------------------------------------------------------------------
# Second-pass judge (skeptical REJUDGE_MODEL, richer evidence) — self-contained
# so the working first-pass path in dedupe.py is never touched.
# ---------------------------------------------------------------------------

class _Runner:
    def __init__(self, cost_cap: float) -> None:
        import threading
        import anthropic
        self.client = anthropic.Anthropic()
        self.cost_cap = cost_cap
        self.spent = 0.0
        self.requests = 0
        self._lock = threading.Lock()
        self._system = REJUDGE_PROMPT.read_text()

    def _record(self, usage) -> None:
        pin, pout = MODEL_PRICES.get(REJUDGE_MODEL, (3.0, 15.0))
        with self._lock:
            self.spent += usage.input_tokens / 1e6 * pin \
                + usage.output_tokens / 1e6 * pout
            self.requests += 1

    def judge(self, batch: list[dict]) -> dict[str, dict]:
        if self.spent >= self.cost_cap:
            return {}
        lines = []
        for c in batch:
            lines.append(json.dumps({
                "pair_id": c["pair_id"],
                "signals": c["signals"],
                "record_a": c["context"]["a"],
                "record_b": c["context"]["b"],
            }, default=str))
        user_msg = ("Verify the following candidate duplicate pairs "
                    "(one JSON object per line):\n\n" + "\n".join(lines))
        cfg = {"format": {"type": "json_schema", "schema": JUDGE_SCHEMA}}
        try:
            resp = self.client.messages.create(
                model=REJUDGE_MODEL, max_tokens=JUDGE_MAX_TOKENS,
                system=self._system, output_config=cfg,
                messages=[{"role": "user", "content": user_msg}])
        except TypeError:
            resp = self.client.messages.create(
                model=REJUDGE_MODEL, max_tokens=JUDGE_MAX_TOKENS,
                system=self._system,
                messages=[{"role": "user", "content": user_msg}],
                extra_body={"output_config": cfg})
        self._record(resp.usage)
        text = next((b.text for b in resp.content if b.type == "text"), "")
        try:
            verdicts = json.loads(text)["verdicts"]
        except (json.JSONDecodeError, KeyError):
            print(f"  !! unparseable re-judge response ({len(text)} chars)")
            return {}
        out = {}
        for v in verdicts:
            conf = max(0.0, min(1.0, float(v.get("confidence", 0.0))))
            out[v["pair_id"]] = {
                "same_human": v["same_human"], "confidence": conf,
                "reason": (v.get("reason") or "")[:300], "model": REJUDGE_MODEL,
            }
        return out


def _rejudge(cands: list[dict], cost_cap: float) -> float:
    """Judge `cands` in place: sets c['rejudge'] = verdict dict. Returns spend."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    runner = _Runner(cost_cap)
    batches = [cands[i:i + PAIRS_PER_REQUEST]
               for i in range(0, len(cands), PAIRS_PER_REQUEST)]
    by_id = {c["pair_id"]: c for c in cands}
    print(f"re-judging {len(cands):,} pairs on {REJUDGE_MODEL} "
          f"({len(batches)} batches, cap ${cost_cap:.2f})", flush=True)
    with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
        futs = {pool.submit(runner.judge, b): b for b in batches}
        done = 0
        for fut in as_completed(futs):
            done += 1
            try:
                verdicts = fut.result()
            except Exception as e:  # noqa: BLE001 — keep going
                print(f"  !! batch error: {type(e).__name__}: {e}")
                continue
            for pid_, v in verdicts.items():
                if pid_ in by_id:
                    by_id[pid_]["rejudge"] = v
            if done % 5 == 0:
                print(f"  ... {done}/{len(batches)} batches, "
                      f"${runner.spent:.2f}", flush=True)
    print(f"re-judge done: {runner.requests} requests, ${runner.spent:.4f}")
    return runner.spent


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------

def _max_meetings(c: dict) -> int:
    return max(c["context"]["a"].get("meeting_count") or 0,
               c["context"]["b"].get("meeting_count") or 0)


def _route(c: dict) -> tuple[str, str]:
    """Return (target, reason). target in {auto, rejected, review, proposed}.

    Policy (importance-gated, trust-the-skeptic): merge/reject on confident
    evidence regardless of whether the pair touches the network; elevate to a
    human ONLY when a pair is both genuinely uncertain AND important; otherwise
    park silently. 'review' and 'proposed' both stay status='proposed' in the
    DB — the only difference is whether the pair is surfaced to a human.
    """
    a, b = c["context"]["a"], c["context"]["b"]
    j = c.get("judge") or {}
    rj = c.get("rejudge") or {}
    corrob = _corroborated(a, b)
    jy = j.get("same_human") == "yes"
    jc = j.get("confidence") or 0
    rv = rj.get("same_human")
    rc = rj.get("confidence") or 0

    # --- confident duplicate -> merge (reversible; network-touching or not) ---
    if corrob and jy and jc >= MIN_AUTO_CONF:
        return "auto", "corroborated (name+domain/email) + judge yes"
    if rv == "yes" and rc >= MERGE_YES_CONF:
        return "auto", f"skeptic yes {rc:.2f}"
    if rv == "yes" and corrob and rc >= MERGE_YES_CORROB_CONF:
        return "auto", f"skeptic yes {rc:.2f} + corroborated"

    # --- confident different people -> reject ---
    if rv == "no" and rc >= REJECT_NO_CONF:
        return "rejected", f"skeptic no {rc:.2f}: {rj.get('reason', '')[:80]}"

    # --- uncertain: elevate ONLY if important, else park silently ---
    if _max_meetings(c) >= IMPORTANT_MEETINGS:
        return "review", f"important ({_max_meetings(c)} mtgs) + uncertain " \
                         f"(skeptic {rv or 'n/a'} {rc:.2f})"
    return "proposed", "low-signal, parked (not elevated)"


# ---------------------------------------------------------------------------
# Load proposed rows + context
# ---------------------------------------------------------------------------

def _load(cur) -> list[dict]:
    cur.execute("SET TRANSACTION READ ONLY")
    cur.execute("""
        SELECT id, person_a, person_b, tier, signals,
               judge_verdict, judge_confidence, judge_reason, judge_model
        FROM crm.merge_candidates WHERE status = 'proposed'
        ORDER BY id
    """)
    rows = cur.fetchall()
    persons = pull_persons(cur)
    contacts = pull_contacts(cur)
    stats = pull_meeting_stats(cur)
    cands = []
    for rid, a, b, tier, signals, jv, jc, jr, jm in rows:
        if a not in persons or b not in persons:
            continue  # a side was merged away since the pair was proposed
        cands.append({
            "row_id": rid, "pair_id": f"{a}-{b}", "tier": tier,
            "signals": signals or {},
            "judge": {"same_human": jv, "confidence": jc, "reason": jr,
                      "model": jm} if jv else None,
            "context": {"a": _person_context(a, persons, contacts, stats),
                        "b": _person_context(b, persons, contacts, stats)},
        })
    return cands


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def _fmt_pair(c: dict) -> str:
    a, b = c["context"]["a"], c["context"]["b"]
    sigs = ", ".join(c["signals"].keys())
    return (f"{a['name']!r} ({a.get('company_domain') or '-'}) ⇄ "
            f"{b['name']!r} ({b.get('company_domain') or '-'})  [{sigs}]")


def _write_report(cands: list[dict], spend: float, rejudged: int) -> None:
    buckets: dict[str, list[dict]] = defaultdict(list)
    for c in cands:
        buckets[c["route"][0]].append(c)
    merge = buckets["auto"]
    rejected = buckets["rejected"]
    elevate = buckets["review"]
    parked = buckets["proposed"]

    L = [
        "# Dedupe re-route (importance-gated)",
        f"\ngenerated: {datetime.now(timezone.utc).isoformat()}",
        f"re-judge model: {REJUDGE_MODEL}  ·  pairs re-judged: {rejudged:,}  "
        f"·  spend: ${spend:.2f}",
        "\n## Outcome\n",
        "| route | pairs | then |", "|---|---|---|",
        f"| **merge** | {len(merge):,} | `dedupe apply --execute` (reversible) |",
        f"| **reject** | {len(rejected):,} | marked rejected, dropped from queue |",
        f"| **elevate to you** | {len(elevate):,} | important + uncertain — the only "
        "pairs that reach you |",
        f"| **parked** | {len(parked):,} | low-signal, left proposed, never surfaced |",
        f"\nOf {len(cands):,} open pairs, **{len(elevate)}** reach you; the rest are "
        "auto-handled or parked.",
    ]

    L.append(f"\n## Elevated — important + uncertain ({len(elevate)})\n")
    if not elevate:
        L.append("_None — nothing important was uncertain._")
    for c in sorted(elevate, key=lambda c: -_max_meetings(c)):
        L.append(f"- #{c['row_id']} ({_max_meetings(c)} mtgs) {_fmt_pair(c)} "
                 f"— {c['route'][1]}")

    L.append(f"\n## Merges ({len(merge)}) — sample of 40\n")
    for c in sorted(merge, key=lambda c: -_max_meetings(c))[:40]:
        L.append(f"- #{c['row_id']} ({_max_meetings(c)}m) {_fmt_pair(c)} — {c['route'][1]}")

    L.append(f"\n## Rejects ({len(rejected)}) — sample of 30\n")
    for c in sorted(rejected,
                    key=lambda c: -(c.get("rejudge") or {}).get("confidence", 0))[:30]:
        L.append(f"- #{c['row_id']} {_fmt_pair(c)} — {c['route'][1]}")

    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text("\n".join(L) + "\n")
    print(f"\nwrote {REPORT}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def _apply_statuses(cands: list[dict]) -> None:
    """Write the routed status back to crm.merge_candidates (the gated write).
    Only rows still 'proposed' are touched, so re-running is safe/idempotent."""
    changed = defaultdict(int)
    with connect() as conn, conn.cursor() as cur:
        for c in cands:
            target = c["route"][0]
            rj = c.get("rejudge")
            if target in ("proposed", "review"):
                # Stays proposed (parked, or surfaced for review). If it was
                # freshly re-judged, persist the skeptic verdict + model so the
                # recurring job never pays to re-judge this pair again.
                if rj:
                    cur.execute("""
                        UPDATE crm.merge_candidates
                        SET judge_verdict=%s, judge_confidence=%s,
                            judge_reason=%s, judge_model=%s
                        WHERE id=%s AND status='proposed'
                    """, (rj["same_human"], rj["confidence"], rj["reason"],
                          rj["model"], c["row_id"]))
                    changed["parked+verdict"] += cur.rowcount
                continue
            if rj and target in ("rejected", "auto") and not _corroborated(
                    c["context"]["a"], c["context"]["b"]):
                # persist the sharper second-pass verdict alongside the status
                cur.execute("""
                    UPDATE crm.merge_candidates
                    SET status=%s, judge_verdict=%s, judge_confidence=%s,
                        judge_reason=%s, judge_model=%s, decided_at=now()
                    WHERE id=%s AND status='proposed'
                """, (target, rj["same_human"], rj["confidence"],
                      rj["reason"], rj["model"], c["row_id"]))
            else:
                cur.execute("""
                    UPDATE crm.merge_candidates SET status=%s, decided_at=now()
                    WHERE id=%s AND status='proposed'
                """, (target, c["row_id"]))
            changed[target] += cur.rowcount
        conn.commit()
    print(f"[execute] wrote status: {dict(changed)}")
    print("next: `python -m crm.dedupe apply --execute` (merge the auto rows)")


def reroute(execute: bool, do_rejudge: bool, cost_cap: float,
            from_artifact: bool = False) -> None:
    if from_artifact:
        # Recompute routes from the stored judge/skeptic verdicts under the
        # CURRENT policy — no DB reload of context, no re-judge (free). Focus on
        # rows still open (status='proposed'); already merged/rejected rows are
        # left untouched by _apply_statuses' WHERE clause regardless.
        data = json.loads(ARTIFACT.read_text())
        with connect() as conn, conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SELECT id FROM crm.merge_candidates WHERE status='proposed'")
            open_ids = {r[0] for r in cur.fetchall()}
        cands = [c for c in data["candidates"] if c["row_id"] in open_ids]
        for c in cands:
            c["route"] = _route(c)
        _write_report(cands, data.get("rejudge_spend_usd", 0.0),
                      sum(1 for c in cands if c.get("rejudge")))
        counts = defaultdict(int)
        for c in cands:
            counts[c["route"][0]] += 1
        print(f"[from-artifact] {len(cands):,} still-open pairs recomputed: "
              f"merge={counts['auto']:,} reject={counts['rejected']:,} "
              f"elevate={counts['review']:,} parked={counts['proposed']:,}")
        if not execute:
            print("[dry-run] pass --execute to write status changes.")
            return
        _apply_statuses(cands)
        return

    with connect() as conn, conn.cursor() as cur:
        cands = _load(cur)
    print(f"loaded {len(cands):,} proposed pairs")

    # Which pairs need the second pass: everything that isn't already a
    # structural auto (corroborated + confident first-pass yes keeps its verdict).
    def is_structural_auto(c):
        a, b = c["context"]["a"], c["context"]["b"]
        j = c.get("judge") or {}
        return (_corroborated(a, b) and j.get("same_human") == "yes"
                and (j.get("confidence") or 0) >= MIN_AUTO_CONF)

    spend = 0.0
    rejudged = 0
    if do_rejudge:
        # Re-judge only pairs that need it: not a structural auto, and not
        # already judged by the skeptic on a prior run (keeps the recurring
        # weekly job's cost proportional to NEW pairs, not the standing backlog).
        todo = [c for c in cands if not is_structural_auto(c)
                and (c.get("judge") or {}).get("model") != REJUDGE_MODEL]
        # attach richer evidence for the skeptic
        with connect() as conn, conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            pids = sorted({int(c["pair_id"].split("-")[0]) for c in todo}
                          | {int(c["pair_id"].split("-")[1]) for c in todo})
            rich = _rich_fields(cur, pids)
        for c in todo:
            pa, pb = (int(x) for x in c["pair_id"].split("-"))
            c["context"]["a"] = _rich_context(c["context"]["a"], rich.get(pa, {}))
            c["context"]["b"] = _rich_context(c["context"]["b"], rich.get(pb, {}))
        spend = _rejudge(todo, cost_cap) or 0.0
        rejudged = sum(1 for c in todo if c.get("rejudge"))

    for c in cands:
        c["route"] = _route(c)

    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(json.dumps(
        {"generated_at": datetime.now(timezone.utc).isoformat(),
         "rejudge_spend_usd": round(spend, 4), "candidates": cands},
        indent=1, default=str))
    _write_report(cands, spend, rejudged)

    counts = defaultdict(int)
    for c in cands:
        counts[c["route"][0]] += 1
    print(f"\nrouting: auto={counts['auto']:,}  rejected={counts['rejected']:,}  "
          f"review(proposed)={counts['proposed']:,}")

    if not execute:
        print(f"\n[dry-run] nothing written. Read {REPORT}, then re-run with "
              "--execute to write status changes.")
        return
    _apply_statuses(cands)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--execute", action="store_true",
                   help="write status changes to crm.merge_candidates (default: dry-run)")
    p.add_argument("--no-rejudge", action="store_true",
                   help="skip the second-pass judge (structural routing only)")
    p.add_argument("--from-artifact", action="store_true",
                   help=f"replay routes from the last run's artifact ({ARTIFACT}; "
                        "no DB reload, no re-judge) — apply exactly the reviewed run")
    p.add_argument("--cost-cap", type=float, default=DEFAULT_COST_CAP)
    args = p.parse_args()
    reroute(args.execute, not args.no_rejudge, args.cost_cap, args.from_artifact)


if __name__ == "__main__":
    main()
