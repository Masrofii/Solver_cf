#!/usr/bin/env bash
# Railway / Docker entrypoint for the GoLogin farm.
#
#   ./deploy/railway/entrypoint.sh all       # bot + panel + gateway + auto-farm
#   ./deploy/railway/entrypoint.sh gateway   # gateway only
#   ./deploy/railway/entrypoint.sh bot
#   ./deploy/railway/entrypoint.sh panel
#
# Runtime state lives on the mounted volume; the image only carries the
# proxy/base seed data.
set -euo pipefail

# Work from the project root regardless of where the entrypoint is invoked.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"
cd "$APP_DIR"

# Resolve the persistent storage root.
STORAGE="${STORAGE_DIR:-}"
if [ -z "$STORAGE" ]; then
    MOUNT="${RAILWAY_VOLUME_MOUNT_PATH:-/data}"
    STORAGE="$MOUNT/storage"
fi
mkdir -p "$STORAGE"

# First boot: copy the shipped proxy/base data onto the volume once.
# Later boots keep whatever the farm produced (accounts, inventory, logs).
# The image ships the seed data in seed/ (preferred) or storage/.
SEED_DIR=""
for candidate in "$APP_DIR/seed" "$APP_DIR/storage"; do
    if [ -d "$candidate" ]; then
        SEED_DIR="$candidate"
        break
    fi
done

for f in base_accounts.txt dead_bases.txt extracted_proxies.txt proxies.txt \
         proxies_floppydata_backup.txt working_proxies.txt \
         premium_seeds.txt premium_proxies.txt; do
    if [ -n "$SEED_DIR" ] && [ -f "$SEED_DIR/$f" ] && [ ! -f "$STORAGE/$f" ]; then
        cp "$SEED_DIR/$f" "$STORAGE/$f"
        echo "[seed] $f -> $STORAGE/$f"
    fi
done

export STORAGE_DIR="$STORAGE"
EFFECTIVE_MODE="${RUN_MODE:-all}"
if [ "$#" -gt 0 ]; then EFFECTIVE_MODE="$*"; fi
echo "[boot] storage=$STORAGE panel_port=${PORT:-8081} mode=$EFFECTIVE_MODE"

if [ "$#" -eq 0 ]; then
    # RUN_MODE lets a PaaS start the same image in another mode without
    # overriding the start command, e.g. RUN_MODE="worker 8" or "gateway".
    read -r -a MODE_ARGS <<< "${RUN_MODE:-all}"
    exec python run.py "${MODE_ARGS[@]}"
fi

case "$1" in
    all|panel|bot|buyer-bot|gateway|worker|bases|health|reset)
        exec python run.py "$@"
        ;;
    *)
        # Allow a full command to be passed through (e.g. Railway startCommand).
        exec "$@"
        ;;
esac
