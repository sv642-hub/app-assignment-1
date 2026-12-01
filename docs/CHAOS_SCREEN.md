# Chaos mode screen (draft spec)

**Status: proposal.** Nothing in this file is built, and nothing has been measured. It answers [#85](https://github.com/sv642-hub/app-assignment-1/issues/85) (draft spec for the screen, for discussion before any code). Jackson owns the screen; Pavlos owns the faults and the chaos scenarios (`docs/TEAM_PLAN.md`).

## Goal

The project claims the gateway notices bad replies and recovers on its own. The Chaos mode screen is where the team shows that: start a fault, watch the monitor notice it and the controller act, and read the detection and recovery times, with no restart and no terminal.

## Where things stand

- **Faults can already be set while the gateway runs.** `POST /v1/faults` sets one simulated fault (`outage`, `bad_format`, `label_swap`, `hang`, `slow`, `bad_prompt`, or `none` to clear) on one mock model. `POST /v1/faults/jev` does the same for the mock Jev router. Both need the operator token (`APP_OPERATOR_TOKEN`) and are lost on a restart.
- **There is no run record.** Nothing times a fault, ends it on its own, or computes detection and recovery times. `scripts/measure_recovery.py` does that from outside the gateway, for the scenarios in `docs/CHAOS_SCENARIOS.md`.
- **There is no screen.** Health has a "Try a simulated failure" walkthrough that still needs a stack restart. `docs/CHAOS_DEMO.md` has the live demo script.

## Who uses it

The team, for the demo and for the chaos results. Not beta testers: a fault changes what every customer gets. Starting or stopping a fault needs the operator token. Without it the screen is read-only and says so.

## What the screen shows

- **Start a fault:** pick a scenario from the list in `docs/CHAOS_SCENARIOS.md`, see what should happen, and start it. Disabled without the token or while a run is active.
- **Active run:** the run's events as they arrive (fault started, controller action), the per-model state from `/v1/health`, and request counts. A "Stop now" button ends it.
- **Past runs:** detection time, intervention time, recovery time and failed replies for each run. A dash means not detected, which is a result too.
- **Test traffic:** detection needs requests. While a run is active, the screen can send a fixed list of banking test messages at a steady rate. These are ordinary chat requests; see open question 3.
- **Navigation:** a sidebar entry, `#/chaos`, next to Chat and Health.

## Proposed run API (open, for Pavlos)

The fault routes above stay as they are. A run wraps them with a timer and a record:

| Route | What it does |
|---|---|
| `GET /v1/faults/runs` | The active run (if any) and the recent runs. No token. |
| `POST /v1/faults/runs` | Start a scenario for `duration_seconds` (with a maximum). Token. 409 if a run is active. |
| `DELETE /v1/faults/runs/active` | Stop the active run now and clear its faults. Token. |

One run at a time, kept in gateway memory, and every run ends on its own so a forgotten fault cannot stay on. The gateway would compute the times from data it already has: the intervention log and each request's completion time, model and format check.

## Measurements

Agree these before any number is reported:

- **Detection:** the first moment the monitor marks the affected model unhealthy. For `label_swap`, the first semantic status change.
- **Intervention:** the first controller action on that model. This measures the controller's reaction, not detection, so record both (Sebastian's answer on #85).
- **Recovery:** fault start to the first passing reply from a model that is not faulted.
- **Failed replies:** requests during the run that failed the format check or got a 503.
- **False interventions:** interventions with no fault active. A no-fault run of the same length is the baseline.

All of these depend on the controller settings (window, minimum samples, threshold, cooldown) and on how fast test traffic arrives, so each run should save the settings it ran with, and the screen should show them next to the times.

## Out of scope

- Faults on the real GPU host or vLLM.
- The unattended runner for every scenario (`scripts/measure_recovery.py`).

## Done when

- A scenario starts and stops from the screen without a restart, and request history survives.
- Each run ends on its own.
- Detection, intervention and recovery times show for at least the bad-format and outage scenarios, computed by the gateway.
- Without the operator token, nothing can be started by the screen or by `curl`.
- Frontend tests cover start, stop, read-only mode and a run with no detection.

## Open questions

1. **Pavlos:** does a run record replace the external measuring script, or sit beside it? Which scenarios come first?
2. **Pavlos:** should a run record live in memory only or in Postgres, so results survive a restart?
3. **Verness:** should test traffic be marked (for example a header the gateway records in the trace) so it can be filtered out of history and metrics?
4. **Everyone:** who runs the demo?
