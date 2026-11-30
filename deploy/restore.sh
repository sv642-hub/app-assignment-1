#!/usr/bin/env bash
# Restore the gateway database from a backup made by deploy/backup.sh.
#
#   deploy/restore.sh --verify FILE    prove the backup restores, touching nothing live
#   deploy/restore.sh FILE --yes       replace the live database with the backup
#
# --verify restores into a scratch database, counts the rows of every table,
# and drops the scratch database. Run it after a backup to know the backup
# works before you need it.
#
# A live restore stops the gateway, then takes a safety backup of what is there
# now (label pre-restore; if it fails the gateway is started again and nothing is
# restored), replaces every table inside one transaction (so a bad file
# leaves the old data in place, and tables a newer release added do not survive an
# older backup), starts the stack again and waits for it to be ready. If it does
# not become ready, the safety backup is put back and the script fails. It refuses to run without --yes: it overwrites request history.
set -euo pipefail
# shellcheck source=deploy/common.sh
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"

verify=no
yes=no
file=""
for arg in "$@"; do
    case $arg in
        --verify) verify=yes ;;
        --yes) yes=yes ;;
        -*) die "usage: deploy/restore.sh --verify FILE | deploy/restore.sh FILE --yes" ;;
        *) file=$arg ;;
    esac
done
[ -n "$file" ] || die "usage: deploy/restore.sh --verify FILE | deploy/restore.sh FILE --yes"
[ -f "$file" ] || die "no such file: $file"
postgres_running || die "the postgres container is not running"

# Refuse a truncated or damaged file now, before anything is stopped or dropped.
say "Checking that $file is a whole archive"
archive_whole "$file" || die "$file is truncated or damaged (pg_restore cannot read all of it); nothing was changed"

# Row counts of every table in a database (default: the live one), one
# "table<TAB>count" line each.
row_counts() {
    compose exec -T postgres sh -c \
        'psql -U "$POSTGRES_USER" -d "${1:-$POSTGRES_DB}" -At -F "	" -v ON_ERROR_STOP=1' _ "${1:-}" <<'SQL'
SELECT table_name,
       (xpath('/row/c/text()',
              query_to_xml(format('SELECT count(*) AS c FROM %I.%I', table_schema, table_name),
                           false, true, '')))[1]::text
FROM information_schema.tables
WHERE table_schema = 'public' AND table_type = 'BASE TABLE'
ORDER BY table_name;
SQL
}

if [ "$verify" = yes ]; then
    scratch="restore_check_$(date -u +%Y%m%d%H%M%S)"
    say "Restoring $file into the scratch database $scratch"
    compose exec -T postgres sh -c 'createdb -U "$POSTGRES_USER" '"$scratch"
    trap 'compose exec -T postgres sh -c "dropdb -U \"\$POSTGRES_USER\" --if-exists '"$scratch"'" >/dev/null 2>&1 || true' EXIT
    compose exec -T postgres sh -c \
        'pg_restore -U "$POSTGRES_USER" -d '"$scratch"' --no-owner --exit-on-error' <"$file"
    counts=$(row_counts "$scratch")
    say "Rows per table in the backup:"
    say "$counts" | sed 's/^/  /'
    grep -q '^schema_migrations	' <<<"$counts" || die "the backup has no schema_migrations table"
    log_line "action=restore-verify file=$(basename "$file") result=ok"
    say "OK: the backup restores. The scratch database is dropped."
    exit 0
fi

[ "$yes" = yes ] || die "this replaces the live database; run again with --yes to confirm"

# Stop the writers first. A safety backup taken while the gateway still runs
# would miss requests saved between the dump and the stop, and those would be
# lost in both the restored data and the safety copy.
say "Stopping the gateway so nothing writes during the backup or the restore"
compose stop proxy gateway

say "Taking a safety backup of the live database"
if ! safety=$("$ROOT/deploy/backup.sh" --label pre-restore | tail -n 1) || [ -z "$safety" ]; then
    compose start gateway proxy || true
    log_line "action=restore file=$(basename "$file") result=failed reason=safety-backup"
    die "the safety backup failed, so nothing was restored; the gateway is running again"
fi
say "Safety backup: $safety"

