"""Granola-note helpers shared by scripts/sync_granola.py (and the bot through it).

  md_to_blocks   a Granola summary (markdown) -> Notion blocks: headings, nested
                 bullets, bold, quotes, paragraphs
  _rich_text     one line of markdown -> Notion rich text (**bold** runs, 1990-char
                 segments under Notion's 2000-char limit)
  externals      attendee addresses minus our own: the people a meeting was WITH

Stdlib + crm.config only.
"""

import os
import re
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:  # a script run directly has only scripts/ on its path
    sys.path.insert(0, _ROOT)

from crm.config import cfg  # noqa: E402  (needs the repo root on the path)


# ---- markdown -> Notion blocks ----

def _rich_text(text):
    out = []
    for part in re.split(r"(\*\*.+?\*\*)", text):
        if not part:
            continue
        bold = part.startswith("**") and part.endswith("**") and len(part) > 4
        content = part[2:-2] if bold else part
        for i in range(0, len(content), 1990):
            seg = {"type": "text", "text": {"content": content[i:i + 1990]}}
            if bold:
                seg["annotations"] = {"bold": True}
            out.append(seg)
    return out or [{"type": "text", "text": {"content": ""}}]


def md_to_blocks(md):
    """Small converter for Granola summaries: #/##/### headings, -/* bullets
    (4-space nesting, capped at depth 2), > quotes, paragraphs."""
    blocks = []
    parents = {}  # depth -> last bullet block at that depth
    for raw in md.splitlines():
        if not raw.strip():
            continue
        m = re.match(r"^(#{1,3})\s+(.*)", raw)
        if m:
            level = min(len(m.group(1)), 3)
            blocks.append({"type": f"heading_{level}",
                           f"heading_{level}": {"rich_text": _rich_text(m.group(2))}})
            parents = {}
            continue
        m = re.match(r"^(\s*)[-*]\s+(.*)", raw)
        if m:
            depth = min(len(m.group(1)) // 4, 2)
            block = {"type": "bulleted_list_item",
                     "bulleted_list_item": {"rich_text": _rich_text(m.group(2))}}
            if depth and (depth - 1) in parents:
                parent = parents[depth - 1]["bulleted_list_item"]
                parent.setdefault("children", []).append(block)
            else:
                depth = 0
                blocks.append(block)
            parents[depth] = block
            for d in list(parents):
                if d > depth:
                    del parents[d]
            continue
        if raw.lstrip().startswith(">"):
            blocks.append({"type": "quote",
                           "quote": {"rich_text": _rich_text(raw.lstrip()[1:].strip())}})
        else:
            blocks.append({"type": "paragraph",
                           "paragraph": {"rich_text": _rich_text(raw.strip())}})
        parents = {}
    return blocks


# ---- matching ----

def externals(emails):
    """The external attendees: drops anything that isn't an address, our own
    addresses (every user's, aliases included, and the bot mailbox) and our own
    organization's domains (colleagues who aren't CRM users)."""
    out = []
    for e in emails:
        e = (e or "").lower()
        if "@" not in e or cfg().is_team(e) or cfg().is_internal_domain(e):
            continue
        out.append(e)
    return out
