"""Off-turn delivery: getting a message to a person when they didn't just ask.

Two things in the bots speak unprompted — the detached deep-work runner
(bot/deep_worker.py) and the reminder tick (bot/reminders.py) — and both owe the
same two guarantees. The message goes back down the channel the request came
from: a Telegram DM, or the requester's own mail thread, never a third party's. And
it is appended to that conversation's history, so the reply it provokes ("move
it to Thursday", "undo the third one") arrives with its context instead of as a
non-sequitur.

A `reply_to` dict is that return address. It is built by whichever bot took the
original turn (telegram_bot.handle / email_bot._process), handed to the agent,
and carried along by whatever gets dispatched:

    telegram: {"kind": "telegram", "chat_id": ..., "key": ...}
    email:    {"kind": "email", "sender": ..., "subject": ..., "message_id": ...,
               "references": ..., "thread": bool, "fresh_thread": bool, "key": ...}

Any other kind (or None) prints to the log — the REPL has nobody to deliver to,
and that is a fact for the caller to relay at dispatch time, not a failure here.
"""

from email.message import EmailMessage

import convo
import plaintext


def send_telegram(chat_id, text):
    import telegram_bot  # here, not at import: pulls in the token/env, never the poll loop
    telegram_bot.send(chat_id, text)


def send_email(reply_to, text):
    """Same guarantees as email_bot._reply, off-turn: only ever TO the requester,
    threaded only when the original conversation was (BCC'd-outbound stays off the
    other recipients' thread, a forward gets its own thread and subject), the send
    recorded under the conversation's key so a reply resumes the history
    (convo.resolve)."""
    import gmail_send
    out = EmailMessage()
    out["From"] = gmail_send.from_header()
    out["To"] = reply_to["sender"]
    subject = reply_to.get("subject", "") or "CRM"
    if reply_to.get("fresh_thread"):   # answering a forward: our own thread, not theirs
        out["Subject"] = convo.fresh_subject(subject)
    else:
        out["Subject"] = subject if subject.lower().startswith("re:") else f"Re: {subject}"
    if reply_to.get("thread") and reply_to.get("message_id"):
        out["In-Reply-To"] = reply_to["message_id"]
        out["References"] = f"{reply_to.get('references', '')} {reply_to['message_id']}".strip()
    plaintext.set_mail_body(out, text)   # same body as email_bot replies
    gmail_send.send_message(out, kind="deliver", key=reply_to.get("key", ""))


def deliver(reply_to, text):
    """Send `text` down `reply_to`'s channel. Raises on a delivery failure — the
    caller decides whether that means "retry next tick" or "give up loudly"."""
    kind = (reply_to or {}).get("kind", "log")
    if kind == "telegram":
        send_telegram(reply_to["chat_id"], text)
    elif kind == "email":
        send_email(reply_to, text)
    else:
        print(f"--- undelivered (no reply path) ---\n{text}")


def remember(reply_to, source, text, label=""):
    """Append what was just delivered to the conversation it belongs to, as an
    assistant turn. Best-effort: a concurrent live turn can win the file write —
    the message was still delivered, and the cost is only lost context."""
    key = (reply_to or {}).get("key")
    if not key:
        return
    messages = convo.load(key)
    messages.append({"role": "assistant", "content": [{"type": "text", "text": text}]})
    convo.save(key, messages, source=source, label=label)
