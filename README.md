# genizah

[![checks](https://github.com/yrechtman/genizah-crm/actions/workflows/checks.yml/badge.svg)](https://github.com/yrechtman/genizah-crm/actions/workflows/checks.yml)

**A personal CRM that takes action.** Forward it a deal and it's on your pipeline,
founders linked. BCC it on a pass and the deal is marked passed, with the reason.
Ask who you know at a company and it answers from your real meetings and mail. Tell
it to log a note, remind you next week, or send the thread a few intro ideas, and
it does.

Notion is the interface for humans, Postgres is the system of record for machines,
and one Claude agent does the work, on Telegram and email.

*By Yoni Rechtman: [99% Derisible](https://99d.substack.com) · [X](https://x.com/yrechtman) · [LinkedIn](https://www.linkedin.com/in/yonirechtman)*

> A *genizah* is the storeroom where a synagogue keeps worn-out texts it may never
> throw away. Keeping things is the easy part. This one acts on them.

Underneath, it ingests your calendar, Gmail metadata and Granola notes; enriches
the people you actually meet through a pay-per-call waterfall; dedupes them weekly
with an LLM judge whose every merge can be undone; embeds people, notes and
companies for semantic search; and keeps Notion in sync hourly under a
one-writer-per-field contract. You keep working in Notion. The machine keeps it
fresh.

This is the reference implementation behind
[the genizah post on 99% Derisible](https://99d.substack.com/p/genizah). It was
extracted from a working personal deployment and generalized, so expect to adapt
it rather than run it untouched.

![Sync contract](docs/architecture-sync.svg)

## What you get

- **Notion workspace**: All Organizations, All People, Interactions, a Dealflow
  pipeline, an Error Reports queue, and any lists you add (discovered
  automatically). One command creates them: `scripts/bootstrap_notion.py`.
- **Machine layer** (`crm/`): Google Calendar + Gmail metadata + Granola ingest;
  an enrichment waterfall (Minerva → Exa + LLM judge → company firmographics)
  paid per call from an AgentCash wallet; relationship summaries; pgvector
  embeddings; weekly dedupe with reversible merges; the hourly Notion bridge; an
  optional MCP server so Claude apps can query the CRM (read-only, except lessons).
- **The agent** (`bot/`): one Claude loop behind Telegram and email. It finds and
  updates people and companies, logs notes, works the pipeline, searches
  everything semantically, runs read-only SQL, sets reminders, and learns from
  your corrections. A cheap first pass, deterministic checks in code, and a deep
  pass only when something looks off.
- **Ops** (`deploy/`): one installer for a fresh Ubuntu VM, systemd timers, a
  shared writer lock, failure alerts to Telegram/email, and an Error Reports queue
  in Notion.

## What it costs to run

A small VM (2 vCPU / 4 GB is plenty), a small managed Postgres with pgvector,
Claude API usage for the agent and judges, a few cents of OpenAI embeddings, and
enrichment at a few cents per person, only for people you met or wrote to,
attempted once each. There are no SaaS seats.

Two choices drive the bill. Claude: the agent answers on a fast model and escalates
to the strongest one (`CRM_REVIEW_MODEL`) only when its checks find doubt; point
both at cheaper models in `.env` to trade quality for cost. Enrichment: it pays per
lookup from an [AgentCash](https://agentcash.dev) wallet holding USDC (a dollar
stablecoin) on Base. With no wallet, enrichment is skipped and everything else runs.

## Get started

The fastest path: clone it, open it in a coding agent (Claude Code, Codex, or
another), and say "set this up for me". [AGENTS.md](AGENTS.md) is the agent's
playbook. It works the setup in order, asks you only for the things only you can
do (accounts, keys, consent screens, funding), and loops on
`python3 scripts/doctor.py` until every check is green.

By hand:

1. Read [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) (ten minutes).
2. Follow [docs/SETUP.md](docs/SETUP.md): config → Notion → Postgres → Google
   OAuth → VM install → bots → enrichment wallet.
3. Make it yours: [docs/PERSONALIZE.md](docs/PERSONALIZE.md). It ships with no one's
   voice or process. You add your writing guides, your pipeline stages and your
   corrections.

## Layout

```
AGENTS.md       setup playbook for a coding agent (CLAUDE.md points here)
crm/            machine layer: ingest, enrichment, dedupe, embeddings, Notion bridge, MCP
  config.py     the ONE place instance identity lives (reads crm.config.json + .env)
bot/            the agent: Telegram + email front ends, tools, lessons, reminders
  skills/       writing guides the agent loads by name (markdown; yours to write)
scripts/        bootstrap_notion.py (creates the Notion side), doctor.py (setup checks),
                check_schema.py, and the Notion helpers: API client, list discovery,
                list healing, page dedupe, error queue, Granola → Notion
schema/         Postgres schema (apply once; later changes as numbered files)
deploy/         install.sh, pipeline + dedupe runners, systemd units, alerting
docs/           architecture, setup, Notion schema, personalization
tests/          what CI runs on every push: every module imports against the pinned
                dependencies, plus security tests (email sender check, read-only SQL
                guard, forwarded mail), plus which Notion edits reach Postgres. The
                rest of the bridge and dedupe have no unit tests yet; they were
                checked end to end on a fresh VM.
tools/          public_check.py, the leak gate for forks
```

Nothing instance-specific is hard-coded: people, addresses, domains and Notion
ids live in `crm.config.json`, and secrets live in `.env`. Both are gitignored.

## Privacy

See [SECURITY.md](SECURITY.md). Short version: no inbound ports, the database
admits only your VM, readers use a read-only role, Gmail ingest stores headers but
never bodies, and excluded addresses are dropped at ingestion.

## Author

Built by Yoni Rechtman: [99% Derisible](https://99d.substack.com) ·
[X](https://x.com/yrechtman) · [LinkedIn](https://www.linkedin.com/in/yonirechtman).
It started as his own CRM; this is the version you can make yours.

## License

MIT. See [LICENSE](LICENSE).
