"""Strip markdown from bot replies, because every channel we send on is literal text.

Telegram sendMessage without parse_mode and our mail replies (set_content, plain
text) both render the characters they're given. A model that writes
`**jane@example.com**` therefore ships the asterisks, and on a phone that's not
just ugly: the client's autolink stops at the `*`, so tapping the address to copy
it either fails or drags the markers along — which is the whole point of asking a
bot for an email address.

The prompts ask for plain text; this is the belt to the prompt's suspenders, applied at the
delivery boundary so every sender (Telegram replies, off-turn delivery, mail via
`set_mail_body`, which keeps **bold** as real HTML bold) gets it without remembering to.
Conservative by design — it removes markers, never content, and leaves anything
ambiguous alone:

  **bold** __bold__ `code` ```fences``` #headers  -> unwrapped
  [text](url)                                     -> "text (url)", or just the url
  *italic* _italic_                               -> unwrapped only when unambiguous,
                                                     so 3 * 4, a *.py glob, and
                                                     snake_case names survive intact

Bullets ("- x", "* x") stay: they read fine as text and carry list structure.
"""

import re

_FENCE = re.compile(r"^[ \t]*```[^\n]*\n?", re.M)      # fence lines, keep the code
_HEADER = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+", re.M)  # "## Heading" -> "Heading"
_BOLD = re.compile(r"\*\*(?=[^\s])(.+?)(?<=[^\s])\*\*", re.S)
# `__bold__` gets word-boundary guards that `**bold**` doesn't need, so `snake__case`
# mid-word survives. A standalone `__dunder__` is indistinguishable from bold and
# loses its underscores — a fair trade in a chat reply.
_BOLD_ = re.compile(r"(?<![\w*_])__(?=[^\s_])(.+?)(?<=[^\s_])__(?![\w*_])", re.S)
_CODE = re.compile(r"``?(?=[^\s`])([^`\n]+?)(?<=[^\s`])``?")
_LINK = re.compile(r"\[([^\]\n]+)\]\(\s*(<?)([^)\s]+)\2\s*\)")
# One-char emphasis, tightly fenced: the marker must open at a word boundary, wrap
# non-space content on a single line, and close at one. That spares `3 * 4`,
# `*.py`, and `some_var_name` (no boundary before the underscore) while still
# catching the *italic* a model actually writes.
_ITALIC = re.compile(r"(?<![\w*_])([*_])(?=[^\s*_])([^*_\n]+?)(?<=[^\s*_])\1(?![\w*_])")
# ...and even then, never inside a URL or an address: `/_drafts_/` in a path is a path,
# and mangling the one thing the reply exists to hand over is the bug we're fixing.
_ATOMIC = re.compile(r"(?:https?://|www\.)\S+|[\w.+-]+@[\w-]+\.[\w.-]+")


def _sub_outside_urls(pattern, repl, text):
    """Apply a substitution to everything except URLs and email addresses."""
    out, last = [], 0
    for m in _ATOMIC.finditer(text):
        out += [pattern.sub(repl, text[last:m.start()]), m.group(0)]
        last = m.end()
    out.append(pattern.sub(repl, text[last:]))
    return "".join(out)


def _link(m):
    text, url = m.group(1).strip(), m.group(3)
    # A bare autolink is the common case ([jane@example.com](mailto:...)); showing
    # it twice is noise, and the client links the address on its own.
    if text == url or url in (f"mailto:{text}", f"tel:{text}") or url.rstrip("/") == text.rstrip("/"):
        return text
    return f"{text} ({url})"


def strip_markdown(text):
    """Markdown markers -> the text they were wrapping. Safe on plain text."""
    if not text:
        return text
    out = _FENCE.sub("", text)
    out = _LINK.sub(_link, out)
    out = _BOLD.sub(lambda m: m.group(1), out)
    out = _BOLD_.sub(lambda m: m.group(1), out)
    out = _CODE.sub(lambda m: m.group(1), out)
    out = _sub_outside_urls(_ITALIC, lambda m: m.group(2), out)
    return _HEADER.sub("", out)


def set_mail_body(out, text):
    """An EmailMessage body: the plain part stripped of markers, plus an HTML twin when
    the text uses **bold**. What people copy out of mail replies gets pasted into their
    own email (a draft's bolded company names, say), so mail bold has to be real, not
    asterisks."""
    from html import escape
    out.set_content(strip_markdown(text))
    if text and _BOLD.search(text):
        html = _BOLD.sub(r"<b>\1</b>", escape(text, quote=False))
        out.add_alternative(f'<div style="white-space: pre-wrap">{html}</div>', subtype="html")
