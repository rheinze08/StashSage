#!/bin/sh
# Runs inside the expressvpn container. Watches for the rotation flag written
# by the scraper (see core/vpn.py) and reconnects ExpressVPN to the next
# region, then removes the flag so the scraper resumes.
#
# EXPRESSVPN_REGIONS: optional comma-separated region list to round-robin
# through. A per-worker $FLAG.regions file can supply/update the pool live.
# Pools must be disjoint across workers so they keep separate per-IP quotas.

FLAG="${ROTATE_FLAG_FILE:-/vpnshare/.rotate_vpn}"
REGIONS="${EXPRESSVPN_REGIONS:-}"
STATE="${ROTATOR_STATE_FILE:-/tmp/.rotator_index}"

ctl() { expressvpnctl --timeout 5 "$@"; }

rotate() {
  # A reachable tunnel with the same IP still carries the exhausted API quota.
  old_ip="$(curl -fsS --connect-timeout 3 --max-time 5 https://api.ipify.org)" || return 1
  if [ -z "$old_ip" ]; then
    echo "[rotator] cannot verify old IP; leaving request pending"
    return 1
  fi
  pool="$(cat "$FLAG.regions" 2>/dev/null || printf '%s' "$REGIONS")"
  pool="$(printf '%s\n' "$pool" | tr ',' '\n' | sed 's/^[[:space:]]*//;s/[[:space:]]*$//;/^$/d')"

  # The CLI returns before the tunnel changes state. A fixed sleep followed by
  # one connect can leave it disconnected; never acknowledge that as success.
  # Finish inside the scraper's 180-second handshake budget, including retries.
  deadline=$(( $(date +%s) + 150 ))
  for attempt in 1 2 3; do
    [ -f "$FLAG" ] || return 1
    [ "$(date +%s)" -lt "$deadline" ] || break
    region="${REGION:-${SERVER:-}}"
    current_region="$(ctl get region)"
    if [ -n "$pool" ]; then
      idx="$(cat "$STATE" 2>/dev/null || echo 0)"
      count="$(printf '%s\n' "$pool" | grep -c .)"
      # Skip the active location rather than spending a retry reconnecting it.
      for candidate in 1 2; do
        pick=$(( (idx % count) + 1 ))
        region="$(printf '%s\n' "$pool" | sed -n "${pick}p")"
        idx=$((idx + 1))
        [ "$region" != "$current_region" ] || [ "$count" = 1 ] || continue
        break
      done
      echo "$idx" > "$STATE"
    fi
    if [ -z "$region" ]; then region="$current_region"; fi
    case "$region" in
      "" | smart | Smart)
        echo "[rotator] no explicit region available; leaving request pending"
        return 1
        ;;
    esac
    echo "[rotator] reconnect attempt $attempt -> region '$region'"
    ctl disconnect || true
    until [ "$(ctl get connectionstate)" = "Disconnected" ]; do
      [ -f "$FLAG" ] || return 1
      [ "$(date +%s)" -lt "$deadline" ] || return 1
      sleep 2
    done

    # Do not fall back to Smart: that can put independent workers on one IP.
    if ! ctl connect "$region"; then
      echo "[rotator] connect command failed; retrying"
      sleep 2
      continue
    fi
    attempt_deadline=$(( $(date +%s) + 35 ))
    while [ "$(date +%s)" -lt "$attempt_deadline" ] && [ "$(date +%s)" -lt "$deadline" ]; do
      [ -f "$FLAG" ] || return 1
      if [ "$(ctl get connectionstate)" = "Connected" ]; then
        new_ip="$(curl -fsS --connect-timeout 3 --max-time 5 https://api.ipify.org)" || new_ip=""
        if [ -n "$new_ip" ]; then
          if [ "$new_ip" = "$old_ip" ]; then
            echo "[rotator] '$region' returned unchanged IP $new_ip; trying next location"
            break
          fi
          echo "[rotator] reconnected to '$region'; public IP changed $old_ip -> $new_ip"
          rm -f "$FLAG"
          return 0
        fi
      fi
      sleep 2
    done
    echo "[rotator] tunnel not ready; retrying"
  done
  echo "[rotator] reconnect failed; leaving request pending for recovery"
  return 1
}

# Also useful for a live smoke test without launching a second watcher.
if [ "${1:-}" = "--once" ]; then
  [ -f "$FLAG" ] || exit 1
  rotate
  exit $?
fi

echo "[rotator] watching $FLAG (regions: ${REGIONS:-configured worker region})"

while true; do
  if [ -f "$FLAG" ]; then
    rotate || sleep 5
  fi
  sleep 3
done
