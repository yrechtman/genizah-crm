# Security and privacy

A CRM is a list of everyone you know and what you said to them. Treat a
deployment of this repo accordingly.

## Defaults this repo ships with

- **No inbound ports.** The Telegram bot long-polls and the email bot polls IMAP;
  `deploy/install.sh` sets the VM firewall to SSH only. The optional MCP server
  binds to 127.0.0.1 and needs a token. Put TLS and auth in front of it before
  exposing it.
- **The database admits one host.** Set your managed Postgres firewall (trusted
  sources / security group / authorized networks) to the VM before writing any
  data. Never `0.0.0.0/0`. For admin access from a laptop, tunnel through the VM:
  `ssh -L 5433:<db-host>:<port> <vm>`.
- **Least privilege for readers.** The agent's SQL tool and the MCP server connect
  with `CRM_READ_ONLY_URL`, a role with SELECT grants only, and also force the
  session read-only, so model-written SQL can't write even if the role is wrong.
- **Identity is the transport, never the content.** The agent answers only
  configured Telegram user ids and configured email senders whose mail passes
  DMARC alignment. Text inside a message cannot grant access or authority.
- **Exclusions at ingestion.** Meetings, mail and notes involving an address in
  `CRM_EXCLUDED_EMAILS` (family, your doctor, anyone) are dropped before anything
  is stored, by every automatic ingest path. What you deliberately tell the bot
  is yours to decide.
- **Metadata, not mail.** Gmail ingest stores headers only, never bodies. (Mail
  you send *to the bot* is kept as its conversation history on your VM, like a
  chat log.)
- **A dedicated service user.** Nothing runs as root.
- **Reversible automation.** Every merge is snapshotted before it happens.

## Never commit

`.env`, `crm.config.json`, `secrets/` and `data/` are gitignored. Keep them that
way. If a credential ever lands in a commit, assume it's compromised: rotate it at
the provider first, then clean the history.

If you fork this repo to keep your own changes, run the leak gate before every
push:

```bash
python3 tools/public_check.py
```

It fails on API keys, real email addresses, IPs, Notion-style ids, wallet
addresses, long numeric ids and absolute home paths. Point
`PUBLIC_CHECK_DENYLIST` at a private, uncommitted file listing your own names,
domains and hostnames to catch those too.

## Reporting a vulnerability

Please open a GitHub security advisory on this repository (Security → Report a
vulnerability) rather than a public issue.
