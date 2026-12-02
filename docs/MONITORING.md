# Monitoring and recovery runbook

For whoever runs the stack: the demo, the Jetstream2 deployment or a chaos test. It says how the gateway recovers on its own, where to look when something goes wrong, and what to do for each alert.

The [README](../README.md#monitor-and-controller) explains each part in detail; this page puts them together. Everything here is what `main` does today. Thresholds are the defaults, and they are starting points for the mock prototype, not measured values. With the mock backends, latency and failure rates are simulated and say nothing about real models.

## How the gateway recovers on its own

| Problem | What notices it | What the gateway does | How it ends |
| --- | --- | --- | --- |
| Jev is slow or down | The Jev call times out (`APP_JEV_TIMEOUT_SECONDS`, 2 s) or errors | The rule router picks the route: 20 words or more is complex | The next request tries Jev again |
| Jev keeps failing | 5 failures in a row (`APP_JEV_BREAKER_FAILURES`) | The circuit breaker opens and skips Jev for 30 s (`APP_JEV_BREAKER_COOLDOWN_SECONDS`); the rule router routes | After the cool-off, one request tries Jev. Success closes the breaker; a failure opens it again |
| Jev's route answer is invalid | The answer fails its check | The rule router picks the route for that request | Per request |
| A model call fails | The call raises or times out | The other model answers the same request (`fallback_reason: "selected_backend_error"`); the failure goes into the model's window | Per request |
| A model's reply is malformed | The format check | The customer gets a fixed "could not produce a valid reply" message; the failure goes into the window | Per request |
| A model keeps failing | Failure rate of 50% or more (`APP_MONITOR_FAILURE_THRESHOLD`) over its last 20 calls (`APP_MONITOR_WINDOW`), with at least 5 calls (`APP_MONITOR_MIN_SAMPLES`) | The controller disables it for 60 s (`APP_CONTROLLER_COOLDOWN_SECONDS`). Its route's traffic goes to the other model (`selected_backend_disabled`) | Re-enabled with an empty window when the next request, Health check or Prometheus scrape after the cooldown looks at it |
| A model hangs | A call runs past `APP_ATTEMPT_TIMEOUT_SECONDS` (6 s) while the other model could answer; 3 timeouts in a row (`APP_MONITOR_TIMEOUT_STREAK`) | The call is cut off and the other model answers that request. After 3 in a row the controller disables the model without waiting for 5 samples, so it is out about 18 s after the first hung call (3 × 6 s; not measured on real Qwen yet, and the 6 s limit rests on one eval run's latencies, not on tester load). Before this change, a hung model took 186 s to disable on real Qwen (6 requests at about 31 s each; measured on 26 Nov, 185.85 s). A model that is only slow, past 6 s on every call, is treated the same as a hung one. Draft target: under 30 s | As for a failing model. `gateway_fault_detection_seconds` records the time from the first failure to the disable |
| The failing model is the only one left | Same as above | The controller does not disable it. It logs `kept_last_backend` once and keeps serving | When the rate drops below the threshold |
| A model gives well-formed replies with the wrong intent | The semantic monitor: its intent disagrees with Jev's more than the baseline plus 0.15. Only replies where Jev and the model are both mocks or both real are compared | By default, nothing: status `above_baseline`, a red banner on Health, and an alert. With `APP_SEMANTIC_ACTIONS_ENABLED=true`, the controller disables it like a failing model, but only while the other model is answering | The cooldown, or an operator (see [PossibleWrongIntents](#possiblewrongintents)) |
| The other model fails while one is disabled for wrong intents | The second model's call fails | The model disabled for its intents still answers, as a last resort (`fallback_reason` ending in `semantic_last_resort`): a possibly wrong intent beats a 503. A model disabled for failures or held by an operator is never a last resort | Per request |
| A request runs long | The request deadline (`APP_REQUEST_DEADLINE_SECONDS`, 45 s) | The first model gets the deadline minus 15 s (`APP_ALTERNATE_RESERVE_SECONDS`) when the other model can still answer, so a fallback has time. If the deadline cuts the fallback short, the request gets a 503 with `deadline_exceeded` | Per request |
| No model can answer | Both are unavailable, disabled for failures or held, or both failed this request | 503 `No mock backend is available`. If the other model's cooldown ends during the failing call, it answers instead | When a model is usable again |
| The database is slow or down | A store write takes longer than `APP_STORE_TIMEOUT_SECONDS` (2 s) or fails | The customer still gets the reply, but it can't be looked up by id. Interventions that fail to save are kept and retried in order | When the database answers again |

Two limits to keep in mind:
- **Per process:** the windows, cooldowns and operator holds live in the gateway process. With Postgres, a restart rebuilds them from the saved samples and interventions; with the memory store it clears them. Run one gateway worker.
- **No Alertmanager:** alerts show in Prometheus and nowhere else, so someone has to look.

## Where to look

1. **Health screen:** `http://localhost:8080/#/health`, refreshed every 5 seconds. It shows a banner when a model is out or above the semantic baseline, and a note while Jev is skipped. Below it are each model's monitor, one line on Jev and the intent check, then tabs for the intervention log, releases, recent requests, usage and the controller rules (logs show five rows until you ask for all). The full Jev router and semantic monitor cards are on the Jev screen, under Settings in the sidebar.
2. **`GET /v1/health`:** the same data as JSON. The fields that matter most here:
   - `status`: `degraded` when any model is unavailable, disabled or held;
   - `monitor`: per model, the samples, failures, `disabled_by_controller`, `disabled_for` (`failure` or `semantic`), `disabled_by_operator`, `disabled_for_seconds` and `answering`;
   - `interventions`: the last 50, oldest first, each with its reason, such as `format failure rate 100% over last 5 calls`;
   - `jev_breaker`: the state (`closed`, `open` or `half_open`) and consecutive failures;
   - `semantic`: per model, the disagreement rate, coverage, status and `not_compared` (replies skipped because one of Jev and the model is a mock);
   - `usage`: attempted, completed and failed calls per model since startup.
   - `jev_usage`: answered Jev calls, tokens and estimated cost since startup (null cost while `APP_JEV_INPUT_PRICE_PER_MILLION_USD` is unset).
3. **Prometheus alerts.** Prometheus has no published port, so use `exec`:

   ```bash
   docker compose exec prometheus wget -qO- http://127.0.0.1:9090/api/v1/alerts
   ```

4. **Gateway logs.** They hold error types only, never message text or exception messages:

   ```bash
   docker compose logs --since 15m gateway
   ```

   | Log line | Meaning |
   | --- | --- |
   | `Backend qwen3-1.7b failed (TimeoutError)` | One call to that model failed; the type says why |
   | `Jev routing failed; using rule router (timeout)` | One Jev call failed; the rule router routed |
   | `Jev route answer was invalid; using rule router (...)` | Jev answered, but the route answer failed its check |
   | `Could not save request (...)` | A store write failed; the customer still got the reply |
   | `Could not save interventions (...)` | Same for the intervention log; the batch is retried |

5. **The full intervention log** in Postgres:

   ```bash
   docker compose exec postgres psql -U gateway -c 'SELECT at, backend, action, reason FROM interventions ORDER BY seq DESC LIMIT 20'
   ```

## Scraping the private vLLM servers

On the CPU host, create `prometheus/targets/gpu.yml` with the following contents. Replace `GPU_PRIVATE_IP` with the address reachable from the Prometheus container. The directory is mounted read-only into Prometheus and its target files are ignored by Git.

```yaml
- targets: ["GPU_PRIVATE_IP:8001", "GPU_PRIVATE_IP:8002"]
```

Apply the new mount and configuration with `docker compose up -d --force-recreate prometheus` once. Prometheus discovers subsequent target-file changes automatically. If an edit is not picked up within five minutes, run `docker compose restart prometheus`. Check `up{job="vllm"}` for one series per server. An empty directory configures zero targets. Scrapes use the private `/metrics` endpoint and require no model API key.

## Alerts

[`prometheus/alerts.yml`](../prometheus/alerts.yml) has the rules. Each one links to its section below.

### GatewayDown

**Critical.** Prometheus can't scrape the gateway's `/metrics` for 1 minute. The app can't answer chats.

Check:
- `docker compose ps`: is `gateway` running and healthy?
- `docker compose logs gateway`: a startup error says why it stopped. Common ones:
  - `APP_STORE=postgres` without `APP_DATABASE_URL`;
  - the public default database password with `APP_ENVIRONMENT` set to `staging` or `production`;
  - a settings value out of range.
- Is `postgres` healthy? The gateway waits for it at startup.

Do: fix the cause, then run `docker compose up -d --wait`. Compose restarts a gateway that crashes (`restart: unless-stopped`), so an alert that keeps firing means it can't start.

It clears 1 minute after the scrape works again.

### ModelDisabledByController

**Warning.** The controller disabled a model. Its route's traffic goes to the other model until the cooldown ends (60 s by default). Customers still get answers.

This alert covers the controller only. A model an operator holds shows `disabled_by_operator` on Health, but there is no metric or alert for holds.

Check the newest `disabled` intervention for the model on Health. Its reason says what failed:
- **`format failure rate ...`:** the replies were malformed: an unknown label, or policy facts missing or not on the card. Problems in the model's own text do not count here; they are in `gateway_discarded_text_problems_total`. With a real model, look at its output. With the mocks, a fault is set: the chaos override, or `POST /v1/faults` with `bad_format`.
- **`call error rate ...`:** calls raised. With a real model, its server is down, unreachable or timing out. With the mocks: the outage override, or `/v1/faults` with `outage`.
- **`failure rate ...`:** a mix of both.
- **`N timeouts in a row ...`:** the model hung. With the mocks: `/v1/faults` with `hang`.
- **`intent differs from Jev's on ...`:** a semantic disable, only with `APP_SEMANTIC_ACTIONS_ENABLED=true`. `disabled_for` is `semantic`, and the model still answers as a last resort. See [PossibleWrongIntents](#possiblewrongintents).

Do:
- **A one-off:** the model is re-enabled after the cooldown with an empty window. Nothing to do.
- **It cycles** between `disabled` and `re-enabled`: the problem is still there. Hold it with an operator disable (see [Operator actions](#operator-actions)) until it is fixed, then enable it.
- **A mock fault from `/v1/faults`:** clear it with `{"model": "...", "fault": "none"}`. For a Compose override, run `docker compose up -d --wait`.

It clears at the first scrape after the model is re-enabled.

### ModelFailureRateRising

**Warning.** A model fails 25% or more of the calls in its window, with at least 5 calls, for 2 minutes. The controller acts at 50%.

This is the early warning. It matters most when the other model is out: the controller never disables the last usable model, so this alert, plus `kept_last_backend` in the intervention log, is the main sign that the only model left is failing.

Check: the model's row on Health (format failures and call errors), and the gateway logs for `Backend ... failed`. Do: the same as [ModelDisabledByController](#modeldisabledbycontroller).

It is meant for partial failures the controller doesn't act on. In a hard failure, the controller disables the model first, and its re-enable clears the window, which restarts this alert's 2-minute timer. So it may never fire there; [ModelDisabledByController](#modeldisabledbycontroller) covers it.

It clears when the window's failure rate drops below 25%.

### PossibleWrongIntents

**Warning.** For 5 minutes, a model's intent has disagreed with Jev's more often than the baseline plus the margin (0.15). Its replies pass the format check, so the failure monitor sees nothing.

It can fire only when `APP_SEMANTIC_BASELINE_DISAGREEMENT_RATE` is set. Without a baseline, the status is `no_baseline` and nothing is flagged.

Check the semantic table on the Jev screen:
- **Coverage:** the rate only means something with enough Jev answers behind it. Low coverage gives the status `low_coverage`, not this alert.
- **Mock mode:** Jev and both models share one keyword classifier, and the label-swap override sets a baseline of 0. Any disagreement there is a simulated fault: `compose.labelswap.yml`, or `/v1/faults` with `label_swap`.
- **Real mode:** Jev can be wrong too, and the baseline is a placeholder until it is set from dev data. Look at recent requests before trusting the rate.

Do:
- **Semantic actions off** (the default): the gateway takes no action. If you are confident the model is wrong, hold it with an operator disable, and its route's traffic goes to the other model.
- **Semantic actions on** (`compose.labelswap.yml` turns them on): the controller disables the model once the other one is answering, and [ModelDisabledByController](#modeldisabledbycontroller) fires. If it logs `kept_last_backend` instead, the other model isn't answering, so check it first.
- **Doubtful about the rate** (low coverage, or no baseline from dev data yet): leave semantic actions off.
- **A mock fault:** clear it with `"fault": "none"`.

With semantic actions on, a model giving the wrong intent on every reply is disabled within a few replies. Its re-enable clears the window, so this alert's 5-minute timer restarts and it may not fire; [ModelDisabledByController](#modeldisabledbycontroller) covers that case.

It clears when the model is back within the baseline plus margin.

### ChatRequestsFailing

**Warning.** At least one chat request got a 503 in the last 5 minutes.

The 503's `detail` says which kind:
- **`No mock backend is available`:** no model could answer. Either both are out (unavailable in `config/backends.json`, disabled or held), or the only usable one failed this request.
- **`deadline_exceeded`:** the first model failed or ran long, and the deadline cut the fallback short.

Check: Health's monitor rows for both models, `usage` for failed calls, and the logs.

Do:
- **One model is held and the other is failing:** enable the held one.
- **A mock fault:** clear it.
- **One 503 while both models had a bad moment:** nothing to do.

It clears 5 minutes after the last 503.

### ChatMostlyFailing

**Critical.** More than 20% of chat requests (1 in 5) get a 503, for 5 minutes. Customers are mostly not getting answers. It also fires when no request has succeeded since the gateway started.

Do, in order:
1. On Health, find which models are out and why: disabled, held, or unavailable in config.
2. Enable any model an operator holds, if it works.
3. Clear any mock faults (`"fault": "none"` for each model) or return from an override with `docker compose up -d --wait`.
4. With real models, check that their servers are up and reachable from the gateway.
5. As a last resort, `docker compose restart gateway`. This clears faults set through `/v1/faults`. With Postgres, the windows, running cooldowns and holds come back after the restart, so a restart doesn't end a cooldown or a hold: use `/enable` for that.

It clears when the share of 503s stays under 20%.

### JevMostlySkipped

**Warning.** For 5 minutes, the rule router has routed more than half of the messages. Either Jev calls fail or time out, its route answers are invalid, or its circuit breaker is open.

Routing still works, but by word count only. The semantic monitor also loses its signal: without Jev's intent answer, replies score `no_signal` and coverage drops. So during a Jev outage [PossibleWrongIntents](#possiblewrongintents) can't fire, and Health shows `low_coverage` instead.

Check:
- `jev_breaker`, on the Jev screen: an `open` state and its consecutive failures.
- The logs: `Jev routing failed; using rule router (...)`. The type in brackets says why, for example `timeout` or an error code from the client.

Do: in real mode, check the TypeSafe API key in `env/.env`, the network from the gateway, and the provider's status. The gateway needs no action: the breaker tries Jev again every 30 s and closes on the first success. In mock mode this should not happen; if it does, look at the logs.

It clears when most messages are routed by Jev again.

### ChatLatencyHigh

**Warning.** The request latency p95, measured inside the gateway and including 503s, is above 10 s for 10 minutes. This is not the answer latency the dashboard compares with its 2 s and 4 s targets: that one leaves 503s out and is split by model (see [Metric definitions](#metric-definitions)).

Check which part is slow:
- **The models:** with the mocks, latency is simulated, 120 ms for the small model and 350 ms for the large one. So in mock mode, high latency points elsewhere. With real models, check their servers.
- **Jev:** each call can take up to its 2 s timeout before the rule router takes over.
- **The database:** during an outage, each store write waits up to 2 s, and requests queue behind failed intervention saves (see [Storage](../README.md#storage)). Look for `Could not save` in the logs.
- **Fallbacks:** a request whose first model fails waits for that model before the other one answers.

It clears when p95 drops back under 10 s.

### VLLMDown

**Warning.** A configured server has failed every scrape for two minutes. Check whether the GPU is intentionally shelved before investigating the network or server. For a planned shutdown, remove the local target file and restore it when monitoring should resume. This rule has no paging route.

## Operator actions

Set `APP_OPERATOR_TOKEN` (16 characters or more) in `env/.env` first. Without it, the operator routes answer 403. Never share the token with testers. Caddy proxies `/v1`, so the token is the only guard.

```bash
TOKEN='your-operator-token'
H="Authorization: Bearer $TOKEN"

# Hold a model out until you enable it (refused with 409 for the last usable model)
curl -fsS -X POST -H "$H" -H 'Content-Type: application/json' \
  -d '{"reason": "small model returning bad JSON"}' \
  http://localhost:8080/v1/operator/models/qwen3-1.7b/disable

# Enable it again: lifts a hold, or ends a controller cooldown early, with an empty window
curl -fsS -X POST -H "$H" http://localhost:8080/v1/operator/models/qwen3-1.7b/enable

# Clear a simulated fault on a mock model
curl -fsS -X POST -H "$H" -H 'Content-Type: application/json' \
  -d '{"model": "qwen3-1.7b", "fault": "none"}' http://localhost:8080/v1/faults
```

- **The reason is public:** `GET /v1/health` lists it without a token, so never put customer data in it.
- **Holds survive a restart with Postgres:** the gateway reads each model's last operator action at startup. With the memory store, re-apply a hold after restarting.
- **Overrides replace the stack:** don't run the Compose fault overrides on the deployment testers use. They take over port 8080 and the default project. Use `/v1/faults`, or another machine.
- **No new ports:** never publish the gateway, Postgres or Prometheus ports to debug. Use `docker compose exec`, as above.

## Dashboard

Grafana (at `/grafana`) has two dashboards. The summary on the app's Metrics screen has eight panels. The full dashboard, linked from there, plots the same series the alerts use, plus per-model latency percentiles, in-flight requests, Jev call latency and auth failures. Its rows and targets are listed in the README under Grafana dashboard. The *Time to detect a fault* panels (Self-healing row of the full dashboard) show how long the controller took from a model's first failure to disabling it, from `gateway_fault_detection_seconds`; they have data only once a model has been disabled for failures. The *1st vs 2nd Jev (reply check)* row compares the first Jev call, which sees only the customer's message, with the optional second call, which also sees the reply (off by default; one extra Jev call per checked request). *Qwen vs Jev intent agreement* (Reply quality) is a different measure: the model's own label against the first call. A hung model call shows first in *In-flight requests*, because a latency histogram only counts calls that have finished. The latency targets there (small under 2 s, large under 4 s at p95, answered requests only) and the availability target (99% answered) are proposals, not measured values.

## Metric definitions

The meaning of each metric, its formula and its target are in the metrics catalog, [`config/metrics.yaml`](../config/metrics.yaml), and the generated page [METRICS.md](METRICS.md). The dashboard, the alerts and these docs repeat its numbers, and `tests/test_metrics_catalog.py` fails when they differ. Three terms are easy to mix up:

- **Answer latency p95** (`answer_latency_p95_seconds`): answered requests only, per model. The dashboard's 2 s and 4 s targets use it.
- **Request latency p95** (`request_latency_p95_seconds`): every request including 503s, not split by model. `ChatLatencyHigh` uses it, with a 10 s threshold.
- **Monitor failure rate** (`monitor_failure_rate`): format failures plus failed calls over the model's last calls. The controller and `ModelFailureRateRising` use it. It is not the share of replies that fail the format check (`format_check_pass_ratio`).

Two more views of the same traffic differ during self-healing. The **escalation rate** is the share of answered requests the router sent down the complex route. The **large-model share** is the share the large model answered, so a standard request moved to the large model while the small one is disabled raises the second and not the first.

## The second Jev call (reply check)

Off by default. With `APP_JEV_REPLY_CHECK_ENABLED=true`, after the reply is built the gateway sends the customer's message and the reply to Jev once more, in the background. Jev answers the route and intent questions again and says whether the reply fits. The gateway compares those answers with the first call, which saw only the message. The customer never waits for it, a failure of it never opens the Jev circuit breaker, and neither the message nor the reply is stored.

It costs one extra Jev call per checked request. Read the cost on the dashboard (row *1st vs 2nd Jev*) or in `gateway_reply_check_estimated_cost_usd_total` before leaving it on.

Metrics: `gateway_reply_check_agreement_total{question,result}` (agree, disagree, no_signal), `gateway_reply_check_fit_total{result}`, `gateway_reply_check_latency_seconds{outcome}`, `gateway_reply_check_skipped_total{reason}` (no first answer, format fallback, breaker not closed, too many running), `gateway_reply_check_tokens_total` and `gateway_reply_check_enabled`. Rows are in `jev_reply_checks`. No alert is defined yet, because there is no measured baseline for how often the two calls agree.

## Measuring a semantic baseline

Use a dedicated real Jev and real Qwen gateway backed by Postgres. Run the
Banking77 development split with semantic controller actions off. The runner
records request IDs so the baseline tool can match the exact evaluation
traffic to its Jev assessment.

```bash
uv run python scripts/run_eval.py run --target gateway \
  --base-url http://127.0.0.1:8080 --dataset-csv data/banking77_split.csv \
  --split dev --out dev-gateway.jsonl
# Set APP_DATABASE_URL securely before exporting.
uv run python scripts/export_analysis.py --out dev-export
uv run python scripts/semantic_baseline.py dev-gateway.jsonl dev-export > dev-baseline.json
```

The report gives per-model and pooled disagreement, coverage, and exclusion
counts. It uses format-passing replies on their original Jev route and skips
escalations and fallback routes. Missing intent assessments lower coverage.
Review coverage, sample sizes, exclusions, and differences between models before
using the pooled rate as the shared `APP_SEMANTIC_BASELINE_DISAGREEMENT_RATE`.
Collect a new baseline after changes to the prompts or model configuration.

**Measured on December 2, 2026.** Main at `8f486d8`, real Jev and real Qwen, escalation off, semantic actions off, on a separate stack on the CPU instance. One run of the whole dev split. Settings version `settings-4a6d44a8e0c5`, prompt version `prompt-a17b0ba185fda2ef`. 1,989 rows; 2 left out as fallbacks.

| Model | Agree | Disagree | No signal | Coverage | Disagreement rate |
| --- | --- | --- | --- | --- | --- |
| qwen3-1.7b | 880 | 564 | 0 | 1.00 | 0.391 |
| qwen3-4b | 344 | 199 | 0 | 1.00 | 0.366 |
| Pooled | 1,224 | 763 | 0 | 1.00 | 0.384 |

The two models differ by 2.5 points, so one shared baseline fits both. With 0.38 and the default margin of 0.15, a model is flagged above 0.53. A healthy model at 0.384 reaches that in a 50-sample window (27 or more disagreements) with probability 1.8%, under a binomial model. Windows overlap and the check runs on every reply, so over a long day of traffic a false flag is likely. Keep semantic actions off at this margin, or widen it. The baseline is not yet set on any stack: `APP_SEMANTIC_BASELINE_DISAGREEMENT_RATE` stays unset until the team agrees on the value and the margin. It cost 1,989 TypeSafe calls.

## Qwen usage and prompt versions

Health and Prometheus report Qwen input and output tokens when vLLM supplies
them. To estimate token-priced cost, set both
`APP_QWEN_INPUT_PRICE_PER_MILLION_USD` and
`APP_QWEN_OUTPUT_PRICE_PER_MILLION_USD` to JSON maps from model name to USD per
million tokens. For example, an input map may be
`{"qwen3-1.7b":0.05,"qwen3-4b":0.10}`. Use your own accounting rates for both
maps. A missing price or incomplete token usage leaves a call unpriced. Health
shows the number of priced calls. The estimate covers parsed provider replies,
including fallback and escalation attempts that completed. Failed calls may
have used tokens outside this estimate. Self-hosted GPU charges are tracked
separately by the infrastructure provider.

Health, request traces, and gateway evaluation output expose `prompt_version`.
It fingerprints the real Jev questions, the enabled reply check instructions,
and the real Qwen system prompts and reply schemas used by the gateway.
The gateway also includes the prompt ID in its settings fingerprint.
