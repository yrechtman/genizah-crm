"""Send mail via the Gmail API over HTTPS (port 443).

Why not SMTP: many cloud hosts (DigitalOcean among them) block outbound SMTP
(ports 25/465/587) at the network layer to fight spam. IMAP receive (993) and
HTTPS (443) work fine, so the bot reads over IMAP and replies over the Gmail
API — no SMTP egress needed, replies still come from the real mailbox.

The mailbox is crm.config.json `bot_email`. Auth is an OAuth2 refresh token for it
(scope gmail.send only). Mint it once with bot/google_oauth_setup.py; the three
values live in .env:
  GMAIL_CLIENT_ID / GMAIL_CLIENT_SECRET   the Google OAuth *Desktop* client
  GMAIL_REFRESH_TOKEN                      offline token for the mailbox
plus CRM_EMAIL_PASSWORD (the mailbox's IMAP app password), used here only to read
back the Message-ID Gmail assigned to a send.

Threading: Gmail REPLACES the Message-ID of anything sent through the API, so a
Message-ID we set never reaches the reader and can't name a conversation. A send
made `kind=` is recorded instead (convo.record_sent): the API's `id` and `threadId`,
plus the Message-ID Gmail actually assigned, read back over IMAP (`assigned_message_id`;
the send-only token can't call messages.get). A reply's In-Reply-To/References then
point at an id the bot knows.

Stdlib only (urllib, imaplib) — no google-api-python-client dependency on the server.
"""

import base64
import imaplib
import json
import logging
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

import config  # noqa: F401 — puts the repo root on sys.path, loads .env
from config import cfg

log = logging.getLogger("gmail_send")

TOKEN_URL = "https://oauth2.googleapis.com/token"
SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
TIMEOUT = 30
ATTEMPTS = 4  # backoff 1s, 2s, 4s


class GmailSendError(RuntimeError):
    """Raised when token refresh or message send fails; message is safe to log."""


def _post(url, data, headers=None, is_json=False, *, idempotent=False):
    """POST with a retry budget that respects whether the call can be repeated.

    Gmail has no idempotency key, so retrying a send that Gmail already accepted
    puts two copies in the recipient's inbox. What makes a retry safe is knowing
    the request never completed, and urllib says exactly that: `do_open` wraps
    only connect-and-write failures in URLError, so a URLError means Gmail never
    saw a whole request. A timeout escaping raw comes from getresponse()/read()
    — the body went out and the message may already be on its way — so only an
    idempotent caller (the token refresh) retries through one.
    """
    body = json.dumps(data).encode() if is_json else urllib.parse.urlencode(data).encode()
    hdrs = {"Content-Type": "application/json" if is_json else "application/x-www-form-urlencoded"}
    hdrs.update(headers or {})
    req = urllib.request.Request(url, data=body, headers=hdrs, method="POST")
    what = url.rsplit("/", 1)[-1]
    for attempt in range(ATTEMPTS):
        last = attempt == ATTEMPTS - 1
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:  # surface Google's error body, not just the code
            detail = e.read().decode(errors="replace")[:500]
            if e.code >= 500 and not last:  # Google documents 5xx on this endpoint as retryable
                time.sleep(2 ** attempt)
                continue
            raise GmailSendError(f"{what} -> HTTP {e.code}: {detail}") from None
        except (TimeoutError, socket.timeout) as e:  # not a URLError subclass; getresponse/read timeouts escape URLError
            if idempotent and not last:
                time.sleep(2 ** attempt)
                continue
            raise GmailSendError(f"{what} -> timed out: {e}") from None
        except urllib.error.URLError as e:
            if not last:
                time.sleep(2 ** attempt)
                continue
            raise GmailSendError(f"{what} -> {e.reason}") from None


def access_token():
    cid = os.environ.get("GMAIL_CLIENT_ID", "")
    secret = os.environ.get("GMAIL_CLIENT_SECRET", "")
    refresh = os.environ.get("GMAIL_REFRESH_TOKEN", "")
    if not (cid and secret and refresh):
        raise GmailSendError("GMAIL_CLIENT_ID / GMAIL_CLIENT_SECRET / GMAIL_REFRESH_TOKEN not set")
    out = _post(TOKEN_URL, {
        "client_id": cid,
        "client_secret": secret,
        "refresh_token": refresh,
        "grant_type": "refresh_token",
    }, idempotent=True)  # minting a token twice costs nothing; losing the reply does
    tok = out.get("access_token")
    if not tok:
        raise GmailSendError(f"token refresh returned no access_token: {out}")
    return tok


