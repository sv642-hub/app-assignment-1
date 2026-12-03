# AGENTS.md

Instructions for coding agents (Claude Code, Codex, Cursor) and for anyone pasting this into a chat.

## Project

Smart AI Gateway (DSAN 6700 final project): a FastAPI gateway that routes banking-support messages to a small or large Qwen model, monitors reply quality, and recovers on its own. Jev and the Qwen backends are currently mocked by JSON files in config/; real clients replace them behind the same interfaces. Request history and controller interventions go through a `Store`: in memory by default and in tests, Postgres in Compose.

## Layout

- `src/app_assignment_1/api.py`: FastAPI app, the `/v1/chat`, `/v1/requests/{id}` and `/v1/health` routes, the operator routes (`/v1/operator/models/{name}/disable`, `/enable`, `/release` and `/rollback`, `/canary` and `/canary/stop`, `/v1/operator/escalation`, `/v1/faults` and `/v1/faults/jev`, behind `APP_OPERATOR_TOKEN`), and the internal `/metrics` route.
- `src/app_assignment_1/logs.py`: loguru setup (JSON lines or text, stdlib logging routed through it), the per-request fields (`annotate`, `add_tokens`) and `scrub`, which drops fields named like a message, reply or secret. Never log message text, replies or keys; log codes, counts and durations.
- `src/app_assignment_1/middleware.py`: pure-ASGI middleware: `X-Request-ID` (kept only if plain, else new), the `APP_MAX_BODY_BYTES` limit (413), and one `request completed` log line per request.
- `src/app_assignment_1/ratelimit.py`: per-client token bucket for `/v1/chat` and `/v1/chat/stream` (429 with `Retry-After`; `APP_RATE_LIMIT_PER_MINUTE`, `APP_RATE_LIMIT_BURST`, `APP_TRUST_FORWARDED_FOR`). Scripts that send bursts (demo, measure) need `APP_RATE_LIMIT_PER_MINUTE=0`.
- `src/app_assignment_1/retry.py`: exponential backoff with full jitter; `VLLMBackend` uses it for timeouts, refused connections, 502/503/504 and 429 inside the attempt budget. Why a repeat is safe is in its docstring. Jev is never retried (paid call; the breaker and rule router are its fallback).
- `src/app_assignment_1/streaming.py`: SSE for `/v1/chat/stream`: `progress` events, then one `result` or `error`.
- `src/app_assignment_1/auth.py`: `require_operator`, the operator token check every operator route uses (403 while `APP_OPERATOR_TOKEN` is unset, 401 for a missing or wrong token).
- `src/app_assignment_1/service.py`: gateway flow and reply format checks; saves requests and interventions to the store.
- `src/app_assignment_1/store.py`: `Store` interface, `MemoryStore` (default) and `PostgresStore` (psycopg 3, plain SQL), plus the migration runner.
- `src/app_assignment_1/migrations/`: numbered SQL files applied once at startup. Add a new file for schema changes; never edit one that has run. Migrations must be expand-and-contract (create tables, add columns with defaults; drop or rename in a later release), so the previous image still runs on the newer schema and `deploy/deploy.sh previous` stays safe.
- `src/app_assignment_1/router.py`: `Router` interface returning a `JevResult` (route and intent answers), `MockJevRouter`, and the fallback `RuleRouter`.
- `src/app_assignment_1/jev.py`: the real Jev client (`TypeSafeJevRouter`), one TypeSafe call with the route and intent questions; the app uses it when `APP_JEV_MODE=real` (default `mock`).
- `src/app_assignment_1/vllm.py`: `VLLMBackend`, the real Qwen client (one OpenAI-style chat call to vLLM with a JSON schema that has one branch per policy card, so a reply can only list its own card's facts), and its typed failures, including a reply cut off at `max_tokens`.
- `src/app_assignment_1/real_backends.py`: builds the two `VLLMBackend`s and their HTTP clients when `APP_PROVIDER_MODE=real`.
- Second Jev call (reply check): after the reply is built, `Gateway` can send the message and reply to Jev (`check_reply` on the router; `ReplyCheck` record; `jev_reply_checks` table; `gateway_reply_check_*` metrics) and compare with the first call. Off unless `APP_JEV_REPLY_CHECK_ENABLED`; it never delays the customer and never touches the Jev breaker.
- `src/app_assignment_1/confidence.py`: token confidence for the small model's intent (joint probability of the label's tokens from vLLM logprobs) and `ScoredReply`; the gateway escalates to the large model below `APP_ESCALATION_THRESHOLD` when `APP_ESCALATION_SIGNAL` is `token_confidence` (or `APP_ESCALATION_ENABLED`; off by default). It also defines `EscalationScorer`, the interface the `probe` signal plugs into (`Gateway.install_probe_scorer`); operators switch the signal at run time.
- `src/app_assignment_1/breaker.py`: the Jev circuit breaker; while it is open the gateway skips Jev and uses the rule router.
- `src/app_assignment_1/backends.py`: `Backend` interface and `MockBackend` (the mock Qwen backends).
- `src/app_assignment_1/no_match.py`: the fixed no-match replies: a short one for a pure greeting, thanks or goodbye, and one that lists a few topics for everything else. Templated; no model text or customer text is shown.
- `src/app_assignment_1/intents.py`: keyword matching over the configured intents, shared by the mocks.
- `src/app_assignment_1/banking77.py`: the Banking77 development split (`make_split`, `load_split`) for offline evaluation; dev is 20% of Banking77 train per intent, seeded.
- `src/app_assignment_1/labels.py`: loads the shared labels (77 Banking77 intents plus `unknown`) and derives `option_set_version`.
- `src/app_assignment_1/monitor.py`: in-memory failure monitor (format failures and failed calls) and `Controller`; new interventions and window samples wait in `unsaved` and `unsaved_samples` until the gateway stores them, and `restore` rebuilds the windows and running cooldowns at startup. While a new release is watched, the controller rolls it back instead of disabling the model.
- `src/app_assignment_1/evaluation.py`: offline evaluation: loads the official Banking77 test set (pinned download) or a `text,intent` CSV, mirrors the gateway's format checks, scores accuracy and macro F1 over the 77 intents, builds the oracle router from the small and large results, and replays the gateway's low-confidence escalation over them at any threshold (`escalate`, `escalation_sweep`).
- `src/app_assignment_1/releases.py`: model releases: the version each model serves (`base` or one from `config/releases.json`), the rollback target, the canary, and the release events saved through `Store` and reloaded at startup.
- `src/app_assignment_1/probe.py`: offline linear probe skeleton and gate check; not used by the gateway. See `docs/PROBE.md`.
- `src/app_assignment_1/probe_modellens.py`: `ModelLensExtractor`, the real activation extractor for the probe, built on ModelLens. Needs the optional `probe` extra (`uv sync --extra probe`); not used by the gateway.
- `src/app_assignment_1/probe_live.py`: the probe as an escalation scorer (`EscalationScorer`, installed with `Gateway.install_probe_scorer`; used when the escalation signal is `probe`). `VLLMProbeScorer` sends token IDs to the `vllm-probe` pooling server, then applies the weights in `config/probe.json`; `MockProbeScorer` returns the mock's keyword confidence. The scoring server has not run yet. `config/probe-layer27.json` is the full-model alternative.
- `src/app_assignment_1/probe_fit.py`: the probe's numpy fit (L2 logistic regression) and the layer choice by cross-validation on train; needs numpy (dev group and `probe` extra). Not used by the gateway.
- `src/app_assignment_1/records.py`: `JevAssessment` records for the semantic monitor and the checks on them. The gateway builds two records per request and saves them with the request through `Store`.
- `src/app_assignment_1/semantic.py`: in-memory semantic monitor; scores each model's intent against Jev's intent answer, per model, with coverage and a baseline; only when Jev and the model are both mocks or both real (`Backend.mocked`). The controller acts on it only with `APP_SEMANTIC_ACTIONS_ENABLED` (off by default).
- `src/app_assignment_1/chaos.py`: chaos runs for the Chaos mode screen: the scenario catalog, `ChaosRuns` (one run at a time, a timer, an event timeline on the gateway's clock; detection, intervention and recovery times, failed replies, false interventions). The controller's `on_unhealthy` and `on_intervention` hooks and the gateway's reply, semantic status and 503 calls feed it. Routes `/v1/faults/runs` (GET open; POST and DELETE behind the operator token). In memory only.
- `src/app_assignment_1/metrics_catalog.py`: loads and renders the metrics catalog, `config/metrics.yaml` (targets, metric definitions and PromQL, kept once). Not read by the gateway; needs PyYAML from the `dev` extra. `docs/METRICS.md` is generated from the YAML by `scripts/build_metrics_docs.py` (`--check` fails if stale). `tests/test_metrics_catalog.py` fails when the dashboard, alerts, settings defaults or docs drift from it. Thresholds that are `APP_` settings stay in `config.py`; the catalog only names them.
- `src/app_assignment_1/metrics.py`: Prometheus metrics for the gateway, served at the internal `/metrics` path (not proxied by Caddy).
- `src/app_assignment_1/release.py`: canary releases: the per-request split and each model's canary failure window. The canary itself is part of a model's release (`releases.py`). See `docs/CANARY.md`.
- `src/app_assignment_1/schemas.py`: Pydantic API contracts and config models.
- `src/app_assignment_1/config.py`: cached Pydantic Settings.
- `src/app_assignment_1/__init__.py`: package version.
- `frontend/`: React (Vite) app with Chat, Health and Chaos mode screens, plus Jev and Metrics under Settings in the sidebar; `frontend/Dockerfile` builds it into the Caddy image.
- `config/`: `labels.json` (the 78 labels Jev and Qwen classify into), `intents.json`, `policy_cards.json`, `backends.json`, `releases.json` (versions an operator can deploy to each model, or run as its canary), plus `backends.chaos.json`, `backends.outage.json` and `backends.labelswap.json` for simulated faults.
- `tests/`: pytest suite. Frontend tests are in `frontend/src/App.test.jsx` and `frontend/src/JevView.test.jsx`.
- `scripts/smoke_compose.py`: smoke test against the public proxy. Reads the Jev and Qwen modes from `/v1/health` and checks each one, so it passes on the all-mock stack (CI) and on the testers' stack (real Jev: three paid TypeSafe calls). Tested in `tests/test_smoke_compose.py`.
- `scripts/run_eval.py`: the evaluation runner. `run` sends each message to one target (`small` or `large` directly, real vLLM or `--mock`, or `gateway` through `/v1/chat` on a local stack) and writes JSONL with no message or reply text (the small and large targets also save the intent's confidence); `score`, `oracle` and `escalation` (the threshold sweep) read those files. Downloads go to `data/cache/`, which git ignores.
- `scripts/measure_recovery.py`: runs the chaos scenarios in groups A–G of `docs/CHAOS_SCENARIOS.md` (`CATALOG`; B1–B3 by default) through `/v1/faults`, `/v1/faults/jev` and the operator routes (F1–F3 also run `docker compose` with `--docker`), then measures how long the controller takes to act, what customers got meanwhile, false interventions, and how long until the model serves again. Needs `APP_OPERATOR_TOKEN`; refuses any host but localhost unless told otherwise. `compose.measure.yml` turns semantic actions on with the mock baseline so the label-swap scenario can run.
- `scripts/make_banking77_split.py`: downloads Banking77 at a pinned commit and writes `data/banking77_split.csv`; `--check` fails if it differs.
- `data/banking77_split.csv`: the committed split (`text`, `intent`, `split`, `source_row`); source, paper and licence in `data/README.md`. Banking77 is by PolyAI, CC BY 4.0. A test pins its SHA-256. Never regenerate it with different settings once results depend on it.
- `scripts/evaluate_jev_order.py`: the Jev route-order experiment. `run` calls the real Jev client on dev-split messages with the two route options in each order (needs `APP_JEV_API_KEY` and a `--max-calls` budget; saves no message text; a rerun retries failed calls); `summarize` prints the flip rate minus the same-order disagreement, a verdict, and the other measures with bootstrap intervals. `run --mode reply --replies FILE` runs the same test on the reply check (message plus reply, route and `fit` options in both orders); `generate-replies` makes that file with the real Qwen backends (or `--mock`), makes no Jev call, and the file holds reply text, so it stays under `results/`. Route-order runs on November 29 and December 3, 2026, and a reply-check order run on December 3: results in `results/`.
- `scripts/probe_false_pass.py`: simulates how often the probe gate passes with no signal (see `docs/PROBE.md`).
- `scripts/probe_gate.py`: the probe gate run on the GPU host. `extract` saves Qwen3-1.7B activations (no text) for a `run_eval.py --save-completion` file; `gate` picks the layer on train and runs `run_gate` on dev. See `docs/PROBE.md`, Running the gate.
- `scripts/probe_live_fit.py`: refits the probe for the live scoring server. `normalize` applies the model's final RMSNorm to a `probe_gate.py extract` file, then `probe_gate.py gate` fits on it, and `export` writes `config/probe.json` with a threshold that escalates 30% of dev. CPU only.
- `scripts/spike_hidden_states.py`: the #185 spike, run on the GPU host against `compose.gpu-spike.yml` (a second Qwen3-1.7B with vLLM's hidden-state extraction on, bound to loopback; needs `vllm-large` stopped). `run` resends the saved dev run through `VLLMBackend` with `kv_transfer_params`, keeps the label-token vector and deletes each `/dev/shm` file at once; `compare` checks replies against the saved run and a control rerun, matches vLLM's layer IDs to transformers', and scores the saved probe on vLLM's vectors. See `docs/PROBE.md`, Live spike.
- `scripts/e2e_check.py`: end-to-end check of a running gateway (routing, reply format, monitors, optional Prometheus counters); labels the run mock or real from `/v1/health`. Python 3.9, standard library only. See `docs/E2E_CHECK.md`.
- `results/`: committed results of finished experiment runs, one README section per run. Never commit message or reply text; the reply check's `results/replies*.jsonl` is ignored by git.
- `scripts/make_blind_review.py`: writes `data/evaluation/blind_relabel_sheet.csv`, the fresh set without its draft labels in a fixed shuffled order, for the blind relabel before the freeze. `--check` fails if the sheet is out of date.
- `scripts/export_analysis.py`: exports requests and Jev assessments from Postgres as JSON Lines for analysis, without reply text.
- `scripts/jev_live_check.py`: the B6 live Jev check, run by hand with a TypeSafe key. `sample` draws messages from the Banking77 training split, `run` calls Jev once per message, and `summarize` prints the measurements. Its logs keep no message text.
- `scripts/chaos_demo.py`: live chaos demo; injects the three faults through `/v1/faults` into a stack started with `compose.demo.yml` and prints what the controller did. Runbook: `docs/CHAOS_DEMO.md`.
- `scripts/render_architecture.py`: draws `docs/architecture.svg` from `docs/architecture.yaml`; `--check` fails if they differ.
- `scripts/render_architecture_open_prs.py`: draws `docs/architecture-open-prs.svg` (and a PNG copy) from `docs/architecture.yaml` plus `docs/architecture-open-prs.yaml`, which lists the open PRs. A dated snapshot, not checked by CI; `tests/test_architecture_open_prs.py` only checks that the overlay names real components. Redraw it when you want a fresh picture; do not put open-PR items in `docs/architecture.yaml`.
- `env/`: `.env.example`, `.env.production.example` and `postgres.env.example` templates. Real `env/.env` and `env/postgres.env` are optional and ignored by git. `compose.defaults.env` holds public throwaway values (store and database password) so Compose and CI start without private files; never use it for a deployment.
- `compose.yml`: `gateway`, `postgres` (named volume `postgres-data`), `proxy`, `prometheus`, `grafana` and the one-off `grafana-db-setup` services; only `proxy` publishes a port. `compose.chaos.yml`: override that makes the small model corrupt every reply. `compose.outage.yml`: override that makes every call to the small model raise an error. `compose.labelswap.yml`: override that makes the small model answer with the wrong intent and turns semantic actions on, so the controller disables it. `compose.demo.yml`: demo-only override with a public operator token, semantic actions on and a 20 s cooldown, for `scripts/chaos_demo.py`. `compose.real.yml`: override for real Qwen; sets `APP_PROVIDER_MODE=real` and passes `APP_VLLM_API_KEY` in from the shell, so the key never goes in an env file.
- `compose.gpu-probe.yml`: the live probe's scoring server (`vllm-probe`, Qwen3-1.7B in vLLM's pooling runner, port 8003 on the private IP, needs the key); used when `APP_PROBE_BASE_URL` is set; not yet run, and the served models' memory shares must come down first.
- `compose.gpu.yml`: a separate Compose project for the GPU host. `vllm-small` (Qwen3-1.7B, port 8001) and `vllm-large` (Qwen3-4B, port 8002), with pinned vLLM and model revisions. The model cache is a host directory, `MODEL_CACHE_DIR` (an attached volume on Jetstream2). Each binds only to `VLLM_BIND_IP` from `env/gpu.env` and requires the bearer key `VLLM_API_KEY` on `/v1`; all three settings are required (template `env/gpu.env.example`; the real file is ignored by git). `tests/test_compose_ports.py` checks the port rules.
- `deploy/autostart/`: systemd units that start each instance's Compose stack at boot (`smart-gateway-cpu.service`, `smart-gateway-gpu.service`), and `gpu-preflight.sh`, which checks the private IP, the model volume and the GPU first. Install steps are in the README, Start at boot. `tests/test_autostart.py` checks the units' Compose commands.
- `deploy/`: `deploy.sh VERSION` (backup, pull GHCR images, start, readiness, golden set, automatic rollback), `backup.sh`, `restore.sh`, `start.sh` (boot start with the same Compose files) and `common.sh`. `compose.https.yml` (Caddy on 80 and 443 with `SITE_ADDRESS`) and `compose.release.yml` (the published images) are the overrides they add; settings in `env/deploy.env`. Runbook: `docs/RUNBOOK_DEPLOY.md`.
- `Caddyfile`: serves the React app on port 8080, proxies `/v1`, `/docs`, `/redoc` and `/openapi.json` to the gateway, and `/grafana` to Grafana. Never add `/metrics`.
- `grafana/`: provisioned data sources (Prometheus, and Postgres through the read-only `grafana_ro` role from `db-setup.sql`), the summary and full dashboard JSON, generated by `scripts/build_grafana_dashboard.py` (`--check` fails if the JSON is stale); it takes targets, models and the metrics catalog's PromQL from `config/metrics.yaml`. Grafana has no published port; Caddy serves it at `/grafana` as an anonymous viewer and the React Metrics screen embeds it. `tests/test_grafana.py` checks every panel query against the series the gateway serves.
- `prometheus/prometheus.yml`: Prometheus scrape config; scrapes `gateway:8000/metrics` on the Compose network. `prometheus/alerts.yml`: alert rules (no Alertmanager yet), tested by `prometheus/alerts_test.yml` with promtool and by `tests/test_alert_rules.py`.
- `docs/MONITORING.md`: the monitoring and recovery runbook, with one section per alert; each alert's `runbook_url` links to it, and a test checks the sections match the rules.
- `docs/CHAOS_SCENARIOS.md`: the planned chaos scenarios, what each injects, what the gateway should do and what to measure. A plan; nothing in it is measured unless it says so.
- `docs/DEPLOYMENT.md`: what is running on each Jetstream2 instance now (checkout, Compose project, which env files and settings, start at boot) and a change log. No IPs or secret values. Update it with any change to an instance.
- `docs/TEAM_PLAN.md`: who owns what. `USER_BRIEF.md`: guide for beta testers.
- `docs/architecture.yaml`: what is built, simulated or planned in each part of the architecture, and who owns it. `docs/architecture.svg` is generated from it.

## Commands

Run from the repo root unless noted. CI uses Python 3.13 and Node 22.

```bash
# Install
uv sync --frozen

# Python tests (Postgres store tests are skipped unless TEST_DATABASE_URL is set)
uv run pytest
TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55432/postgres uv run pytest

# Lint and type check
uv run ruff check
uv run ruff format --check
uv run mypy src/

# Pre-commit (ruff only; run mypy separately)
uv run pre-commit install
uv run pre-commit run --all-files

# Frontend install, tests and build
cd frontend
npm ci
npm test
npm run build
cd ..

# Run the stack
docker compose up -d --build --wait

# Rebuild or check the Banking77 development split (downloads about 1 MB)
uv run python scripts/make_banking77_split.py --check

# Redraw the architecture diagram after editing docs/architecture.yaml
uv run python scripts/render_architecture.py

# Smoke test the running stack
python3 scripts/smoke_compose.py http://localhost:8080

# Evaluation on the mocks (see README, Offline evaluation, for the real models)
uv run python scripts/run_eval.py run --target small --mock --out eval/mock-small.jsonl
uv run python scripts/run_eval.py score eval/mock-small.jsonl

# Chaos mode, a simulated outage or a label swap, then back to normal
docker compose -f compose.yml -f compose.chaos.yml up -d --build --wait
docker compose -f compose.yml -f compose.outage.yml up -d --build --wait
docker compose -f compose.yml -f compose.labelswap.yml up -d --build --wait
docker compose up -d --wait

# Stop the stack
docker compose down
```

## Rules

- Work on a branch and open a pull request; never push to main.
- Run the tests and pre-commit before committing; keep CI green.
- Only Caddy publishes ports: 8080 with `compose.yml`, and 80 and 443 (nothing else) with `compose.https.yml`. Never publish gateway, database, Prometheus or vLLM ports. The one exception is vLLM on the GPU host (`compose.gpu.yml`): it binds only to that host's private IP, so only the CPU instance can reach it. Never bind it to 0.0.0.0 or the public IP.
- The vLLM API key lives only in `env/gpu.env` on the GPU host and `~/.vllm_api_key` on the CPU instance. Never commit it, print it, or ask anyone to paste it into a PR, issue or chat; to use it, run `export VLLM_API_KEY=$(cat ~/.vllm_api_key)` on the CPU instance.
- Settings come from Pydantic Settings and env/ files. Never commit secrets or a real .env. Only `APP_` keys belong in `env/.env`; the Postgres container's password goes in `env/postgres.env`.
- Every module, class, function and method in `src/` and `scripts/` has a docstring (`tests/test_docstrings.py` checks).
- User-visible changes go under `[Unreleased]` in `CHANGELOG.md`. The version lives only in `pyproject.toml`; see `docs/RELEASING.md`.
- Pin GitHub Actions by commit hash and container images by digest. CI scans the Git history with gitleaks (`.gitleaks.toml`); pre-commit runs it too. CI publishes the gateway image to `ghcr.io` (`gateway` and `proxy`, tagged with the commit sha and, on a release tag, the version) after all checks pass, then smoke-tests it.
- Never store the customer's message text. `ChatResponse` has no message field; keep it that way.
- Mocks sit behind interfaces (router, backends). Replace them by adding a real implementation, not by editing callers.
- Do not edit the frozen evaluation set or human grades once they exist.
- Docs use plain language. Do not claim results that have not been measured.
- Check docs/TEAM_PLAN.md for who owns an area before making large changes there; mention the owner in the PR.
- If a PR changes what is built, simulated or owned, update `docs/architecture.yaml` in the same PR and run `scripts/render_architecture.py`. Mark what is true on main after the PR merges, not plans from other open PRs. Commit the YAML and the SVG together; CI fails if they differ.
