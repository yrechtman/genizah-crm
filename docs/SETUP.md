# Setup

About two hours end to end, most of it in Google Cloud and Notion. Two places:
**your laptop** (anything with a browser consent screen) and **the VM**
(everything that runs). `scripts/doctor.py` checks your progress at every step.

You'll need: a Notion workspace; an Anthropic API key; an OpenAI API key (for
embeddings); a Google account per user; a cloud account for one small VM and a
managed Postgres; optionally a Telegram account, Granola, and a Gmail or Google
Workspace mailbox for the bot.

## 1. Laptop: clone and configure

```bash
git clone <your fork> crm && cd crm
python3 -m venv venv && venv/bin/pip install -r requirements.txt
cp .env.example .env
cp crm.config.example.json crm.config.json
mkdir -p secrets
```

Edit `crm.config.json`:

- `users`: one entry per person using the CRM. The **first user is the primary**:
  the default owner of everything. `aliases` are their other addresses (so they're
  never treated as their own contact). Set `calendar_colors: true` on the one user
  whose Google Calendar colors define meeting categories (`crm.category_map`;
  docs/PERSONALIZE.md). `guides` names their folder of writing guides under
  `bot/skills/`.
- `team_domains`: your organization's email domains. Colleagues who aren't users
  are never treated as relationships.
- `bot_email`: the bot's mailbox, or `""` if you won't use the email agent.
- Leave `notion` empty; step 2 fills it.

