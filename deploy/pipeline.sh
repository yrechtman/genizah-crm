#!/bin/bash
# The machine layer's scheduled run (crm-pipeline.timer, six times a day):
#   ingest (calendar, gmail metadata, granola) -> enrichment waterfall ->
#   relationship context -> embeddings -> per-person stats.
#
# Each step is capped and isolated: a failed step is logged and alerted, and the
# run carries on, because a calendar outage shouldn't stop enrichment. One flock
# is shared with the Notion bridge and dedupe, so exactly one writer runs at a time.
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT" || exit 1
STATE="${CRM_STATE_DIR:-/var/lib/crm}"
mkdir -p "$STATE/logs"
LOG="$STATE/logs/pipeline-$(date -u +%Y-%m).log"
exec >>"$LOG" 2>&1

exec 200>/var/lock/crm-sync.lock
flock -w 900 200 || { echo "$(date -u +%FT%TZ) skip: another writer held the lock for 15 min"; exit 0; }

. "$ROOT/deploy/env.sh"; load_dotenv "$ROOT/.env"
export PATH="$PATH:/snap/bin"   # node/npx from the snap (deploy/install.sh)
# shellcheck disable=SC1091
source venv/bin/activate

RUN_START=$(($(wc -l < "$LOG") + 1))   # this run's first log line, for the failure report
echo; echo "=== $(date -u +%FT%TZ) pipeline starting ==="
FAILED=()
STEP_TIMEOUT="${CRM_STEP_TIMEOUT:-3600}"   # only catches a hang; a normal step takes seconds
run() {  # run <label> <module> [args...]
    local label="$1"; shift
    echo; echo "--- $label ---"
    if timeout -k 30 "$STEP_TIMEOUT" python3 -u -m "$@"; then
        echo "$label: ok"
    else
        local rc=$?
        [ "$rc" = 124 ] && echo "$label: timed out after ${STEP_TIMEOUT}s"
        echo "$label: FAILED (exit $rc)"
        FAILED+=("$label")
    fi
}

# 1. Ingest. Every user with "google": true in crm.config.json is synced.
run "calendar" crm.gcal_ingest
run "gmail metadata" crm.gmail_ingest
# Granola after calendars: a note is linked to its meeting once, at insert, by
# calendar event id, so the meeting row has to exist first.
if [ -n "${GRANOLA_API_KEY:-}" ]; then run "granola" crm.granola_ingest; fi

# 2. Enrichment waterfall, paid per call from the AgentCash wallet (x402).
#    Only people you met or wrote to are ever enriched; each person is attempted
#    once per rung and stamped, so spend is self-limiting. Skipped when the
#    wallet is missing or below the floor.
# Pinned (crm/agentcash_cli.py): the CLI holds the wallet key; bump AGENTCASH_VERSION deliberately.
AGENTCASH="${AGENTCASH_CMD:-npx --yes agentcash@${AGENTCASH_VERSION:-0.17.1}}"
WALLET_MIN_USD="${CRM_WALLET_MIN_USD:-0.50}"
WALLET_OK=0
if [ -f "$HOME/.agentcash/wallet.json" ] && command -v npx >/dev/null 2>&1; then
    BAL=$(timeout 180 $AGENTCASH balance 2>/dev/null \
          | python3 -c 'import sys,json; print(json.load(sys.stdin)["data"]["balance"])' 2>/dev/null || echo "")
    if [ -n "$BAL" ] && python3 -c 'import sys; sys.exit(0 if float(sys.argv[1]) >= float(sys.argv[2]) else 1)' "$BAL" "$WALLET_MIN_USD" 2>/dev/null; then
        WALLET_OK=1
        echo "wallet: \$$BAL"
    else
        echo "wallet: ${BAL:-unreadable}, below \$$WALLET_MIN_USD; paid enrichment skipped"
        STAMP="$STATE/wallet-low-alerted"
        TODAY=$(date -u +%F)
        if [ "$(cat "$STAMP" 2>/dev/null)" != "$TODAY" ]; then
            echo "$TODAY" > "$STAMP"
            "$ROOT/deploy/crm-alert" wallet "enrichment wallet is at \$${BAL:-?}; paid lookups pause below \$$WALLET_MIN_USD. Top it up (see docs/SETUP.md)." || true
        fi
    fi
else
    echo "agentcash: no wallet on this host; paid enrichment skipped (see docs/SETUP.md)"
fi
if [ "$WALLET_OK" = 1 ]; then
    run "minerva" crm.enrich_agentcash --min-meetings 0 --max-cost-usd 0.20
    if [ -n "${ANTHROPIC_API_KEY:-}" ]; then
        run "exa + judge" crm.enrich_exa --min-meetings 0 --max-cost-usd 0.50 --judge-cap-usd 0.25
    fi
    run "companies" crm.enrich_companies_agentcash --min-meetings 1 --max-cost-usd 0.30
fi

# 3. Relationship context (a changed context clears the embedding, so step 4
#    re-embeds the same person in this run), then embeddings, then stats.
if [ -n "${ANTHROPIC_API_KEY:-}" ]; then run "person context" crm.person_context run; fi
if [ -n "${OPENAI_API_KEY:-}" ]; then run "embeddings" crm.embed backfill; fi
run "stats" crm.refresh_stats

echo; echo "=== $(date -u +%FT%TZ) pipeline done ==="
if [ ${#FAILED[@]} -gt 0 ]; then
    SUMMARY="pipeline failed steps: ${FAILED[*]}"
    "$ROOT/deploy/crm-alert" pipeline "$SUMMARY" || true
    # This run's log, with the summary as the last line: the queue titles and
    # dedupes a report by its last error-looking line.
    { tail -n "+$RUN_START" "$LOG" | tail -n 80; echo "$SUMMARY"; } | \
        PYTHONPATH="$ROOT:$ROOT/scripts" python3 scripts/error_queue.py file \
        --job pipeline --source cron --error - --context "$SUMMARY" || true
fi
exit 0
