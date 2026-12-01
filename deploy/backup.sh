#!/usr/bin/env bash
# Back up the gateway database with pg_dump, check the whole file reads back, copy it
# off the instance and prune old local copies.
#
#   deploy/backup.sh [--label NAME]
#
# Writes $BACKUP_DIR/gateway-<UTC time>[-NAME].dump (pg_dump custom format,
# mode 600) and prints its path as the last line. With BACKUP_REMOTE set
# (user@host:directory) it copies the file there with scp. Without it, or when
# the copy fails (the host may be shelved), it warns, logs copied_off_instance=no
# and still succeeds, because the checked local backup is what a deploy needs.
# A failed local dump or check still aborts.
# Needs the postgres container running. Nothing in the dump is message text:
# the gateway never stores it.
set -euo pipefail
# shellcheck source=deploy/common.sh
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"

label=""
while [ $# -gt 0 ]; do
    case $1 in
        --label)
            [ $# -ge 2 ] || die "--label needs a name"
            label=$2
            shift 2
            ;;
        *) die "usage: deploy/backup.sh [--label NAME]" ;;
    esac
done
case $label in
    *[!A-Za-z0-9_-]*) die "the label may hold only letters, digits, - and _" ;;
esac

postgres_running || die "the postgres container is not running; nothing to back up"

stamp=$(date -u +%Y%m%dT%H%M%SZ)
file="$BACKUP_DIR/gateway-$stamp${label:+-$label}.dump"
partial="$file.partial"
trap 'rm -f "$partial"' EXIT

say "Dumping the database to $file"
# The container's own user and database names; no password is needed on the
# container's local socket, so none passes through here.
compose exec -T postgres sh -c 'pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB"' >"$partial"
[ -s "$partial" ] || die "pg_dump wrote an empty file"

# Read the whole archive back. Listing the table of contents is not enough: it
# sits at the front of the file, so a truncated dump still lists every entry.
archive_whole "$partial" || die "the dump does not read back with pg_restore (truncated or damaged); nothing kept"
mv "$partial" "$file"
chmod 600 "$file"
say "Checked: pg_restore reads the whole archive"

if [ -n "$BACKUP_REMOTE" ]; then
    say "Copying to $BACKUP_REMOTE"
    # BACKUP_SCP_OPTS is split on purpose, so it can hold several options.
    # A failed copy is a warning: the checked local backup is what a deploy
    # needs, and the remote host may be shelved.
    # shellcheck disable=SC2086
    if scp -q -o BatchMode=yes $BACKUP_SCP_OPTS "$file" "$BACKUP_REMOTE/"; then
        copied=yes
    else
        say "WARNING: the copy to $BACKUP_REMOTE failed; the checked local backup is at $file"
        copied=no
    fi
else
    say "WARNING: BACKUP_REMOTE is not set, so this backup is only on this instance"
    copied=no
fi

# Prune each kind on its own. Safety backups (labels pre-deploy and pre-restore,
# taken by deploy.sh and restore.sh) keep the newest BACKUP_SAFETY_KEEP; every
# other backup keeps the newest BACKUP_KEEP. Counted apart, a run of retried
# deploys cannot push out the manual backups you took on purpose.
# shellcheck disable=SC2012
prune() { # prune KEEP FILE...   (FILE... newest first)
    local keep=$1
    shift
    [ "$#" -gt "$keep" ] && printf '%s\n' "${@:$((keep + 1))}" | while read -r old; do rm -f -- "$old"; done
    return 0
}
mapfile -t safety < <(ls -1t "$BACKUP_DIR"/gateway-*-pre-deploy.dump "$BACKUP_DIR"/gateway-*-pre-restore.dump 2>/dev/null)
mapfile -t regular < <(ls -1t "$BACKUP_DIR"/gateway-*.dump 2>/dev/null | grep -v -e '-pre-deploy\.dump$' -e '-pre-restore\.dump$' || true)
prune "$BACKUP_SAFETY_KEEP" ${safety[@]+"${safety[@]}"}
prune "$BACKUP_KEEP" ${regular[@]+"${regular[@]}"}

log_line "action=backup file=$(basename "$file") copied_off_instance=$copied result=ok"
say "$file"
