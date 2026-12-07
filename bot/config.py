"""Bot-side config shim. Every bot module imports this first.

It puts the repo root and scripts/ on sys.path (systemd already sets
PYTHONPATH=<root>:<root>/scripts; this covers a REPL or a dev run), so `crm.*` and
the Notion helpers import from the one venv, and re-exports the instance config.
Importing crm.config loads the repo's .env without overriding anything already set.
Nothing instance-specific lives here: identity is crm.config.json, secrets are .env.
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _path in (os.path.join(ROOT, "scripts"), ROOT):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from crm.config import cfg, load_env  # noqa: E402,F401  (import loads .env)
