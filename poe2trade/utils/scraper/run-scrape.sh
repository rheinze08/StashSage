#!/usr/bin/env bash
set -euo pipefail

# Where the caller invoked us, captured before we cd to the compose directory.
# The scrape writes into a bind mount rooted here, so listings, progress and
# history land next to the caller and are readable while the run is still going
# -- a Docker-managed volume hid them until the container was inspected.
caller_dir="$PWD"

cd "$(dirname "$0")"

if [ ! -f ".env" ]; then
  echo "Missing .env. Copy scraper.env.example to .env and set EXPRESSVPN_ACTIVATION_CODE." >&2
  exit 1
fi
# Read one key out of .env without sourcing it (an env file is data, not script).
env_value() {
  sed -n "s/^$1[[:space:]]*=[[:space:]]*//p" .env | tail -n 1 | tr -d '\r' \
    | sed -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'\$//"
}

# Compose substitutes .env itself, but this script computes the output path
# before compose ever runs, so it has to read the same file or the two disagree
# -- silently scraping into the current directory instead. Shell environment
# still wins, so a one-off override on the command line works.
if [ -z "${SCRAPER_HOST_OUTPUT_DIR:-}" ]; then
  _env_output="$(env_value SCRAPER_HOST_OUTPUT_DIR)"
  if [ -n "$_env_output" ]; then
    SCRAPER_HOST_OUTPUT_DIR="$_env_output"
  fi
fi

activation_code="$(sed -n 's/^EXPRESSVPN_ACTIVATION_CODE[[:space:]]*=[[:space:]]*//p' .env | tail -n 1 | tr -d '\r')"
activation_code="${activation_code#\"}"
activation_code="${activation_code%\"}"
activation_code="${activation_code#\'}"
activation_code="${activation_code%\'}"
if [ -z "$activation_code" ] || [ "$activation_code" = "your_activation_code_here" ]; then
  echo "EXPRESSVPN_ACTIVATION_CODE is missing or empty in .env; refusing to start Docker." >&2
  exit 1
fi

# Accept the per-worker settings as flags, not just environment variables.
# PowerShell cannot reliably hand env vars to Git Bash -- `$env:X=...` does not
# propagate, and inline `X=y bash ...` gets mangled passing through the native
# command boundary. A worker that silently loses SCRAPER_WORKER_ID shares one
# progress file with every other worker, which is the failure this avoids.
audit_divine_tail=0
audit_categories=""
preflight_only=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --worker)
      SCRAPER_WORKER_ID="${2:?--worker needs a value}"
      shift 2
      ;;
    --region)
      EXPRESSVPN_REGION="${2:?--region needs a value}"
      shift 2
      ;;
    --output)
      SCRAPER_HOST_OUTPUT_DIR="${2:?--output needs a value}"
      shift 2
      ;;
    --season)
      SCRAPER_SEASON="${2:?--season needs a value}"
      shift 2
      ;;
    --audit-divine-tail)
      audit_divine_tail=1
      shift
      ;;
    --audit-categories)
      audit_categories="${2:?--audit-categories needs a comma-separated value}"
      shift 2
      ;;
    --preflight-only)
      preflight_only=1
      shift
      ;;
    *) break ;;
  esac
done
export SCRAPER_WORKER_ID="${SCRAPER_WORKER_ID:-}"
export EXPRESSVPN_REGION="${EXPRESSVPN_REGION:-}"
export SCRAPER_HOST_OUTPUT_DIR="${SCRAPER_HOST_OUTPUT_DIR:-}"
export SCRAPER_SEASON="${SCRAPER_SEASON:-}"

category="${1:-all}"
if [ "$#" -gt 0 ]; then
  shift
fi

# A second bare word is the range set. Leaving it unset matters: passing
# --ranges default would pick a different band grid from season.json's
# `market_adjusted` (divine tops out at 10 instead of 10001+), which changes
# every task key and orphans all existing progress and history.
range="${SCRAPER_RANGE:-}"
case "${1:-}" in
  "" | -*) ;;
  *)
    range="$1"
    shift
    ;;
