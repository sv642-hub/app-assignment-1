# Runbook: HTTPS, deploy, rollback, backup, restore

The scripts live in `deploy/`. Run them on the CPU instance, from the checkout. Settings go in `env/deploy.env` (template: `env/deploy.env.example`). The "you should see" lines say what a good run prints. What was rehearsed on the instance is under Rehearsal results at the end.

## One-time setup

1. The public DNS name is the one you set as `SITE_ADDRESS` (the CPU gateway instance, not the GPU host). Check it resolves to the gateway's public IP, and open ports 80 and 443 in the Jetstream2 security group. Nothing else needs to be open to the internet except SSH.
2. `cp env/deploy.env.example env/deploy.env`, then set `SITE_ADDRESS` to the real DNS name and, if you want an off-instance copy, `BACKUP_REMOTE=user@GPU_PRIVATE_IP:backups` (the GPU host over the private network; its address is in `docs/DEPLOYMENT.md` terms, not in this repo). On that host run `mkdir -p ~/backups`, and make sure the CPU instance's key can ssh there; if it needs a specific key, set `BACKUP_SCP_OPTS=-i ~/.ssh/<key>`. While that host is shelved the copy fails with a warning and the deploy goes on with the local backup.
3. Check the stack file: `SITE_ADDRESS=<name> IMAGE_TAG=x docker compose -f compose.yml -f compose.https.yml -f compose.release.yml config | grep -E 'target:|published:|protocol:'`. You should see only 80 and 443 (TCP), and 443 over UDP for HTTP/3. Open UDP 443 in the security group too, or browsers fall back to TCP, which still works.

**Setting `SITE_ADDRESS` ends `:8080`.** The HTTPS override publishes only 80 and 443, so the old `http://<ip>:8080` link stops working the moment the stack is recreated. Change the testers' link in `USER_BRIEF.md` in the same step, and tell the testers.

**The first deploy has no automatic rollback.** Rollback needs a previous version, and the first deploy has none. A failed first deploy leaves the new stack as it is (see the command below to go back to the local build).

## Before relying on HTTPS (check once on Jetstream2)

Not tested yet; each is a one-minute check.
- The floating IP changes every time the instance is shelved, so the DNS name must follow it, or Let's Encrypt and the testers' link break after an unshelve.
- The security group must allow 80 and 443.
- `deploy.sh` checks readiness and the golden set through `https://$SITE_ADDRESS` from the instance itself. That works only if the instance can reach its own floating IP. Try `curl -sI https://$SITE_ADDRESS` on the instance; if it hangs, the deploy checks will fail even though the site is fine from outside, and `BASE_URL` in `env/deploy.env` would need a different address.

## Real Qwen

To keep `compose.real.yml` on every deploy, rollback and boot start, put `COMPOSE_EXTRA_FILES=compose.real.yml` in `env/deploy.env`. The scripts read the vLLM key from `~/.vllm_api_key` (`VLLM_KEY_FILE` changes the path), or from `APP_VLLM_API_KEY` if it is already exported. They fail with a clear message when neither exists, and never print the key.

Before deploying, rolling back, or restoring a real-Qwen stack, unshelve the GPU host and verify that the configured model endpoints are reachable from the gateway. Readiness requires a reachable model. A GPU outage can trigger rollback even when the release or database restore succeeded.

## Deploy a release

```bash
deploy/deploy.sh v1.0.0
```

`v1.0.0` is the git tag. The release workflow pushes its images as `1.0.0` (it drops the `v`), and the script does the same, so `v1.0.0` and `1.0.0` mean the same release. A commit sha works too.

The backup comes first, and only a fresh install skips it: no postgres container and no data volume. If Docker cannot say what is there, or an existing database (even a stopped one) cannot be backed up, the script stops before anything changes. A stopped database with data is started just to be backed up.

You should see: a pre-deploy backup path, the two image digests, `OK: 1.0.0 is running at https://<name>`. The same line, with the digests, is appended to `~/deploy.log`.

On the very first deploy there is no previous version to go back to. If it fails, start the locally built images again, as long as they have not been pruned: `docker compose -p app-assignment-1 up -d --wait --no-build --pull never` from the checkout.

If the new version does not become healthy, answer 200 on `/v1/ready`, or fail the golden set (`scripts/e2e_check.py`), the script puts the previous version back and exits non-zero. A release that never answers `/v1/ready` is given 45 s after its containers are healthy (`READY_WAIT`), and the log says `reason=ready`; `reason=start` means the containers did not come up healthy. `--no-golden` skips the golden set (with real Jev it sends paid calls).

