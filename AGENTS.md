# For the coding agent setting this up

You've been handed this repo to stand up a working personal CRM for your user.
Read `README.md` and `docs/ARCHITECTURE.md` first, then work through this file.
The goal is a running install where `python3 scripts/doctor.py` is all green and
your user can message the agent and get answers from their own data.

## How to work

- **Drive with the doctor.** `scripts/doctor.py` checks every part of the install
  and says what to fix next. Run it after each step: on the laptop as
  `venv/bin/python scripts/doctor.py <sections>`, on the VM as
  `crm-run scripts/doctor.py`. The database admits only the VM, so the `db`
  section passes only there.
- **Follow `docs/SETUP.md` in order.** It is the authoritative sequence; this file
  says where you need the human.
- **Never put anything instance-specific in code.** People, addresses, domains,
  Notion ids and timezone go in `crm.config.json`; secrets go in `.env`. Both are
  gitignored. If you find yourself typing an email address or an id into a `.py`
  file, stop: it belongs in config.
- **Never commit `.env`, `crm.config.json`, `secrets/` or `data/`.** If your user
  keeps a fork, run `python3 tools/public_check.py` before every push.
- **Reads are free; writes need care.** The schema is applied once. Migrations are
  new numbered SQL files in `schema/`, shown to the user before they run. Don't
  run ad-hoc UPDATE/DELETE against their database.
- **The machine runs on the VM.** Ingest, enrichment, dedupe, the bridge and the
  bots run there under systemd. The laptop is for browser consent screens and for
  editing.

## What only the human can do (ask, then wait)

Ask for these one at a time, when the step needs them. Explain why each is needed.

1. **Who uses the CRM**: names, work emails, other addresses, their org's domains,
   timezone. → `crm.config.json`
2. **Notion**: create an internal integration and share a "CRM" page with it.
   You need the integration secret and the page URL. (docs/SETUP.md, step 2)
3. **Cloud**: a VM (Ubuntu 24.04, ~4 GB) and a managed Postgres with pgvector,
   with the database firewall set to the VM only. If you have a cloud provider's
   tools connected (e.g. a DigitalOcean MCP), you can create these with the
   user's go-ahead. Always set the firewall before any data goes in.
4. **Google**: a Google Cloud project with the Calendar and Gmail APIs, a consent
   screen set to Internal (Workspace) or published (Testing-mode tokens expire
   weekly), and a Desktop OAuth client. Then each user signs in once on a machine
   with a browser (`venv/bin/python -m crm.google_auth --account <email>`).
5. **API keys**: Anthropic (required), OpenAI (embeddings), Granola (optional).
6. **Telegram**: a bot from @BotFather. Then the user messages it once so you
   can read their numeric id from the reply.
7. **Bot mailbox** (optional): a Gmail or Google Workspace mailbox for the bot
   (it trusts Gmail's DMARC verdict, so users' sending domains need DMARC), an
   IMAP app password, and a one-time Gmail-send consent (`bot/google_oauth_setup.py`).
8. **Money**: funding the AgentCash enrichment wallet is the user's decision and
   action. Show them the balance command and the deposit flow; never move funds.
9. **Privacy**: which addresses must never be stored (`CRM_EXCLUDED_EMAILS`).

## Order of operations (docs/SETUP.md has the commands)

1. Laptop: venv, `crm.config.json` + `.env` (doctor: config, env)
2. Laptop: Notion, `scripts/bootstrap_notion.py --parent <page>` (doctor: notion)
3. Laptop: Google consent screen (Internal, or published: Testing-mode tokens
   expire weekly) and a token per user (doctor: google)
4. Cloud: VM + managed Postgres, database firewall set to the VM first
5. VM: ship `.env`, `crm.config.json`, `secrets/`; `sudo bash deploy/install.sh`
6. VM: apply `schema/001_schema.sql`, create the read-only role (doctor: db)
7. VM: run `crm-pipeline` once and read its log, then `crm-notion-sync` once;
   check that rows appear in Notion
8. Optional: Granola, wallet, Telegram, email, MCP. The acceptance test: ask the
   agent "who did I meet last week?" and get a real answer.
9. Personalize: `docs/PERSONALIZE.md`. Interview the user; don't invent their voice.

If you have a Notion MCP connected, you can also create the views the user wants
(Dealflow board by Status, People sorted by Last Contact). The REST API can't
make views.

## When something breaks

- Unit failures land in Notion's Error Reports and in
  `journalctl -u <unit>`. Work the queue: `crm-run scripts/error_queue.py show all`.
- Pipeline logs: `/var/lib/crm/logs/pipeline-YYYY-MM.log`.
- `crm-run scripts/check_schema.py` after any Notion property change. Property
  names are API contract.
