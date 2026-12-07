#!/usr/bin/env python3
"""Error-report queue: ops failures become rows in the Notion "Error Reports"
database instead of only Telegram pings — workable by any session with the CLI
below, no copy-pasting tracebacks out of chat. Stdlib only.

Writers:
  - systemd: ExecStopPost=-.../error_queue.py file --from-systemd %n --job <job>
    (no-op on clean stops; grabs the journal tail).
  - bots: error_queue.file_error(job, traceback, context=...) — never raises;
    returns the page URL so the bot's error reply can link the queue row.

Dedupe: a report's Signature is sha1(job + call site + error line) with
volatile bits (numbers, hex ids) stripped, so repeats bump Count + Last Seen on
the existing row instead of piling up. A row resolved **Fixed** is left alone —
recurrence files a NEW row (that's a regression); **Ignored** keeps absorbing
repeats silently (known-noisy). Per-signature stamp files rate-limit crash
loops (one filing per 5 min).

Fix loop (any checkout with NOTION_TOKEN, from the repo root):
  python3 scripts/error_queue.py list                  # open reports, one line each
  python3 scripts/error_queue.py show all              # every open report in full —
                                                       #   start "fix the errors" here
  python3 scripts/error_queue.py show <sig>            # one report: detail + log tail
  python3 scripts/error_queue.py resolve <sig> --note "root cause / commit"
  python3 scripts/error_queue.py resolve <sig> --status Ignored   # known-noisy

The database is `notion.errors_db` in crm.config.json (notionlib.ERRORS_DB, read
only when a report is filed or listed, so importing this module never needs
config); the schema is enforced by scripts/check_schema.py.
"""

import argparse
import hashlib
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# property name -> Notion type; API contract, verified by scripts/check_schema.py
REQUIRED_PROPS = {
    "Name": "title", "Status": "select", "Job": "select", "Source": "select",
    "Error": "rich_text", "Signature": "rich_text", "Count": "number",
    "First Seen": "date", "Last Seen": "date", "Host": "rich_text",
    "Unit": "rich_text",
}
OPEN_STATUSES = ("New", "Investigating")
MIN_INTERVAL = int(os.environ.get("CRM_ERRORS_MIN_INTERVAL", "300"))
_ERRORISH = re.compile(r"(traceback|error|exception|critical|fatal|failed|refused|timed?\s?out)", re.I)


def __getattr__(name):
    """`error_queue.ERRORS_DB` is notionlib's, resolved on use (one definition)."""
    if name == "ERRORS_DB":
        import notionlib as nl
        return nl.ERRORS_DB
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# ---- signatures ----

def _normalize(s):
    s = s.strip().lower()
    s = re.sub(r"0x[0-9a-f]+", "0x#", s)
    s = re.sub(r"[0-9a-f]{8,}", "#", s)   # uuids, hashes, message ids
    s = re.sub(r"\d+", "#", s)
    return re.sub(r"\s+", " ", s)


def _headline(text):
    lines = [l.strip() for l in (text or "").splitlines() if l.strip()]
    if not lines:
        return "unknown error"
    for l in reversed(lines):             # last error-looking line wins
        if _ERRORISH.search(l):
            return l
    return lines[-1]


def _call_site(text):
    site = ""
    for m in re.finditer(r'File "([^"]+)", line \d+, in (\S+)', text or ""):
        site = f"{m.group(1)}:{m.group(2)}"   # last frame = raising frame
    return site


def _signature(job, text):
    key = f"{job}\n{_normalize(_call_site(text))}\n{_normalize(_headline(text))}"
    return hashlib.sha1(key.encode()).hexdigest()[:12]


# ---- crash-loop rate limit (per-signature stamp files) ----

def _stamp_path(sig):
    d = os.environ.get("CRM_STATE_DIR", "/var/lib/crm")
    if not (os.path.isdir(d) and os.access(d, os.W_OK)):
        d = tempfile.gettempdir()
    return os.path.join(d, f"crm-error-{sig}.stamp")


def _recently_filed(sig):
    try:
        return time.time() - os.path.getmtime(_stamp_path(sig)) < MIN_INTERVAL
    except OSError:
        return False


def _stamp(sig):
    try:
        with open(_stamp_path(sig), "w") as f:
            f.write(str(int(time.time())))
    except OSError:
        pass


# ---- reading properties back ----

def _text_of(page, name):
    p = page["properties"].get(name) or {}
    return "".join(t.get("plain_text", "") for t in p.get(p.get("type", ""), []) or []
                   if isinstance(t, dict))


