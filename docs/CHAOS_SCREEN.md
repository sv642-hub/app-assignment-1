# Chaos mode screen (spec)

**Status: built.** The run API and the screen are on `main` ([#191](https://github.com/sv642-hub/app-assignment-1/pull/191)). The sections below are the spec they were built from; nothing here has been measured. It answers [#85](https://github.com/sv642-hub/app-assignment-1/issues/85) (the request for a spec of the screen). Jackson owns the screen; Pavlos owns the faults and the chaos scenarios (`docs/TEAM_PLAN.md`).

## Goal

The project claims the gateway notices bad replies and recovers on its own. The Chaos mode screen is where the team shows that: start a fault, watch the monitor notice it and the controller act, and read the detection and recovery times, with no restart and no terminal.

## Where things stand

- **Faults can already be set while the gateway runs.** `POST /v1/faults` sets one simulated fault (`outage`, `bad_format`, `label_swap`, `hang`, `slow`, `bad_prompt`, or `none` to clear) on one mock model. `POST /v1/faults/jev` does the same for the mock Jev router. Both need the operator token (`APP_OPERATOR_TOKEN`) and are lost on a restart.
- **Runs exist.** `/v1/faults/runs` times a fault, ends it on its own and computes detection, intervention and recovery times in the gateway (`chaos.py`), in memory only. `scripts/measure_recovery.py` still measures from outside the gateway, repeats runs, and is where numbers for the report come from.
- **The screen exists.** Chaos mode (`#/chaos`) starts and stops runs. Health's "Try a simulated failure" walkthrough still needs a stack restart. `docs/CHAOS_DEMO.md` has the live demo script.

## Who uses it

The team, for the demo and for the chaos results. Not beta testers: a fault changes what every customer gets. Starting or stopping a fault needs the operator token. Without it the screen is read-only and says so.

## What the screen shows

- **Start a fault:** pick a scenario from the list in `docs/CHAOS_SCENARIOS.md`, see what should happen, and start it. Disabled without the token or while a run is active.
- **Active run:** the run's events as they arrive (fault started, controller action), the per-model state from `/v1/health`, and request counts. A "Stop now" button ends it.
- **Past runs:** detection time, intervention time, recovery time and failed replies for each run. A dash means not detected, which is a result too.
- **Test traffic:** detection needs requests. While a run is active, the screen can send a fixed list of banking test messages at a steady rate. These are ordinary chat requests; see open question 3. The screen sends them only from a browser where the operator token has been entered, so read-only viewers send nothing. On a deployment with real Jev, each test message is a paid TypeSafe call.
- **Navigation:** a sidebar entry, `#/chaos`, next to Chat and Health.

## Run API

The fault routes above stay as they are. A run wraps them with a timer and a record:

| Route | What it does |
|---|---|
| `GET /v1/faults/runs` | The active run (if any) and the recent runs. No token. |
| `POST /v1/faults/runs` | Start a scenario for `duration_seconds` (with a maximum). Token. 409 if a run is active. |
| `DELETE /v1/faults/runs/active` | Stop the active run now and clear its faults. Token. |

One run at a time, kept in gateway memory, and every run ends on its own so a forgotten fault cannot stay on. The saved request records and the intervention log are not enough to compute the times (see How each run captures the data), so a run would also keep its own timeline of events, kept in the run record.

## Measurements

Agree these before any number is reported:

- **Detection:** the first moment the monitor marks the affected model unhealthy, whether or not the controller then acts. For `label_swap`, the first entry of that model into `above_baseline`. A change to `normal` during warm-up is not detection.
- **Intervention:** the first controller action on that model. This measures the controller's reaction, not detection, so record both (Sebastian's answer on #85).
- **Recovery** (shown on the screen as "Customers served again"): fault start to the first passing reply from a model that is not faulted, counting only replies that finish after detection and after the controller made an intervention on the faulted model. A pass before detection does not count: in the small-model outage, the first failed small-model call can fall back to a passing large-model reply several calls before the monitor trips. So `label_swap` with semantic actions off is detected but never counted as recovered. This is not the recovery in `docs/CHAOS_SCENARIOS.md`, which is the time from clearing the fault until the model answers again. If there is no qualifying reply, no detection, or no intervention, recovery is blank (a dash), not zero and not an earlier time.
- **Failed replies:** requests during the run that failed the format check or got a 503. Terminal 503s are counted as described below.
- **False interventions:** a disable or rollback of a model that was not faulted. Nothing else counts, so log entries such as `kept_last_backend` are not false interventions. A no-fault run of the same length is the baseline.

## How each run captures the data

The existing `on_detect` hook runs only after a disable, so it misses a threshold crossing when the controller keeps the last backend (`kept_last_backend`). Terminal 503s (every route failed) create no saved request record. A run therefore records its own events, with a timestamp from one clock, instead of reading them back from history:

- **Unhealthy transition.** The monitor reports when a model's failure window first crosses the threshold, before and independently of any controller action. The run stores the first such moment as detection, even when the controller then logs `kept_last_backend` and does not disable anything. This needs a small new hook in `monitor.py`; today's `on_detect` is not enough.
- **`label_swap`.** The run records each semantic status change for the model and takes detection as the first change to `above_baseline`. Changes to `collecting`, `no_baseline` or `normal` are recorded but never count.
- **Terminal 503s.** The run counts them at the point the gateway returns the 503 (a counter in the run, or a request record written for them), not from saved requests. Open question 5 asks which.
- **Replies for recovery.** Each reply that finishes during the run is recorded with its time, the model that served it and whether it passed the format check. Recovery is computed from these, after detection only.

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

1. ~~Replace the external script?~~ Answered (Pavlos): beside it. Report numbers come from `scripts/measure_recovery.py`; a run on the screen is one example. Built first: B1, B2, then B3 to B5 and D1, D2.
2. ~~Memory or Postgres?~~ Answered (Pavlos): memory only is fine for a demo screen.
3. **Open, Verness:** the screen sends its test messages as ordinary `/v1/chat` requests with no marker (`ChaosView.jsx`, `sendChat`), so they show up in history and metrics like any customer request. Should test traffic be marked (for example a header the gateway records in the trace) so it can be filtered out of history and metrics?
4. **Open, everyone:** who runs the demo? The code does not settle this.
5. ~~Terminal 503s?~~ Answered (Pavlos): a counter inside the run. A saved record would help history and Health too, but it is a separate change.
