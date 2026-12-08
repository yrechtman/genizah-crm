#!/usr/bin/env python3
"""Setup doctor: is this install complete and wired correctly?

Run it after every setup step; it's the loop a person (or a coding agent) works
until everything is green. Read-only: it never writes to Notion, Postgres,
Google, Telegram or the wallet.

    python3 scripts/doctor.py            # every check
    python3 scripts/doctor.py notion db  # just these sections

Sections: config, env, notion, db, google, granola, telegram, email, wallet, models.
Each line is   ok   /  !! (broken: fix before running)  /  -- (optional, not set up).
Exit 0 when nothing is broken.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from crm.config import config_path, load_env  # noqa: E402

load_env()
BROKEN: list[str] = []


def ok(msg: str) -> None:
    print(f"  ok  {msg}")


def bad(msg: str, fix: str = "") -> None:
    BROKEN.append(msg)
    print(f"  !!  {msg}" + (f"\n        fix: {fix}" if fix else ""))


def skip(msg: str) -> None:
    print(f"  --  {msg}")


def env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def http_json(url: str, headers: dict | None = None, timeout: int = 20) -> tuple[int, dict]:
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode() or "{}")
        except ValueError:
            return e.code, {}
    except OSError as e:
        return 0, {"error": str(e)}


# --- sections -----------------------------------------------------------------

def check_config():
    path = config_path()
    if not path.exists():
        return bad(f"{path.name} missing", "cp crm.config.example.json crm.config.json, then edit it")
    try:
        from crm.config import cfg
        c = cfg()
    except (ValueError, SystemExit, json.JSONDecodeError) as e:
        return bad(f"{path.name} invalid: {e}")
    ok(f"{len(c.users)} user(s); primary {c.primary.email}")
    if any(u.email.endswith("@example.com") for u in c.users):
        bad("crm.config.json still has the example user", "replace alex@example.com with real users")
    if not c.team_domains:
        skip("team_domains empty (colleagues at your org will be treated as external)")
    if not c.bot_email:
        skip("bot_email empty (email agent disabled)")
    missing = [k for k in ("orgs_db", "people_db", "interactions_db", "errors_db") if not c.notion.get(k)]
    if missing:
        bad(f"notion ids missing: {', '.join(missing)}", "python3 scripts/bootstrap_notion.py --parent <page>")
    else:
        ok("notion ids present" + ("" if c.notion.get("dealflow_db") else " (no dealflow_db: pipeline tools off)"))
    for u in c.users:
        if not u.notion_user_id:
            skip(f"{u.email}: no notion_user_id (Owner fields won't be stamped)")
    for p in (".env", "crm.config.json", "secrets/", "data/"):
        r = subprocess.run(["git", "-c", f"safe.directory={ROOT}", "-C", str(ROOT), "check-ignore", "-q", p], check=False)
        if r.returncode not in (0, 128):
            bad(f"{p} is not gitignored", "restore .gitignore; never commit it")


def check_env():
    for name in ("NOTION_TOKEN", "DATABASE_URL", "ANTHROPIC_API_KEY"):
        ok(f"{name} set") if env(name) else bad(f"{name} not set in .env")
    for name, why in (("CRM_READ_ONLY_URL", "agent SQL falls back to the writer URL (still read-only sessions)"),
                      ("OPENAI_API_KEY", "no embeddings / semantic search"),
                      ("CRM_EXCLUDED_EMAILS", "no addresses excluded from ingestion"),
                      ("CRM_OPS_CHAT_ID", "failure alerts go to email only, if at all")):
        ok(f"{name} set") if env(name) else skip(f"{name} not set: {why}")


def check_notion():
    if not env("NOTION_TOKEN"):
        return skip("no NOTION_TOKEN")
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "check_schema.py")],
                       capture_output=True, text=True, cwd=ROOT,
                       env={**os.environ, "PYTHONPATH": f"{ROOT}:{ROOT / 'scripts'}"})
    if r.returncode == 0:
        ok("Notion schema matches the contract (scripts/check_schema.py)")
    else:
        tail = "\n        ".join((r.stdout + r.stderr).strip().splitlines()[-8:])
        bad("Notion schema check failed", f"python3 scripts/check_schema.py\n        {tail}")


def check_db():
    if not env("DATABASE_URL"):
        return skip("no DATABASE_URL")
    try:
        import psycopg
    except ImportError:
        return bad("psycopg not installed", "pip install -r requirements.txt")
    try:
        with psycopg.connect(env("DATABASE_URL"), connect_timeout=15) as conn:
            conn.read_only = True
            exts = {r[0] for r in conn.execute("select extname from pg_extension")}
            tables = {r[0] for r in conn.execute(
                "select table_name from information_schema.tables where table_schema='crm'")}
    except Exception as e:  # noqa: BLE001 - report any connection failure
        return bad(f"cannot connect to DATABASE_URL: {str(e).splitlines()[0][:160]}",
                   "check the URL, sslmode=require, and that the DB firewall admits this host")
    for ext in ("vector", "pg_trgm"):
        ok(f"extension {ext}") if ext in exts else bad(f"extension {ext} missing",
                                                      "apply schema/001_schema.sql (needs pgvector + pg_trgm)")
    need = {"persons", "contacts", "companies", "meetings", "attendees", "meeting_notes",
            "emails", "merge_log", "lessons", "sync_state"}
    missing = need - tables
    ok("crm schema applied") if not missing else bad(
        f"crm tables missing: {', '.join(sorted(missing))}",
        'psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f schema/001_schema.sql')
    if env("CRM_READ_ONLY_URL"):
        try:
            with psycopg.connect(env("CRM_READ_ONLY_URL"), connect_timeout=15) as conn:
                conn.execute("select 1 from crm.persons limit 1")
                can_write = conn.execute(
                    "select has_table_privilege('crm.persons', 'INSERT')").fetchone()[0]
            ok("read-only role connects") if not can_write else bad(
                "CRM_READ_ONLY_URL role can INSERT", "use a role with SELECT grants only (docs/SETUP.md)")
        except Exception as e:  # noqa: BLE001
            bad(f"CRM_READ_ONLY_URL fails: {str(e).splitlines()[0][:160]}")


def check_google():
    from crm.config import cfg
    try:
        c = cfg()
    except SystemExit:
        return skip("no config")
    client = ROOT / "secrets" / "google_oauth_client.json"
    users = [u for u in c.users if u.google]
    if not users:
        return skip("no user has google: true")
    ok("OAuth client present") if client.exists() else bad(
        "secrets/google_oauth_client.json missing", "Google Cloud: Desktop OAuth client JSON (docs/SETUP.md, step 3)")
    from crm.google_auth import token_file_for
    for u in users:
        tf = token_file_for(u.email)
        ok(f"token for {u.email}") if tf.exists() else bad(
            f"no Google token for {u.email}", f"on a machine with a browser: python3 -m crm.google_auth --account {u.email}")


def check_granola():
    if not env("GRANOLA_API_KEY"):
        return skip("GRANOLA_API_KEY not set (no meeting notes)")
    from datetime import datetime, timedelta, timezone
    since = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    code, _ = http_json(f"https://public-api.granola.ai/v1/notes?created_after={since}",
                        {"Authorization": f"Bearer {env('GRANOLA_API_KEY')}"})
    ok("Granola key works") if code == 200 else bad(f"Granola API answered {code}", "check GRANOLA_API_KEY")


def check_telegram():
    tok = env("TELEGRAM_BOT_TOKEN")
    if not tok:
        return skip("TELEGRAM_BOT_TOKEN not set (Telegram agent off)")
    code, body = http_json(f"https://api.telegram.org/bot{tok}/getMe")
    if code != 200:
        return bad(f"Telegram getMe answered {code}", "check TELEGRAM_BOT_TOKEN (@BotFather)")
    ok(f"Telegram bot @{body.get('result', {}).get('username')}")
    from crm.config import cfg
    if not any(u.telegram_id for u in cfg().users):
        skip("no user has telegram_id: message the bot, it replies with your id")


def check_email():
    from crm.config import cfg
    if not cfg().bot_email:
        return skip("bot_email not set (email agent off)")
    names = ("CRM_EMAIL_PASSWORD", "GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET", "GMAIL_REFRESH_TOKEN")
    if not any(env(n) for n in names):
        return skip("email agent not set up (bot_email is set, no mailbox credentials yet)")
    for name in names:
        ok(f"{name} set") if env(name) else bad(f"{name} not set", "docs/SETUP.md, the email agent")


def check_wallet():
    wallet = Path.home() / ".agentcash" / "wallet.json"
    if not wallet.exists():
        return skip(f"no AgentCash wallet for {os.environ.get('USER', 'this user')} (paid enrichment off)")
    ok("AgentCash wallet exists (balance: npx agentcash balance)")


def check_models():
    if env("ANTHROPIC_API_KEY"):
        code, _ = http_json("https://api.anthropic.com/v1/models?limit=1",
                            {"x-api-key": env("ANTHROPIC_API_KEY"), "anthropic-version": "2023-06-01"})
        ok("Anthropic key works") if code == 200 else bad(f"Anthropic API answered {code}")
    if env("OPENAI_API_KEY"):
        code, _ = http_json("https://api.openai.com/v1/models", {"Authorization": f"Bearer {env('OPENAI_API_KEY')}"})
        ok("OpenAI key works") if code == 200 else bad(f"OpenAI API answered {code}")


SECTIONS = {"config": check_config, "env": check_env, "notion": check_notion, "db": check_db,
            "google": check_google, "granola": check_granola, "telegram": check_telegram,
            "email": check_email, "wallet": check_wallet, "models": check_models}


def main() -> int:
    wanted = sys.argv[1:] or list(SECTIONS)
    for name in wanted:
        if name not in SECTIONS:
            print(f"unknown section {name!r}; choose from {', '.join(SECTIONS)}")
            return 2
        print(f"{name}:")
        try:
            SECTIONS[name]()
        except SystemExit as e:
            bad(f"{name}: {e}")
    print()
    if BROKEN:
        print(f"{len(BROKEN)} thing(s) to fix.")
        return 1
    print("all required checks pass.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
