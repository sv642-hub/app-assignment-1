# Deployment

How the two Jetstream2 instances are set up right now, and a log of the changes made to them. The README has the general steps; this file says what is actually running. It names files and settings, never their values. It has no IP addresses, because this repository is public: ask Pavlos for them.

Owner: Pavlos (GPU host, Compose, ports and secrets). Update this file in the same PR as a change to either instance, or in a follow-up PR straight after a change made by hand.

## CPU instance (`team-3`)

The stack testers use.

| | |
| --- | --- |
| Checkout | `~/app-assignment-1`, on `main` at `8f486d8`. The running images were built from it on 2026-12-02 |
| Compose project | `app-assignment-1`, as in the README. Use `docker compose -p app-assignment-1 ...` |
| Services | `gateway`, `postgres`, `proxy`, `prometheus`, `grafana` (at `/grafana` through the proxy), and `grafana-db-setup`, which runs once at each start and exits. Only the proxy publishes a port, 8080 |
| Settings | `env/.env`: `APP_ENVIRONMENT=production`, `APP_DATABASE_URL`, `APP_JEV_MODE`, `APP_JEV_API_KEY`, `APP_PROVIDER_MODE`, `APP_VLLM_SMALL_BASE_URL` and `APP_VLLM_LARGE_BASE_URL`. `env/postgres.env`: `POSTGRES_PASSWORD`. `env/grafana.env`: `GRAFANA_DB_PASSWORD`, for the read-only `grafana_ro` role. `env/deploy.env`: `COMPOSE_PROJECT_NAME=app-assignment-1` and `COMPOSE_EXTRA_FILES=compose.real.yml`. All four are mode 600 and ignored by Git. `env/compose.defaults.env` still supplies the non-secret defaults |
| Modes | Since 2026-12-02, `/v1/health` reports Jev **real** (TypeSafe, one paid call per chat message) and Qwen **real** (vLLM on the GPU host). While the GPU host is down, every chat answers 503 and `/v1/ready` answers 503. Testers stay on real Jev (Sebastian, #136) |
| Not set yet | `APP_OPERATOR_TOKEN`, so the operator routes answer 403. `APP_VLLM_API_KEY` is not in `env/.env`, as the README requires: `compose.real.yml` passes it in from `~/.vllm_api_key` |
| Start at boot | `smart-gateway-cpu.service` (`deploy/autostart/`), reinstalled from `main` on 2026-12-02 with `PROJECT_NAME=app-assignment-1`. It runs `deploy/start.sh start`, which reads `env/deploy.env`, adds `compose.real.yml` and reads the vLLM key from `~/.vllm_api_key`, so a reboot keeps real Qwen. No build, no pull, 3 tries. A pull still needs a rebuild (see the next changes) |
| Backups | `~/backups/` (mode 700): a `pg_dump -Fc` of the gateway database, taken before each update, mode 600. The latest is `gateway-20261202T074218Z-pre-real-qwen.dump`, from `deploy/backup.sh` before the switch to real Qwen. `BACKUP_REMOTE` is not set, so it is only on this instance |
| Other stacks | `guacamole` is Jetstream2's web desktop. Leave it alone |

Separate clones for branch work, so the deployed checkout stays on `main`:
- `~/eval-runner`: the evaluation runner
- `~/gpu-smoke`: vLLM smoke tests, a single-branch clone

The vLLM API key is in `~/.vllm_api_key`, mode 600.

**Public address.** Testers reach the app at the address in `USER_BRIEF.md`, the only file that holds it. It is the instance's public IP, and it changes if someone shelves the instance and lets the IP be released. To keep it, keep the public IP when shelving in Exosphere. If it changes anyway, update `USER_BRIEF.md` straight after the unshelve, and tell the testers.

## GPU instance (`gateway-gpu`)

The two vLLM servers. Only the CPU instance can reach them, over the private network.

| | |
| --- | --- |
| Checkout | `~/app-assignment-1`, on `feat/autostart`. #113 has merged, so it can move to `main` |
| Compose project | `smart-gateway-gpu` (`compose.gpu.yml`) |
| Servers | `vllm-small` (Qwen3-1.7B) on 8001 and `vllm-large` (Qwen3-4B) on 8002, bound to the private IP only |
| Settings | `env/gpu.env`: `VLLM_BIND_IP`, `MODEL_CACHE_DIR`, `VLLM_API_KEY`, and `HF_HUB_OFFLINE=1`, so starts never contact Hugging Face. Ignored by Git |
| Model weights | The attached volume at `/media/volume/gpu-models` (`MODEL_CACHE_DIR`) |
| Probe run | `/media/volume/gpu-models/probe-run`, a separate checkout for `scripts/probe_gate.py` (docs/PROBE.md), with its uv cache and Python beside it on the volume (the root disk has about 10 GB free). `uv` 0.13.0 is in `~/.local/bin`. The completions files there hold reply text, mode 600, ignored by Git |
| Start at boot | `smart-gateway-gpu.service`, the version from `b9a93b7`. It checks the bind IP, both pinned models in full and the GPU, then starts `vllm-small`, then `vllm-large`, with no build or pull. About 3 minutes |

## Change log

Newest first. Times are UTC.

### 2026-12-03

- **CPU: chaos F2, F4, F5 and G1 to G3 on real Jev and Qwen,** December 2 23:53 to December 3 02:14 (docs/CHAOS_SCENARIOS.md). A throwaway stack, `chaos-real` (port `127.0.0.1:8280`), with `sudo nsenter` used to add `iptables` and `tc` rules inside its gateway container only. It sat idle from about 00:01 to 02:00. It and its volumes are removed. At most 256 TypeSafe calls. The testers' stack was not restarted.

### 2026-12-02

- **CPU: chaos F and G, 23:18 to 23:43 UTC** (docs/CHAOS_SCENARIOS.md). `live-dev` was updated to `main` at `b5f63b9` and rebuilt; its Postgres and Prometheus were stopped for 60 s each. A second stack, `chaos-fg` (port `127.0.0.1:8280`), ran the mock setups and was removed with its volumes. 62 TypeSafe calls. The testers' stack was not restarted.
- **CPU: testers switched to real Qwen** (Verness's go, #172). At 07:42 UTC:
  - **Before:** `deploy/backup.sh --label pre-real-qwen`. The database held 330 requests.
  - **The update:** `git pull --ff-only` from `e8646cd` to `8f486d8`, a new `env/deploy.env` with `COMPOSE_EXTRA_FILES=compose.real.yml`, then `up -d --build --wait` with `compose.real.yml` and the key from `~/.vllm_api_key` in the shell only. Migration 009 ran.
  - **Boot unit:** reinstalled from `main` with the README's steps. `systemctl restart` took 35 s and the stack came back with real Qwen.
  - **Checks:** `grafana-db-setup` exited 0; 330 requests still there. `/v1/ready` answers 200 with both models `ok`; `/v1/health` reports Jev real, Qwen real. `scripts/smoke_compose.py` passes ("Jev real, Qwen real"). `scripts/e2e_check.py` gives 54 passed, 0 failed, median 500 ms over 7 replies. From outside, the app and `/v1/health` answer 200, and `/metrics` gives the React app. That is 10 paid TypeSafe calls.
- **GPU: one more SSH key on `exouser`** (`claude-team3`, the public half of the team3 key), added by Verness through the Exosphere web shell for the chaos runs. Remove the line ending in `claude-team3` from `~/.ssh/authorized_keys` to revoke it.
- **GPU: chaos H1, H2 and H4 from 07:53 to 08:07 UTC** (docs/CHAOS_SCENARIOS.md). `vllm-small` was down from 07:53 to about 08:05: started alone, it failed vLLM's memory check and restarted 14 times, until `systemctl restart smart-gateway-gpu` brought both back in order at 08:06:32. Then `vllm-large` was restarted alone and was healthy in 43 s. Both servers healthy at the end. Testers on real Qwen would have been answered by the large model during the first part and got 503s for about 95 s during the unit restart; the testers' database shows no tester traffic in that period.
- **CPU: a second stack, `live-dev`, for live runs.** A clone at `~/live-dev` on `main` at `8f486d8`, Compose project `live-dev`, real Jev and real Qwen. Its proxy listens on `127.0.0.1:8180` only (an untracked `dev-ports.yml` override), so it publishes nothing outside the instance. `env/.env` there holds the Jev key and vLLM URLs copied from the testers' file, a generated operator token and `APP_RATE_LIMIT_PER_MINUTE=0`; `env/deploy.env` names `compose.real.yml`. The testers' stack was not touched.
- **CPU: a copy of the boot unit, `smart-gateway-live-dev.service`,** installed from `main` for the `live-dev` stack and **not enabled**, so it never starts at boot. `systemctl restart` of it took 35 s and the stack came back with real Qwen, which shows `deploy/start.sh` keeps real Qwen. Remove it with `sudo rm /etc/systemd/system/smart-gateway-live-dev.service && sudo systemctl daemon-reload`.
- **CPU: live runs on `live-dev`.** The end-to-end check (docs/E2E_CHECK.md), the dev split through the gateway (README, Results on the real models), the semantic baseline (docs/MONITORING.md) and chaos H3 (docs/CHAOS_SCENARIOS.md). About 2,010 TypeSafe calls in all. The run files are in `~/live-dev/eval/`, with no message text.

### 2026-12-01

- **GPU: #185 spike, `vllm-large` stopped from 23:48 to 00:35 (2026-12-02)**, agreed with Pavlos beforehand. A second Qwen3-1.7B with hidden-state extraction ran as its own Compose project, `probe-spike` (`compose.gpu-spike.yml`, loopback port 8003, as `exouser`), from 23:50 to 00:33, then was removed. `vllm-small` stayed up throughout. Two runs failed first, from a memory leak in the spike script (fixed in #186): the second reached 51 GB of the host's 58 GB before it was stopped at 00:25. Both vLLM servers stayed healthy. `/dev/shm/probe-spike` was emptied and removed. The probe checkout is on `spike/vllm-hidden-states`.
- **Both: shelved overnight, unshelved at about 14:00.** The GPU host's private IP did not change. A large-model run started before the unshelve finished failed its first 152 calls; it was stopped and run again.
- **GPU: `vllm-large` stopped from 14:08 to 14:23** for the probe's second pass, as on 2026-11-30, then healthy within a minute. The probe checkout on the volume is on `feat/probe-controls`; the first pass's files moved to `data/cache/probe/v1/`.
- **CPU: a Qwen3-4B dev run** (`run_eval.py --target large`) in `~/eval-runner/eval/dev-large.jsonl`, for the probe's routing analysis.

### 2026-11-30

- **CPU: deploy rehearsal on a separate mock stack** (#154; results in `docs/RUNBOOK_DEPLOY.md`, Rehearsal results). The images came from a loopback registry, since GHCR images do not exist until #155. The reboot in the test took the testers' stack down for about 46 s; all 326 requests were still there afterwards.
- **CPU: two new backups in `~/backups/`** from the rehearsal (a manual one and the pre-restore safety backup). The testers' stack still serves on port 8080; `SITE_ADDRESS` is not set there.
- **GPU: `vllm-large` stopped from 20:38 to 20:54** for the linear probe, which needs about 3.5 GiB of GPU memory for Qwen3-1.7B outside vLLM. Stopped and started with `docker stop` and `docker start` on the same container, and healthy again within a minute. `vllm-small` stayed up. The CPU stack serves mock Qwen, so testers saw no change.
- **GPU: probe checkout and `uv` added** (see the table). The deployed `~/app-assignment-1` was not touched.
- **Both: one more SSH key on `exouser`** (`jmchowes-wsl-jetstream`), for Jackson's probe runs. The GPU host is reached through the CPU instance. Remove that line from `~/.ssh/authorized_keys` to revoke it. It stays until the probe spike and the #185 work are finished, at the latest after the presentation on 2026-12-03; then it can be removed.
- **CPU: `~/eval-runner` moved to `main`**, from a single-branch clone of `feat/eval-runner`, for the dev and train completions runs (`run_eval.py --save-completion`). Their files are in `~/eval-runner/eval/`, ignored by Git.

### 2026-11-29

- **Both: shelved for part of the day, unshelved shortly before 22:50.** On 2026-11-28 Jetstream2 had no GPU capacity. The CPU instance kept its public IP, so `USER_BRIEF.md` is still right. The GPU host's public IP is no longer the one it had when it was created; that only matters for SSH from a laptop. The GPU host's private IP did not change: from the CPU instance, both vLLM servers answered `/v1/models` with the key in `~/.vllm_api_key`.
- **CPU: the boot unit failed at the unshelve, and Grafana did not start.**
  - **Cause:** the deployed checkout had been pulled to `0e2eb2b` at 20:28 without a rebuild (not recorded who). At the boot, the unit started the 2026-11-27 images (`bb39928`), but the containers read their mounted files from the newer checkout. `grafana-db-setup` ran the new `grafana/db-setup.sql`, whose grant on `jev_reply_checks` failed: that table comes from migration 007, which the old gateway image does not have. So `grafana-db-setup` exited 3 and Grafana stayed `Created`. Chat worked; the Metrics screen did not.
  - `env/.env` was unchanged (the same setting names as above), and `/v1/health` still reported Jev real and Qwen mock.
- **CPU: updated to `main` at `e8646cd`.** It adds to the running stack #130 (app screens and the summary dashboard), #133 (the second Jev call, off by default), #134 (escalation scoring, off by default), #135, #138, #144, #145 and #146 (metrics catalog and generated panels), #149 and #150, and migrations 007 and 008.
  - **Before:** a `pg_dump` to `~/backups/`, which `pg_restore --list` reads. The database held 322 requests.
  - **First try failed:** after `git pull` and `up -d --build --wait`, the new gateway crashed on start with `PermissionError` on `src/app_assignment_1/backends.py`. The backup step had set `umask 077` in the same shell, so `git pull` wrote every file it changed as mode 600. The image copies files with their modes, and the gateway runs as a non-root user, so it could not read them. The fix was `chmod a+r` on every file Git tracks and `a+rx` on their folders, then the same `up -d --build --wait`. The `env/` files and the backups stayed mode 600.
  - **Checks:** all five services healthy and `grafana-db-setup` exited 0. The migrations reached 008, and the 322 requests were all there. `/grafana/api/health` answers 200. The smoke test passes ("Jev real, Qwen mock", three paid TypeSafe calls). From outside, the app, `/v1/health` and `/grafana/api/health` answer 200, and `/metrics` gives the React app.
  - **Boot unit:** `systemctl reset-failed`; still enabled, not restarted. The next boot starts the images built from `e8646cd`.
- **CPU: real Qwen checked from the instance, testers unchanged.** `scripts/smoke_vllm.py` passes on both models from `main` and from #161's branch (the 12-branch reply schema). The same check found that `label_confidence` was `None` for every real reply, because vLLM's logprobs end with the end-of-turn token `<|im_end|>`; #167 fixes it, and with that branch both models get a score. Evaluation runs from #167's branch are under way in `~/eval-runner` (results to follow in their own PR).
- **Not recorded here: the run in #163.** That PR reports 300 messages through real Jev and real Qwen on this date, at about 08:34. Which stack it used is not recorded. The testers' stack showed mock Qwen and the same `env/.env` at 22:50.

### 2026-11-28

- **CPU: checkout pulled to `main` at `50c8f57`, no rebuild.** It brings #140–#143, which change only scripts, tests and docs, so the running images are unchanged.
- **CPU: the smoke test passes with real Jev** (#141). `scripts/smoke_compose.py` now reads the modes from `/v1/health` and printed "Jev real, Qwen mock". All three chats came through Jev, each from the model on the route Jev chose (standard, complex, standard), with the format check passed. Its other checks passed too: the app, `/docs`, health, `/metrics` not exposed, Grafana read-only, and request history. That's three paid TypeSafe calls.

### 2026-11-27

- **CPU: updated from `claude/project-thread-7wkd4i` at `53c366e` to `main` at `bb39928`.** It adds Grafana (#129), migrations 005 and 006, and the start-at-boot unit from the #113 review.
  - **Before:** a `pg_dump` of the database went to `~/backups/`. `env/grafana.env` was made with a new random `GRAFANA_DB_PASSWORD`; `docker compose config` showed that `grafana` and `grafana-db-setup` get it, not the public default.
  - **The update:** `docker compose -p app-assignment-1 up -d --build --wait --wait-timeout 300` exited 0. It pulled `grafana/grafana:12.3.0`, so the boot unit's `--pull never` finds it. `grafana-db-setup` exited 0, and `--wait` did not treat that as a failure.
  - **Checks:**
    - `model_releases` and `monitor_samples` exist, and the database held 16 requests and 0 interventions afterwards.
    - The old vLLM key is gone from the gateway container's environment, now that the stack has been recreated.
    - `/grafana/api/health` answers 200. The README's statement-timeout check was run for the first time on a live stack: a 10 s query sent as an anonymous viewer through `/grafana/api/ds/query` was cancelled with "canceling statement due to statement timeout".
    - From outside, `/v1/health` and `/grafana/` answer 200, and `/metrics` gives the React app, not metrics.
  - **Smoke test:** `scripts/smoke_compose.py` fails on this stack, as expected: it requires mock Jev (`router == "mock_jev"`), and testers have real Jev. Everything it checks before that passed, as did the first chat's intent, model and format check. That chat was one paid TypeSafe call.
- **CPU: start-at-boot unit reinstalled** from `main` with the README's steps. This host's Compose has `--no-build`, `--pull never` and `--wait-timeout`. After `systemctl restart`, the unit reached `active (exited)`, every service was healthy again, and `/v1/health` reported Jev real and Qwen mock.

### 2026-11-26

- **CPU: found off `main`, with new settings.** Before a planned update to `main`, the deployed checkout was on `claude/project-thread-7wkd4i` (checked out 2026-11-25 17:21), and the stack had been rebuilt from it at 20:14. `env/.env` had been changed at 17:43 the same day: it now sets `APP_JEV_MODE` and `APP_JEV_API_KEY` (Jev is real for testers), `APP_PROVIDER_MODE` (Qwen mock), both `APP_VLLM_*_BASE_URL`, and `APP_VLLM_API_KEY`. Not recorded here at the time.
- **CPU: vLLM key taken out of `env/.env`.** The key belongs only in `env/gpu.env` on the GPU host and `~/.vllm_api_key` here. The line was removed from `env/.env` and from the private backup copy made just before. The gateway runs mock Qwen, so nothing changed for testers. The running container keeps the old value in its environment until the stack is recreated.
- **GPU: shelved** after the second real test-set run (#109).

### 2026-11-25

- **GPU: shelved, and could not be unshelved for a while.** Jetstream2 had no GPU capacity. Once it came back, the unit started both servers at boot with nobody logged in.
- **GPU: new start-at-boot unit installed** from `feat/autostart` at `b9a93b7` (#113 review fixes). Before installing:
  - `gpu-preflight.sh`, run by hand, printed `ready` against the real cache, so both pinned snapshots are complete, `tokenizer.json` included.
  - This host's Compose supports `--no-build`, `--pull never` and `--wait-timeout`.

  After `systemctl restart`, the unit reached `active (exited)`: the preflight passed as root, then `down`, then `up` waited until both servers were healthy.

### 2026-11-24

- **CPU: public IP changed.** It was released during an earlier shelve, so `USER_BRIEF.md` pointed at an address that no longer answered. The brief now has the current one, which serves the app and `/docs` from outside.

- **CPU: off the public settings.**
  - **Before:** the stack had run on `env/compose.defaults.env` alone since it was deployed, with the public throwaway database password and `APP_ENVIRONMENT` left at `local`. The database port was never published, so only containers on the Compose network could use that password.
  - **The change:** the password was changed with `ALTER USER` inside Postgres, then written to new `env/postgres.env` and `env/.env` files, with `APP_ENVIRONMENT=production`. The stack was recreated.
  - **Result:** the gateway now refuses to start with the public database password or the demo operator token. The stored history was kept, because the volume was never deleted. The smoke test passes.
- **CPU: updated from `78a52d9` to `main` at `1ed9c0b`** (#96 and #106). The only change to the running gateway is in `config.py`: optional vLLM settings, unset, and the demo-token refusal. The smoke test passes.
- **Both: start at boot (#113).** The units were installed on both instances, then the instances were shelved and unshelved. Both stacks came back in order with nobody logged in, and the GPU private IP did not change.
- **GPU: `HF_HUB_OFFLINE=1`** was confirmed in `env/gpu.env` and in both running containers.

### 2026-11-23

- **GPU: instance created** (GRID A100X-20C), and both vLLM servers started with an API key, bound to the private IP (#96). The model weights went onto an attached 50 GB volume. The API key was copied to the CPU instance's `~/.vllm_api_key`.

## Next changes, and who makes them

- **Each update to the CPU stack:** back up the database to `~/backups/` first. If the update adds an image the stack did not have, `up --build` pulls it; the boot unit never pulls.
- **Never pull the deployed checkout without rebuilding.** The containers read `config/`, `grafana/` and `prometheus/` from the checkout, while the code comes from the image. A pull without `up --build` leaves the two out of step until the next start, and at a boot the unit then starts old images with new files (2026-11-29). Pull, back up and rebuild in one sitting.
- **Keep `umask 077` to the backup command only.** Run it in a subshell, for example `(umask 077; docker compose -p app-assignment-1 exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" -Fc "$POSTGRES_DB"' > "$F")`. In the same shell as `git pull`, it makes the pulled files unreadable to the gateway image (2026-11-29).
- **After each update:** run `python3 scripts/smoke_compose.py http://localhost:8080` on the instance. With real Jev it costs three TypeSafe calls.
- **vLLM scrape (not yet on the deployment):** after the next update, create `prometheus/targets/gpu.yml` on the CPU instance (`docs/MONITORING.md`, Scraping the private vLLM servers). Before shelving the GPU instance, remove that file, or `VLLMDown` fires after two minutes. Put it back after the unshelve.
- **GPU: move the checkout to `main`.** The unit there is already the new version; only `git checkout main && git pull` is left.
- **Real models on the deployment:** done on 2026-12-02 (see the change log). To go back to mock Qwen, remove `COMPOSE_EXTRA_FILES` from `env/deploy.env` and run `deploy/start.sh start`. While the GPU is shelved, `/v1/ready` fails, so a `deploy/deploy.sh` rolls back and a restore puts its safety backup back; don't deploy or restore then.
- **The operator token:** if operators need the routes on the deployment, set a long random `APP_OPERATOR_TOKEN` in `env/.env`. Never use the demo token; the gateway refuses it in production.
