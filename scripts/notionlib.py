"""Shared helpers for the Notion scripts and the bot. Stdlib only.

The token comes from NOTION_TOKEN (the environment, or the repo's .env, which
`crm.config` loads on import). Database ids, users and the timezone come from
crm.config.json through `crm.config`. All requests are rate-limited (~2.7 rps)
with retry/backoff on 429/5xx.
"""

import http.client
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:  # a script run directly has only scripts/ on its path
    sys.path.insert(0, ROOT)

from crm.config import cfg, notion_id  # noqa: E402  (needs the repo root on the path)

NOTION_VERSION = "2022-06-28"
TZ = ZoneInfo(cfg().timezone)


def _dashed(notion_uuid):
    """A Notion id in the dashed form the API returns. Config may hold it bare (as
    copied out of a page URL), and every comparison against an API response needs
    the one form."""
    raw = (notion_uuid or "").strip()
    d = raw.replace("-", "").lower()
    return f"{d[0:8]}-{d[8:12]}-{d[12:16]}-{d[16:20]}-{d[20:32]}" if len(d) == 32 else raw


# Notion database ids: API contract, from the `notion` block of crm.config.json.
# Resolved on first use (module __getattr__), so importing this module for `api()`
# never requires every id to be set yet (setup writes them); touching an unset one
# stops with crm.config's message. The Dealflow list is optional: "" = feature off.
_DB_KEYS = {"ORGS_DB": "orgs_db",                # master: all organizations
            "PEOPLE_DB": "people_db",            # master: all people
            "INTERACTIONS_DB": "interactions_db",
            "ERRORS_DB": "errors_db"}            # ops queue: Error Reports (error_queue.py)


def __getattr__(name):
    if name in _DB_KEYS:
        return _dashed(notion_id(_DB_KEYS[name]))
    if name == "DEALFLOW_DB":                    # list: Dealflow (entries -> orgs)
        return _dashed(cfg().notion.get("dealflow_db", ""))
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# The humans who use this CRM (crm.config.json `users`), keyed by email: the one
# identity every surface resolves to (a Telegram user id, an email From header, a
# Granola account). `notion_id` is what an `Owner` people-property gets stamped with
# (empty = this person can't own rows yet), `guides` names that person's directory
# of writing guides under bot/skills/ (empty = they have none of their own yet).
USERS = {
    u.email: {"name": u.name or u.first, "first": u.first, "guides": u.guides,
              "notion_id": _dashed(u.notion_user_id)}
    for u in cfg().users
}
OWNER_EMAIL_TO_NOTION_ID = {email: u["notion_id"] for email, u in USERS.items()
                            if u["notion_id"]}
NOTION_ID_TO_USER = {u["notion_id"]: u for u in USERS.values() if u["notion_id"]}


def user(email):
    """-> the USERS row for `email` (or one of that user's aliases), or a stand-in
    for an unknown sender (no notion_id, so nothing gets stamped to a person we
    can't name)."""
    known = cfg().user(email)
    if known is not None:
        return USERS[known.email]
    e = (email or "").strip().lower()
    local = (e.split("@")[0] or "someone").replace(".", " ").title()
    return {"name": local, "first": local.split()[0], "guides": "", "notion_id": ""}


_last_request = [0.0]
_RATE_LOCK = threading.Lock()


def _token():
    token = os.environ.get("NOTION_TOKEN", "").strip()   # crm.config loaded .env
    if not token:
        sys.exit("NOTION_TOKEN not found in environment or .env")
    return token


TOKEN = _token()

# Retry budgets, in attempts; each sleeps 1, 2, 4, 8, 16, then 30s a go. An HTTP error
# comes from a Notion that is answering, so 6 (~61s) is plenty. A connection reset is the
# network below that, and urllib pins the one resolved edge IP for the whole TLS handshake
# — `create_connection` falls through to Notion's other A record only on a *TCP* failure
# — so one sick edge can reset every attempt in lockstep for longer than a minute.
# 12 (~4 min) rides that out. Kept identical to the copy of `api()` in
# `crm/notion_sync.py`: the two are meant to behave the same.
_HTTP_RETRIES = 6
_NET_RETRIES = 12


class CreateUnconfirmed(RuntimeError):
    """A create or block-append was sent and the answer never came back cleanly (a
    read timeout, a reset after the request went out, a 5xx page from the edge), so
    Notion may or may not have written it. Re-sending blind is how duplicate pages
    get minted; this is raised instead so the caller, or the next run, checks first."""


def _repeatable(method, path):
    """Safe to send twice: reads, queries, and property PATCHes. Not creates
    (POST /pages, comments) and not PATCH .../children, Notion's block *append*."""
    return (method == "GET" or path.endswith("/query")
            or (method == "PATCH" and not path.endswith("/children")))


def _api_said_no(body):
    """An error object from Notion's own API: the call was rejected, nothing written."""
    try:
        return json.loads(body).get("object") == "error"
    except (ValueError, AttributeError):
        return False


