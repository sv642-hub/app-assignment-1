# AGENTS.md

Instructions for coding agents (Claude Code, Codex, Cursor) and for anyone pasting this into a chat.

## Project

Smart AI Gateway (DSAN 6700 final project): a FastAPI gateway that routes banking-support messages to a small or large Qwen model, monitors reply quality, and recovers on its own. Jev and the Qwen backends are currently mocked by JSON files in config/; real clients replace them behind the same interfaces. Request history and controller interventions go through a `Store`: in memory by default and in tests, Postgres in Compose.

## Layout

The full list, one entry per file, is in `docs/CODE_LAYOUT.md`. Read a file's entry there (search for its name) before you change it, and add one when you add a file.

- `src/app_assignment_1/`: the gateway. `api.py` has the routes, `service.py` the request flow, `config.py` the settings. Routing and Jev: `router.py`, `jev.py`, `breaker.py`. Models: `backends.py`, `vllm.py`, `real_backends.py`. Monitoring and recovery: `monitor.py`, `semantic.py`, `releases.py`. Storage: `store.py` and `migrations/`.
- `frontend/`: the React (Vite) app, served by Caddy.
- `config/`: labels, intents, policy cards, backends, releases and the metrics catalog (`metrics.yaml`).
- `scripts/`: evaluation, experiments, chaos runs, smoke tests and generators. `tests/`: the pytest suite.
- `compose*.yml`, `Caddyfile`, `deploy/`, `env/`, `prometheus/`, `grafana/`: running and deploying the stack.
- `data/`, `results/`: the Banking77 split, evaluation sets and committed experiment results.
- `docs/`: start with `ARCHITECTURE.md`; `MONITORING.md` and `RUNBOOK_DEPLOY.md` for operations, `DEPLOYMENT.md` for what runs on each instance now, `PROBE.md` for the linear probe, `CHAOS_SCENARIOS.md` for fault runs.

These files are generated. Edit the source, then run the script; CI fails if they differ:

- `docs/architecture.svg` from `docs/architecture.yaml`: `scripts/render_architecture.py`
- `docs/METRICS.md` from `config/metrics.yaml`: `scripts/build_metrics_docs.py`
- the Grafana dashboard JSON from `config/metrics.yaml`: `scripts/build_grafana_dashboard.py`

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
- Never store or log the customer's message text, and never log replies or keys; log codes, counts and durations. `ChatResponse` has no message field; keep it that way. Never commit message or reply text under `results/`.
- Never proxy `/metrics` through Caddy; it is internal.
- Schema changes go in a new numbered file in `src/app_assignment_1/migrations/`; never edit one that has run. They must be expand-and-contract, so the previous image still runs on the newer schema and a rollback stays safe.
- Jev is a paid API: never retry its calls.
- Never regenerate `data/banking77_split.csv` with different settings; results depend on it.
- Update `docs/DEPLOYMENT.md` with any change to an instance; no IPs or secret values in it.
- Mocks sit behind interfaces (router, backends). Replace them by adding a real implementation, not by editing callers.
- Do not edit the frozen evaluation set or human grades once they exist.
- Docs use plain language. Do not claim results that have not been measured.
- Check docs/TEAM_PLAN.md for who owns an area before making large changes there; mention the owner in the PR.
- If a PR changes what is built, simulated or owned, update `docs/architecture.yaml` in the same PR and run `scripts/render_architecture.py`. Mark what is true on main after the PR merges, not plans from other open PRs. Commit the YAML and the SVG together; CI fails if they differ.
