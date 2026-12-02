# Changelog

All notable changes for users and operators of the Smart AI Gateway. The format
follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project
uses [semantic versioning](https://semver.org/). The version lives only in
`pyproject.toml`; each release is a Git tag `vX.Y.Z` on `main`.

## [Unreleased]

### Added
- The linear probe as an escalation scorer (`probe_live.py`): `VLLMProbeScorer` reads the small model's hidden state at the intent label from a separate vLLM pooling server (`compose.gpu-probe.yml`, `APP_PROBE_BASE_URL`) and applies the weights in `config/probe.json`; with `APP_ESCALATION_SIGNAL=probe` (or the operator route) it picks the messages to escalate, with its own threshold from the weights file, and a slow or failed probe leaves the small model's reply. `gateway_probe_latency_seconds` metric. `scripts/probe_live_fit.py` refits the weights. Off by default; the scoring server has not run yet, so do not turn it on with real Qwen.
- Escalation signal setting (`off`, `token_confidence` or `probe`, default off) that an operator can change at run time with `/v1/operator/escalation`, and an `EscalationScorer` interface for the linear probe (#172).
- `run_eval.py --save-completion`: keeps each raw vLLM completion and its tokens, for the linear probe's dev run.
- `scripts/probe_gate.py`: reads Qwen3-1.7B activations at the intent label and the reply's end, picks the layer on train by cross-validation, and runs the probe gate on dev. The first real run passed on 2026-11-30 (probe AUROC 0.981 against 0.681 for token confidence; docs/PROBE.md, Result).
- #185 spike: `compose.gpu-spike.yml` (a second Qwen3-1.7B with vLLM's hidden-state extraction, loopback only) and `scripts/spike_hidden_states.py`, which checks that extraction leaves replies unchanged and that the probe works on vLLM's own activations. Run on 2026-12-01: the probe scores AUROC 0.980 on vLLM's activations, but extraction doubles latency and changes replies slightly more than a rerun (docs/PROBE.md, Spike result).
- `scripts/probe_gate.py` checks: refuses train and dev in the wrong order, runs not served by the small model, and a system prompt that differs from the run's; counts float16 overflows apart from replies with no label.
- `scripts/probe_gate.py` controls: the probe before the reply, token confidence candidates from the model's logits, the intent prior, AUROC within each intent, the escalation curve and, with `--large`, routing to Qwen3-4B; `--probe-out` saves the probe.
- Optional second Jev call that checks each reply, off by default (#133).
- Escalation to Qwen3-4B when the small model's intent confidence is low, off by default (#134).
- Real vLLM backends for Qwen3-1.7B and Qwen3-4B, with typed failures (#117).
- Per-model releases, rollback, and automatic rollback of a bad release (#107).
- Operator routes and fault-injection routes for the chaos scenarios (#95, #115, #119).
- Prometheus alert rules, a metrics catalog and a monitoring runbook (#101, #102, #145).
- Controller and monitor state restored from Postgres at startup (#100).
- Hung-model detection in about 18 s, with time to detect recorded (#135).
- Start-at-boot systemd units for the CPU and GPU instances (#113).

### Changed
- Dev tools moved from an optional extra to a `dev` dependency group:
  install with `uv sync --frozen`.

## [0.2.0]

Mocked midpoint prototype: FastAPI gateway, mock Jev router and Qwen
backends, React chat and Health screens, Postgres store, Caddy proxy, and the
first monitor and controller.

[Unreleased]: https://github.com/sv642-hub/app-assignment-1/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/sv642-hub/app-assignment-1/releases/tag/v0.2.0