esac

# Name the output directory after the categories it holds ("rings", "modeled",
# "all"), deliberately ignoring the range: a split is defined by which
# categories a machine owns, so the folder name is the split. Anything outside
# [A-Za-z0-9._-] becomes an underscore.
slug() { printf '%s' "$1" | tr -c 'A-Za-z0-9._-' '_'; }
host_output="${SCRAPER_HOST_OUTPUT_DIR:-$caller_dir/$(slug "$category")}"

# Two path forms are needed and they are not interchangeable. .env holds a
# Windows path (that is what Docker wants), but MSYS bash reads "C:/x" as a
# *relative* path, so mkdir would build ./C:/x under the current directory.
# Normalise to POSIX for anything bash touches, and convert back for Docker.
if command -v cygpath >/dev/null 2>&1; then
  host_output="$(cygpath -u "$host_output")"
  docker_output="$(cygpath -m "$host_output")"
else
  # Without cygpath a Windows path would reach Docker verbatim, and Docker
  # Desktop mangles it into an invalid volume specification (the backslashes
  # are stripped into its WSL bind-mount prefix). That is what running this
  # launcher under WSL bash instead of Git Bash looks like; refuse here,
  # where the cause can still be named, instead of inside Docker.
  case "$host_output" in
    [A-Za-z]:* | *\\*)
      echo "Refusing to start: '$host_output' is a Windows path but cygpath is unavailable." >&2
      echo "Run this launcher under Git Bash, not WSL bash." >&2
      exit 1
      ;;
  esac
  docker_output="$host_output"
fi

# config.py moves per-worker state under .state/<id>/ so concurrent workers do
# not overwrite each other's progress; look for it where that worker keeps it.
worker="${SCRAPER_WORKER_ID:-}"
state_dir="$host_output${worker:+/.state/$worker}"

if [ -f "$state_dir/.scrape_progress.json" ]; then
  echo "Resuming the existing scrape in $docker_output"
else
  # Per-search directories are new by design, so this is a notice rather than a
  # refusal -- but a cold start rescrapes every band, which is slow and is what
  # drove the band churn behind the earlier soft ban. Point
  # SCRAPER_HOST_OUTPUT_DIR at an existing scrape to resume one instead.
  echo "Starting a FRESH scrape in $docker_output (no .scrape_progress.json there)."
  echo "Set SCRAPER_HOST_OUTPUT_DIR to an existing scrape directory to resume that one instead."
fi

export SCRAPER_HOST_OUTPUT_DIR="$docker_output"
echo "Output directory (bind mounted to /app/output): $docker_output"

# One Compose *project* per worker. Each project gets its own VPN container and
# its own network namespace, so workers do not share an exit IP -- and therefore
# do not share the trade API's per-IP quota. Unset, this is a single default
# project and behaves exactly as before.
project="${COMPOSE_PROJECT_NAME:-poe2trade-scraper${worker:+-$worker}}"

if [ -n "$worker" ]; then
  # "smart" resolves to the nearest server, so every worker would independently
  # pick the same one and silently share one IP: N VPN sessions, N device slots,
  # one quota split N ways. Refuse rather than fail invisibly.
  case "${EXPRESSVPN_REGION:-smart}" in
    smart | "")
      echo "SCRAPER_WORKER_ID=$worker needs an explicit EXPRESSVPN_REGION." >&2
      echo "Leaving it 'smart' makes every worker pick the nearest server, so they share" >&2
      echo "one exit IP and one rate-limit quota. Give each worker its own region:" >&2
      echo "  SCRAPER_WORKER_ID=a EXPRESSVPN_REGION=nl $0 <categories>" >&2
      echo "  SCRAPER_WORKER_ID=b EXPRESSVPN_REGION=de $0 <other categories>" >&2
      exit 1
      ;;
  esac
  # Every worker's VPN container publishes the noVNC port, so identical ports
  # collide: "Bind for 127.0.0.1:6080 failed: port is already allocated", and
  # the second worker never starts. Derive a stable one per worker id.
  if [ -z "${SCRAPER_GUI_PORT:-}" ]; then
    _port_seed="$(printf '%s' "$worker" | cksum | cut -d' ' -f1)"
    SCRAPER_GUI_PORT=$((6100 + _port_seed % 400))
  fi
  echo "Worker '$worker' -> compose project '$project', region '$EXPRESSVPN_REGION', noVNC port $SCRAPER_GUI_PORT"
