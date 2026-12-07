"""One-time: mint a Gmail-send refresh token for the email bot's reply path.

Run this LOCALLY (it needs your browser). You authenticate in your own browser —
this script never sees your Google password. It captures the OAuth redirect on a
loopback port, exchanges it for an offline refresh token, and prints the .env
lines to paste.

Prereq: a Google OAuth client of type **Desktop app** (Google Cloud console →
APIs & Services → Credentials). Desktop clients allow loopback redirects on any
port with no pre-registration. You also need the Gmail API enabled on that project.
Consent as the BOT mailbox (crm.config.json `bot_email`), not as yourself: the
token sends as whichever account approves it.

Usage:
  GMAIL_CLIENT_ID=... GMAIL_CLIENT_SECRET=... python3 bot/google_oauth_setup.py
  # or pass them as the first two args; the mailbox (login hint) as an optional
  # third, which defaults to bot_email when crm.config.json is present:
  python3 bot/google_oauth_setup.py <client_id> <client_secret> [crm-bot@example.com]

Stdlib only.
"""

import http.server
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCOPE = "https://www.googleapis.com/auth/gmail.send"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"


def _mailbox():
    """The bot mailbox from crm.config.json, or "" when this machine has no config
    (this script usually runs on a laptop, not the server)."""
    try:
        sys.path.insert(0, ROOT)
        from crm.config import cfg, config_path
        return cfg().bot_email if config_path().exists() else ""
    except Exception:  # noqa: BLE001 — only a login hint; the browser asks anyway
        return ""


def _args():
    argv = sys.argv[1:]
    cid = (argv[0] if len(argv) > 0 else os.environ.get("GMAIL_CLIENT_ID", "")).strip()
    secret = (argv[1] if len(argv) > 1 else os.environ.get("GMAIL_CLIENT_SECRET", "")).strip()
    hint = (argv[2] if len(argv) > 2 else _mailbox()).strip()
    if not cid or not secret:
        sys.exit("need GMAIL_CLIENT_ID and GMAIL_CLIENT_SECRET (env or args 1-2)")
    return cid, secret, hint


class _Catch(http.server.BaseHTTPRequestHandler):
    code = None
    error = None

    def do_GET(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        _Catch.code = (q.get("code") or [None])[0]
        _Catch.error = (q.get("error") or [None])[0]
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        msg = "Authorized — you can close this tab and return to the terminal." if _Catch.code \
            else f"Authorization failed: {_Catch.error}"
        self.wfile.write(f"<html><body><h3>{msg}</h3></body></html>".encode())

    def log_message(self, *a):  # silence the default request logging
        pass


def main():
    cid, secret, hint = _args()
    server = http.server.HTTPServer(("127.0.0.1", 0), _Catch)
    redirect_uri = f"http://localhost:{server.server_port}"
    params = {
        "client_id": cid,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SCOPE,
        "access_type": "offline",
        "prompt": "consent",  # force a refresh_token even on re-consent
    }
    if hint:
        params["login_hint"] = hint
    url = f"{AUTH_URL}?{urllib.parse.urlencode(params)}"
    print("\nOpen this URL and consent" + (f" as {hint}" if hint else "") + ":\n\n" + url + "\n")
    try:
        webbrowser.open(url)
    except Exception:
        pass
    server.handle_request()  # blocks until the redirect hits the loopback
    server.server_close()
    if not _Catch.code:
        sys.exit(f"no authorization code received ({_Catch.error})")

    body = urllib.parse.urlencode({
        "code": _Catch.code,
        "client_id": cid,
        "client_secret": secret,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    }).encode()
    req = urllib.request.Request(TOKEN_URL, data=body,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            tok = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:  # surface Google's error body (invalid_grant, redirect_uri_mismatch, ...)
        sys.exit(f"token exchange failed (HTTP {e.code}): {e.read().decode(errors='replace')[:500]}")
    refresh = tok.get("refresh_token")
    if not refresh:
        sys.exit(f"no refresh_token in response (got keys: {list(tok)}). "
                 "Re-run; if it persists, revoke prior access at myaccount.google.com/permissions.")

    print("\n=== add these to .env (GMAIL_CLIENT_ID/SECRET too if not already there) ===\n")
    print(f"GMAIL_CLIENT_ID={cid}")
    print(f"GMAIL_CLIENT_SECRET={secret}")
    print(f"GMAIL_REFRESH_TOKEN={refresh}")
    print()


if __name__ == "__main__":
    main()
