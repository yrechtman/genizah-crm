# Architecture

![The sync contract](architecture-sync.svg)

## Shape

**Notion for humans, Postgres for machines.** Notion is where you read, edit and
work your pipeline. Postgres (with pgvector) is the machine system of record:
everything ingested, enriched, deduped and embedded lives there. An hourly bridge
keeps the two in step under a strict rule: **every field has exactly one writer.**

```
 Google Calendar ─┐                         ┌─────────────── Notion ───────────────┐
 Gmail (metadata)─┼─► crm/ ingest ─┐        │ All Organizations   All People        │
 Granola notes ───┘                │        │ Interactions        Dealflow + lists  │
                                   ▼        │ Error Reports                         │
            ┌──────── Postgres + pgvector ─────────┐  ▲  hourly bridge             │
            │ persons · contacts · companies       │──┼─► crm/notion_sync.py ◄──────┘
            │ meetings · attendees · meeting_notes │  │   push machine facts, poll
            │ emails · merge_log · lessons         │  │   human edits, heal ids
            └──────────────────────────────────────┘  │
               ▲ enrichment waterfall (paid per call)  │
               ▲ weekly dedupe (LLM judge, reversible) │
               ▲ embeddings (people, notes, companies) │
                                                       │
     Telegram ─┐                                       │
     Email ────┴─► bot/ (one Claude agent, ~30 tools) ─┘ reads Postgres read-only,
                                                         writes Notion + lessons
```

One small VM runs everything on systemd timers. Nothing listens on a public port:
the Telegram bot long-polls, the email bot polls IMAP, every other job is outbound.
The database firewall admits only that VM.

## Data model

**Postgres (`schema/001_schema.sql`).** `persons` is one row per human; `contacts`
holds email addresses (many per person; a new address mints a thin person via
trigger unless it already has one). `companies` are keyed by domain. `meetings` +
`attendees` come from calendars, with `owner_email` recording whose calendar;
`meeting_notes` holds Granola notes and notes written in Notion; `note_links` says
which people and companies a note is about. `emails` + `email_participants` are
Gmail **metadata only** (no bodies) for messages that touch known contacts.
`merge_candidates` / `merge_log` drive dedupe, and every merge is snapshotted
first. `lessons` is what you taught the agent. The `people` view joins it all with
meeting/email counts from two materialized views refreshed after each ingest.

**Notion (`docs/NOTION_SCHEMA.md`).** Two master registries hold each entity once:
All Organizations and All People. **Lists are separate databases**: a list row is
an *entry*, a relation to one master record plus the list's own workflow fields
(Status, Priority, Owner) and rollups that show the master's facts. Adding to a
list creates an entry; the master record is untouched. Dealflow is the built-in
list; any database you create with a relation named `Organization` or `Person`
pointing at a master is discovered as a list automatically (`scripts/crmlists.py`).
Interactions (meetings, notes, emails, bot messages) relate to the masters.

**Identity.** Postgres mints the keys: a person's `CRM ID` in Notion is
`crm.persons.id`, an org's is `crm.companies.id`. Matching is CRM ID first, then
email (people) or domain (orgs). The bridge writes the id back onto rows created by
hand or by the bot within one poll.

## The bridge: one writer per field

`crm/notion_sync.py`, hourly, under the same lock as ingest.

- **Postgres owns** freshness (Last Meeting, Last Email, Last Contact, Next
  Meeting; forward-only), enrichment fields on people (LinkedIn, Job Titles,
  Affiliation, Location, extra addresses), **fill-if-empty only**, never an
  overwrite, and the primary Email is never displaced; `Context`, a generated
  relationship summary; and Interactions rows for meetings, keyed on
  `CRM Meeting ID`, adopting rows that already exist instead of duplicating them.
  A new page is created only for someone you met or wrote to.
- **Notion owns** Status, Priority, Owner, list membership, manual rows, notes and
  page bodies. The bridge never writes them.
- **Notion edits win** on Name / Email / LinkedIn, judged per field: the bridge
  keeps a hash of each field as it last saw it, and a field that changed since is
  a correction, whether you typed it or told the bot. Who last touched the page
  can't decide this: the bridge's own writes (Last Contact, Context) and a bot's
  Owner change would replace you as the last editor. The bridge never makes a
  false edit, because on an existing page it writes these fields only with
  Postgres's own value.
- **Healing**: a stale CRM ID (the person was merged away) re-resolves by email
  and is restamped in place; one person on two pages becomes a reversible
  page-merge (`scripts/dupes.py`) or a row in the Error Reports queue.
- **Notes flow back**: Type=Note rows in Interactions become `meeting_notes`
  (source `notion`), so what you write in Notion is embedded and searchable.

## Enrichment waterfall

