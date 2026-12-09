#!/usr/bin/env bash
# Manage the GoLogin solver + worker containers on a VPS host.
#
#   sudo bash deploy/vps/manage.sh build
#   sudo bash deploy/vps/manage.sh up
#   sudo bash deploy/vps/manage.sh status
#   sudo bash deploy/vps/manage.sh logs worker
#   sudo bash deploy/vps/manage.sh down
#
# The worker reaches the master panel through the reverse SSH tunnel that runs
# on the PC (deploy/vps/tunnel.py) and binds 127.0.0.1:18081 on this host.
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ENV_FILE="${ENV_FILE:-/etc/gologin/worker.env}"
STORAGE_VOLUME="${STORAGE_VOLUME:-gologin-storage}"
WORKER_IMAGE="${WORKER_IMAGE:-gologin-worker:local}"
SOLVER_IMAGE="${SOLVER_IMAGE:-gologin-solver:local}"
WORKER_NAME="${WORKER_NAME:-gologin-worker}"
SOLVER_NAME="${SOLVER_NAME:-gologin-solver}"
SOLVER_PORT="${SOLVER_PORT:-6767}"
POOL_SIZE="${POOL_SIZE:-4}"
MASTER_TUNNEL="${MASTER_TUNNEL:-http://127.0.0.1:18081}"

log() { printf '[manage] %s\n' "$*"; }
die() { printf '[manage] ERROR: %s\n' "$*" >&2; exit 1; }
need_root() { [ "$(id -u)" -eq 0 ] || die "run with sudo"; }
need_docker() {
    command -v docker >/dev/null 2>&1 \
        || die "docker is not installed; run deploy/vps/bootstrap.sh first"
    docker info >/dev/null 2>&1 \
        || die "docker daemon is not running; systemctl start docker"
}

build() {
    need_root; need_docker
    log "building solver image: $SOLVER_IMAGE"
    docker build -t "$SOLVER_IMAGE" "$APP_DIR/deploy/railway/solver"
    log "building worker image: $WORKER_IMAGE"
    docker build -t "$WORKER_IMAGE" "$APP_DIR"
}

solver_up() {
    # The image's xvfb-run wrapper stalls under this Docker/kernel combination;
    # starting Xvfb explicitly and exec'ing node is reliable.
    docker rm -f "$SOLVER_NAME" >/dev/null 2>&1 || true
    docker run -d --name "$SOLVER_NAME" --restart unless-stopped \
        -p "127.0.0.1:${SOLVER_PORT}:6767" \
        -e "POOL_SIZE=${POOL_SIZE}" \
        --entrypoint /bin/bash "$SOLVER_IMAGE" -lc \
        'Xvfb :99 -screen 0 1280x1024x24 -nolisten tcp >/tmp/xvfb.log 2>&1 & export DISPLAY=:99; exec node server.js' \
        >/dev/null

    log "solver started; waiting for health"
    for _ in $(seq 1 60); do
        if curl -fsS "http://127.0.0.1:${SOLVER_PORT}/health" >/dev/null 2>&1; then
            log "solver healthy: $(curl -fsS "http://127.0.0.1:${SOLVER_PORT}/health")"
            return 0
        fi
        sleep 1
    done
    docker logs --tail 60 "$SOLVER_NAME" 2>&1 || true
    die "solver did not become healthy"
}

up() {
    need_root; need_docker
    [ -f "$ENV_FILE" ] \
        || die "missing $ENV_FILE; copy deploy/vps/worker.env.example and fill it in"

    solver_up

    docker rm -f "$WORKER_NAME" >/dev/null 2>&1 || true
    docker run -d --name "$WORKER_NAME" --restart unless-stopped \
        --network host --env-file "$ENV_FILE" \
        -v "${STORAGE_VOLUME}:/data/storage" "$WORKER_IMAGE" >/dev/null

    log "worker started: $(docker ps --filter "name=$WORKER_NAME" --format '{{.Status}}')"
    log "recent worker log:"
    docker logs --tail 12 "$WORKER_NAME" 2>&1 | sed 's/^/  /' || true
}

down() {
    need_root; need_docker
    docker rm -f "$WORKER_NAME" >/dev/null 2>&1 || true
    docker rm -f "$SOLVER_NAME" >/dev/null 2>&1 || true
    log "containers removed; volume $STORAGE_VOLUME kept"
}

status() {
    need_root; need_docker
    echo "--- containers ---"
    docker ps --filter "name=$WORKER_NAME" --filter "name=$SOLVER_NAME" \
        --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'
    echo "--- solver ---"
    curl -fsS -m 5 "http://127.0.0.1:${SOLVER_PORT}/health" || echo "solver unreachable"
    echo
    echo "--- master tunnel ---"
    curl -fsS -m 5 "${MASTER_TUNNEL}/healthz" \
        || echo "tunnel unreachable (start deploy/vps/tunnel.py on the PC)"
    echo
}

logs() {
    need_root; need_docker
    case "${1:-worker}" in
        worker) docker logs -f --tail 100 "$WORKER_NAME" ;;
        solver) docker logs -f --tail 100 "$SOLVER_NAME" ;;
        *) die "usage: manage.sh logs [worker|solver]" ;;
    esac
}

solve_test() {
    need_root; need_docker
    local url="${1:-https://app.gologin.com/sign_up}"
    local sitekey="${2:-0x4AAAAAAAQn-wN8S1gi-nJa}"
    curl -sS -m 150 --get "http://127.0.0.1:${SOLVER_PORT}/solve" \
        --data-urlencode "url=$url" --data-urlencode "sitekey=$sitekey"
    echo
}

case "${1:-}" in
    build) build ;;
    up) up ;;
    down) down ;;
    restart) down; up ;;
    status) status ;;
    logs) shift; logs "$@" ;;
    solve-test) shift; solve_test "$@" ;;
    *)
        cat <<EOF
Usage: sudo bash deploy/vps/manage.sh <command>

  build       Build the solver and worker images
  up          Start solver + worker
  down        Stop and remove both containers (volume kept)
  restart     down + up
  status      Container, solver and master-tunnel health
  logs [worker|solver]   Follow logs
  solve-test  Run one Turnstile solve through the local solver

Env file: $ENV_FILE
EOF
        exit 1
        ;;
esac