fi
export SCRAPER_GUI_PORT="${SCRAPER_GUI_PORT:-6080}"

# Check before changing the VPN as well as before launching a second scraper.
# The GUI shares this namespace too; neither may lose its kill switch.
refuse_if_scraper_running() {
  local running service
  for service in poe_scraper poe_scraper_gui; do
    if ! running="$(docker ps -q --filter "label=com.docker.compose.project=$project" \
        --filter "label=com.docker.compose.service=$service")"; then
      echo "Could not list running containers for project '$project'; refusing to start." >&2
      exit 1
    fi
    if [ -n "$running" ]; then
      echo "A scraper/audit/GUI container for project '$project' is still running:" >&2
      docker ps --filter "label=com.docker.compose.project=$project" \
        --filter "label=com.docker.compose.service=$service" --format '  {{.Names}}  {{.Status}}' >&2 || true
      echo "Stop it first (docker stop lets it save progress), then rerun." >&2
      exit 1
    fi
  done
}

# Bringing several projects' VPN containers up at once makes Docker Desktop fail
# one of them with "invalid volume specification" on the shared bind mount. A
# mkdir mutex serialises just this step; mkdir is atomic everywhere here, unlike
# flock which MSYS bash does not reliably provide.
vpn_lock="${TMPDIR:-/tmp}/poe2trade-vpn-bringup.lock"
vpn_lock_held=""
network_lock_restore_pending=0
release_vpn_lock() {
  if [ -n "$vpn_lock_held" ]; then rmdir "$vpn_lock" 2>/dev/null || true; fi
  vpn_lock_held=""
}
restore_network_lock() {
  [ "$network_lock_restore_pending" = 1 ] || return 0
  if docker compose -p "$project" exec -T expressvpn expressvpnctl --timeout 5 set networklock true \
      >/dev/null 2>&1 &&
      [ "$(docker compose -p "$project" exec -T expressvpn expressvpnctl --timeout 5 get networklock 2>/dev/null || true)" = true ]; then
    network_lock_restore_pending=0
    return 0
  fi
  echo "Could not verify Network Lock was restored; stopping the new VPN container." >&2
  docker compose -p "$project" stop expressvpn >&2 || true
  network_lock_restore_pending=0
  return 1
}
cleanup_vpn() {
  local result=$?
  trap - EXIT
  if ! restore_network_lock; then result=1; fi
  release_vpn_lock
  exit "$result"
}
trap cleanup_vpn EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