def _sel_of(page, name):
    return (((page["properties"].get(name) or {}).get("select")) or {}).get("name") or ""


def _chunks(s, size=1990):
    return [{"text": {"content": s[i:i + size]}} for i in range(0, len(s), size)] or \
           [{"text": {"content": "(empty)"}}]


# ---- core ----

_SECRETISH = re.compile(r"[0-9A-Fa-f]{32,}")


def _redact(text):
    """Long hex runs (a connector token in a logged URL, an API key, a hash) never
    reach the queue: it's a Notion database, outside the box."""
    return _SECRETISH.sub("[redacted]", text) if text else text


def file_report(job, error_text, context=None, source="manual", unit=None, host=None):
    """Upsert one report; returns the page URL, or None when rate-limited."""
    error_text, context = _redact(error_text), _redact(context)
    sig = _signature(job, error_text)
    if _recently_filed(sig):
        return None
    import notionlib as nl
    headline = _headline(error_text)
    host = host or os.uname().nodename
    now = datetime.now(nl.TZ).isoformat()
    found = nl.api("POST", f"/databases/{nl.ERRORS_DB}/query", {
        "filter": {"property": "Signature", "rich_text": {"equals": sig}},
        "sorts": [{"timestamp": "created_time", "direction": "descending"}],
        "page_size": 1})["results"]
    page = found[0] if found else None
    if page and _sel_of(page, "Status") != "Fixed":   # Fixed + recurred = regression -> new row
        count = ((page["properties"].get("Count") or {}).get("number") or 0) + 1
        nl.api("PATCH", f"/pages/{page['id']}", {"properties": {
            "Count": nl.num(count), "Last Seen": nl.date_time(now),
            "Error": nl.rich(headline)}})
        _stamp(sig)
        return page.get("url")
    children = []
    if context:
        children.append({"object": "block", "type": "paragraph", "paragraph": {
            "rich_text": _chunks(f"Context: {context[:1500]}")}})
    children.append({"object": "block", "type": "code", "code": {
        "language": "plain text", "rich_text": _chunks(error_text[-5900:])}})
    if unit:
        children.append({"object": "block", "type": "paragraph", "paragraph": {
            "rich_text": _chunks(f"More, on {host}: journalctl -u {unit} -n 200")}})
    page = nl.api("POST", "/pages", {
        "parent": {"database_id": nl.ERRORS_DB},
        "properties": {
            "Name": nl.title(f"{job}: {headline}"[:150]),
            "Status": nl.sel("New"), "Job": nl.sel(job), "Source": nl.sel(source),
            "Error": nl.rich(headline), "Signature": nl.rich(sig),
            "Count": nl.num(1), "First Seen": nl.date_time(now),
            "Last Seen": nl.date_time(now),
            "Host": nl.rich(host), "Unit": nl.rich(unit or "")},
        "children": children})
    _stamp(sig)
    return page.get("url")


def file_error(job, error_text, context=None, source="bot"):
    """Bot-safe wrapper: filing must never take the caller down. -> URL or None."""
    try:
        return file_report(job, error_text, context=context, source=source)
    except (Exception, SystemExit):   # SystemExit: no token, or no config / errors_db
        import logging
        logging.getLogger("error_queue").exception("failed to file error report")
        return None


def _find(sig):
    import notionlib as nl
    found = nl.api("POST", f"/databases/{nl.ERRORS_DB}/query", {
        "filter": {"property": "Signature", "rich_text": {"equals": sig}},
        "sorts": [{"timestamp": "created_time", "direction": "descending"}],
        "page_size": 1})["results"]
    if not found:
        sys.exit(f"no report with signature {sig!r} (see: error_queue.py list)")
    return found[0]


def _open_reports(include_closed=False):
    import notionlib as nl
    payload = {"sorts": [{"property": "Last Seen", "direction": "descending"}],
               "page_size": 100}
    if not include_closed:
        payload["filter"] = {"or": [
            {"property": "Status", "select": {"equals": s}} for s in OPEN_STATUSES]}
    return nl.api("POST", f"/databases/{nl.ERRORS_DB}/query", payload)["results"]


# ---- CLI ----

