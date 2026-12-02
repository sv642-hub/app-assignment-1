"""deploy/deploy.sh, backup.sh and restore.sh against a fake `docker` and `curl`.

The fakes record every call in a log file, so the tests check what the scripts
ask Docker to do, and in what order, without a Docker daemon or a network.
"""

import json
import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("flock") is None,
    reason="the deploy scripts need bash and flock",
)

FAKE_DOCKER = '''#!/usr/bin/env python3
"""A stand-in for docker. Behaviour comes from environment variables."""
import hashlib, os, sys

args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as log:
    tag = os.environ.get("IMAGE_TAG", "")
    log.write(" ".join(args) + " | IMAGE_TAG=" + tag + "\\n")
line = " ".join(args)
if args[0] == "inspect":
    if os.environ.get("FAKE_INSPECT_FAIL"):
        sys.exit(1)
    started = os.path.exists(os.environ["FAKE_LOG"] + ".pgup")
    print("false" if os.environ.get("FAKE_PG_STOPPED") and not started else "true")
elif args[:2] == ["volume", "ls"]:
    if os.environ.get("FAKE_VOLUME_LS_FAIL"):
        sys.exit(1)
    if os.environ.get("FAKE_VOLUME"):
        print("app-assignment-1_postgres-data")
elif args[:2] == ["image", "inspect"]:
    ref = args[-1]
    print("ghcr.io/x/y@sha256:" + hashlib.sha256(ref.encode()).hexdigest()[:12])
elif args[0] == "compose":
    marker = os.environ["FAKE_LOG"] + ".pgup"
    if " up " in line and line.endswith(" postgres"):
        open(marker, "w").close()
    if os.environ.get("FAKE_REAL_PG") and ("pg_dump" in line or "pg_restore" in line):
        # Run the script text for real, against a local Postgres.
        import subprocess
        i = args.index("sh") if "sh" in args else args.index("postgres") + 1
        sys.exit(subprocess.run(args[i:], stdin=sys.stdin).returncode)
    elif " ps -a -q postgres" in line:
        if os.environ.get("FAKE_PS_FAIL"):
            sys.exit(1)
        if os.environ.get("FAKE_NO_POSTGRES") and not os.path.exists(marker):
            sys.exit(0)
        print("pgid")
    elif " pull " in line + " ":
        if os.environ.get("FAKE_PULL_FAIL", "-") == os.environ.get("IMAGE_TAG"):
            sys.exit(1)
    elif " up " in line:
        if os.environ.get("FAKE_UP_FAIL", "-") == os.environ.get("IMAGE_TAG"):
            sys.exit(1)
    elif "pg_dump" in line:
        sys.stdout.write("" if os.environ.get("FAKE_EMPTY_DUMP") else "PGDMP-bytes")
    elif "pg_restore -f /dev/null" in line:
        sys.stdin.read()
        if os.environ.get("FAKE_TRUNCATED"):
            print("pg_restore: error: end of file", file=sys.stderr)
            sys.exit(1)
    elif "pg_restore" in line:
        sys.stdin.read()
        if os.environ.get("FAKE_RESTORE_FAIL"):
            sys.exit(1)
    elif "psql" in line:
        sys.stdin.read()
        print("requests\\t3\\nschema_migrations\\t8")
'''

FAKE_CURL = """#!/usr/bin/env bash
echo "curl $*" >>"$FAKE_LOG"
[ -z "${FAKE_NOT_READY:-}" ] || exit 1
# Not ready until the second restore (the safety backup going back in).
if [ -n "${FAKE_NOT_READY_AFTER_RESTORE:-}" ]; then
    [ "$(grep -c -e '--single-transaction' "$FAKE_LOG")" -ge 2 ] || exit 1
fi
"""