In `.env`, set `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, and `CRM_EXCLUDED_EMAILS`:
addresses that must never be stored at all (family, personal), comma-separated.
Quote any value that contains spaces.

## 2. Laptop: Notion

1. Create an internal integration at notion.so/profile/integrations with read,
   update and insert content, and read user information including email. Put its
   secret in `.env` as `NOTION_TOKEN`.
2. Make a page called "CRM", open its `•••` menu → Connections → add your
   integration.
3. `venv/bin/python scripts/bootstrap_notion.py --parent <page URL>` creates the
   five databases ([NOTION_SCHEMA.md](NOTION_SCHEMA.md)), fills each user's
   `notion_user_id` by email, and writes the ids into `crm.config.json`. No deal
   pipeline? Add `--no-dealflow`.
4. `venv/bin/python scripts/doctor.py config notion` should be green.

Make your views (a Dealflow board by Status, People sorted by Last Contact) in the
Notion UI.

## 3. Laptop: Google (calendar + Gmail metadata, per user)

1. In Google Cloud, create a project and enable the **Google Calendar API** and
   **Gmail API**.
2. OAuth consent screen: if your users are on Google Workspace, make it
   **Internal**. Otherwise make it External and **publish it (In production)**;
   you'll click through an "unverified app" warning for your own accounts. Don't
   leave it in Testing: refresh tokens from apps in Testing expire after 7 days,
   and ingest would stop every week.
3. Create an OAuth client of type **Desktop app**, download its JSON to
   `secrets/google_oauth_client.json`.
4. For each user: `venv/bin/python -m crm.google_auth --account <their email>`. A
   browser opens; sign in as that user. The token lands in
   `secrets/google_token_<email>.json`. Scopes are read-only (calendar, Gmail).
5. `venv/bin/python scripts/doctor.py google` should be green.

## 4. Cloud: VM and Postgres

1. **VM**: Ubuntu 24.04, 2 vCPU / 4 GB, your SSH key.
2. **Postgres**: any managed Postgres 15+ that offers `pgvector` and `pg_trgm`
   (DigitalOcean, Supabase, Neon, RDS, Cloud SQL...).
3. **Before anything else, set the database firewall to admit only the VM**
   (trusted sources / security group / authorized networks). Never `0.0.0.0/0`.
   For access from your laptop later, tunnel through the VM:
   `ssh -L 5433:<db-host>:<db-port> <vm>`.
4. Put the writer URL in `.env` as `DATABASE_URL` (with `?sslmode=require`).

## 5. VM: install

```bash
# on the laptop: ship the config and secrets
ssh <vm> 'mkdir -m 700 -p /tmp/crm-upload'
scp -r .env crm.config.json secrets <vm>:/tmp/crm-upload/
# on the VM
sudo git clone <your fork> /opt/crm
sudo cp -r /tmp/crm-upload/. /opt/crm/ && rm -r /tmp/crm-upload
sudo bash /opt/crm/deploy/install.sh
```

The installer creates a `crm` service user that owns the checkout, a venv, the
systemd units and timers, a `crm-run` helper, and a firewall that allows SSH
only. Run any repo script on the VM through `crm-run`, which uses the right user,
venv and config: `crm-run scripts/doctor.py`.

## 6. VM: schema and read-only role

```bash
cd /opt/crm
sudo -u crm bash -c '. deploy/env.sh; load_dotenv .env; psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f schema/001_schema.sql'
sudo -u crm bash -c '. deploy/env.sh; load_dotenv .env; psql "$DATABASE_URL"'
```

In that `psql` session, create the role the agent and MCP server read with. This
needs a user allowed to create roles: on managed Postgres the admin user that
`DATABASE_URL` usually is (otherwise connect as the admin). `<writer>` is the user
in `DATABASE_URL`, so tables it creates later are readable too:

```sql
CREATE ROLE crm_reader LOGIN PASSWORD '<generate one>';
GRANT USAGE ON SCHEMA crm TO crm_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA crm TO crm_reader;
ALTER DEFAULT PRIVILEGES FOR ROLE <writer> IN SCHEMA crm GRANT SELECT ON TABLES TO crm_reader;
```

Add `CRM_READ_ONLY_URL` (same host, `crm_reader`) to `/opt/crm/.env`
(`sudo nano /opt/crm/.env`; it's root-owned, readable by the service user), then
`crm-run scripts/doctor.py db`.

## 7. VM: first run

```bash
sudo systemctl start --no-block crm-pipeline
sudo tail -f /var/lib/crm/logs/pipeline-*.log      # calendar, gmail, granola, stats
sudo systemctl start crm-notion-sync               # then look in Notion
journalctl -u crm-notion-sync -n 50
```

People you met and wrote to appear in All People, meetings in Interactions.

## 8. Optional: Granola

Each user's Granola API key: the primary's in `GRANOLA_API_KEY`, others in
`GRANOLA_EXTRA_KEYS` as `email:key,email:key`. Re-run
`sudo bash /opt/crm/deploy/install.sh` to switch on the Granola → Notion timer.

## 9. Optional: enrichment wallet

Paid enrichment draws from an [AgentCash](https://agentcash.dev) wallet (USDC on
Base, paid per request over x402). On the VM:

```bash
sudo -u crm -H /snap/bin/npx --yes agentcash@0.17.1 balance   # creates the wallet on first run
```

Fund it with the deposit flow AgentCash shows you. The pipeline skips paid rungs
below `CRM_WALLET_MIN_USD` (default $0.50) and alerts you once a day. Each person is
attempted once per rung, so a modest balance goes a long way.

## 10. Optional: the agent on Telegram

1. Create a bot with @BotFather; put the token in `.env` as `TELEGRAM_BOT_TOKEN`;
   re-run the installer.
2. Message your bot. It replies with your numeric user id, because you're not
   configured yet. Put it in your user's `telegram_id` in `crm.config.json`, then
   `sudo systemctl restart crm-telegram`. Ask it "who did I meet last week?"
3. Failure alerts: make a Telegram group, add the bot, send `/id`; put the id in
   `CRM_OPS_CHAT_ID`.

## 11. Optional: the agent on email

The email agent trusts **Gmail's DMARC verdict** (the `Authentication-Results`
header, parsed clause by clause) to know a message really came from a configured
user. So:

- the bot mailbox must be **Gmail or Google Workspace**, and
- each user's sending domain must publish a **DMARC** record (gmail.com does; check
  your own domain), ideally `p=quarantine` or `p=reject`. With `p=none`, Gmail
  still delivers forged mail (marked `dmarc=fail`) and the bot's check is the only
  thing that stops it. Mail that fails the check is ignored silently.

Steps: create the mailbox and set `bot_email`; turn on 2-step verification and
make an app password for IMAP (`CRM_EMAIL_PASSWORD`); create a Desktop OAuth
client with the Gmail API (the project from step 3 is fine), then on your laptop
run `venv/bin/python bot/google_oauth_setup.py <client_id> <client_secret> <bot mailbox>`
and put the printed `GMAIL_*` lines in `/opt/crm/.env`. Re-run the installer.

Mail the bot from a user's address to ask it things; BCC it on a thread to log it.

## 12. Optional: MCP server

`crm-mcp.service` serves an MCP over the CRM for Claude clients: read-only SQL and
search, plus `learn_lesson`, which writes to `crm.lessons`. It binds
to 127.0.0.1. Put a TLS reverse proxy in front (Caddy is the shortest path), open
its port (`sudo ufw allow 443`), set `CRM_MCP_TOKEN` (32+ random hex characters)
and `CRM_MCP_PUBLIC_HOST`, then `sudo systemctl enable --now crm-mcp`.

## Day to day

- Health: `crm-run scripts/doctor.py`. Errors: Notion's Error Reports, or
  `crm-run scripts/error_queue.py show all`.
- Undo a merge: `crm-run -m crm.person unmerge <dropped id>`.
- Teach the agent: tell it what it got wrong; it records a lesson it reads every turn.
- Add a list: a Notion database with a `Person` or `Organization` relation.
- Update: `sudo git -C /opt/crm pull && sudo bash /opt/crm/deploy/install.sh`.

## Backups

Three places hold state; back up all three.

- **Postgres** is the system of record. Turn on your provider's daily backups
  (managed Postgres usually has them on by default) and check you can restore one.
- **Notion** keeps page history, and the bridge can rebuild most of it from Postgres.
- **The VM** holds what lives nowhere else: `/var/lib/crm` (reminders, conversation
  memory, the email bot's ledger, sync cursors, dedupe artifacts) and, in `/opt/crm`,
  `.env`, `crm.config.json` and `secrets/` (Google tokens). Turn on your provider's
  weekly VM backups, or copy those somewhere private on a schedule.
