#!/usr/bin/env python3
"""Import every module against the pinned dependencies, with a throwaway config.

Catches what `compileall` can't: a renamed SDK symbol, a missing dependency, a
module that breaks at import time. Needs `pip install -r requirements.txt`; makes
no network or database calls (clients are created, never used).

    python3 tests/import_all.py
"""
import importlib
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LAYERS = ("crm", "scripts", "bot")
# Command-line tools that do their work at import time, not library modules.
SKIP = {"bootstrap_notion", "doctor", "check_schema"}


def fixture_env(tmp: Path) -> None:
    conf = json.loads((ROOT / "crm.config.example.json").read_text())
    conf["notion"] = {k: f"00000000-0000-4000-8000-{i:012d}"
                      for i, k in enumerate(conf["notion"], 1)}
    path = tmp / "crm.config.json"
    path.write_text(json.dumps(conf))
    os.environ.update({
        "CRM_CONFIG": str(path),
        "CRM_STATE_DIR": str(tmp / "state"),
        "NOTION_TOKEN": "test",
        "DATABASE_URL": "postgresql://test@127.0.0.1/test",
        "CRM_READ_ONLY_URL": "postgresql://test@127.0.0.1/test",
        "ANTHROPIC_API_KEY": "test",
        "OPENAI_API_KEY": "test",
    })


def main() -> int:
    tmp = Path(tempfile.mkdtemp())
    fixture_env(tmp)
    sys.path[:0] = [str(ROOT), str(ROOT / "scripts"), str(ROOT / "bot")]
    fails = 0
    for layer in LAYERS:
        for f in sorted((ROOT / layer).glob("*.py")):
            name = f.stem
            if name == "__init__" or name in SKIP:
                continue
            mod = f"crm.{name}" if layer == "crm" else name
            try:
                importlib.import_module(mod)
            except BaseException as e:  # SystemExit from a config check counts too
                fails += 1
                print(f"FAIL {mod}: {type(e).__name__}: {str(e).splitlines()[0][:200] if str(e) else ''}")
    print(f"import_all: {'clean' if not fails else f'{fails} module(s) failed'}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
