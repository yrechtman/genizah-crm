"""Telegram bot: long-polls getUpdates, runs the CRM agent, replies.

No inbound ports needed (long-polling), so the server's firewall can stay SSH-only.

  .env                TELEGRAM_BOT_TOKEN (from @BotFather)
  crm.config.json     users[].telegram_id: the allowlist AND the identity map

A sender who isn't a configured user gets their numeric Telegram user id back (so
the operator can add it to crm.config.json) and nothing else.

Multiplayer: the Telegram id -> user mapping IS the identity. Each person gets their
own chat, their own conversation history, and their own Owner stamp on what they
add; a user without a notion_user_id can chat but can't own rows, so it's flagged
at startup instead of silently writing owner-less entries. Direct messages only:
group chats are ignored (one shared chat would mix several people into one history),
except that a configured user can ask a group for its id with /id (the ops chat for
failure alerts, CRM_OPS_CHAT_ID, is usually a group).
"""

import http.client
import json
import logging
import os
import re
import sys
import time
import traceback
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config  # noqa: F401 — puts the repo root + scripts/ on sys.path, loads .env
from config import cfg
import agent
import convo
import busy
import plaintext
import error_queue  # scripts/

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("telegram")

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
API = f"https://api.telegram.org/bot{TOKEN}"

# Conversation history is persisted per chat by bot/convo.py — it survives
# restarts and deploys; /reset is the only thing that clears it.


def tg(method, **params):
    data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(f"{API}/{method}", data=data)
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            if e.code == 429:
                retry = json.loads(body).get("parameters", {}).get("retry_after", 3)
                time.sleep(retry + 1)
                continue
            if e.code >= 500 and attempt < 4:
                # Telegram's edge serves the odd transient 502/504. Only 429 used to be
                # retried, so a blip the OSError branch below would have absorbed on any
                # other failure mode instead became a fatal poll + an Error Reports row.
                time.sleep(2 ** attempt)
                continue
            raise RuntimeError(f"telegram {method} -> {e.code}: {body[:300]}") from None
        except (OSError, http.client.HTTPException):  # + a response cut off mid-body
            if attempt == 4:
                raise
            time.sleep(2 ** attempt)
    raise RuntimeError(f"telegram {method}: retries exhausted")


def send(chat_id, text):
    # No parse_mode: Telegram renders exactly these characters, so markdown the model
    # slipped in would ship as literal `**`, and asterisks glued to an email address
    # break the tap-to-copy that made someone ask for it. Strip at the wire.
    text = plaintext.strip_markdown(text) or "(empty reply)"
    for i in range(0, len(text), 4000):
        tg("sendMessage", chat_id=chat_id, text=text[i:i + 4000])


