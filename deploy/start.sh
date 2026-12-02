#!/usr/bin/env bash
# Start or stop the CPU instance's stack the same way deploy.sh runs it, for the
# systemd unit at boot (deploy/autostart/smart-gateway-cpu.service).
#
#   deploy/start.sh start     bring the stack up and wait until it is healthy
#   deploy/start.sh stop      take it down
#
# It uses the Compose files deploy.sh uses: compose.yml, compose.https.yml when
# SITE_ADDRESS is set, compose.release.yml with the version in
# $STATE_DIR/current once a version has been deployed, and the files named in
# COMPOSE_EXTRA_FILES (such as compose.real.yml), all from env/deploy.env. So a
# reboot or an unshelve brings back what the last deploy left, not an older
# build. It never builds or pulls: it starts the images already on the host,
# and fails if one is missing.
set -euo pipefail
# shellcheck source=deploy/common.sh
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"

case ${1:-} in
    start)
        say "Starting $COMPOSE_PROJECT_NAME (version: $(current_version || true))"
        compose up -d --wait --wait-timeout "${DEPLOY_WAIT:-300}" --no-build --pull never
        ;;
    stop)
        compose down
        ;;
    *) die "usage: deploy/start.sh start|stop" ;;
esac
