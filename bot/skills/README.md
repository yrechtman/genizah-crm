# Writing guides

A writing guide is a short markdown file that teaches the bot how one person writes or runs
something they do often: a follow-up note, a weekly update, an interview method. The bot
follows the guide over its own instincts and writes from it plus the CRM context it looks up
(the company, the meetings, the notes).

## Where guides live

    bot/skills/<slug>/<name>.md     one person's guides
    bot/skills/<name>.md            shared guides, for everyone

`<slug>` is a user's `guides` value in `crm.config.json`:

    {"email": "alex@example.com", "name": "Alex Example", "guides": "example"}

so Alex's guides are `bot/skills/example/*.md`. `<name>` (the file name without `.md`) is
what the bot calls the guide: letters, digits, `-` and `_`. This README is never a guide.

## How the bot uses them

- Every turn, the system prompt lists the guides the person talking can load, by name and
  description (`bot/agent.py` builds this index).
- When an ask matches a description, the bot calls its `writing_guide` tool
  (`bot/crm_tools.py`) with the name, gets the full text, looks up the CRM context, and
  writes the draft. It never sends a draft on its own.
- Lookup order for a name: your own directory, then the shared guides, then each
  teammate's directory. So your own copy always wins. A teammate's guide you have no copy
  of is still listed, marked as theirs; when it's used, the bot says whose it is and, for a
  voice guide, asks whether to write in their voice or in yours.
- Edits to descriptions show up in the index on the next turn; the guide text itself is
  read once per process, so restart the bots after editing a guide's body.

## File format

    ---
    description: One line saying what the guide is for and when to use it.
    review: false
    ---
    # Title
    ...the guide itself...

The front matter is optional:

- `description`: the line the bot sees in its index every turn. Write it as triggers
  ("Use when asked to follow up after a meeting, ..."). Without it, the first heading is used.
- `review`: `true` gives every draft written from this guide a second, deep pass that
  re-checks it against the guide before it is returned. Worth the cost for long, rule-heavy
  deliverables; leave it off for short notes.

## Writing a good guide

- Voice: what the writing sounds like, words to use and words to avoid, the sign-off.
- Structure: the parts, in order, with rough lengths.
- Hard rules: what must always or never appear.
- Examples: two or three real ones beat a page of description.
- When a draft comes back wrong, fix the guide (or teach the bot a lesson) instead of
  correcting each draft by hand.
- Deep-work jobs that feel recurring end with a `PLAYBOOK:` line, kept in the deep-work
  state directory's `proposals.jsonl`: a good source of guides worth writing.

Guides are committed with the repo. If your repository is public, keep real names, real
emails and anything private out of them.

`example/follow-up-email.md` shows the format.
