"""Durable conversation memory for both bots.

The agent asks questions — "which of these two records do you want to keep?" — and
the answer arrives in the NEXT message, so a turn has to remember the last one.
Telegram kept history in a dict that died with the process; email had none at all
(`respond([], ...)`), which made every question the bot asked over email
unanswerable. Both bots now go through here.

One conversation = one JSON file: `{key, source, label, updated, messages}`, where
`messages` are the plain message params the API sees (`agent` serializes SDK blocks
for exactly this reason). State lives OUTSIDE the repo checkout — `bot-history`
under the state directory (CRM_STATE_DIR, default `/var/lib/crm`) by default,
`BOT_STATE_DIR` overrides, temp dir as a last resort — because it holds message
text: same box and same trust boundary as the CRM data, never the git tree.

Keys:

- **Telegram** — `tg-<chat_id>`: one conversation per chat as before, but it now
  survives restarts, and `/reset` deletes it.
- **Email** — `resolve` names the conversation an inbound mail belongs to. Gmail
  replaces the Message-ID of everything the bot sends, so the bot can't name a
  conversation in its own headers; instead every send records what Gmail assigned
  (`record_sent`: API id, threadId, real Message-ID) in `sent-index.jsonl` next to the
  histories. A reply then resolves by (a) an In-Reply-To/References id the bot sent,
  (b) the Gmail thread (IMAP X-GM-THRID) of something it sent, else (c) `thread_key`:
  the chain's root (References root, else In-Reply-To, else its own Message-ID),
  hashed. (a)/(b) are what reach back from an off-thread reply (BCC, forward), where
  the chain doesn't reach the original.

Failure mode is amnesia, never an outage: a corrupt, oversized or stale file is
dropped and that conversation starts fresh.
"""

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from datetime import datetime, timezone

log = logging.getLogger("convo")

STATE_DIR = (os.environ.get("BOT_STATE_DIR")
             or os.path.join(os.environ.get("CRM_STATE_DIR") or "/var/lib/crm", "bot-history"))
KEEP_DAYS = int(os.environ.get("BOT_HISTORY_DAYS", "30"))
MAX_BYTES = int(os.environ.get("BOT_HISTORY_MAX_BYTES", "1000000"))

_DIR = []          # resolved state dir (cached)
_LAST_PRUNE = [0.0]
_MSGID = re.compile(r"<[^<>@\s]+@[^<>\s]+>")


def _dir():
    if _DIR:
        return _DIR[0]
    for path in (STATE_DIR, os.path.join(tempfile.gettempdir(), "crm-bot-history")):
        try:
            os.makedirs(path, exist_ok=True)
            probe = os.path.join(path, ".writable")
            with open(probe, "w") as f:
                f.write("")
            os.remove(probe)
        except OSError:
            continue
        if path != STATE_DIR:
            log.warning("%s unusable; conversations kept in %s (lost on reboot)", STATE_DIR, path)
        _DIR.append(path)
        return path
    raise RuntimeError("no writable conversation directory")


def _path(key):
    return os.path.join(_dir(), re.sub(r"[^A-Za-z0-9_-]", "_", str(key))[:64] + ".json")


# ---------- keys ----------

def telegram_key(chat_id):
    return f"tg-{chat_id}"


def thread_key(msg):
    """Conversation key from an inbound email's own chain — stable across a thread."""
    ids = _MSGID.findall(msg.get("In-Reply-To") or "")
    refs = _MSGID.findall(msg.get("References") or "")
    root = (refs[0] if refs else "") or (ids[0] if ids else "") or (msg.get("Message-ID") or "")
    if not root.strip():  # a client that sends no Message-ID at all: group by sender+subject
        root = f"{msg.get('From', '')}|{msg.get('Subject', '')}"
    return hashlib.sha1(root.strip().encode(errors="replace")).hexdigest()[:16]


