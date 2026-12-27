#!/usr/bin/env bash
set -euo pipefail

caller_dir="$PWD"

cd "$(dirname "$0")"

# The GUI picks its categories interactively, so there is no search to name the
# directory after; it gets one fixed folder. Point SCRAPER_HOST_OUTPUT_DIR at a
# specific scrape to have the GUI continue that one instead.
host_output="${SCRAPER_HOST_OUTPUT_DIR:-$caller_dir/scrape-gui}"
mkdir -p "$host_output"
if command -v cygpath >/dev/null 2>&1; then
  host_output="$(cygpath -m "$host_output")"
fi
export SCRAPER_HOST_OUTPUT_DIR="$host_output"
echo "Output directory (bind mounted to /app/output): $host_output"

# Same project-per-worker scheme as run-scrape.sh, so a GUI session gets its own
# VPN container rather than joining a CLI worker's. SCRAPER_GUI_PORT keeps the
# published noVNC port from colliding when more than one project is up.
worker="${SCRAPER_WORKER_ID:-}"
project="${COMPOSE_PROJECT_NAME:-poe2trade-scraper${worker:+-$worker}}"
gui_port="${SCRAPER_GUI_PORT:-6080}"

gui_url="http://localhost:${gui_port}/vnc.html?autoconnect=true&resize=scale&cache_bust=$(date +%s)"

open_gui() {
  if command -v powershell.exe >/dev/null 2>&1; then
    powershell.exe -NoProfile -Command "Start-Process '$gui_url'" >/dev/null 2>&1 &
  elif command -v open >/dev/null 2>&1; then
    open "$gui_url" >/dev/null 2>&1 &
  elif command -v xdg-open >/dev/null 2>&1; then
    xdg-open "$gui_url" >/dev/null 2>&1 &
  else
    echo "Open $gui_url in a browser."
  fi
}

docker compose -p "$project" up -d expressvpn

for attempt in $(seq 1 12); do
  status="$(docker compose -p "$project" exec -T expressvpn expressvpnctl status || true)"
  if printf '%s\n' "$status" | grep -q '^Connected'; then
    break
  fi

  docker compose -p "$project" exec -T expressvpn expressvpnctl connect >/dev/null 2>&1 || true
  sleep 5

  if [ "$attempt" = "12" ]; then
    printf '%s\n' "$status"
    echo "ExpressVPN did not connect before timeout." >&2
    exit 1
  fi
done

if ! docker compose -p "$project" exec -T expressvpn sh -c "ps | grep -v grep | grep -q vpn-rotator"; then
  docker compose -p "$project" exec -d expressvpn sh /vpn-rotator.sh
fi

docker compose -p "$project" up -d --build --wait --wait-timeout 60 poe_scraper_gui
open_gui