FAKE_SCP = """#!/usr/bin/env bash
echo "scp $*" >>"$FAKE_LOG"
[ -z "${FAKE_SCP_FAIL:-}" ]
"""


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    """A PATH with the fakes first, and every state directory under tmp_path."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in [
        ("docker", FAKE_DOCKER),
        ("curl", FAKE_CURL),
        ("scp", FAKE_SCP),
        ("sleep", "#!/usr/bin/env bash\nexit 0\n"),
    ]:
        path = bin_dir / name
        path.write_text(body)
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "FAKE_LOG": str(tmp_path / "calls.log"),
        "DEPLOY_LOG": str(tmp_path / "deploy.log"),
        "STATE_DIR": str(tmp_path / "state"),
        "BACKUP_DIR": str(tmp_path / "backups"),
        "DEPLOY_GOLDEN_CMD": "true",
    }


def run(script: str, env: dict[str, str], *args: str, **extra: str):
    return subprocess.run(
        ["bash", str(ROOT / "deploy" / script), *args],
        env={**env, **extra},
        capture_output=True,
        text=True,
        cwd=ROOT,
    )


def calls(env: dict[str, str]) -> list[str]:
    path = Path(env["FAKE_LOG"])
    return path.read_text().splitlines() if path.exists() else []


def backup_log(env: dict[str, str]) -> list[str]:
    """The backup lines of the deploy log."""
    path = Path(env["DEPLOY_LOG"])
    return [ln for ln in path.read_text().splitlines() if "action=backup" in ln]


def deploy_log(env: dict[str, str]) -> list[str]:
    """The deploy and rollback lines (backups write their own lines too)."""
    path = Path(env["DEPLOY_LOG"])
    lines = path.read_text().splitlines() if path.exists() else []
    return [ln for ln in lines if "action=backup" not in ln]


def state(env: dict[str, str], name: str) -> str:
    path = Path(env["STATE_DIR"]) / name
    return path.read_text().strip() if path.exists() else ""


# --- deploy ---------------------------------------------------------------


def test_deploy_records_digests_and_the_deploy_log(env):
    result = run("deploy.sh", env, "1.0.0")
    assert result.returncode == 0, result.stderr
    (line,) = deploy_log(env)
    assert "action=deploy version=1.0.0 previous=none" in line
    assert "gateway=sha256:" in line and "proxy=sha256:" in line
    assert line.endswith("result=ok")
    assert state(env, "current") == "1.0.0"
    log = "\n".join(calls(env))
    # Pulled and started the published images, never built.
    assert "pull gateway proxy | IMAGE_TAG=1.0.0" in log
    assert "--no-build --pull never | IMAGE_TAG=1.0.0" in log
    assert "compose.release.yml" in log
    assert "/v1/ready" in log


def test_deploy_pulls_the_stack_dependencies_before_starting(env):
    """--pull never needs Postgres and the rest present on a clean host."""
    run("deploy.sh", env, "1.0.0")
    log = calls(env)
    deps = next(i for i, c in enumerate(log) if "pull --ignore-buildable" in c)
    start = next(i for i, c in enumerate(log) if "--pull never" in c)
    assert deps < start


def test_deploy_backs_up_before_it_pulls(env):
    run("deploy.sh", env, "1.0.0")
    log = calls(env)
    dump = next(i for i, c in enumerate(log) if "pg_dump" in c)
    pull = next(i for i, c in enumerate(log) if " pull " in c)
    assert dump < pull
    (backup,) = Path(env["BACKUP_DIR"]).glob("gateway-*-pre-deploy.dump")
    assert backup.read_text() == "PGDMP-bytes"
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    assert backup.name in "\n".join(deploy_log(env))


def test_first_deploy_has_nothing_to_back_up(env):
    # No container and no data volume: only then is a backup skipped.
    result = run("deploy.sh", env, "1.0.0", FAKE_NO_POSTGRES="1")
    assert result.returncode == 0, result.stderr
    assert any("volume ls" in c for c in calls(env))
    assert not any("pg_dump" in c for c in calls(env))
    assert "backup=none" in deploy_log(env)[0]


def test_a_release_tag_with_a_v_deploys_the_image_without_it(env):
    # #155 pushes X.Y.Z for the git tag vX.Y.Z.
    result = run("deploy.sh", env, "v1.2.0")
    assert result.returncode == 0, result.stderr
    assert any(c.endswith("pull gateway proxy | IMAGE_TAG=1.2.0") for c in calls(env))
    assert state(env, "current") == "1.2.0"
    assert "version=1.2.0" in deploy_log(env)[0]


def _nothing_changed(env, version="1.0.0"):
    # Starting a stopped postgres to back it up is not a change to the stack.
    assert not any(
        " pull " in c or c.endswith(f"IMAGE_TAG={version}") for c in calls(env)
    )
    assert state(env, "current") == ""


@pytest.mark.parametrize(
    "fault", ["FAKE_PS_FAIL", "FAKE_INSPECT_FAIL", "FAKE_VOLUME_LS_FAIL"]
)
def test_deploy_stops_when_docker_cannot_say_whether_a_database_exists(env, fault):
    extra = {fault: "1"}
    if fault == "FAKE_VOLUME_LS_FAIL":
        extra["FAKE_NO_POSTGRES"] = "1"
    result = run("deploy.sh", env, "1.0.0", **extra)
    assert result.returncode != 0
    assert "nothing to back up" not in result.stdout
    assert not any("pg_dump" in c for c in calls(env))
    _nothing_changed(env)


def test_deploy_backs_up_a_stopped_database_that_has_data(env):
    result = run("deploy.sh", env, "1.0.0", FAKE_PG_STOPPED="1")
    assert result.returncode == 0, result.stderr
    log = calls(env)
    start = next(i for i, c in enumerate(log) if " up " in c and "postgres" in c)
    dump = next(i for i, c in enumerate(log) if "pg_dump" in c)
    pull = next(i for i, c in enumerate(log) if " pull " in c)
    assert start < dump < pull
    (backup,) = Path(env["BACKUP_DIR"]).glob("gateway-*-pre-deploy.dump")
    assert backup.name in deploy_log(env)[0]


def test_deploy_backs_up_when_only_the_data_volume_is_left(env):
    result = run("deploy.sh", env, "1.0.0", FAKE_NO_POSTGRES="1", FAKE_VOLUME="1")
    assert result.returncode == 0, result.stderr
    assert any("pg_dump" in c for c in calls(env))
    assert "backup=none" not in deploy_log(env)[0]


def test_an_existing_database_that_cannot_be_backed_up_stops_the_deploy(env):
    result = run("deploy.sh", env, "1.0.0", FAKE_PG_STOPPED="1", FAKE_EMPTY_DUMP="1")
    assert result.returncode != 0
    _nothing_changed(env)


def test_a_failed_backup_stops_the_deploy_before_anything_changes(env):
    result = run("deploy.sh", env, "1.0.0", FAKE_EMPTY_DUMP="1")
    assert result.returncode != 0
    assert not any(" pull " in c or " up " in c for c in calls(env))
    assert state(env, "current") == ""


def test_a_second_deploy_keeps_the_previous_version(env):
    run("deploy.sh", env, "1.0.0")
    run("deploy.sh", env, "1.1.0")
    assert state(env, "current") == "1.1.0"
    assert state(env, "previous") == "1.0.0"
    assert "previous=1.0.0" in deploy_log(env)[-1]


def test_rolling_back_is_the_same_script_with_an_older_version(env):
    run("deploy.sh", env, "1.0.0")
    run("deploy.sh", env, "1.1.0")
    result = run("deploy.sh", env, "previous")
    assert result.returncode == 0, result.stderr
    assert state(env, "current") == "1.0.0"
    assert "version=1.0.0 previous=1.1.0" in deploy_log(env)[-1]


def test_a_failed_start_rolls_back_to_the_previous_version(env):
    run("deploy.sh", env, "1.0.0")
    result = run("deploy.sh", env, "2.0.0", FAKE_UP_FAIL="2.0.0")
    assert result.returncode != 0
    assert "1.0.0 is running again" in result.stderr
    lines = deploy_log(env)
    assert "version=2.0.0" in lines[-2] and "result=failed reason=start" in lines[-2]
    assert "action=rollback version=1.0.0 from=2.0.0" in lines[-1]
    assert lines[-1].endswith("result=ok")
    # The failed version was never recorded as current.
    assert state(env, "current") == "1.0.0"


def test_a_failed_golden_set_rolls_back_too(env):
    run("deploy.sh", env, "1.0.0")
    result = run("deploy.sh", env, "2.0.0", DEPLOY_GOLDEN_CMD="false")
    assert result.returncode != 0
    assert "reason=golden" in deploy_log(env)[-2]
    assert state(env, "current") == "1.0.0"


def test_not_ready_counts_as_a_failure(env):
    result = run("deploy.sh", env, "1.0.0", FAKE_NOT_READY="1", READY_WAIT="3")
    assert result.returncode != 0
    assert "reason=ready" in deploy_log(env)[0]
    assert state(env, "current") == ""


def test_no_rollback_leaves_the_failed_version_running(env):
    run("deploy.sh", env, "1.0.0")
    result = run("deploy.sh", env, "2.0.0", "--no-rollback", FAKE_UP_FAIL="2.0.0")
    assert result.returncode != 0
    assert not any("action=rollback" in line for line in deploy_log(env))


def test_a_failed_pull_changes_nothing(env):
    run("deploy.sh", env, "1.0.0")
    result = run("deploy.sh", env, "9", FAKE_PULL_FAIL="9")
    assert result.returncode != 0
    assert "nothing was changed" in result.stderr
    assert not any("IMAGE_TAG=9" in c and " up " in c for c in calls(env))
    assert state(env, "current") == "1.0.0"


@pytest.mark.parametrize("bad", ["../etc", "1;rm", "-x", "a b", ""])
def test_a_bad_version_is_refused(env, bad):
    result = run("deploy.sh", env, bad)
    assert result.returncode != 0
    assert calls(env) == []


def test_previous_with_no_history_is_an_error(env):
    result = run("deploy.sh", env, "previous")
    assert result.returncode != 0
    assert "no previous version" in result.stderr


# --- backup ---------------------------------------------------------------


def test_backup_checks_the_file_and_warns_without_a_remote(env):
    result = run("backup.sh", env)
    assert result.returncode == 0, result.stderr
    assert "WARNING: BACKUP_REMOTE is not set" in result.stdout
    (backup,) = Path(env["BACKUP_DIR"]).glob("gateway-*.dump")
    assert result.stdout.strip().splitlines()[-1] == str(backup)
    assert "copied_off_instance=no" in backup_log(env)[0]
    assert not list(Path(env["BACKUP_DIR"]).glob("*.partial"))


def test_backup_copies_off_the_instance_with_scp(env):
    result = run("backup.sh", env, BACKUP_REMOTE="me@host:backups")
    assert result.returncode == 0, result.stderr
    scp = next(c for c in calls(env) if c.startswith("scp"))
    assert "BatchMode=yes" in scp and scp.endswith("me@host:backups/")
    assert "copied_off_instance=yes" in backup_log(env)[0]


def test_backup_keeps_the_local_file_when_the_copy_fails(env):
    result = run("backup.sh", env, BACKUP_REMOTE="me@host:b", FAKE_SCP_FAIL="1")
    assert result.returncode == 0, result.stderr
    assert "WARNING: the copy to me@host:b failed" in result.stdout
    (backup,) = Path(env["BACKUP_DIR"]).glob("gateway-*.dump")
    assert result.stdout.strip().splitlines()[-1] == str(backup)
    assert "copied_off_instance=no" in backup_log(env)[0]


def test_backup_rejects_an_empty_dump_and_keeps_no_file(env):
    result = run("backup.sh", env, FAKE_EMPTY_DUMP="1")
    assert result.returncode != 0
    assert list(Path(env["BACKUP_DIR"]).iterdir()) == []


def test_backup_keeps_only_the_newest_files(env):
    backups = Path(env["BACKUP_DIR"])
    backups.mkdir()
    for n in range(5):
        old = backups / f"gateway-2020010{n}T000000Z.dump"
        old.write_text("x")
        os.utime(old, (1_000_000 + n, 1_000_000 + n))
    result = run("backup.sh", env, BACKUP_KEEP="3")
    assert result.returncode == 0, result.stderr
    kept = sorted(p.name for p in backups.glob("gateway-*.dump"))
    assert len(kept) == 3
    assert "gateway-20200100T000000Z.dump" not in kept


def test_backup_label_is_limited_to_safe_characters(env):
    assert run("backup.sh", env, "--label", "a/b").returncode != 0
    assert run("backup.sh", env, "--label", "pre-deploy").returncode == 0


def test_backup_needs_a_running_database(env):
    result = run("backup.sh", env, FAKE_NO_POSTGRES="1")
    assert result.returncode != 0
    assert "not running" in result.stderr


# --- restore --------------------------------------------------------------


@pytest.fixture
def dump(tmp_path: Path) -> Path:
    path = tmp_path / "gateway-test.dump"
    path.write_text("PGDMP-bytes")
    return path


def test_restore_refuses_without_yes(env, dump):
    result = run("restore.sh", env, str(dump))
    assert result.returncode != 0
    assert "--yes" in result.stderr
    assert not any("--single-transaction" in c for c in calls(env))
    assert not any(" stop " in c + " " for c in calls(env))


def test_restore_verify_uses_a_scratch_database_and_drops_it(env, dump):
    result = run("restore.sh", env, "--verify", str(dump))
    assert result.returncode == 0, result.stderr
    log = "\n".join(calls(env))
    assert "createdb" in log and "restore_check_" in log and "dropdb" in log
    # The live database is never the target of a verify.
    assert "--single-transaction" not in log
    assert "schema_migrations" in result.stdout
    assert "action=restore-verify" in deploy_log(env)[0]


def test_live_restore_stops_the_gateway_before_the_safety_backup(env, dump):
    result = run("restore.sh", env, str(dump), "--yes")
    assert result.returncode == 0, result.stderr
    log = calls(env)
    dumped = next(i for i, c in enumerate(log) if "pg_dump" in c)
    stopped = next(i for i, c in enumerate(log) if " stop " in c + " ")
    restored = next(i for i, c in enumerate(log) if "--single-transaction" in c)
    assert stopped < dumped < restored
    assert list(Path(env["BACKUP_DIR"]).glob("*-pre-restore.dump"))
    assert deploy_log(env)[-1].endswith("result=ok")


def test_a_failed_safety_backup_restores_nothing_and_restarts_the_gateway(env, dump):
    result = run("restore.sh", env, str(dump), "--yes", FAKE_EMPTY_DUMP="1")
    assert result.returncode != 0
    assert "nothing was restored" in result.stderr
    log = calls(env)
    assert not any("--single-transaction" in c for c in log)
    stopped = next(i for i, c in enumerate(log) if " stop " in c + " ")
    started = next(i for i, c in enumerate(log) if " start " in c + " ")
    assert stopped < started
    assert "reason=safety-backup" in deploy_log(env)[-1]


def test_a_failed_restore_starts_the_old_stack_and_names_the_safety_backup(env, dump):
    result = run("restore.sh", env, str(dump), "--yes", FAKE_RESTORE_FAIL="1")
    assert result.returncode != 0
    assert "the database is as it was" in result.stderr
    assert any(" start " in c + " " for c in calls(env))
    assert "result=failed" in deploy_log(env)[-1]


def test_a_gateway_that_never_gets_ready_puts_the_safety_backup_back(env, dump):
    result = run(
        "restore.sh", env, str(dump), "--yes", FAKE_NOT_READY_AFTER_RESTORE="1"
    )
    assert result.returncode != 0
    assert "safety backup was put back" in result.stderr
    restores = [c for c in calls(env) if "--single-transaction" in c]
    assert len(restores) == 2
    assert "fallback=ok" in deploy_log(env)[-1]
    assert "reason=not-ready" in deploy_log(env)[-1]


def test_a_failed_fallback_says_so_and_names_the_safety_backup(env, dump):
    result = run("restore.sh", env, str(dump), "--yes", FAKE_NOT_READY="1")
    assert result.returncode != 0
    assert "also failed" in result.stderr
    assert "fallback=failed" in deploy_log(env)[-1]


# --- restore against a real Postgres ----------------------------------------


def _pg_bin(name: str) -> str | None:
    found = sorted(Path("/usr/lib/postgresql").glob(f"*/bin/{name}"))
    return str(found[-1]) if found else shutil.which(name)


@pytest.fixture
def local_pg():
    """A throwaway Postgres cluster; skipped where the server binaries are missing."""
    initdb, pg_ctl = _pg_bin("initdb"), _pg_bin("pg_ctl")
    if not (initdb and pg_ctl and shutil.which("pg_restore") and shutil.which("psql")):
        pytest.skip("needs a local Postgres server and client tools")
    base = Path(tempfile.mkdtemp(prefix="pgtest"))
    base.chmod(0o755)
    data, sock, port = base / "data", base / "sock", "55439"
    sock.mkdir()
    prefix: list[str] = []
    if os.geteuid() == 0:  # Postgres refuses to run as root
        prefix = ["runuser", "-u", "postgres", "--"]
        for d in (base, sock):
            shutil.chown(d, "postgres")
    user = "gw"
    subprocess.run(
        [*prefix, initdb, "-D", str(data), "-U", user, "-A", "trust"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            *prefix,
            pg_ctl,
            "-D",
            str(data),
            "-w",
            "-l",
            str(base / "log"),
            "-o",
            f"-p {port} -k {sock} -c listen_addresses=''",
            "start",
        ],
        check=True,
        capture_output=True,
    )
    pg_env = {
        "PGHOST": str(sock),
        "PGPORT": port,
        "POSTGRES_USER": user,
        "POSTGRES_DB": "gw",
    }
    subprocess.run(
        ["createdb", "-U", user, "gw"], check=True, env={**os.environ, **pg_env}
    )
    try:
        yield pg_env
    finally:
        subprocess.run(
            [*prefix, pg_ctl, "-D", str(data), "-m", "immediate", "stop"],
            capture_output=True,
        )
        shutil.rmtree(base, ignore_errors=True)


def _sql(pg_env: dict[str, str], sql: str) -> str:
    out = subprocess.run(
        ["psql", "-U", pg_env["POSTGRES_USER"], "-d", "gw", "-At", "-c", sql],
        env={**os.environ, **pg_env},
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


def test_restoring_an_older_backup_removes_tables_a_newer_release_added(
    env, local_pg, tmp_path
):
    """The rehearsal bug: an older dump over a newer database left the newer
    tables behind, and the gateway then crashed on its migration."""
    _sql(
        local_pg,
        "CREATE TABLE schema_migrations (version int); "
        "INSERT INTO schema_migrations VALUES (7); "
        "CREATE TABLE requests (id int); INSERT INTO requests VALUES (1)",
    )
    old = tmp_path / "old.dump"
    with old.open("wb") as fh:
        subprocess.run(
            ["pg_dump", "-Fc", "-U", local_pg["POSTGRES_USER"], "-d", "gw"],
            env={**os.environ, **local_pg},
            stdout=fh,
            check=True,
        )
    # The newer release: a table the old dump knows nothing about, plus new data.
    _sql(
        local_pg,
        "CREATE TABLE monitor_samples (id int); "
        "CREATE VIEW v AS SELECT * FROM monitor_samples; "
        "INSERT INTO schema_migrations VALUES (8); INSERT INTO requests VALUES (2)",
    )
    result = run(
        "restore.sh", {**env, **local_pg, "FAKE_REAL_PG": "1"}, str(old), "--yes"
    )
    assert result.returncode == 0, result.stderr
    assert _sql(
        local_pg,
        "SELECT string_agg(table_name, ',' ORDER BY table_name) "
        "FROM information_schema.tables WHERE table_schema = 'public'",
    ) == ("requests,schema_migrations")
    assert _sql(local_pg, "SELECT string_agg(id::text, ',') FROM requests") == "1"
    assert _sql(local_pg, "SELECT max(version) FROM schema_migrations") == "7"
    # The safety backup still holds the newer state.
    safety = next(Path(env["BACKUP_DIR"]).glob("*-pre-restore.dump"))
    listing = subprocess.run(
        ["pg_restore", "--list", str(safety)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "monitor_samples" in listing


def test_backup_rejects_a_truncated_dump_and_keeps_no_file(env):
    result = run("backup.sh", env, FAKE_TRUNCATED="1")
    assert result.returncode != 0
    assert "truncated or damaged" in result.stderr
    assert not list(Path(env["BACKUP_DIR"]).glob("gateway-*"))


def test_restore_refuses_a_truncated_file_before_stopping_anything(env, dump):
    for args in (("--verify", str(dump)), (str(dump), "--yes")):
        result = run("restore.sh", env, *args, FAKE_TRUNCATED="1")
        assert result.returncode != 0
        assert "truncated or damaged" in result.stderr
    log = calls(env)
    assert not any(" stop " in c + " " or "--single-transaction" in c for c in log)
    assert not any("createdb" in c for c in log)


def _real_dump(local_pg, path: Path) -> None:
    _sql(
        local_pg,
        "CREATE TABLE schema_migrations (version int); "
        "INSERT INTO schema_migrations VALUES (7); "
        "CREATE TABLE requests AS SELECT g AS id, "
        "md5(random()::text) || md5(random()::text) AS pad "
        "FROM generate_series(1, 3000) g",
    )
    with path.open("wb") as fh:
        subprocess.run(
            ["pg_dump", "-Fc", "-U", local_pg["POSTGRES_USER"], "-d", "gw"],
            env={**os.environ, **local_pg},
            stdout=fh,
            check=True,
        )


@pytest.mark.parametrize("fraction", [0.3, 0.6, 0.9])
def test_a_truncated_real_dump_is_refused_and_no_data_is_lost(
    env, local_pg, tmp_path, fraction
):
    good = tmp_path / "good.dump"
    _real_dump(local_pg, good)
    cut = tmp_path / "cut.dump"
    data = good.read_bytes()
    cut.write_bytes(data[: int(len(data) * fraction)])
    real = {**env, **local_pg, "FAKE_REAL_PG": "1"}
    result = run("restore.sh", real, str(cut), "--yes")
    assert result.returncode != 0
    assert "truncated or damaged" in result.stderr
    assert _sql(local_pg, "SELECT count(*) FROM requests") == "3000"


def test_a_failing_pg_restore_cannot_empty_the_database(env, local_pg, tmp_path):
    """Past the up-front check (a stub that always passes it), pg_restore fails
    inside the piped shell. The old `pg_restore | psql` committed the drop."""
    good = tmp_path / "good.dump"
    _real_dump(local_pg, good)
    cut = tmp_path / "cut.dump"
    data = good.read_bytes()
    cut.write_bytes(data[: len(data) // 2])
    stub = tmp_path / "stubbin"
    stub.mkdir()
    real_pg_restore = shutil.which("pg_restore")
    (stub / "pg_restore").write_text(
        "#!/usr/bin/env bash\n"
        'for a in "$@"; do [ "$a" = /dev/null ] && { cat >/dev/null; exit 0; }; done\n'
        f'exec {real_pg_restore} "$@"\n'
    )
    (stub / "pg_restore").chmod(0o755)
    real = {
        **env,
        **local_pg,
        "FAKE_REAL_PG": "1",
        "PATH": f"{stub}:{env['PATH']}",
    }
    result = run("restore.sh", real, str(cut), "--yes")
    assert result.returncode != 0
    assert "the database is as it was" in result.stderr
    assert _sql(local_pg, "SELECT count(*) FROM requests") == "3000"


def test_restore_needs_an_existing_file(env, tmp_path):
    result = run("restore.sh", env, str(tmp_path / "nope.dump"), "--yes")
    assert result.returncode != 0
    assert "no such file" in result.stderr


# --- compose files --------------------------------------------------------


def _load(name: str) -> dict:
    # Compose's !override tag is not plain YAML; drop it to read the rest.
    return yaml.safe_load((ROOT / name).read_text().replace("!override", ""))


def test_https_override_publishes_only_80_and_443():
    text = (ROOT / "compose.https.yml").read_text()
    assert "ports: !override" in text
    proxy = _load("compose.https.yml")["services"]["proxy"]
    assert proxy["ports"] == ["80:80", "443:443", "443:443/udp"]
    # Certificates must survive a container recreate.
    assert "caddy-data:/data" in proxy["volumes"]
    assert "caddy-data" in _load("compose.https.yml")["volumes"]
    # Only the proxy is touched: no other service gains a port.
    assert set(_load("compose.https.yml")["services"]) == {"proxy"}


def test_caddy_site_address_comes_from_the_environment():
    caddyfile = (ROOT / "Caddyfile").read_text()
    # Unset it is plain :8080, so local runs and CI are unchanged.
    assert "{$SITE_ADDRESS::8080} {" in caddyfile


def test_release_override_names_the_gateway_and_proxy_images():
    services = _load("compose.release.yml")["services"]
    assert set(services) == {"gateway", "proxy"}
    for name, service in services.items():
        assert service["image"].startswith("${IMAGE_REPO:-ghcr.io/")
        assert f"/{name}:${{IMAGE_TAG:?" in service["image"]


def test_deploy_env_example_lists_every_setting_the_scripts_read():
    example = (ROOT / "env/deploy.env.example").read_text()
    for key in [
        "SITE_ADDRESS",
        "IMAGE_REPO",
        "COMPOSE_PROJECT_NAME",
        "DEPLOY_LOG",
        "BACKUP_DIR",
        "BACKUP_KEEP",
        "BACKUP_REMOTE",
        "BACKUP_SCP_OPTS",
    ]:
        assert f"{key}=" in example, key
    # No real secret or address: templates only.
    assert json.dumps(example).count("password") == 0


def test_golden_set_fits_inside_the_rate_limit_burst():
    # The deploy runs it against the live gateway, whose limit is on. Its
    # chats must fit in the default burst so none is answered with a 429.
    source = (ROOT / "scripts/e2e_check.py").read_text()
    start = source.index("MESSAGES = [")
    chats = source[start : source.index("]\n", start)].count('\n    ("')
    assert 0 < chats <= 30


def test_the_proxy_streams_and_the_gateway_trusts_only_the_proxy():
    caddyfile = (ROOT / "Caddyfile").read_text()
    assert "flush_interval -1" in caddyfile
    assert "@compressible not path /v1/chat/stream" in caddyfile
    gateway = _load("compose.yml")["services"]["gateway"]
    assert gateway["environment"]["APP_TRUST_FORWARDED_FOR"] == "true"


# --- extra Compose files, boot start --------------------------------------


def test_extra_compose_files_ride_along_on_a_deploy_and_a_rollback(env, tmp_path):
    key = tmp_path / "vllm_key"
    key.write_text("secret-not-printed\n")
    extra = {
        "COMPOSE_EXTRA_FILES": "compose.real.yml",
        "VLLM_KEY_FILE": str(key),
    }
    assert run("deploy.sh", env, "1.0.0", **extra).returncode == 0
    assert run("deploy.sh", env, "1.1.0", **extra).returncode == 0
    result = run("deploy.sh", env, "previous", **extra)
    assert result.returncode == 0, result.stderr
    ups = [c for c in calls(env) if " up " in c and "--no-build" in c]
    assert len(ups) == 3
    assert all("-f compose.real.yml" in c for c in ups)
    assert "secret-not-printed" not in result.stdout + result.stderr
    assert "secret-not-printed" not in "\n".join(calls(env))


def test_compose_real_needs_the_vllm_key(env, tmp_path):
    result = run(
        "deploy.sh",
        env,
        "1.0.0",
        COMPOSE_EXTRA_FILES="compose.real.yml",
        VLLM_KEY_FILE=str(tmp_path / "missing"),
    )
    assert result.returncode != 0
    assert "vLLM key" in result.stderr
    assert not any(" up " in c for c in calls(env))


def test_an_extra_file_that_does_not_exist_is_an_error(env):
    result = run("deploy.sh", env, "1.0.0", COMPOSE_EXTRA_FILES="compose.nope.yml")
    assert result.returncode != 0
    assert "compose.nope.yml" in result.stderr


def test_boot_start_uses_the_files_and_version_of_the_last_deploy(env):
    assert run("deploy.sh", env, "1.0.0", SITE_ADDRESS="gw.example.org").returncode == 0
    Path(env["FAKE_LOG"]).unlink()
    result = run("start.sh", env, "start", SITE_ADDRESS="gw.example.org")
    assert result.returncode == 0, result.stderr
    (up,) = [c for c in calls(env) if " up " in c]
    assert "-f compose.yml -f compose.https.yml -f compose.release.yml" in up
    assert "--no-build --pull never" in up and "--wait" in up
    assert up.endswith("IMAGE_TAG=1.0.0")


def test_boot_stop_takes_the_stack_down(env):
    assert run("start.sh", env, "stop").returncode == 0
    assert any(" down" in c for c in calls(env))


def test_start_script_needs_a_known_action(env):
    assert run("start.sh", env, "restart").returncode != 0


def test_deploy_env_example_documents_the_extra_files_and_key_file():
    text = (ROOT / "env/deploy.env.example").read_text()
    assert "COMPOSE_EXTRA_FILES" in text and "VLLM_KEY_FILE" in text


def test_safety_backups_are_pruned_apart_from_manual_ones(env):
    backups = Path(env["BACKUP_DIR"])
    backups.mkdir()
    manual = []
    for n in range(3):
        f = backups / f"gateway-2020010{n}T000000Z.dump"
        f.write_text("x")
        os.utime(f, (1_000_000 + n, 1_000_000 + n))
        manual.append(f)
    for n in range(5):
        f = backups / f"gateway-2020020{n}T000000Z-pre-deploy.dump"
        f.write_text("x")
        os.utime(f, (2_000_000 + n, 2_000_000 + n))
    result = run(
        "backup.sh",
        env,
        "--label",
        "pre-deploy",
        BACKUP_KEEP="3",
        BACKUP_SAFETY_KEEP="2",
    )
    assert result.returncode == 0, result.stderr
    assert all(f.exists() for f in manual)
    assert len(list(backups.glob("gateway-*-pre-deploy.dump"))) == 2


def test_restore_drops_functions_and_types_too():
    script = (ROOT / "deploy/restore.sh").read_text()
    assert "pg_proc" in script and "DROP TYPE" in script