recover_cold_vpn() {
  local recovery_attempt recovered=1 disconnected=0
  # The image enables Network Lock before login, which can block its initial
  # connection. Never unlock a reused namespace: another launcher may already
  # have released the mutex and be building a scraper for that container.
  [ -z "$prior_vpn" ] || return 1
  [ -n "$EXPRESSVPN_REGION" ] && [ "$EXPRESSVPN_REGION" != smart ] || return 1
  [ "$(docker compose -p "$project" exec -T expressvpn expressvpnctl --timeout 5 get connectionstate 2>/dev/null || true)" = Connecting ] || return 1
  [ "$(docker compose -p "$project" exec -T expressvpn expressvpnctl --timeout 5 get networklock 2>/dev/null || true)" = true ] || return 1
  refuse_if_scraper_running
  echo "Retrying the new VPN's initial connection with Network Lock restored before preflight..."
  docker compose -p "$project" exec -T expressvpn expressvpnctl --timeout 5 disconnect >/dev/null 2>&1 || return 1
  for recovery_attempt in $(seq 1 12); do
    if [ "$(docker compose -p "$project" exec -T expressvpn expressvpnctl --timeout 5 get connectionstate 2>/dev/null || true)" = Disconnected ]; then
      disconnected=1
      break
    fi
    sleep 5
  done
  [ "$disconnected" = 1 ] || return 1
  # Arm cleanup before the first command that could leave the lock disabled.
  network_lock_restore_pending=1
  if docker compose -p "$project" exec -T expressvpn expressvpnctl --timeout 5 set networklock false >/dev/null 2>&1 &&
      docker compose -p "$project" exec -T expressvpn expressvpnctl --timeout 5 connect "$EXPRESSVPN_REGION" >/dev/null 2>&1; then
    for recovery_attempt in $(seq 1 12); do
      status="$(docker compose -p "$project" exec -T expressvpn expressvpnctl --timeout 5 status 2>&1 || true)"
      if printf '%s\n' "$status" | grep -q '^Connected'; then
        recovered=0
        break
      fi
      sleep 5
    done
  fi
  restore_network_lock || return 1
  status="$(docker compose -p "$project" exec -T expressvpn expressvpnctl --timeout 5 status 2>&1 || true)"
  if ! printf '%s\n' "$status" | grep -q '^Connected'; then return 1; fi
  return "$recovered"
}

waited=0
until mkdir "$vpn_lock" 2>/dev/null; do
  if [ "$waited" -ge 300 ]; then
    echo "Timed out waiting for another worker to finish starting its VPN." >&2
    exit 1
  fi
  if [ "$waited" = 0 ]; then echo "Another worker is starting its VPN; waiting..."; fi
  sleep 5
  waited=$((waited + 5))
done
vpn_lock_held=1

refuse_if_scraper_running
if ! prior_vpn="$(docker compose -p "$project" ps -a -q expressvpn)"; then
  echo "Could not inspect the existing VPN container; refusing to start." >&2
  exit 1
fi
echo "Starting ExpressVPN container..."
# Not silenced: with `set -e` a suppressed failure here exits the script with no
# output at all, which is indistinguishable from the run having detached.
if ! docker compose -p "$project" up -d expressvpn; then
  echo "Failed to start the ExpressVPN container for project '$project'." >&2
  exit 1
fi
# The image entrypoint keeps its own region vocabulary and rejects names that
# expressvpnctl itself accepts -- "Unknown region: switzerland" even though
# `expressvpnctl connect switzerland` connects. It then falls back to Smart, so
# every worker converges on the nearest server. Drive the connection ourselves
# instead of trusting REGION/SERVER, and let the Smart check below catch it if
# this ever stops working.
if [ -n "${EXPRESSVPN_REGION:-}" ] && [ "$EXPRESSVPN_REGION" != "smart" ]; then
  echo "Connecting to '$EXPRESSVPN_REGION'..."
  docker compose -p "$project" exec -T expressvpn     expressvpnctl connect "$EXPRESSVPN_REGION" >/dev/null 2>&1 || true
fi

echo "Waiting for ExpressVPN to connect..."

for attempt in $(seq 1 36); do
  status="$(docker compose -p "$project" exec -T expressvpn expressvpnctl --timeout 5 status 2>&1 || true)"
  if printf '%s\n' "$status" | grep -q '^Connected'; then
    break
  fi

  if printf '%s\n' "$status" | grep -qiE 'requires a logged in account|not logged in|not activated'; then
    sleep 10
    continue
  fi

  if [ -n "${EXPRESSVPN_REGION:-}" ] && [ "$EXPRESSVPN_REGION" != "smart" ]; then
    docker compose -p "$project" exec -T expressvpn       expressvpnctl --timeout 5 connect "$EXPRESSVPN_REGION" >/dev/null 2>&1 || true
  else
    docker compose -p "$project" exec -T expressvpn expressvpnctl --timeout 5 connect >/dev/null 2>&1 || true
  fi
  sleep 10

  if [ "$attempt" = "12" ]; then
    if recover_cold_vpn; then break; fi
    printf '%s\n' "$status"
    echo "ExpressVPN did not connect before timeout." >&2
    exit 1
  fi
