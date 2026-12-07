"""argv prefix for the agentcash CLI, shared by every paid-call module.

AgentCash pays each API call (x402) out of a USDC wallet that the operator
creates and funds with the CLI itself (`agentcash balance`, its deposit link).
Nothing in this repo holds a wallet key or address: the CLI keeps its own.

An `agentcash` executable on PATH wins. That is the place for a wrapper that
queues runs machine-wide, so parallel sweeps wait their turn instead of running
a small box out of memory. /usr/local/bin is searched explicitly because cron's
minimal PATH leaves it out. Anywhere else, the CLI runs through npx.
"""

import os
import shutil

_CLI = shutil.which("agentcash", path=os.pathsep.join(
    [os.environ.get("PATH", ""), "/usr/local/bin"]))
# Pinned: this CLI holds the wallet's key, so it should never change underneath you
# on a cron run. Bump deliberately (AGENTCASH_VERSION in .env) after reading the changelog.
VERSION = os.environ.get("AGENTCASH_VERSION", "0.17.1")
AGENTCASH = [_CLI] if _CLI else ["npx", "--yes", f"agentcash@{VERSION}"]
