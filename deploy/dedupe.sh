#!/bin/bash
# Weekly dedupe (crm-dedupe.timer, under the shared writer lock):
# generate candidates -> LLM judge (cost-capped) -> persist -> route on the
# standing policy -> surface the uncertain-and-important few -> merge the rest. Every merge is snapshotted to
# crm.merge_log first and can be undone (python -m crm.person unmerge).
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT" || exit 1
. "$ROOT/deploy/env.sh"; load_dotenv "$ROOT/.env"
# shellcheck disable=SC1091
source venv/bin/activate
ART="${CRM_STATE_DIR:-/var/lib/crm}/dedupe/candidates.json"
mkdir -p "$(dirname "$ART")"
rc=0
echo "=== $(date -u +%FT%TZ) dedupe ==="
python3 -u -m crm.dedupe generate --skip-existing --out "$ART" || { echo "generate: FAILED"; rc=1; }
python3 -u -m crm.dedupe judge --candidates "$ART" --tiers T1,T2 --cost-cap 3.0 \
    || echo "judge: partial (non-fatal)"
python3 -u -m crm.dedupe persist --candidates "$ART" || { echo "persist: FAILED"; rc=1; }
python3 -u -m crm.dedupe_reroute --execute || { echo "reroute: FAILED"; rc=1; }
# Pairs left uncertain AND important go to the ops chat (a no-op without
# TELEGRAM_BOT_TOKEN + CRM_OPS_CHAT_ID); everything else was decided above.
python3 -u -m crm.dedupe notify --send || echo "notify: failed (non-fatal)"
python3 -u -m crm.dedupe apply --execute || { echo "apply: FAILED"; rc=1; }
echo "=== $(date -u +%FT%TZ) dedupe done (rc=$rc) ==="
exit $rc
