# Notion schema

`scripts/bootstrap_notion.py` creates all of this. This page is the reference, and
the contract `scripts/check_schema.py` verifies. **Property names are API contract**:
rename a property in Notion and in the code together, or not at all.

## All Organizations (master)

| Property | Type | Writer |
|---|---|---|
| Name | title | human / bot / bridge (new rows) |
| Domain | url | human / bot; the match key after CRM ID |
| CRM ID | number | bridge only (`crm.companies.id`) |
| Description, Industry, Location, Investors | text | enrichment / human |
| Headcount, Year Founded, Total Funding (USD) | number | enrichment / human |
| Last Funding Date | date | enrichment / human |
| LinkedIn, Deck | url | enrichment / human |
| Last Meeting, Last Email, Next Meeting | date | bridge only (forward-only) |
| Source | select: Manual, Email, Telegram, Auto-sync | whoever created the row |
| People | relation ↔ All People | |
| Interactions | relation ↔ Interactions | |
| Dealflow | relation ↔ Dealflow | |

## All People (master)

| Property | Type | Writer |
|---|---|---|
| Name | title | a Notion edit (yours or the bot's) wins; bridge for new rows |
| Email | email | a Notion edit wins; never displaced by the bridge |
| Other Emails | text | bridge appends addresses it has seen |
| CRM ID | number | bridge only (`crm.persons.id`) |
| Context | text | bridge only (generated relationship summary) |
| Affiliation, Job Titles, Location | text | bridge fill-if-empty / human |
| LinkedIn | url | a Notion edit wins; bridge fill-if-empty |
| Last Contact | date | bridge only |
| Roles | multi-select | human |
| Source | select: Manual, Email, Telegram, Auto-sync | whoever created the row |
| Organizations | relation ↔ All Organizations | |
| Interactions | relation ↔ Interactions | |

## Interactions (log)

| Property | Type | Notes |
|---|---|---|
| Title | title | |
| Date | date | |
| Type | select: Meeting, Note, Email, Telegram | Type=Note rows flow back into Postgres |
| Source | select: Telegram, Email, Manual, Auto-sync, Granola sync | |
| Summary | text | |
| CRM Meeting ID | number | bridge key (`crm.meetings.id`) |
| Google Event ID | text | lets Granola notes find their meeting row |
| Granola ID | text | a row with one is never re-attached |
| Note Key | text | optional: an id from whatever created the note (your own scripts), copied to Postgres |
| Owner | person | whose interaction |
| Organizations, People | relations to the masters | |

## Dealflow (the built-in list)

| Property | Type |
|---|---|
| Name | title |
| Organization | relation → All Organizations (the entry's entity) |
| Status | select: On Radar, First Meeting, Second Meeting, Diligence, Committed, Closing, Portfolio, Passed, Lost, Tracking |
| Status Changed | date |
| Priority | select: High, Medium, Low |
| Owner | person |
| Lead Source | select: Inbound, Intro, Investor share, Portfolio, Outbound, Event |
| Pass Reason | multi-select |
| Referred By | relation → All People |
| Source | select |
| Domain, Description, Last Meeting, Next Meeting, Last Email | rollups from Organization |

The default options describe an investor's deal pipeline. Lead Source, Pass
Reason and Source options are yours to rename; the bot reads them live. Status
options are fixed, because the agent's pipeline rules name them (see
PERSONALIZE.md). Keep the property names.

## Error Reports (ops queue)

Name (title), Status (New, Investigating, Fixed, Ignored), Job (select), Source
(systemd, bot, manual, cron), Error, Signature, Host, Unit (text), Count (number),
First Seen, Last Seen (date). Rows are deduplicated by Signature: a repeat bumps
Count; a row marked Fixed that recurs files a new row (a regression).

## Your own lists

Make a database with a title property `Name`, a `Source` select, and a relation
named `Organization` (to All Organizations) or `Person` (to All People). It's
discovered automatically: the agent can list it, add to it, and filter it, and
`scripts/heal_lists.py` keeps its entries linked. Add whatever workflow fields you
want. Views (boards, filters, sorts) are made in the Notion UI.