Only people you met or wrote to are enriched. Each rung is tried at most once per
person and stamped (`agentcash_attempted_at`, `raw->'exa_judge'`), so spend is
self-limiting. Calls are paid per request from an
[AgentCash](https://agentcash.dev) wallet over x402: no vendor accounts or API
keys, and a wallet floor stops paid work when it runs low.

1. **Minerva** (people data, batched)
2. **Exa search + an LLM judge** that accepts a profile only with corroboration,
   which catches the people the identity graphs miss
3. **Company firmographics** for domains you've met with

Then `crm/person_context.py` writes a short relationship summary per person
(hash-gated: it runs only when their data changed), and `crm/embed.py` embeds
people, notes and companies for semantic search.

## Dedupe

`crm/dedupe.py` and `crm/dedupe_reroute.py`, weekly. Candidate tiers: **T1** two
people with the same LinkedIn profile; **T2** a shared name plus a shared domain or
email; **T3** a shared name plus overlapping titles. The weekly run has a cheap
model judge every T1 and T2 pair in batches under a hard cost cap; T3 pairs only
meet on a name, so they are judged only when you ask (`--tiers T3`). A stronger
"skeptic" model then re-judges the pairs that aren't clear-cut, with richer
evidence (both people's meetings, mail and work history). A standing policy routes
the verdicts: a confident yes is merged, a confident no is rejected, and what's
left is parked. Only pairs that are still uncertain **and** important (people you
meet often) are sent to you, with the command to merge them. There is no review
queue to babysit. The thresholds are constants at the top of
`crm/dedupe_reroute.py`. Every merge snapshots both rows to `crm.merge_log` first,
and `python -m crm.person unmerge <dropped id>` reverses it.

## The agent

`bot/agent.py`, behind `bot/telegram_bot.py` and `bot/email_bot.py`.

![One bot turn](architecture-turn.svg)

- **Identity is the transport.** Telegram user ids and email senders map to a
  configured user (email additionally requires DMARC alignment); everyone else is
  ignored. Nothing in a message body can grant access.
- **The model proposes, code decides.** A first pass runs at low effort. Code then
  checks: did the write land? Did the agent flag itself unsure? Is it about to ask
  a question, or did a change request produce no change? Only if something trips
  does a second pass run at high effort. Code decides what is sent.
- **Lessons** (`crm.lessons`) load on every turn: corrections become scoped rules,
  not prompt edits. **Writing guides** (`bot/skills/<user>/`) are markdown the agent
  loads by name.
- Reads go to Postgres through a read-only role and session; writes go to Notion
  (the one exception is the lessons store, `crm.lessons`).
  Merges are reversible. Failures are filed to Error Reports with a traceback and
  no message content.

## Operations

`deploy/install.sh` installs a dedicated `crm` user, a venv and the systemd units:

| Unit | When | What |
|---|---|---|
| `crm-pipeline.timer` | 6×/day | ingest → enrich → context → embed → stats (`deploy/pipeline.sh`) |
| `crm-notion-sync.timer` | hourly | the bridge |
| `crm-notion-upkeep.timer` | 3-hourly | heal list entries (link orphans, mirror titles), refresh each page's relationship history |
| `crm-dedupe.timer` | weekly | detect → judge → route → merge (`deploy/dedupe.sh`) |
| `crm-granola-notion.timer` | 6-hourly | attach Granola summaries to Notion Interactions |
| `crm-reminders.timer` | 5 min | deliver due reminders |
| `crm-telegram` / `crm-email` | always | the agent |
| `crm-mcp` (optional) | always | MCP server over the CRM: read-only, except it can record lessons |

Every scheduled writer takes one shared lock, so exactly one runs at a time. A failed unit
alerts Telegram (`CRM_OPS_CHAT_ID`) and/or email, and files a deduplicated row in
the Notion Error Reports queue (`python3 scripts/error_queue.py show all`).

## Design decisions worth stealing

- **One writer per field.** Two writers on one field is a bug with a delay.
- **Postgres mints ids.** Notion page ids are not identity; `CRM ID` is.
- **Fill-if-empty for machine facts about humans.** Enrichment never overwrites
  what a person typed.
- **Spend is stamped, not budgeted.** Every paid attempt is recorded on the row it
  was for, so a re-run can't pay twice.
- **Every merge is a snapshot first.** If you can't undo it, don't automate it.
- **Elevate only what is uncertain AND important.** Everything else is decided by
  policy, or nobody reads the queue.
- **A cheap pass, a deterministic check, an expensive pass only on doubt.** The same
  shape everywhere a model judges: dedupe, enrichment, the agent.
- **Exclusions at ingestion.** Addresses in `CRM_EXCLUDED_EMAILS` are dropped by
  every automatic ingest path (calendar, Gmail, Granola, Granola → Notion, the
  bridge): a filter that runs later has already leaked.