done
if ! printf '%s\n' "$status" | grep -q '^Connected'; then
  printf '%s\n' "$status"
  echo "ExpressVPN did not connect before timeout." >&2
  exit 1
fi

# Report where this worker actually landed. An unknown EXPRESSVPN_REGION does not
# error -- vpn-rotator.sh and the image entrypoint both fall back to the nearest
# server -- so several workers can silently converge on one location and split a
# single IP quota instead of multiplying it. Printing the connected location makes
# that visible in the first seconds instead of as unexplained slowness.
if [ -n "$worker" ]; then
  connected="$(docker compose -p "$project" exec -T expressvpn expressvpnctl --timeout 5 status 2>/dev/null | head -n 3 || true)"
  echo "Worker '$worker' requested region '$EXPRESSVPN_REGION'; VPN reports:"
  printf '%s\n' "$connected" | sed 's/^/    /'
  # An unrecognised region is not an error to the image: it logs
  # "Unknown region: <x>" and connects to Smart, the nearest server. Every
  # worker then converges on one location and splits a single IP quota instead
  # of multiplying it -- the same failure the "smart" refusal above prevents,
  # arriving through the back door. Refuse it here too.
  if printf '%s' "$connected" | grep -qi 'Connected to Smart'; then
    echo "" >&2
    echo "Worker '$worker' asked for '$EXPRESSVPN_REGION' but the VPN connected to Smart." >&2
    echo "The image rejects unknown names silently, so this worker shares an exit IP" >&2
    echo "with every other Smart worker and adds no parallelism." >&2
    echo "Use an unambiguous location name, for example:" >&2
    echo "  switzerland | 'netherlands - amsterdam' | 'germany - frankfurt - 1' | 'uk - london'" >&2
    echo "A bare country with several cities ('netherlands', 'usa') is ambiguous." >&2
    exit 1
  fi
fi

# This worker's VPN is up and verified, so the next worker may start its own.
# Releasing here rather than leaving it to the EXIT trap matters: the trap fires
# when the whole scrape finishes, which would serialise the runs themselves
# instead of just their container bring-up.
release_vpn_lock

# Building resolves the Dockerfile's base image, which consults Docker's
# credential helper whenever that base is not already local. In a Windows
# logon session whose credential store is unreachable (a scheduled task:
# "A specified logon session does not exist") every such lookup fails even
# though the engine, and a previously built image, are fine. Build once,
# here, under this worker's project instead of via `run --build` on each
# later step: on that exact credential failure an existing local image is
# reused with a warning, and with no local image the operator gets the
# proven seeding fix instead of a raw BuildKit trace. Any other build
# failure stays fatal -- running stale scraper code after a real code
# error would be worse than not running at all.
local_scraper_image() {
  # Compose lowercases the project in image refs; inspect must match.
  local image_project
  image_project="$(printf '%s' "$project" | tr '[:upper:]' '[:lower:]')"
  docker image inspect "${image_project}-poe_scraper" >/dev/null 2>&1 \
    || docker image inspect "${image_project}_poe_scraper" >/dev/null 2>&1
}

