"""Google OAuth for the calendar and Gmail ingesters: one token per user.

Each user with "google": true in crm.config.json keeps a refresh token at
secrets/google_token_<email>.json (token_file_for). The OAuth client
(secrets/google_oauth_client.json, a Desktop-app client from the Google Cloud
console) is shared by every user. A user's `email` in crm.config.json must be
their Google account's address: the ingesters check the token against it.

Consent is its own step, once per user, on a machine with a browser:

    python -m crm.google_auth --account you@example.com

It pops Google's consent screen for that account, caches the refresh token, and
checks whose it is. It needs no database, so it runs on a laptop even when the
database only accepts connections from the server. The ingesters then run headless
on the cached token and never open a browser themselves: a batch job waiting on a
consent screen just hangs. If they run on a server, copy the token file into that
checkout's secrets/ directory.
"""
from __future__ import annotations

import re
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

from crm.config import ROOT, cfg

# Read-only: the ingesters store calendar events and Gmail metadata, and never
# write to Google.
SCOPES = [
    "https://www.googleapis.com/auth/calendar.readonly",
    "https://www.googleapis.com/auth/gmail.readonly",
]

SECRETS_DIR = ROOT / "secrets"
CLIENT_SECRETS_FILE = SECRETS_DIR / "google_oauth_client.json"


class ConsentRequired(RuntimeError):
    """No usable cached token, and the caller must not open a browser."""


def _account(account: str | None) -> str:
    return (account or cfg().primary.email).strip().lower()


def token_file_for(account: str | None = None) -> Path:
    """Token cache path for a Google account: secrets/google_token_<email>.json.
    None = the primary user (the first user in crm.config.json)."""
    safe = re.sub(r"[^a-z0-9@._+-]", "_", _account(account))
    return SECRETS_DIR / f"google_token_{safe}.json"


def google_accounts(only: str | None = None) -> list[str]:
    """The users whose Calendar and Gmail are ingested ("google": true in
    crm.config.json), primary first; just `only` when given."""
    if only:
        u = cfg().user(only)
        if not (u and u.google):
            raise SystemExit(f'{only} is not a user with "google": true in crm.config.json')
        return [u.email]
    return [u.email for u in cfg().users if u.google]


def _has_all_scopes(creds: Credentials) -> bool:
    """Return True if the credentials' granted scopes include all of SCOPES.
    Google's refresh_token is bound to the scopes granted at initial consent;
    adding a scope without re-consenting yields 'invalid_scope' errors. This
    lets get_credentials() detect drift and trigger a fresh flow."""
    granted = set(creds.scopes or [])
    required = set(SCOPES)
    return required.issubset(granted)


def get_credentials(account: str | None = None, *, interactive: bool = True) -> Credentials:
    """Credentials for `account` (default: the primary user) from its cached token,
    refreshed as needed. Without a usable token: the browser consent flow, or
    ConsentRequired when interactive=False (every batch job)."""
    account = _account(account)
    token_file = token_file_for(account)
    creds: Credentials | None = None
    if token_file.exists():
        creds = Credentials.from_authorized_user_file(str(token_file), SCOPES)

    # If cached token is valid AND has all the scopes we need, use it.
    if creds and creds.valid and _has_all_scopes(creds):
        return creds

    # Expired-but-refreshable with all scopes: refresh.
    if creds and creds.expired and creds.refresh_token and _has_all_scopes(creds):
        creds.refresh(Request())
    else:
        # Either no token, or scopes drifted (SCOPES added). Fresh consent.
        if not interactive:
            raise ConsentRequired(
                f"no usable Google token for {account} ({token_file}): run "
                f"`python -m crm.google_auth --account {account}` on a machine with a "
                f"browser, then copy the token file here if this is a server")
        flow = InstalledAppFlow.from_client_secrets_file(
            str(CLIENT_SECRETS_FILE), SCOPES
        )
        print(f"OAuth consent: sign in as {account} in the browser window.")
        # port=0 picks a free port; Google redirects back to http://localhost:<port>
        # login_hint pre-selects the right Google account on the consent screen.
        creds = flow.run_local_server(port=0, prompt="consent", login_hint=account)

    token_file.write_text(creds.to_json())
    return creds


def verified_account(creds: Credentials) -> str:
    """The Google address the token actually belongs to, read from the primary
    calendar (same check the ingesters do). Import is local so consent works on
    a machine without the ingest dependency tree warm."""
    import httplib2
    from google_auth_httplib2 import AuthorizedHttp
    from googleapiclient.discovery import build

    service = build("calendar", "v3",
                    http=AuthorizedHttp(creds, http=httplib2.Http(timeout=60)),
                    cache_discovery=False)
    return service.calendarList().get(calendarId="primary").execute()["id"].lower()


def main() -> None:
    """Consent-only entry point: mint (or refresh) a token and verify whose it is,
    with no database involved.

        python -m crm.google_auth --account you@example.com
    """
    import argparse

    p = argparse.ArgumentParser(description="Mint a Google OAuth token for a user.")
    p.add_argument("--account", default=None,
                   help="Google address to consent as (default: the primary user)")
    args = p.parse_args()

    account = _account(args.account)
    creds = get_credentials(account)
    token_file = token_file_for(account)
    detected = verified_account(creds)
    if account != detected:
        raise SystemExit(
            f"asked for {account} but the token belongs to {detected}. "
            f"Delete {token_file} and re-run, signing in as the right account.")

    print(f"token OK for {detected}")
    print(f"  scopes: {', '.join(sorted(creds.scopes or SCOPES))}")
    print(f"  file:   {token_file}")
    u = cfg().user(detected)
    if not (u and u.google):
        print(f'\nNote: {detected} is not a user with "google": true in crm.config.json, '
              "so the ingesters won't sync it until it is.")
    print("\nIf the ingest jobs run on a server, copy this file into that checkout's "
          "secrets/ directory. The first sync backfills 2 years of calendar and "
          "365 days of Gmail.")


if __name__ == "__main__":
    main()