# Replace the live tables with the contents of a dump, in one transaction: first
# drop every table, view, sequence, function and type in the public schema, then
# load the dump.
# Dropping first matters. pg_restore --clean only drops what the dump contains,
# so restoring an older backup over a newer database left the newer tables
# behind; the gateway then crashed on its first migration ("relation ... already
# exists") and the restore looked successful. The schema itself (and the grants
# on it) stays, and one failing statement rolls the whole thing back.
# Objects that belong to a table (owned sequences, indexes) or to an extension
# go with their owner and are skipped. Functions and types go last, after the
# tables that may use them; a table's own row type goes with the table.
DROP_ALL_SQL='DO $do$ DECLARE r record; BEGIN
  FOR r IN SELECT c.relname, c.relkind FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
           WHERE n.nspname = $$public$$ AND c.relkind IN ($$r$$, $$p$$, $$v$$, $$m$$, $$S$$)
           AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = c.oid AND d.deptype IN ($$a$$, $$i$$, $$e$$)) LOOP
    EXECUTE format($$DROP %s IF EXISTS public.%I CASCADE$$,
      CASE r.relkind WHEN $$v$$ THEN $$VIEW$$ WHEN $$m$$ THEN $$MATERIALIZED VIEW$$
                     WHEN $$S$$ THEN $$SEQUENCE$$ ELSE $$TABLE$$ END, r.relname);
  END LOOP;
  FOR r IN SELECT p.oid::regprocedure::text AS sig, p.prokind FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
           WHERE n.nspname = $$public$$ AND p.prokind IN ($$f$$, $$p$$, $$a$$)
           AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = $$e$$) LOOP
    EXECUTE format($$DROP %s IF EXISTS %s CASCADE$$,
      CASE r.prokind WHEN $$p$$ THEN $$PROCEDURE$$ WHEN $$a$$ THEN $$AGGREGATE$$ ELSE $$FUNCTION$$ END, r.sig);
  END LOOP;
  FOR r IN SELECT t.oid::regtype::text AS name FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
           WHERE n.nspname = $$public$$
           AND (t.typtype IN ($$e$$, $$d$$, $$r$$, $$m$$)
                OR (t.typtype = $$c$$ AND EXISTS (SELECT 1 FROM pg_class c WHERE c.oid = t.typrelid AND c.relkind = $$c$$)))
           AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = t.oid AND d.deptype = $$e$$) LOOP
    EXECUTE format($$DROP TYPE IF EXISTS %s CASCADE$$, r.name);
  END LOOP; END $do$;'
# pg_restore writes the dump's SQL to a temp file first and its exit status is
# checked; only then does psql run the drop and the SQL in one transaction.
# Streaming them (pg_restore | psql) lost data: a sh pipeline returns only
# psql's status, and psql commits at the end of its input, so a pg_restore that
# failed part-way (a truncated file) was ignored after every table was dropped.
replace_database() {
    compose exec -T postgres sh -c \
        'set -e
         d=$(mktemp -d); trap "rm -rf \"$d\"" EXIT
         printf "%s\n" "$1" >"$d/drop.sql"
         pg_restore -U "$POSTGRES_USER" --no-owner -f "$d/restore.sql"
         psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -q -v ON_ERROR_STOP=1 --single-transaction -o /dev/null -f "$d/drop.sql" -f "$d/restore.sql"' \
        _ "$DROP_ALL_SQL" <"$1"
}

say "Restoring $file"
if ! replace_database "$file"; then
    compose start gateway proxy || true
    log_line "action=restore file=$(basename "$file") safety=$(basename "$safety") result=failed"
    die "the restore failed; the database is as it was. Safety backup: $safety"
fi

# The proof that a restore worked is a gateway that serves, not an exit code.
# If it does not come up, put the safety backup back and say so.
say "Starting the gateway"
if ! { compose up -d --wait --wait-timeout 300 --no-build --pull never && wait_ready 120; }; then
    say "The gateway did not become ready on the restored data; putting the safety backup back" >&2
    compose stop proxy gateway || true
    if replace_database "$safety" &&
        compose up -d --wait --wait-timeout 300 --no-build --pull never && wait_ready 120; then
        log_line "action=restore file=$(basename "$file") safety=$(basename "$safety") result=failed reason=not-ready fallback=ok"
        die "the gateway did not become ready after the restore, so the safety backup was put back and the old data is serving again. Backup that failed: $file"
    fi
    log_line "action=restore file=$(basename "$file") safety=$(basename "$safety") result=failed reason=not-ready fallback=failed"
    die "the gateway did not become ready after the restore, and putting the safety backup back also failed. Restore by hand from $safety"
fi
counts=$(row_counts)
say "Rows per table after the restore:"
say "$counts" | sed 's/^/  /'
log_line "action=restore file=$(basename "$file") safety=$(basename "$safety") result=ok"
say "OK: restored from $file"