ensure_scraper_image() {
  local build_log build_status=0
  build_log="$(mktemp "${TMPDIR:-/tmp}/poe2trade-scraper-build-XXXXXX.log")"
  echo "Building the poe_scraper image for project '$project'..."
  docker compose -p "$project" build poe_scraper 2>&1 | tee "$build_log" || build_status=$?
  if [ "$build_status" = 0 ]; then
    rm -f "$build_log"
    return 0
  fi
  if grep -Eqi 'error getting credentials|specified logon session does not exist|docker-credential' "$build_log"; then
    if local_scraper_image; then
      echo "Warning: Docker's credential helper failed in this session, so the" >&2
      echo "poe_scraper image could not be rebuilt. Reusing the existing local" >&2
      echo "image '${project}-poe_scraper'; it may predate the latest scraper code." >&2
      echo "Rebuild from a session where Docker credentials work to refresh it." >&2
      rm -f "$build_log"
      return 0
    fi
    echo "Docker's credential helper failed in this session and no local" >&2
    echo "'${project}-poe_scraper' image exists to fall back on. This is the" >&2
    echo "broken-logon-session credential store, not a scraper error. Seed the" >&2
    echo "base images once from a shell where Docker credentials work (for" >&2
    echo "example WSL against the same Docker Desktop engine):" >&2
    echo "  docker pull python:3.12-slim        # scraper Dockerfile base" >&2
    echo "  docker pull python:3.12-bookworm    # tools/Dockerfile.linux-build base" >&2
    echo "With the bases local, BuildKit never calls the credential helper." >&2
    echo "Signing in to Docker Desktop from this logon session also fixes it." >&2
  fi
  rm -f "$build_log"
  echo "Failed to build the poe_scraper image for project '$project'." >&2
  exit 1
}

# Docker's `--rm` removes the container after a completed command.  A mounted
# path can still be wrong (especially when a Windows host path leaks into the
# Linux container), making a long run look successful while all artifacts die
# with that container.  Prove the exact project can write through /app/output
# and that the marker remains on the host after the probe container exits
# before permitting any costly scrape or live audit.
verify_host_persistence() {
  local preflight_dir marker marker_host marker_container
  ensure_scraper_image
  preflight_dir="$host_output/.state/preflight"
  marker="container-write-${worker:-manual}-$(date -u +%Y%m%dT%H%M%SZ)-$$.json"
  marker_host="$preflight_dir/$marker"
  marker_container="/app/output/.state/preflight/$marker"
  echo "Preflight: verifying container output persists on the host..."
  MSYS_NO_PATHCONV=1 docker compose -p "$project" run --rm --no-deps \
    --entrypoint sh poe_scraper -c "mkdir -p /app/output/.state/preflight && printf '%s\\n' '$marker' > '$marker_container'"
  if [ ! -f "$marker_host" ] || ! grep -Fqx "$marker" "$marker_host"; then
    echo "Container-output preflight failed: no persistent sentinel at $marker_host" >&2
    echo "Refusing to start a scrape or audit because its results could be lost on container removal." >&2
    exit 1
  fi
  echo "Preflight passed: container exit left sentinel on host at $marker_host"
}

if [ "$audit_divine_tail" = "1" ]; then
  # A divine-tail audit is a sequential live-search sample. Reuse exactly this
  # worker's VPN namespace and rotation watcher; it is not a category scrape.
  if [ -z "$SCRAPER_SEASON" ]; then
    echo "--audit-divine-tail requires --season so each worker has an isolated report path." >&2
    exit 1
  fi
  if [ -z "$worker" ]; then
    echo "--audit-divine-tail requires --worker: the report is named after it." >&2
    exit 1
  fi
  audit_args=(audit_divine_tail.py)
  if [ -n "$audit_categories" ]; then
    IFS=',' read -r -a selected_categories <<< "$audit_categories"
    audit_args+=("${selected_categories[@]}")
  else
    audit_args+=(modeled)
  fi
  # Container-absolute on purpose: both must resolve through the verified
  # /app/output bind mount, never the disposable container filesystem. Progress
  # is one file per slot shared by every worker, so results never depend on
  # which worker probed them.
  audit_root="/app/output/audits/$SCRAPER_SEASON"
  audit_args+=(--mode sample --output "$audit_root/divine-tail-workers/$worker.json"
    --progress-dir "$audit_root/divine-tail-progress")
fi