def api(method, path, payload=None, attempt=0):
    # Check-sleep-stamp under one lock: the email bot runs turns in parallel threads,
    # and an unlocked check lets them all read the same stamp and fire together.
    with _RATE_LOCK:
        wait = 0.37 - (time.monotonic() - _last_request[0])
        if wait > 0:
            time.sleep(wait)
        _last_request[0] = time.monotonic()
    req = urllib.request.Request(
        "https://api.notion.com/v1" + path,
        data=json.dumps(payload).encode() if payload is not None else None,
        method=method,
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Notion-Version": NOTION_VERSION,
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        # A gateway error (502/504), or a 5xx that isn't Notion's own error object,
        # says nothing about whether a create went through before the answer was lost.
        if (e.code >= 500 and not _repeatable(method, path)
                and (e.code in (502, 504) or not _api_said_no(body))):
            raise CreateUnconfirmed(f"{method} {path} -> {e.code}, outcome unknown, "
                                    f"not re-sent: {body[:200]}") from None
        # 409 conflict_error = Notion could not complete the transaction and asks
        # for a retry; nothing was written, so every method may repeat it.
        if e.code in (409, 429) or e.code >= 500:
            if attempt >= _HTTP_RETRIES:
                raise RuntimeError(f"{method} {path} failed after retries: {e.code} {body[:300]}") from None
            time.sleep(float(e.headers.get("Retry-After") or min(2 ** attempt, 30)))
            return api(method, path, payload, attempt + 1)
        raise RuntimeError(f"{method} {path} -> {e.code}: {body[:500]}") from None
    except OSError as e:  # URLError, socket.timeout (pre-3.10 it isn't TimeoutError), conn resets
        # urllib wraps a failure to connect or send in URLError: the request never
        # fully went out, so any method may go again. A bare OSError (read timeout,
        # reset) comes after it was sent, and a create may already have landed.
        if not isinstance(e, urllib.error.URLError) and not _repeatable(method, path):
            raise CreateUnconfirmed(f"{method} {path} sent, no answer, outcome unknown, "
                                    f"not re-sent: {e!r}") from None
        if attempt >= _NET_RETRIES:
            # `from None` on every terminal raise: retrying recursively chains one
            # near-identical traceback per attempt, and an alert or queue row carries
            # only the tail — so the last line has to name the call that died.
            raise RuntimeError(f"{method} {path} failed after {attempt} retries: {e!r}") from None
        time.sleep(min(2 ** attempt, 30))
        return api(method, path, payload, attempt + 1)
    except (http.client.HTTPException, ValueError) as e:
        # The response died mid-body (IncompleteRead), or was not JSON at all
        # (ValueError: an edge error page served with a 200). Not an OSError, so the
        # clause above never sees it. Repeat only what is safe to repeat: the server
        # has already acted, so re-sending a create (POST /pages, a comment, appended
        # blocks) would write it twice. Those fail loudly, naming the call.
        if not _repeatable(method, path):
            raise CreateUnconfirmed(f"{method} {path} response unreadable, outcome unknown, "
                                    f"not re-sent: {e!r}") from None
        if attempt >= _NET_RETRIES:
            raise RuntimeError(f"{method} {path} response unreadable after {attempt} retries: {e!r}") from None
        time.sleep(min(2 ** attempt, 30))
        return api(method, path, payload, attempt + 1)


# property readers

def read_prop(prop):
    """Python value of a raw Notion property object, any type (None when empty or
    unsupported). Shared by the scripts; `bot/crm_tools.py` keeps its own copy of the
    same rules for the tool layer."""
    t = (prop or {}).get("type")
    if t in ("title", "rich_text"):
        return "".join(x.get("plain_text", "") for x in prop[t])
    if t in ("select", "status"):
        return (prop[t] or {}).get("name")
    if t == "multi_select":
        return [o["name"] for o in prop[t]]
    if t == "date":
        return (prop[t] or {}).get("start")
    if t == "relation":
        return [r["id"] for r in prop[t]]
    if t == "people":
        return [u.get("id") for u in prop[t] if u.get("id")]
    if t == "files":
        return [f.get("name") for f in prop[t]]
    if t == "formula":
        f = prop[t]
        return f.get(f.get("type"))
    if t == "rollup":
        r = prop[t]
        if r["type"] == "array":
            return [read_prop(item) for item in r["array"]]
        if r["type"] == "date":
            return (r["date"] or {}).get("start")
        return r.get(r["type"])
    if t == "unique_id":
        return f"{(prop[t].get('prefix') or '')}{prop[t].get('number')}"
    if t in ("url", "email", "phone_number", "number", "checkbox",
             "created_time", "last_edited_time"):
        return prop[t]
    return None


def prop(page, name):
    return read_prop(page.get("properties", {}).get(name))


def flat(value):
    """Flatten a rollup array into a scalar-ish value (first non-empty item)."""
    if isinstance(value, list):
        for item in value:
            item = flat(item)
            if item not in (None, "", []):
                return item
        return None
    return value


# property value builders

def rich(s, limit=1990):
    s = (s or "").strip()
    return {"rich_text": [{"text": {"content": s[:limit]}}]} if s else {"rich_text": []}


def title(s):
    return {"title": [{"text": {"content": (s or "Untitled")[:1990]}}]}


def url(s):
    s = (s or "").strip()
    return {"url": s or None}


def sel(name):
    return {"select": {"name": name} if name else None}


def multi(names):
    return {"multi_select": [{"name": n} for n in names or []]}


def num(v):
    return {"number": v if v is not None else None}


def date_only(iso):
    if not iso:
        return {"date": None}
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(TZ)
    return {"date": {"start": dt.date().isoformat()}}


def date_time(iso):
    if not iso:
        return {"date": None}
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(TZ)
    return {"date": {"start": dt.isoformat()}}


def query_all(db_id):
    """Yield every page in a database."""
    cursor = None
    while True:
        payload = {"page_size": 100}
        if cursor:
            payload["start_cursor"] = cursor
        resp = api("POST", f"/databases/{db_id}/query", payload)
        yield from resp["results"]
        if not resp.get("has_more"):
            return
        cursor = resp["next_cursor"]
