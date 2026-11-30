# Shared settings and helpers for deploy.sh, backup.sh and restore.sh. Source
# it; do not run it. It moves to the repository root, reads env/deploy.env
# when there is one (template: env/deploy.env.example), and sets the Compose
# command every script uses.

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$ROOT"

# Settings given on the command line win over env/deploy.env.
_before=$(export -p)
if [ -f env/deploy.env ]; then
    set -a
    # shellcheck disable=SC1091
    . env/deploy.env
    set +a
    eval "$_before"
fi
unset _before

# A leading ~ in a setting is the home directory (the shell does not expand it
# inside a sourced file).
expand_home() { printf '%s' "${1/#\~/$HOME}"; }

COMPOSE_PROJECT_NAME=${COMPOSE_PROJECT_NAME:-app-assignment-1}
IMAGE_REPO=${IMAGE_REPO:-ghcr.io/sv642-hub/app-assignment-1}
DEPLOY_LOG=$(expand_home "${DEPLOY_LOG:-~/deploy.log}")
STATE_DIR=$(expand_home "${STATE_DIR:-~/.smart-gateway}")
BACKUP_DIR=$(expand_home "${BACKUP_DIR:-~/backups}")
BACKUP_KEEP=${BACKUP_KEEP:-14}
BACKUP_SAFETY_KEEP=${BACKUP_SAFETY_KEEP:-14}
BACKUP_REMOTE=${BACKUP_REMOTE:-}
BACKUP_SCP_OPTS=${BACKUP_SCP_OPTS:-}
export COMPOSE_PROJECT_NAME IMAGE_REPO

umask 077
mkdir -p "$STATE_DIR" "$BACKUP_DIR"
chmod 700 "$STATE_DIR" "$BACKUP_DIR"

# The address the stack answers on, for health checks run on this host.
if [ -n "${SITE_ADDRESS:-}" ]; then
    BASE_URL=${BASE_URL:-https://$SITE_ADDRESS}
else
    BASE_URL=${BASE_URL:-http://127.0.0.1:8080}
fi

now() { date -u +%Y-%m-%dT%H:%M:%SZ; }

# One line to the deploy log: a timestamp, then key=value pairs.
log_line() {
    printf '%s %s\n' "$(now)" "$*" >>"$DEPLOY_LOG"
}

say() { printf '%s\n' "$*"; }
die() {
    printf 'ERROR: %s\n' "$*" >&2
    exit 1
}

# The version the stack runs now ("" before the first deploy) and the one
# before it. deploy.sh writes them after a deploy that passed its checks.
current_version() { cat "$STATE_DIR/current" 2>/dev/null || true; }
previous_version() { cat "$STATE_DIR/previous" 2>/dev/null || true; }

# docker compose with the project's files: HTTPS when SITE_ADDRESS is set, the
# published images when a version has been deployed, then each file named in
# COMPOSE_EXTRA_FILES (space separated, for example compose.real.yml). IMAGE_TAG
# picks the version; it defaults to the current one.
compose() {
    local files=(-f compose.yml) extra
    [ -n "${SITE_ADDRESS:-}" ] && files+=(-f compose.https.yml)
    IMAGE_TAG=${IMAGE_TAG:-$(current_version)}
    if [ -n "$IMAGE_TAG" ]; then
        files+=(-f compose.release.yml)
        export IMAGE_TAG
    fi
    for extra in ${COMPOSE_EXTRA_FILES:-}; do
        [ -f "$extra" ] || die "COMPOSE_EXTRA_FILES names $extra, which is not in $ROOT"
        files+=(-f "$extra")
    done
    docker compose "${files[@]}" "$@"
}

# compose.real.yml needs APP_VLLM_API_KEY. Read it from the key file the
# runbook already uses, unless the shell has it, so a boot start, a deploy and a
# rollback all keep real Qwen. The key is never printed or written anywhere.
VLLM_KEY_FILE=$(expand_home "${VLLM_KEY_FILE:-~/.vllm_api_key}")
case " ${COMPOSE_EXTRA_FILES:-} " in
    *" compose.real.yml "*)
        if [ -z "${APP_VLLM_API_KEY:-}" ]; then
            [ -r "$VLLM_KEY_FILE" ] ||
                die "compose.real.yml needs the vLLM key: export APP_VLLM_API_KEY or create $VLLM_KEY_FILE"
            APP_VLLM_API_KEY=$(<"$VLLM_KEY_FILE")
        fi
        export APP_VLLM_API_KEY
        ;;
esac

# What the database is, for a backup before a change. Prints one word:
#   running  the postgres container is up
#   stopped  a container or the data volume exists but postgres is not up
#   fresh    no container and no volume: nothing to lose
# It fails closed. If Docker cannot answer, it says so and returns non-zero, so
# a caller never mistakes "could not look" for "nothing there".
postgres_state() {
    local id running volumes
    id=$(compose ps -a -q postgres) || {
        say "cannot ask Docker about the postgres container" >&2
        return 1
    }
    if [ -n "$id" ]; then
        running=$(docker inspect -f '{{.State.Running}}' "$id" 2>/dev/null) || {
            say "cannot inspect the postgres container $id" >&2
            return 1
        }
        if [ "$running" = true ]; then echo running; else echo stopped; fi
        return 0
    fi
    volumes=$(docker volume ls -q --filter "name=^${COMPOSE_PROJECT_NAME}_postgres-data\$" 2>/dev/null) || {
        say "cannot list Docker volumes" >&2
        return 1
    }
    if [ -n "$volumes" ]; then echo stopped; else echo fresh; fi
}

# True when the postgres container is running. Fails (and says so) when Docker
# cannot tell, the same as for a stopped container.
postgres_running() {
    [ "$(postgres_state)" = running ]
}

# Wait until GET /v1/ready answers 200, for up to $1 seconds.
wait_ready() {
    local limit=${1:-120} waited=0
    until curl -fsS --max-time 5 "$BASE_URL/v1/ready" >/dev/null 2>&1; do
        waited=$((waited + 3))
        [ "$waited" -ge "$limit" ] && return 1
        sleep 3
    done
}

# Prove a dump is a whole archive by reading all of it. `pg_restore --list` only
# reads the table of contents, which is at the front, so a file cut off mid-way
# still lists every entry; `pg_restore -f /dev/null` reads every data block and
# exits non-zero on a truncated or damaged file. Reads the file on stdin, so it
# works whether the file is on the host or the container.
archive_whole() {
    compose exec -T postgres pg_restore -f /dev/null <"$1" >/dev/null
}