def resolve(msg, gm_thread=""):
    """-> (key, via) for an inbound email. via "mid": it answers a mail the bot sent
    (In-Reply-To first, then References newest-first); "thread": it is a reply (a chain,
    or a Re: subject) that landed in a Gmail thread the bot sent into (`gm_thread` = hex
    X-GM-THRID, the API's threadId); either one means the sender is replying to the bot.
    A brand-new mail never matches by thread: Gmail can file it under an old thread on
    its subject alone. "chain": neither, `thread_key`."""
    by_mid, by_thread = _sent_maps()
    ids = _MSGID.findall(msg.get("In-Reply-To") or "")
    refs = _MSGID.findall(msg.get("References") or "")
    for mid in ids + refs[::-1]:
        key = (by_mid.get(mid) or {}).get("key")
        if key:
            return key, "mid"
    replying = ids or refs or re.match(r"\s*re\s*:", str(msg.get("Subject") or ""), re.I)
    if gm_thread and replying and by_thread.get(gm_thread):
        return by_thread[gm_thread], "thread"
    return thread_key(msg), "chain"


def sent_by_bot(msg):
    """Whether this mail's own Message-ID is one Gmail assigned to a bot send."""
    mid = " ".join(str(msg.get("Message-ID") or "").split())
    return bool(mid) and mid in _sent_maps()[0]


# ---------- what the bot sent: Gmail's ids, so replies find their conversation ----------
#
# One content-free JSON line per tracked send (gmail_send.send_message with a kind):
# {ts, kind, key, id, thread, mid[, ref]}. Appended by whichever process sent (the bot,
# deep work, reminders, a watchdog's canary) under flock; compacted by `prune`.
SENT_INDEX = "sent-index.jsonl"


