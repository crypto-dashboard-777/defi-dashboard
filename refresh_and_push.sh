#!/bin/bash
cd "/Users/gpichkhadze/New app/Dashboard"
# The cloud does this every 30 minutes. The Mac is only a backup: it steps in when the newest cloud data is over 2 hours old.
git fetch -q origin main 2>> /tmp/defi_refresh.log
NEWEST=$(git ls-tree --name-only origin/main outputs/snapshots/ | grep '/2' | tail -1 | sed 's#.*/##; s/Z.json//')
if [ -n "$NEWEST" ]; then
  AGE=$(( $(date -u +%s) - $(date -j -u -f '%Y-%m-%dT%H-%M-%S' "$NEWEST" +%s 2>/dev/null || echo 0) ))
  if [ "$AGE" -lt 7200 ]; then
    git diff --quiet && git diff --cached --quiet && git merge -q --ff-only origin/main >> /tmp/defi_refresh.log 2>&1
    echo "$(date -u '+%F %H:%M') cloud data is $((AGE / 60)) min old, nothing to do" >> /tmp/defi_refresh.log
    exit 0
  fi
fi
export DEBANK_WALLET="0xe16be042f9433779909a972669be3a2003956348"
export SOL_WALLET="36RwE5mMFqZhkMrC445AYXSQpj8xDtRLC3QfnNx18e1F"
export OFFCHAIN_USD=0
python3 outputs/refresh_positions.py >> /tmp/defi_refresh.log 2>&1
python3 outputs/page_reader.py >> /tmp/defi_monitor.log 2>&1
python3 outputs/market_monitor.py >> /tmp/defi_monitor.log 2>&1
cp docs/index.html fund.html   # the old fund page; index.html is the new dashboard, written by the monitor
cp docs/history.html history.html
git add docs/ index.html digest.html fund.html history.html outputs/page_reader.py outputs/bonuses.py outputs/home.py monitor.html ledger.html value.html returns.html collateral.html markets.html snapshots.html snapshots.csv digest.json grokbot_jobs.json alerts.html details.html reconcile.html GROKBOT.md outputs/market_monitor.py outputs/refresh_positions.py outputs/monitor outputs/snapshots/ outputs/debank_positions_log.xlsx
git diff --staged --quiet || git commit -m "refresh: $(date -u '+%Y-%m-%d %H:%M UTC')"

# Push with divergence handling: GitHub Actions also commits to main every 6h.
# Snapshots never conflict (unique filenames); generated HTML/xlsx conflicts
# are resolved in favor of local (freshest data) via merge -X ours.
for attempt in 1 2; do
  git push origin main >> /tmp/defi_refresh.log 2>&1 && break
  git fetch origin main >> /tmp/defi_refresh.log 2>&1
  git merge -X ours --no-edit origin/main >> /tmp/defi_refresh.log 2>&1 || git merge --abort
done