# What the bot is called wherever it signs or sends: never "Claude". To the people on
# a thread it is the user's assistant, whoever asked ("Alex's Assistant", say).
BOT_NAME = os.environ.get("CRM_BOT_NAME", "CRM Assistant")


def from_header():
    """From header for anything the bot sends: its name on the CRM mailbox."""
    from email.utils import formataddr
    return formataddr((BOT_NAME, cfg().bot_email))


# Stamped on everything the bot sends. Gmail keeps custom headers (it is only the
# Message-ID it replaces), so this survives a relay that rewrites From: email_bot
# refuses a turn on inbound mail carrying it, as it does for its own address and
# for any Message-ID recorded at send.
MARKER_HEADER = "X-CRM-Bot"


def send_message(msg, kind=None, key="", ref=""):
    """Send a prebuilt email.message.EmailMessage via the Gmail API -> the API's
    response ({id, threadId, labelIds}).

    The From is forced to the authenticated mailbox by Gmail regardless of the
    header, so this always sends from the account that owns the refresh token.
    `kind` (reply, reply_all, deliver, canary) records the send against
    conversation `key` (see the module docstring); `ref` is the canary's nonce.
    Recording is best-effort AFTER the mail is out and never raises: a caller that
    saw an exception would report or retry a send that already happened.
    """
    if MARKER_HEADER not in msg:
        msg[MARKER_HEADER] = "1"
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    resp = _post(
        SEND_URL,
        {"raw": raw},
        headers={"Authorization": f"Bearer {access_token()}"},
        is_json=True,
    )
    if kind:
        gid, mid = (resp or {}).get("id", ""), ""
        try:
            mid = assigned_message_id(gid)
        except Exception:  # noqa: BLE001 — id + threadId still let the Gmail thread match
            log.exception("sent %s, but reading back its Message-ID failed", gid)
        try:
            import convo  # bot/ is on sys.path for every caller that passes a kind
            convo.record_sent(key, kind, gid, (resp or {}).get("threadId", ""), mid, ref=ref)
        except Exception:  # noqa: BLE001 — the mail is out; only threading is at stake
            log.exception("sent %s, but recording it for threading failed", gid)
    return resp


_MID = re.compile(rb"(?im)^message-id:\s*(<[^<>\s]+>)")


def assigned_message_id(gid, attempts=4):
    """The RFC Message-ID Gmail assigned to sent message `gid`, or "" if it never
    shows up (an IMAP error raises; send_message absorbs it).

    Read over IMAP from the Sent folder: the API's message id is the hex of Gmail's
    X-GM-MSGID. (messages.get would need a read scope this token doesn't have.) The
    message can take a moment to show up there, hence the short retry."""
    addr = cfg().bot_email
    password = os.environ.get("CRM_EMAIL_PASSWORD", "")
    if not (gid and addr and password):
        return ""
    imap = imaplib.IMAP4_SSL(os.environ.get("IMAP_HOST", "imap.gmail.com"), timeout=30)
    try:
        imap.login(addr, password)
        sent = '"[Gmail]/Sent Mail"'
        for line in imap.list()[1] or []:
            text = line.decode(errors="replace") if isinstance(line, bytes) else str(line)
            if "\\Sent" in text.split(")")[0]:
                sent = text.rsplit(' "/" ', 1)[-1].strip()
                break
        imap.select(sent, readonly=True)
        for attempt in range(attempts):
            _, data = imap.uid("SEARCH", None, "X-GM-MSGID", str(int(gid, 16)))
            uids = (data[0] or b"").split()
            if uids:
                _, fetched = imap.uid("FETCH", uids[-1], "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
                for part in fetched or []:
                    m = _MID.search(part[1]) if isinstance(part, tuple) else None
                    if m:
                        return m.group(1).decode(errors="replace")
            time.sleep(0.5 * 2 ** attempt)
        log.warning("sent message %s not found in %s; recorded without its Message-ID", gid, sent)
        return ""
    finally:
        try:
            imap.logout()
        except Exception:  # noqa: BLE001
            pass


def configured():
    return all(os.environ.get(k) for k in ("GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET", "GMAIL_REFRESH_TOKEN"))