# The generic sentinel above travels inside one `sh -c` string, which Git Bash
# never rewrites -- so it passed while the real audit's leading-slash arguments
# were being rewritten to C:/Program Files/Git/app/... and lost. This runs the
# audit script itself with the identical argument array and MSYS_NO_PATHCONV, so
# the report and progress paths are proven on the host before any search.
verify_audit_persistence() {
  local token host_audit sentinel
  token="audit-preflight-${worker}-$(date -u +%Y%m%dT%H%M%SZ)-$$"
  host_audit="$host_output/audits/$SCRAPER_SEASON"
  echo "Preflight: verifying the audit's report and progress paths persist on the host..."
  if ! MSYS_NO_PATHCONV=1 docker compose -p "$project" run --rm --no-deps --entrypoint python poe_scraper \
      "${audit_args[@]}" --preflight-token "$token"; then
    echo "Audit preflight failed inside the container; refusing to start the audit." >&2
    exit 1
  fi
  for sentinel in "$host_audit/divine-tail-workers/$worker.json.preflight" \
      "$host_audit/divine-tail-progress/.preflight"; do
    if [ ! -f "$sentinel" ] || ! grep -Fq "$token" "$sentinel"; then
      echo "Audit preflight failed: no token at $sentinel on the host." >&2
      echo "Refusing to start: the audit's results would be lost when its container is removed." >&2
      exit 1
    fi
    rm -f "$sentinel"
  done
  echo "Audit preflight passed: report and progress paths persist on the host."
}

refuse_if_scraper_running
verify_host_persistence
if [ "$audit_divine_tail" = "1" ]; then
  verify_audit_persistence
fi
mkdir -p "$state_dir"
if [ "$preflight_only" = "1" ]; then
  echo "Preflight-only requested; no scrape or audit was started."
  exit 0
fi

# Start the rotation watcher inside the VPN container (idempotent). It reacts
# to the flag file the scraper writes when rate limiting crosses the rotation
# thresholds (SCRAPER_VPN_ROTATE=1).
# Two Windows-specific traps here, both of which made rotation silently dead:
#
#   1. MSYS rewrites a leading-slash argument into a Windows path before docker
#      sees it, so `exec -d expressvpn sh /vpn-rotator.sh` actually ran
#      "sh C:/Program Files/Git/vpn-rotator.sh". With -d the failure is
#      invisible, so the watcher never started and every rotation the scraper
#      requested timed out after 180s and fell back to waiting out the rate
#      limit. MSYS_NO_PATHCONV=1 keeps the path container-absolute.
#
#   2. busybox `ps` prints only the command name, never its arguments, so
#      `ps | grep vpn-rotator` could never match a running watcher. The guard
#      was always true and would have spawned a duplicate on every run. `ps -ef`
#      includes the argument.
if ! docker compose -p "$project" exec -T expressvpn sh -c "ps -ef | grep -v grep | grep -q vpn-rotator"; then
  MSYS_NO_PATHCONV=1 docker compose -p "$project" exec -T -d expressvpn sh -c \
    'exec sh /vpn-rotator.sh >> "${ROTATE_FLAG_FILE}.log" 2>&1'
  # -d cannot report failure, so confirm the watcher is actually there. A
  # scrape that thinks it can rotate but cannot is slower than one that knows
  # it cannot: it waits out a rotation that will never happen.
  sleep 2
  if ! docker compose -p "$project" exec -T expressvpn sh -c "ps -ef | grep -v grep | grep -q vpn-rotator"; then
    echo "Warning: vpn-rotator.sh did not start in project '$project'." >&2
    echo "Rotation requests will time out and fall back to waiting out rate limits." >&2
  fi
fi

# No --build on the runs below: ensure_scraper_image built this project's
# image (or decided the credential-failure reuse) during preflight, so a
# second build here would only repeat the registry metadata lookup.
if [ "$audit_divine_tail" = "1" ]; then
  # MSYS rewrites a leading /app argument into C:/Program Files/Git/app unless
  # conversion is disabled for this exact docker invocation. Same array the
  # audit preflight proved above.
  MSYS_NO_PATHCONV=1 docker compose -p "$project" run --rm --entrypoint python poe_scraper \
    "${audit_args[@]}"
  exit $?
fi

if [ -n "$range" ]; then
  docker compose -p "$project" run --rm poe_scraper "$category" --ranges "$range" "$@"
else
  docker compose -p "$project" run --rm poe_scraper "$category" "$@"
fi