def handle(message):
    chat_id = message["chat"]["id"]
    chat_type = (message.get("chat") or {}).get("type", "private")
    user_id = (message.get("from") or {}).get("id")
    text = (message.get("text") or "").strip()
    if not text:
        return
    user = cfg().user_by_telegram(user_id) if user_id is not None else None
    if chat_type != "private":
        # One group chat would fold several people into one conversation; each of them
        # gets their own DM instead, so identity and history stay separate. Groups are
        # still useful as a one-way destination though (the ops chat is one), so `/id`
        # hands a configured user the chat id needed to wire that up. Anyone else in
        # the group gets nothing.
        log.info("ignoring %s chat %s (DMs only)", chat_type, chat_id)
        if user is None:
            return
        if text.split("@")[0] in ("/id", "/chatid"):
            send(chat_id, f"This chat's id is {chat_id}\n\nSet it as CRM_OPS_CHAT_ID in .env "
                          f"to send failure alerts here. I don't answer questions in groups: "
                          f"DM me for that.")
        elif text.startswith("/"):
            send(chat_id, "I work in direct messages only: message me privately and "
                          "I'll have your own CRM conversation there. (/id gives this "
                          "chat's id, for pointing ops alerts at it.)")
        return
    if user is None:
        log.warning("unauthorized message from user %s", user_id)
        send(chat_id, f"Not authorized. Your Telegram user id is {user_id}.")
        return
    if text == "/start":
        send(chat_id, f"CRM bot ready: you're {user.name or user.first}, and what you add is "
                      f"stamped to you. Try: \"add acme.com to my dealflow\", \"what's on my "
                      f"radar?\", \"log a note on Acme: met the CEO\".")
        return
    if text == "/reset":
        convo.clear(convo.telegram_key(chat_id))
        send(chat_id, "Conversation reset.")
        return
    # Who, and how big — never WHAT. A failure alert ships the last journal lines to the
    # ops chat, so anything logged here is readable by everyone in it: enough to answer
    # "whose request broke the bot?", nothing of what they asked.
    log.info("handling message from %s (chat %s, %d chars)", user.email, chat_id, len(text))
    tg("sendChatAction", chat_id=chat_id, action="typing")
    key = convo.telegram_key(chat_id)
    history = convo.load(key)
    try:
        reply = agent.respond(history, text, owner_email=user.email, source="Telegram",
                              reply_to={"kind": "telegram", "chat_id": chat_id, "key": key})
        convo.save(key, history, source="Telegram", label=user.email)
    except Exception as e:  # noqa: BLE001 — surfaced to the user, bot keeps running
        log.exception("agent error")
        reply = f"Error: {str(e)[:400]}"
        # Error Reports is a shared Notion database; the traceback is what fixes a bug,
        # the sender's message text isn't ours to file there. The `/reset`-able history on
        # the server still has it if a repro is genuinely needed.
        url = error_queue.file_error("telegram-bot", traceback.format_exc(),
                                     context=f"{user.email} in chat {chat_id} "
                                             f"({len(text)} chars)")
        if url:
            reply += f"\nFiled to the error queue: {url}"
    send(chat_id, reply)


def main():
    if not TOKEN:
        sys.exit("TELEGRAM_BOT_TOKEN not set")
    allowed = [u for u in cfg().users if u.telegram_id is not None]
    if not allowed:
        # Onboarding: keep polling with an empty allowlist. Everyone who messages is
        # unauthorized and gets their numeric id back (see the handler), which is how
        # the first user learns the value to put in crm.config.json.
        log.warning("no user in crm.config.json has a telegram_id yet: message the bot, "
                    "it replies with your id; set it as your telegram_id and restart")
    me = tg("getMe")["result"]
    log.info("polling as @%s; %d allowed user(s): %s", me.get("username"), len(allowed),
             ", ".join(u.email for u in allowed))
    # A user without a Notion user id can chat but can't own rows: loud here rather
    # than discovered later as a pile of owner-less entries.
    for u in allowed:
        if not u.notion_user_id:
            log.warning("%s has no notion_user_id in crm.config.json: their rows will have "
                        "no Owner", u.email)
    offset = 0
    # A timeout or a 5xx from Telegram is a blip the next poll rides out; it files a
    # report only once 3 polls in a row have failed. Anything else files at once.
    fails = 0
    while True:
        try:
            resp = tg("getUpdates", offset=offset, timeout=50)
            fails = 0
        except Exception as e:
            fails += 1
            log.exception("getUpdates failed (%d in a row); retrying in 5s", fails)
            transient = isinstance(e, OSError) or bool(re.search(r"-> 5\d\d", str(e)))
            if not transient or fails >= 3:
                error_queue.file_error("telegram-bot", traceback.format_exc(),
                                       context=f"getUpdates poll ({fails} failed in a row)")
            time.sleep(5)
            continue
        for update in resp.get("result", []):
            offset = update["update_id"] + 1
            if "message" in update:
                try:
                    with busy.busy("telegram"):  # a deploy's restart waits for this turn
                        handle(update["message"])
                except Exception:
                    log.exception("handler error")
                    error_queue.file_error("telegram-bot", traceback.format_exc(), context="message handler")


if __name__ == "__main__":
    main()