def cmd_file(args):
    if args.from_systemd:
        if os.environ.get("SERVICE_RESULT", "") == "success":
            return                        # clean stop/restart — nothing to file
        unit = args.from_systemd
        try:
            tail = subprocess.run(
                ["journalctl", "-u", unit, "-n", "25", "--no-pager", "-o", "short-iso"],
                capture_output=True, text=True, timeout=20).stdout.strip()
        except Exception as e:            # noqa: BLE001 — journal is best-effort
            tail = f"(journalctl unavailable: {e})"
        head = (f"{unit} stopped: {os.environ.get('SERVICE_RESULT', '?')} "
                f"(exit {os.environ.get('EXIT_CODE', '?')}/{os.environ.get('EXIT_STATUS', '?')})")
        url = file_report(args.job, f"{head}\n{tail}", source="systemd", unit=unit)
    else:
        text = sys.stdin.read() if args.error == "-" else args.error
        if not text:
            sys.exit("need --error TEXT (or '-' for stdin), or --from-systemd UNIT")
        url = file_report(args.job, text, context=args.context, source=args.source)
    print(url or "skipped (same signature filed <5 min ago)")


def cmd_list(args):
    rows = _open_reports(include_closed=args.all)
    if not rows:
        print("queue empty" + ("" if args.all else " (no open reports)"))
        return
    for p in rows:
        last = (((p["properties"].get("Last Seen") or {}).get("date")) or {}).get("start", "")[:16]
        count = int((p["properties"].get("Count") or {}).get("number") or 1)
        print(f"{_text_of(p, 'Signature')}  {_sel_of(p, 'Status'):<13} x{count:<4} "
              f"{last:<16} {_sel_of(p, 'Job'):<13} {_text_of(p, 'Error')[:70]}")


def _print_report(p):
    import notionlib as nl
    print(f"{'Signature':<11} {_text_of(p, 'Signature')}")
    for name in ("Status", "Job", "Source"):
        print(f"{name:<11} {_sel_of(p, name)}")
    for name in ("Error", "Host", "Unit"):
        print(f"{name:<11} {_text_of(p, name)}")
    for name in ("First Seen", "Last Seen"):
        print(f"{name:<11} {(((p['properties'].get(name) or {}).get('date')) or {}).get('start', '')}")
    print(f"{'Count':<11} {int((p['properties'].get('Count') or {}).get('number') or 1)}")
    print(f"{'Page':<11} {p.get('url')}\n")
    for b in nl.api("GET", f"/blocks/{p['id']}/children?page_size=100")["results"]:
        text = "".join(t.get("plain_text", "") for t in (b.get(b["type"]) or {}).get("rich_text", []))
        if text:
            print(text if b["type"] != "code" else "  | " + text.replace("\n", "\n  | "))


def cmd_show(args):
    if args.signature == "all":                # the "fix all the errors" entry point
        rows = _open_reports()
        if not rows:
            print("queue empty (no open reports)")
        for i, p in enumerate(rows):
            if i:
                print("\n" + "=" * 72 + "\n")
            _print_report(p)
        return
    _print_report(_find(args.signature))


def cmd_resolve(args):
    import notionlib as nl
    p = _find(args.signature)
    nl.api("PATCH", f"/pages/{p['id']}", {"properties": {"Status": nl.sel(args.status)}})
    if args.note:
        nl.api("PATCH", f"/blocks/{p['id']}/children", {"children": [
            {"object": "block", "type": "paragraph", "paragraph": {"rich_text": _chunks(
                f"{datetime.now(nl.TZ).date().isoformat()} — {args.status}: {args.note}")}}]})
    print(f"{args.signature} -> {args.status}  {p.get('url')}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("file", help="file (or bump) an error report")
    f.add_argument("--job", required=True,
                   help="the failing job, a free select (e.g. telegram-bot, granola-sync)")
    f.add_argument("--from-systemd", metavar="UNIT", help="%%n from an ExecStopPost hook")
    f.add_argument("--error", help="error text, '-' reads stdin")
    f.add_argument("--context", help="what was being attempted")
    f.add_argument("--source", default="manual", help="systemd | bot | manual | cron")
    f.set_defaults(fn=cmd_file)
    l = sub.add_parser("list", help="open reports, most recent first")
    l.add_argument("--all", action="store_true", help="include Fixed/Ignored")
    l.set_defaults(fn=cmd_list)
    s = sub.add_parser("show", help="a report in full, incl. log tail ('all' = every open one)")
    s.add_argument("signature", help="12-hex signature from `list`, or 'all'")
    s.set_defaults(fn=cmd_show)
    r = sub.add_parser("resolve", help="set Status (+ optional dated note)")
    r.add_argument("signature")
    r.add_argument("--status", default="Fixed",
                   choices=["Fixed", "Ignored", "Investigating", "New"])
    r.add_argument("--note", help="root cause / fixing commit")
    r.set_defaults(fn=cmd_resolve)
    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
