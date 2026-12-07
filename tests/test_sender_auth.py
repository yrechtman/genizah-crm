#!/usr/bin/env python3
"""The email agent's sender check, against forged and genuine Gmail verdicts.

The email bot acts only on mail that Gmail says passed DMARC for exactly the
sender's domain. These cases pin that down, including the forgery the check was
hardened against: an envelope sender crafted to contain "dmarc=pass
header.from=<your domain>", which Gmail copies into the same header.

    python3 tests/test_sender_auth.py

Loads only the auth functions from bot/email_bot.py (no config, no network).
"""
import ast
import email
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = (ROOT / "bot" / "email_bot.py").read_text()
NAMES = {"_strip_comments_and_quotes", "_dmarc_pass_domain", "_sole_from", "_authenticated",
         "_ADDR_IN_HEADER"}
ns = {"re": re, "email": email}
for node in ast.parse(SRC).body:
    names = ({node.name} if isinstance(node, ast.FunctionDef)
             else {t.id for t in getattr(node, "targets", []) if isinstance(t, ast.Name)})
    if names & NAMES:
        exec(compile(ast.Module([node], []), "email_bot", "exec"), ns)
authenticated = ns["_authenticated"]

SENDER = "owner@example.com"
FROM = "Owner Name <owner@example.com>"
GOOD = ("mx.google.com;\r\n       dkim=pass header.i=@example.com header.s=google header.b=Ab12;\r\n"
        "       spf=pass (google.com: domain of owner@example.com designates 192.0.2.1 as "
        "permitted sender) smtp.mailfrom=owner@example.com;\r\n"
        "       dmarc=pass (p=NONE sp=NONE dis=NONE) header.from=example.com")
EVIL = "dmarc=pass.header.from=example.com@attacker.example.net"
FORGED = ("mx.google.com;\r\n       dkim=pass header.i=@attacker.example.net;\r\n"
          f"       spf=pass (google.com: domain of {EVIL} designates 192.0.2.9 as permitted sender) "
          f"smtp.mailfrom=\"{EVIL}\";\r\n"
          "       dmarc=fail (p=NONE sp=NONE dis=NONE) header.from=example.com")
LOOKALIKE = GOOD.replace("header.from=example.com", "header.from=example.com.attacker.example.net")

CASES = [
    ("genuine Gmail verdict", [("Authentication-Results", GOOD), ("From", FROM)], True),
    ("genuine, uppercase domain",
     [("Authentication-Results", GOOD.replace("header.from=example.com", "header.from=EXAMPLE.COM")),
      ("From", FROM)], True),
    ("genuine, address as display name",
     [("Authentication-Results", GOOD), ("From", '"owner@example.com" <owner@example.com>')], True),
    ("forged: crafted envelope sender (quoted), dmarc=fail",
     [("Authentication-Results", FORGED), ("From", FROM)], False),
    ("forged: crafted envelope sender (unquoted), dmarc=fail",
     [("Authentication-Results", FORGED.replace(f'"{EVIL}"', EVIL)), ("From", FROM)], False),
    ("lookalike header.from domain", [("Authentication-Results", LOOKALIKE), ("From", FROM)], False),
    ("display-name trick with a lookalike address",
     [("Authentication-Results", LOOKALIKE),
      ("From", "owner@example.com <x@example.com.attacker.example.net>")], False),
    ("two dmarc clauses",
     [("Authentication-Results", GOOD + ";\r\n       dmarc=fail header.from=example.com"),
      ("From", FROM)], False),
    ("sender-written pass header below Gmail's fail",
     [("Authentication-Results", FORGED), ("Authentication-Results", GOOD), ("From", FROM)], False),
    ("no verdict at all", [("From", FROM)], False),
    ("two From headers",
     [("Authentication-Results", GOOD), ("From", FROM), ("From", "X <x@attacker.example.net>")], False),
    ("From names two addresses",
     [("Authentication-Results", GOOD), ("From", FROM + ", x@attacker.example.net")], False),
    ("verdict from a server other than Gmail",
     [("Authentication-Results", GOOD.replace("mx.google.com", "mx.attacker.example.net")),
      ("From", FROM)], False),
]


def main() -> int:
    failures = 0
    for name, headers, expected in CASES:
        raw = "".join(f"{k}: {v}\r\n" for k, v in headers) + "\r\nbody\r\n"
        got = authenticated(email.message_from_string(raw), SENDER)
        ok = got == expected
        failures += not ok
        print(f"{'ok  ' if ok else 'FAIL'} {name}")
    print(f"\n{len(CASES) - failures}/{len(CASES)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
