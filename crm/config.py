"""Instance configuration: the one place a deployment's identity lives.

Nothing instance-specific (people, addresses, domains, Notion ids, hosts) is
hard-coded anywhere else in this repo. Two files at the repo root, both gitignored:

  .env              secrets: API tokens, DATABASE_URL, OAuth paths, and personal
                    lists such as CRM_EXCLUDED_EMAILS. Template: .env.example.
  crm.config.json   structure: the users, your team's domains, the bot mailbox,
                    Notion database ids, timezone. Template: crm.config.example.json.
                    `python3 scripts/bootstrap_notion.py` creates the Notion
                    databases and writes their ids here for you.

`CRM_CONFIG` overrides the config path (tests point it at a fixture).

    from crm.config import cfg
    cfg().primary.email            # the first user: the default owner of everything
    cfg().user("a@example.com")    # -> User or None
    cfg().is_team("a@example.com") # one of us (never a CRM contact)
    cfg().notion["people_db"]

Stdlib only, so the bot processes and the ingest jobs can both import it.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

NOTION_KEYS = ("home_page_id", "orgs_db", "people_db", "interactions_db",
               "errors_db", "dealflow_db")


def load_env(path: Path | None = None) -> None:
    """Load KEY=VALUE lines from the repo's .env into os.environ without
    overriding anything already set (systemd's EnvironmentFile wins)."""
    path = path or ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        os.environ.setdefault(key.strip(), val)


load_env()


@dataclass(frozen=True)
class User:
    """A human who uses this CRM. `email` is the identity every surface resolves
    to: a Telegram id maps to it, an email From header is checked against it, a
    Notion `Owner` is stamped from `notion_user_id`."""
    email: str
    name: str
    aliases: tuple[str, ...] = ()        # other addresses that are this person
    notion_user_id: str = ""             # for Owner (people) properties
    telegram_id: int | None = None       # Telegram user id allowed to command the bot
    google: bool = True                  # ingest this person's Calendar + Gmail
    calendar_colors: bool = False        # this calendar's colors define meeting categories
    guides: str = ""                     # bot/skills/<guides>/ holds this person's writing guides

    @property
    def first(self) -> str:
        return (self.name or self.email.split("@")[0]).split()[0]

    @property
    def addresses(self) -> frozenset[str]:
        return frozenset({self.email, *self.aliases})


@dataclass(frozen=True)
class Config:
    users: tuple[User, ...]
    timezone: str = "America/New_York"
    team_domains: tuple[str, ...] = ()
    bot_email: str = ""
    alert_email: str = ""
    notion: dict = field(default_factory=dict)

    @property
    def primary(self) -> User:
        return self.users[0]

    def user(self, email: str | None) -> User | None:
        e = (email or "").strip().lower()
        for u in self.users:
            if e in u.addresses:
                return u
        return None

    def user_by_telegram(self, telegram_id: int | str | None) -> User | None:
        for u in self.users:
            if u.telegram_id is not None and str(u.telegram_id) == str(telegram_id):
                return u
        return None

    def user_by_notion_id(self, notion_user_id: str | None) -> User | None:
        want = dashed_id(notion_user_id)
        for u in self.users:
            if u.notion_user_id and u.notion_user_id == want:
                return u
        return None

    @property
    def team_emails(self) -> frozenset[str]:
        """Every address that belongs to one of us, plus the bot's own mailbox.
        Team addresses are never CRM contacts and always count as `is_self`."""
        out: set[str] = set()
        for u in self.users:
            out |= u.addresses
        if self.bot_email:
            out.add(self.bot_email)
        return frozenset(out)

    def is_team(self, email: str | None) -> bool:
        return bool(email) and email.strip().lower() in self.team_emails

    def is_internal_domain(self, domain_or_email: str | None) -> bool:
        """Your own organization's domains: colleagues who aren't CRM users are
        still not external relationships."""
        d = (domain_or_email or "").strip().lower().rsplit("@", 1)[-1]
        return bool(d) and d in self.team_domains

    @property
    def color_authority(self) -> str:
        """Whose Google Calendar colors map to meeting categories (crm.category_map).
        A shared event is one meeting row, so exactly one account's colors count."""
        for u in self.users:
            if u.calendar_colors:
                return u.email
        return self.primary.email

    @property
    def alert_to(self) -> str:
        return self.alert_email or self.primary.email


def dashed_id(raw: str | None) -> str:
    """A Notion id in the dashed 8-4-4-4-12 form the API returns, from either form
    (or from a pasted URL ending in the id). Anything else comes back unchanged."""
    s = (raw or "").strip()
    h = s.rsplit("/", 1)[-1].rsplit("-", 1)[-1] if "notion" in s else s.replace("-", "")
    h = h.split("?", 1)[0].lower()
    if len(h) == 32 and all(c in "0123456789abcdef" for c in h):
        return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"
    return s


def _lower(xs) -> tuple[str, ...]:
    return tuple(str(x).strip().lower() for x in (xs or []) if str(x).strip())


def _parse(raw: dict) -> Config:
    users = []
    for u in raw.get("users") or []:
        email = str(u.get("email") or "").strip().lower()
        if not email:
            raise ValueError("every user in crm.config.json needs an email")
        tid = u.get("telegram_id")
        users.append(User(
            email=email,
            name=str(u.get("name") or "").strip(),
            aliases=_lower(u.get("aliases")),
            notion_user_id=dashed_id(str(u.get("notion_user_id") or "")),
            telegram_id=int(tid) if tid not in (None, "") else None,
            google=bool(u.get("google", True)),
            calendar_colors=bool(u.get("calendar_colors", False)),
            guides=str(u.get("guides") or "").strip(),
        ))
    if not users:
        raise ValueError("crm.config.json must list at least one user")
    notion = {k: dashed_id(str((raw.get("notion") or {}).get(k) or "")) for k in NOTION_KEYS}
    return Config(
        users=tuple(users),
        timezone=str(raw.get("timezone") or "America/New_York"),
        team_domains=_lower(raw.get("team_domains")),
        bot_email=str(raw.get("bot_email") or "").strip().lower(),
        alert_email=str(raw.get("alert_email") or "").strip().lower(),
        notion=notion,
    )


def config_path() -> Path:
    return Path(os.environ.get("CRM_CONFIG") or ROOT / "crm.config.json")


@lru_cache(maxsize=1)
def cfg() -> Config:
    path = config_path()
    if not path.exists():
        raise SystemExit(
            f"{path} not found. Copy crm.config.example.json to crm.config.json and "
            "fill it in (scripts/bootstrap_notion.py writes the Notion ids).")
    return _parse(json.loads(path.read_text()))


def notion_id(key: str) -> str:
    """A Notion database id from config, failing loudly when it isn't set."""
    val = cfg().notion.get(key, "")
    if not val:
        raise SystemExit(f"crm.config.json: notion.{key} is not set "
                         "(run scripts/bootstrap_notion.py, or paste the id)")
    return val
