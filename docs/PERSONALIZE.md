# Personalize it

The template ships with no one's voice, opinions or process. A CRM gets good
when it knows how *you* work, and that part is yours to add. Everything below is
data or markdown: no code changes needed.

If a coding agent is helping you, have it **interview you** for each section and
write what you say, in your words. It shouldn't invent a voice or a process for
you.

## 1. Writing guides (how the agent writes as you)

`bot/skills/<guides>/<name>.md`, where `<guides>` is the folder named in your
user entry in `crm.config.json`. The agent loads a guide by name when you ask for
that kind of writing ("draft a follow-up to Jane", "write the intro").
`bot/skills/example/follow-up-email.md` shows the format: voice rules, structure,
and a couple of short examples.

Good guides come from your own sent mail. Paste 5–10 real examples of one kind of
email you send often (follow-ups, intros, declines, updates), and have an agent
pull out the patterns: length, openers, sign-off, what you never say. Keep the
examples in the guide. They teach more than the rules do. Then correct drafts as
you use them and fold the corrections back in.

Writing guides are personal: keep them in your own fork or a private repo. Don't
publish them.

## 2. Lessons (corrections the agent remembers)

When the agent gets something wrong, tell it. It records a lesson in
`crm.lessons`, scoped to you (or `shared` for everyone) and to a kind of ask, and
reads the relevant ones on every turn. Ask "what lessons do you have?" to review
them, and "forget the one about X" to retire one. This is the main way it
improves. Prefer it to editing prompts.

## 3. Your pipeline

The Dealflow list's Lead Source and Pass Reason options are plain Notion selects:
rename and reorder them to match your process. The agent reads them live.

Status is different: the agent's pipeline rules name its stages (new deals start
at On Radar, a pass moves to Passed), so its options are fixed. Rename a stage in
`bot/agent.py`, `bot/crm_tools.py` and `bot/email_bot.py` together with Notion, or
not at all. Keep every property *name* too (they're API contract).

Don't need a deal pipeline? Run `scripts/bootstrap_notion.py --no-dealflow` (or
clear `notion.dealflow_db`) and the pipeline tools turn off. Add your own lists instead (any database with a `Person` or
`Organization` relation to a master; see NOTION_SCHEMA.md).

## 4. Meeting categories

`crm.category_map` maps Google Calendar colors to categories (startups,
portfolio, investors, personal...). Set `calendar_colors: true` on the one user
whose colors count, then edit the rows to match how you color your calendar:

```sql
UPDATE crm.category_map SET category = 'customers', display_name = 'Customers' WHERE color_id = '5';
```

## 5. What gets enriched and summarized

- `CRM_EXCLUDED_EMAILS`: people who must never be stored.
- `team_domains`: your colleagues, who are never "relationships".
- The relationship-context prompt (`crm/person_context.py`) and the enrichment
  judge prompts (`crm/prompts/`) are generic. Tune them if your world is
  specialized (e.g. academics, artists, operators), but keep the rule that the
  judge accepts a profile only with corroboration.

## 6. The agent's standing instructions

`bot/agent.py` builds the system prompt from your config. For durable
preferences ("always CC my assistant", "say 'customer', never 'client'"),
use a lesson first. Edit the prompt only for structural changes,
and keep it about behavior, not about specific people.
