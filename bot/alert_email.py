"""Email copy of a failure alert, sent from the bot mailbox.

deploy/crm-alert (the choke point every unit's failure path funnels through) calls
this so the same failure also lands in an inbox: an email pastes cleanly into a
coding session, which a phone chat makes awkward. The caller side is guarded and
best-effort: missing creds or a failed send never block the Telegram alert or the
unit itself.

Usage:  python3 bot/alert_email.py "<subject>" ["<body>"]    (no body arg: stdin)

To is crm.config.json `alert_email` (default: the first user). From is always the
bot mailbox: Gmail forces it to the account that owns the refresh token (see
bot/gmail_send.py).
"""

import os
import sys
from email.message import EmailMessage

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config  # noqa: F401,E402 — puts the repo root on sys.path, loads .env
from config import cfg  # noqa: E402
import gmail_send  # noqa: E402


def main() -> int:
    if len(sys.argv) not in (2, 3):
        print("usage: python3 bot/alert_email.py '<subject>' ['<body>']  (no body: stdin)",
              file=sys.stderr)
        return 2
    if not gmail_send.configured():
        # Valid no-op on a host without the mailbox creds — not an error.
        print("alert_email: GMAIL_* not configured; skipping", file=sys.stderr)
        return 0
    # Collapse whitespace so multi-line alert text can't inject headers.
    subject = " ".join(sys.argv[1].split())[:180] or "crm alert"
    body = (sys.argv[2] if len(sys.argv) == 3 else sys.stdin.read()).strip() or subject
    msg = EmailMessage()
    msg["From"] = gmail_send.from_header()
    msg["To"] = cfg().alert_to
    msg["Subject"] = subject
    msg.set_content(body)
    try:
        gmail_send.send_message(msg)
    except gmail_send.GmailSendError as e:
        print(f"alert_email: send failed: {e}", file=sys.stderr)
        return 1
    print("alert_email: sent")
    return 0


if __name__ == "__main__":
    sys.exit(main())