def record_sent(key, kind, gid, thread, mid, ref=""):
    import fcntl
    entry = {"ts": round(time.time(), 1), "kind": kind, "key": key or "", "id": gid or "",
             "thread": thread or "", "mid": mid or ""}
    if ref:
        entry["ref"] = ref
    with open(os.path.join(_dir(), SENT_INDEX), "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.write(json.dumps(entry) + "\n")


def sent_records():
    """Every tracked send within KEEP_DAYS, oldest first."""
    cutoff, out = time.time() - KEEP_DAYS * 86400, []
    try:
        with open(os.path.join(_dir(), SENT_INDEX)) as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if isinstance(e, dict) and e.get("ts", 0) >= cutoff:
                    out.append(e)
    except OSError:
        pass
    return out


def _sent_maps():
    """({Message-ID: record}, {threadId: key}), the latest send winning."""
    by_mid, by_thread = {}, {}
    for e in sent_records():
        if e.get("mid"):
            by_mid[e["mid"]] = e
        if e.get("thread") and e.get("key"):
            by_thread[e["thread"]] = e["key"]
    return by_mid, by_thread


# A client's own prefix chain: "Re: Fwd: Re: ..." down to the subject underneath.
_SUBJECT_PREFIXES = re.compile(r"^(?:\s*(?:re|fwd?|fw)\s*:\s*)+", re.I)


def fresh_subject(subject):
    """Subject for a reply that starts its own thread instead of joining the one it
    answers. Strips the client's Re:/Fwd: chain and marks the note ours, because the
    bare subject underneath is the forwarded chain's own — and clients still group by
    subject where References don't match, which would drop the reply back into exactly
    the thread it was kept out of."""
    base = _SUBJECT_PREFIXES.sub("", subject or "").strip()
    return f"CRM: {base}" if base else "CRM: (no subject)"


# ---------- history shape ----------

def jsonable(value):
    """Message params as plain JSON. The SDK hands back pydantic content blocks, and a
    conversation that has to survive a restart can't hold objects. `exclude_none` keeps
    the payload API-clean; thinking-block signatures survive the round trip intact."""
    if hasattr(value, "model_dump"):
        return value.model_dump(exclude_none=True, mode="json")
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    return value


def repair(history):
    """Drop a trailing half-finished exchange before a history is reused. A turn that
    raised mid-loop leaves a tool_use with no tool_result, and an interrupted one can
    end on an unanswered user turn — either would make the next request invalid. Only
    the incomplete tail goes; every complete turn before it is kept."""
    while history:
        last = history[-1]
        if isinstance(last, dict) and last.get("role") == "assistant":
            content = last.get("content")
            types = {b.get("type") if isinstance(b, dict) else getattr(b, "type", None)
                     for b in content} if isinstance(content, list) else set()
            if "tool_use" not in types:
                return
        history.pop()
    return


# ---------- store ----------

def load(key):
    """-> message list for `key` ([] when there's nothing usable to resume)."""
    path = _path(key)
    try:
        stat = os.stat(path)
    except OSError:
        return []
    if stat.st_size > MAX_BYTES:
        return _drop(path, "oversized")
    if time.time() - stat.st_mtime > KEEP_DAYS * 86400:
        return _drop(path, "stale")
    try:
        with open(path) as f:
            messages = json.load(f).get("messages")
    except (OSError, ValueError, AttributeError):
        return _drop(path, "unreadable")
    return messages if isinstance(messages, list) else []


def save(key, messages, source="", label=""):
    """Persist a conversation. Call it only after a SUCCESSFUL turn: a failed turn
    leaves a half-finished exchange in the caller's list, and not saving means the
    next message resumes from the last good state instead."""
    payload = {"key": str(key), "source": source, "label": (label or "")[:200],
               "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "messages": _fit(list(messages))}
    path = _path(key)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"  # parallel email turns save at once
    try:
        with open(tmp, "w") as f:
            json.dump(payload, f)
        os.replace(tmp, path)          # atomic: a crash mid-write can't corrupt the file
    except (OSError, TypeError, ValueError):
        log.exception("could not persist conversation %s (continuing without memory)", key)
        try:
            os.remove(tmp)
        except OSError:
            pass
    _maybe_prune()


def clear(key):
    try:
        os.remove(_path(key))
    except OSError:
        pass


def _drop(path, why):
    log.warning("dropping %s conversation %s — starting fresh", why, path)
    try:
        os.remove(path)
    except OSError:
        pass
    return []


def _fit(messages):
    """Trim from the front until the file fits, keeping the head on a real user turn
    so tool_use/tool_result pairs are never split (same rule as agent._trim)."""
    while messages and len(json.dumps(messages, default=str)) > MAX_BYTES:
        del messages[0]
        while messages and not (isinstance(messages[0], dict)
                                and messages[0].get("role") == "user"
                                and isinstance(messages[0].get("content"), str)):
            del messages[0]
    return messages


def _maybe_prune(interval=3600):
    if time.time() - _LAST_PRUNE[0] < interval:
        return
    _LAST_PRUNE[0] = time.time()
    prune()


def prune():
    """Delete conversations nobody can resume any more (and stray temp files)."""
    cutoff = time.time() - KEEP_DAYS * 86400
    dropped = 0
    try:
        names = os.listdir(_dir())
    except OSError:
        return 0
    for name in names:
        path = os.path.join(_dir(), name)
        try:
            # a .tmp younger than an hour may be another thread's save in flight
            mtime = os.path.getmtime(path)
            if mtime < cutoff or (name.endswith(".tmp") and mtime < time.time() - 3600):
                os.remove(path)
                dropped += 1
        except OSError:
            continue
    if dropped:
        log.info("pruned %d expired conversation file(s)", dropped)
    _compact_sent(cutoff)
    return dropped


def _compact_sent(cutoff):
    """Drop index lines older than the histories they could resume (in place, under
    the same flock the appenders take, so a send landing mid-compaction isn't lost)."""
    import fcntl
    try:
        with open(os.path.join(_dir(), SENT_INDEX), "r+") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            lines = f.readlines()
            keep = []
            for line in lines:
                try:
                    if json.loads(line).get("ts", 0) >= cutoff:
                        keep.append(line)
                except (ValueError, AttributeError):
                    continue
            if len(keep) < len(lines):
                f.seek(0)
                f.writelines(keep)
                f.truncate()
    except OSError:
        pass