## Roll back

```bash
deploy/deploy.sh previous      # or: deploy/deploy.sh v0.9.0
```

It is the same script, so the same checks run. The database is not rolled back: a migration must keep the older version working (add first, remove in a later release). To undo data too, restore the pre-deploy backup named in the log line (below).

## After a reboot or unshelve

`smart-gateway-cpu.service` runs `deploy/start.sh start`, which brings the stack up with the same Compose files `deploy.sh` uses: HTTPS from `SITE_ADDRESS`, the release images of the version in `~/.smart-gateway/current`, and `COMPOSE_EXTRA_FILES`. It never builds or pulls. Install steps are in the README, Start at boot. To do the same by hand: `deploy/start.sh start`.

## Back up

```bash
deploy/backup.sh
```

You should see `Checked: pg_restore reads the whole archive`, then the file path. The file is mode 600 in `~/backups`, copied to `BACKUP_REMOTE` with scp (a warning says so when that is unset or the copy fails), and the newest 14 are kept. A deploy takes one itself. Safety backups (`-pre-deploy`, `-pre-restore`) are counted apart (`BACKUP_SAFETY_KEEP`, default 14), so retried deploys never push out your manual backups.

### Copy the latest backup to your Mac (before the demo)

Run on your Mac. It pulls the newest dump from the GPU host, using your Jetstream2 key and the GPU host's public IP (replace `GPU_PUBLIC_IP`):

```bash
mkdir -p ~/jetstream-backups && scp -i ~/.ssh/jetstream2_ed25519 "exouser@GPU_PUBLIC_IP:backups/$(ssh -i ~/.ssh/jetstream2_ed25519 exouser@GPU_PUBLIC_IP 'ls -t backups | head -1')" ~/jetstream-backups/
```

You should see the dump's file name with 100%, and the file in `~/jetstream-backups`.

## Restore

First prove the backup works, without touching live data:

```bash
deploy/restore.sh --verify ~/backups/gateway-<time>.dump
```

You should see the row count of each table and `OK: the backup restores`. To replace the live database:

```bash
deploy/restore.sh ~/backups/gateway-<time>.dump --yes
```

It stops the gateway, takes a safety backup (`-pre-restore`; if that fails the gateway starts again and nothing is restored), replaces every table in one transaction (tables, views, sequences, functions and types a newer release added are dropped, so an older backup restores cleanly), starts the stack, waits for `/v1/ready` and prints the row counts. If the restore fails, the old data is untouched. If the restore works but the gateway does not become ready, the script puts the safety backup back, waits for ready again, and exits with an error naming both files.

Keep client traffic paused through the final readiness check. The proxy starts during the 120-second readiness wait, so requests that write to the restored database during that window are lost if the script reapplies the safety backup. If the script reports that putting the safety backup back failed, check the database and gateway readiness separately. The backup may have been reapplied successfully while readiness still failed.

## Check readiness

```bash
curl -fsS https://<name>/v1/ready
```

200 with `"status":"ready"` when the database answers and at least one model is reachable. 503 otherwise; the body says which one.

## Rehearsal results (2026-11-30)

Run on the CPU instance against a separate mock stack, not the testers' stack. The images came from a loopback registry on the instance, because the GHCR images do not exist until #155 publishes them. So the GHCR pull itself is not tested.

- HTTPS: a Let's Encrypt certificate for the team-3 name, and HTTP answers 308 to HTTPS.
- `deploy.sh`: the golden set passed 47/47 over HTTPS. A manual rollback, an automatic rollback, the deploy lock and an offline rollback (images already local) all worked. `start.sh` brought the stack up at boot.
- Reboot: HTTPS was back in 43 s. The testers' stack was back in 46 s with all 326 requests intact. That 46 s was the testers' downtime that day.
- Backups: dumps cut at 6 different points were all refused. A backup from an older schema restored cleanly, and the safety fallback worked.
- Found and fixed after the rehearsal: restore did not drop functions or types; safety backups counted toward `BACKUP_KEEP`; a release that never answered `/v1/ready` was logged `reason=start` and left the site not ready for 143 s before rollback; UDP 443 was not published although Caddy advertises HTTP/3.
- Not tested: the pull from GHCR, a first deploy on a clean host, and the off-instance copy to a shelved host.
