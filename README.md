# Smart AI Gateway

**Team:** Sebastian Villalobos, Verness Chin, Pavlos Baffes, Yanzhen Gao, Jackson Howes, Eric Kim.


Who owns what: [docs/TEAM_PLAN.md](docs/TEAM_PLAN.md) · What is built: [docs/architecture.svg](docs/architecture.svg) · Beta testers: [USER_BRIEF.md](USER_BRIEF.md)

A mocked banking-support gateway for DSAN 6700 Deliverable 2, with a React chat app in front of it. Send a customer message and get a reply from a fictional policy card, tagged `standard` or `complex`, with the intent and routing trace one click away. A Health screen shows the models and the self-healing controller.

**By default everything is simulated.** Jev and both Qwen models are mocks, and the app needs no Qwen weights, GPU, torch or Transformers. A real Jev client exists, but it is off unless `APP_JEV_MODE=real` (see Real Jev below); the Qwen backends are mocks unless `APP_PROVIDER_MODE=real` (see Real Qwen below). This prototype demonstrates the user journey in our planned architecture. It does not implement the full monitoring, self-healing, canary-release or linear-probe design. A model can run a canary, another of its release versions, on a share of its requests; the gateway stops a canary that keeps failing ([docs/CANARY.md](docs/CANARY.md)).

## What happens to a message

1. The React app sends the message over HTTP to the FastAPI gateway.
2. `MockJevRouter` stands in for Jev's combined call, which answers two questions: the route (`standard` or `complex`) and the intent. It uses the configured complexity and intent of the best keyword match; unmatched messages go to `standard` with intent `unknown`. The gateway uses only the route answer. Jev's intent is an assessment for the monitor and never replaces the backend's intent. The gateway builds a record for each answer and saves it with the request (see Storage).
3. Standard selects mock `qwen3-1.7b`. Complex selects mock `qwen3-4b`. The selected mock backend waits for its simulated delay, detects the intent by matching complete keyword phrases (longer/more matches score higher; config order breaks ties), and fills the reply template with fictional policy facts. Both mock backends share this classifier.
4. Reply checks reject intent labels outside `config/labels.json`, policy facts that are not on the intent's card, and a carded reply with no facts. The model's own text is never shown: the reply is built from the card. So blank text, text over 4,000 characters or an unfilled `{placeholder}` in the model's text does not fail the check; the gateway counts it in `gateway_discarded_text_problems_total`. The reply the gateway builds from the card must still pass those three text checks. Pydantic validates the result. The chat shows the reply and its route; **Show details** opens the intent, policy facts and trace.

**Real Jev.** With `APP_JEV_MODE=real`, the gateway sends each message to TypeSafe in place of step 2, using `TypeSafeJevRouter` in `jev.py`: one `/v1/systemone` call with the route question and the intent question over the 78 labels. Every chat message then leaves the server, so use only made-up details, and update `USER_BRIEF.md` before testers use a gateway in this mode. It needs `APP_JEV_API_KEY` and an `https` `APP_JEV_BASE_URL`. The trace shows `router: "jev"` when real Jev chose the route, and `/v1/health` shows `jev_mode: "real"` and `router: "jev"`. Compose and CI run with the default, `mock`. No test calls TypeSafe; the tests use a fake TypeSafe server.

**Real Qwen.** With `APP_PROVIDER_MODE=real`, step 3 calls the two vLLM servers on the GPU host (see [GPU host](#gpu-host-vllm)) through `VLLMBackend` in `vllm.py`, built by `real_backends.py`. Standard messages go to `APP_VLLM_SMALL_BASE_URL` and complex ones to `APP_VLLM_LARGE_BASE_URL`, each with `Authorization: Bearer <APP_VLLM_API_KEY>`; it needs all three. The model chooses the intent and which of that intent's card facts apply. The gateway then builds the reply from the card's template with those facts, as for the mocks, so the model's own text is never shown or stored: it could repeat the customer's message or say things the card doesn't. A fact that isn't in the intent's card fails the format check (`unknown_policy_facts`), and so does a carded reply with no fact (`missing_policy_facts`). A reply with intent `unknown` gets the fixed no-match text. The trace shows `reply_source: "policy_template"`, `mocked: false` and `simulated_latency_ms: 0`, and `/v1/health` shows `mode: "real"`. Each call gets the time the request deadline leaves; the client follows no redirects and makes no retries. A failed call still counts as a call error for the controller, and also gets an error code: `timeout`, `call_failed` (an HTTP error or no connection), `invalid_output` (not a valid `BackendReply`) or `other`. `usage[].failed_by_error` in `/v1/health` and `gateway_backend_errors_total` count them by model. The log line names the code and the exception type, never the message or the provider's text. `/v1/faults` answers 409, because only the mocks have fault rates. The semantic monitor compares only like with like, so real Qwen with mock Jev, or the reverse, is not scored. Compose and CI run with the default, `mock`. No test calls vLLM; the tests use two fake vLLM servers.

If Jev fails or does not answer within `APP_JEV_TIMEOUT_SECONDS`, the rule router chooses the route instead: messages of `APP_RULE_ROUTER_COMPLEX_MIN_WORDS` words or more go to `complex`, shorter ones to `standard`. The request still goes to a backend. The trace shows `router: "rule_router"`, `jev_choice: null`, `confidence: null` and `fallback_reason` `jev_timeout` or `jev_error`. Jev's answers are checked one at a time: an invalid route answer also uses the rule router, with `fallback_reason: "jev_invalid_route"`, while an invalid intent answer still uses Jev's route.

After `APP_JEV_BREAKER_FAILURES` failed Jev calls in a row (default 5), a circuit breaker skips Jev for `APP_JEV_BREAKER_COOLDOWN_SECONDS` (default 30), and the rule router routes every message with `fallback_reason: "jev_circuit_open"`. After the cool-off, one message tries Jev again: success closes the breaker, failure opens it for another cool-off. An invalid answer is not a failed call. `/v1/health` shows the breaker in `jev_breaker`. The breaker does not change `status`, which is about the backends only: while Jev is skipped, customers still get answers from the right models.

If the backend detects no intent, it returns intent `unknown` with a reply asking the customer to describe their banking problem (`reply_source: "no_match"`). The gateway always sends this standard no-match text for `unknown`, whatever the model wrote. If a real backend returns `unknown` with an empty reply and no policy facts, the reply still passes the format check; `gateway_empty_unknown_filled_total` counts these per model. In the first test-set run with real Qwen (#109), the small model did this on 304 of 3,080 messages. Vague and off-topic messages currently get the same reply. If a backend returns one of the 67 Banking77 intents that has no policy card, it should send an empty reply and no policy facts. The gateway then replies that the demo does not cover that topic (`reply_source: "unsupported_topic"`), keeps the intent and discards anything else the backend sent. Policy facts sent anyway are dropped, not counted as a format failure, because nothing the model wrote is shown; `gateway_uncarded_facts_dropped_total` counts them per model. In the first test-set run with real Qwen (#109), these leftover facts failed 36–39% of replies, most with the right intent. The mock backends only match the 10 carded intents, so they never take this path. If the selected backend is marked unavailable, the other is used only when available (`selected_backend_unavailable`). When both are unavailable, every message returns HTTP 503. When Jev fails and the backend falls back, `fallback_reason` lists both reasons.

If the selected backend's call raises an error, or returns a reply that does not match the backend reply schema, the request is tried once on the other usable backend (`selected_backend_error`). Both cases count as failed calls (`call_errors`), not format failures. When no backend can answer, the message returns HTTP 503. The log records the backend and error type, not the message or the provider's error text. Each chat request gets `APP_REQUEST_DEADLINE_SECONDS` in all, counted from before the Jev call. When the other backend is usable, the first attempt gets the time left minus `APP_ALTERNATE_RESERVE_SECONDS`, so the other backend still has time to answer. A first attempt that runs out of time counts as a failed call for its backend. While another backend could still answer, one call also gets at most `APP_ATTEMPT_TIMEOUT_SECONDS` (default 6; real medians are 0.37 s and 0.85 s), so a hung model costs a customer 6 s, not the whole first-attempt budget; running out of that is the model's failure, not a deadline cut. If the other backend is then cut short by the deadline, the message returns HTTP 503 with detail `deadline_exceeded`; that call counts in `deadline_exceeded_calls` in `/v1/health`, not as a failed call. When only one backend is usable, it gets all the time left. If it runs out, that counts as a failed call and the message returns the usual 503, not `deadline_exceeded`.

Confidence is a keyword heuristic, not a calibrated probability. Measured latency includes the simulated wait. A failed format check returns a safe apology (`reply_source: "format_fallback"`) with `format_check: "failed"` and reasons in `format_errors`. The malformed reply is not returned or stored. A passed format check does not establish semantic correctness.

## Monitor and controller

The gateway runs a small in-memory self-healing loop, the first piece of the planned monitor. [docs/MONITORING.md](docs/MONITORING.md) is the runbook: how the pieces below recover together, where to look, and what to do for each alert.

- **Monitor:** for each backend, the gateway records whether each reply passed the format check and whether each call raised an error, over the last `APP_MONITOR_WINDOW` calls (default 20).
- **Controller:** once a backend has at least `APP_MONITOR_MIN_SAMPLES` calls (default 5) and its failure rate (failed format checks plus failed calls) reaches `APP_MONITOR_FAILURE_THRESHOLD` (default 0.5), the controller disables it for `APP_CONTROLLER_COOLDOWN_SECONDS` (default 60). A hang does not wait for that sample count: `APP_MONITOR_TIMEOUT_STREAK` timeouts in a row (default 3) disable the model at once, so a hung model is out after about 3 × 6 s. Any reply or other error breaks the streak. The seconds from a model's first failure to its disable are in the `gateway_fault_detection_seconds` histogram, by model and reason. Traffic for that route moves to the other backend with `fallback_reason: "selected_backend_disabled"`. After the cooldown, the backend is re-enabled with an empty window.
- **Action limit:** the controller never disables the last usable backend. It logs `kept_last_backend` instead and keeps serving.
- **Visibility:** the request that triggers an action shows it in `trace.controller_action` and in that reply's details. `GET /v1/health` lists samples, format failures, call errors, failure rate and disabled status for each backend, the last 50 interventions with their reasons, and the controller rules. It also lists `recent_requests`, up to 20 retained requests that got a reply, newest first, with `completed_at`, route, actual model, fallback reason and format check, but no request id. `usage` gives attempted, completed and failed calls for each model since startup, including fallback attempts; token and cost fields are `null` in mock mode. The **Health** screen shows the same data and refreshes every 5 seconds.

The failure monitor watches format failures and failed calls only. It does not know whether an intent or reply is correct. The intervention log is kept in the store (see [Storage](#storage)), so with Postgres it survives a restart. With Postgres, each window sample is saved too, and at startup the gateway rebuilds the windows from the newest samples and resumes any cooldown still running. Samples from before a model's last re-enable are left out, because a re-enable clears its window. That includes a cooldown that ended while the gateway was stopped: samples from before its end are left out. A release deploy or rollback clears the windows too, so samples from before a model's last one are left out. An operator's deploy or rollback is dated by the store when it writes the change, not when the gateway planned it, so replies to the old version that finish during the write are left out after a restart, as they are while running. Each model's last re-enable and operator action are read however old they are, so a long run of newer interventions can't hide them. Each sample has an id, so a save retried after a cancel stores it once. Operator holds come back too, and an operator enable ends the cooldown for good. A resumed cooldown keeps its reason, so a model disabled for its intents is still a last resort. With semantic actions on, the semantic window also starts after the last re-enable, as it does while running. With the memory store, everything starts empty after a restart.

Do not run the overrides below on the deployment testers use. They use the default Compose project and port 8080, so they replace the running stack and reset its history. Use your own machine or a different host.

To see the loop work, start the stack with the chaos override. In `config/backends.chaos.json`, the small model has `fault_rate: 1`, so it adds an invented policy fact to every reply, and every reply fails the format check:

```bash
docker compose -f compose.yml -f compose.chaos.yml up -d --build --wait
```

Send five standard messages, such as "My card has not arrived". All five fail the format check, and the fifth disables `qwen3-1.7b`. The sixth is answered by `qwen3-4b`. Open the **Health** screen (`http://localhost:8080/#/health`) to see the model disabled and the intervention. Return to normal with `docker compose up -d --wait`.

To see an outage instead, use the outage override. In `config/backends.outage.json`, the small model has `error_rate: 1`, so every call to it raises an error:

```bash
docker compose -f compose.yml -f compose.outage.yml up -d --build --wait
```

Send five standard messages. Each one is still answered, by `qwen3-4b` with `fallback_reason: "selected_backend_error"`, and the fifth disables `qwen3-1.7b`. Health shows the failed calls and the intervention. Both overrides simulate faults with the mock backends; neither stops a real model.

### Measure detection and recovery

[`scripts/measure_recovery.py`](scripts/measure_recovery.py) times the loop. It runs the scenarios in groups A to G of [`docs/CHAOS_SCENARIOS.md`](docs/CHAOS_SCENARIOS.md). By default it runs B1–B3, the full fault on the small model (`outage`, `bad_format`, and `label_swap` when semantic actions are on). For each run, it:
1. starts from clean monitor windows: it waits out any cooldown, then disables and enables each model through the operator routes, which clears both models' windows, so each run is an independent sample whatever ran before;
2. sends 8 normal messages and counts any controller action, a false intervention;
3. sets the scenario's faults with `POST /v1/faults`;
4. sends a message every 0.5 s, or as soon as the last reply arrives if it took longer (three standard, then one complex; the other way round for a fault on the large model), until the controller disables the model, then 4 more;
5. clears the faults and keeps sending until every faulted model answers its own route again. The time until it serves again counts from the moment the fault was cleared.

The other scenarios change steps 3–5:
- **A1** sends healthy traffic for 10 minutes, and **A2** adds 60 healthy messages after the recovery. Any controller action in them is a false intervention.
- **C1–C5** set the fault on a share of calls (10–70%) and send a fixed 60 messages, since whether the model is disabled is random. Run them with `--runs 10` or more: the report gives the share of runs with a disable.
- **D1–D4** fault both models, or hold the large one with an operator disable (D4). The run checks the controller logged `kept_last_backend`.
- **E1–E4** are about timing: E1 sets the fault again after the recovery, E2 clears it a sixth of the cooldown after the disable, E3 turns it on and off every 10 s for 5 minutes, and E4 sends only complex messages for the first 2 minutes of the fault.

Pick scenarios with `--scenario B4` or a whole group with `--group C` (both can repeat). `outage`, `bad_format` and `label_swap` still name B1–B3. Each run also reads the interventions in `/v1/health` before and after, because a `kept_last_backend` decision and a disable during a 503 are not on any reply's trace.

A run fails if it doesn't show what its scenario expects: for most, that the model is disabled and then serves again. It also fails if the controller acted during the normal messages, or disabled a model with no fault. A run that stops on an error (a dropped connection, say) is reported as failed, and the other runs go on. `--out` is rewritten after each run, so a crash keeps the runs before it. The fault is cleared on Ctrl-C and on SIGTERM. The script exits 1 if any run failed or none ran.

It needs an operator token, and it changes the running models, so it refuses any host but localhost unless you pass `--allow-remote`. Never run it on the deployment testers use. Set `APP_OPERATOR_TOKEN` in `env/.env` first, then pass the same value to the script (it runs on Python 3.9 or later):

```bash
docker compose -f compose.yml -f compose.measure.yml up -d --build --wait
APP_OPERATOR_TOKEN='your-operator-token' python3 scripts/measure_recovery.py --runs 3 --out recovery.json
```

[`compose.measure.yml`](compose.measure.yml) turns semantic actions on with the mock baseline of 0, so the label-swap scenario can run. `--out` saves every reply's trace fields and the results as JSON.

Measured on November 26, 2026, with the mock models, the default settings (window 20, 5 samples minimum, 50% threshold, 60 s cooldown), semantic actions on with a baseline of 0, and 3 runs per fault. The gateway ran under uvicorn with the in-memory store in a cloud container, not under Compose. Each run started from clean windows, and the three runs of each fault gave the same counts, with times within 0.01 s:

| Fault | Time to disable | Standard requests until disabled | Bad replies to customers: until the disable / whole run | 503s | False interventions | Time from clearing the fault until the model serves again | Median latency: normal / fault until the disable / after the disable |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `outage` | 3.5 s | 6 | 0 / 0 | 0 | 0 | 58.6 s | 121 / 472 / 351 ms |
| `bad_format` | 3.1 s | 6 | 6 / 6 | 0 | 0 | 58.6 s | 121 / 121 / 351 ms |
| `label_swap` | 2.1 s | 4 | 4 / 4 | 0 | 0 | 58.1 s | 121 / 121 / 351 ms |

These replace the November 23 numbers, which depended on the order the scenarios ran in: each run then started with the windows the last one left.

How to read it:
- **The controller counts requests, not seconds.** The times above follow from one message every 0.5 s. With other traffic, the request counts are what carry over.
- **How fast it acts depends on the healthy calls already in the window.** Each run starts with 6 healthy calls to the small model (3 of every 4 normal messages), so it takes 6 failures to reach 50%. With a full window of 20 healthy calls it would take 10. For `label_swap`, 4 wrong intents out of 10 scored replies were above the 0 baseline plus the 0.15 margin; 10 is the semantic minimum.
- **During an outage, customers got no bad replies or 503s,** but each request waited for the failed call before the large model answered. That's the higher latency until the disable.
- **After the disable, the large model answers the small model's route.** The mock large model is slower (about 350 ms), so the latency after the disable shows the reroute, not a slower small model.
- **The time until the model serves again is the rest of the 60 s cooldown.** The gateway doesn't notice that a fault is fixed; it tries the model again when the cooldown ends. The cooldown starts at the disable, and the script sends 4 more messages before it clears the fault, so about 58 s of the 60 are left.
- **"No false interventions" covers 72 normal requests only.** That's too few to say anything about a false intervention rate.

These are mock models with simulated latency, so the numbers show how the loop behaves. They say nothing about real models.

Groups A–E were measured on November 27, 2026, on a local Compose stack (A, B, D and E once each, C ten times per scenario). Every run of A, B, D and E showed what its scenario expects. The full tables and what they show are in [`docs/CHAOS_SCENARIOS.md`](docs/CHAOS_SCENARIOS.md#measured-on-november-27-2026). In short:
- **Partial faults:** no disable at 10%, 5 of 10 runs at 30%, and every run at 50% and 70%. Every 30% trip came with a full 20-call window, so `APP_MONITOR_MIN_SAMPLES` doesn't cause them.
- **One model down, one malformed (D3):** on November 27 the controller disabled the malformed model and kept the dead one, so 10 of 13 requests got a 503. Since #149 it swaps them when the dead model trips: the malformed model comes back and the dead one is disabled. Re-run on November 28 on main (3 runs): 2 of 13 requests got a 503, then customers got apologies from the malformed model.
- **After an operator hold (D4):** on November 27, releasing the hold disabled the small model on the failures still in its window, though its fault was gone. Since #144 the controller clears that window when the other model is usable again. Re-run on November 28 on main (3 runs): the first call after the release was answered and nothing was disabled.

### Semantic monitor

A model can return a well-formed reply for the wrong intent, which the format check cannot see. The semantic monitor compares each model's intent with Jev's answer to the intent question, from the same request:

- **Samples:** a reply that passed the format check is an `agree` if the model's label matches Jev's, a `disagree` if it differs, and `no_signal` if Jev has no usable intent answer (timeout, error, invalid answer or circuit breaker open). Failed format checks and failed calls give no sample; the failure monitor counts them. `unknown` is a label like any other.
- **Window:** the last `APP_SEMANTIC_WINDOW` samples per model (default 50). A model serving the other route's messages (after a fallback) sees different traffic, so those samples are counted apart, as `rerouted_agreements`, `rerouted_disagreements` and `rerouted_no_signal`.
- **Status** for each model, checked in this order:
  - `low_coverage`: at least `APP_SEMANTIC_MIN_SAMPLES` (default 10) samples, but fewer than `APP_SEMANTIC_MIN_COVERAGE` (default 0.5) had a Jev answer. During a Jev outage, missing data does not look like a healthy model.
  - `collecting`: fewer scored samples than the minimum.
  - `no_baseline`: no healthy baseline is set (`APP_SEMANTIC_BASELINE_DISAGREEMENT_RATE`, unset by default), so rates are reported but never flagged.
  - `above_baseline`: the disagreement rate is above the baseline plus `APP_SEMANTIC_ALERT_MARGIN` (default 0.15).
  - `normal`: otherwise.
- **Visibility:** `GET /v1/health` has `semantic` (per model: counts, `disagreement_rate`, `coverage`, `status`) and `semantic_rules`. `/metrics` has `gateway_semantic_samples_total`, `gateway_semantic_disagreement_rate`, `gateway_semantic_coverage` and `gateway_semantic_above_baseline`. The rate and coverage gauges are absent while a model has no data, so an empty window never reads as 0%.
- **Like with like:** a reply is only compared when Jev and the model are both mocks or both real. Real Jev answers over 78 labels while the mock models know 10 intents, so a mix would disagree by design. Those replies are counted in `not_compared` in `/v1/health` and `gateway_semantic_not_compared_total`, and stay out of the windows.

- **Escalation:** the small model's reply carries a token confidence for its intent: the joint probability of the intent label's tokens, from the logprobs vLLM returns (`confidence.py`). The mock models give 0.9 for a keyword match and 0.3 for no match; that measures nothing. When the score is below `APP_ESCALATION_THRESHOLD` (default 0.5; measured on the real models, 0.99 and 0.999 are the candidates, see [Results on the real models](#results-on-the-real-models)) and `APP_ESCALATION_ENABLED=true` (default off), the large model answers the same message within the time left, and its reply is used if it passes the format check. Otherwise the customer keeps the small model's reply. Both replies go to the monitors. The trace has `escalation_score` and `escalated`, and `fallback_reason` includes `low_confidence_escalation`; Postgres copies both into columns. `/metrics` has `gateway_escalation_score` (a histogram, recorded with escalation on or off) and `gateway_escalations_total` by outcome: `escalated`, `shadow` (below the threshold with escalation off), `large_unusable`, `no_time`, `large_failed` and `large_format_failed`, plus `score_failed` (the probe signal is on but gave no score). **Escalation signal:** `APP_ESCALATION_SIGNAL` picks the score that decides: `off` (default), `token_confidence`, or `probe` (a scorer the gateway is given with `Gateway.install_probe_scorer`; nothing installs one yet, so `probe` is refused until the linear probe is wired in, `docs/PROBE.md`). Unset, it follows `APP_ESCALATION_ENABLED`. An operator changes it while the gateway runs, with no redeploy: `POST /v1/operator/escalation` with `{"signal": "probe", "threshold": 0.4, "reason": "..."}` (`threshold` belongs to the chosen signal; the probe has its own, `APP_ESCALATION_PROBE_THRESHOLD`), and `GET` shows what is in force. The change is lost on restart, and it changes `settings_version`. The trace's `escalation_signal` says which signal produced `escalation_score`. A probe that raises, times out or returns a score outside 0 to 1 counts as no score: the customer keeps the small reply.

- **Semantic actions:** off by default (`APP_SEMANTIC_ACTIONS_ENABLED=false`), so the monitor only reports. When they are on and a model's status is `above_baseline`, the controller disables it for `APP_CONTROLLER_COOLDOWN_SECONDS`. It does so only while the other model is serving and has answered recently without failing: its failure window has calls, and its failure rate is below `APP_MONITOR_FAILURE_THRESHOLD`. A model that fails every call stays usable until its own window fills, and an empty window after a re-enable says nothing, so neither counts. Otherwise the controller logs `kept_last_backend` once. The other model can still start failing after the disable. So a model disabled only for its intents stays a last resort: when no other model answers, the gateway calls it anyway, with `fallback_reason` ending in `semantic_last_resort`, because a reply with a possibly wrong intent beats a 503. A model disabled for failures is never a last resort. A last resort keeps being called even if some of its own calls fail, like the last enabled model: a model that answers some calls beats a certain 503. If a model's cooldown ends while another model's call is running, the gateway tries it in the same request. This holds with semantic actions off too: when the only usable model fails, a model whose failure cooldown ended during that call answers the request instead of a 503. `/v1/health` shows `disabled_for` (`failure` or `semantic`) and `answering` for each model. The intervention reason gives the disagreement rate and the baseline. Only replies on the model's own route can trigger an action; a rerouted reply never does. Low coverage and a missing baseline never cause an action. With actions on, any re-enable also starts the model's semantic window again; with actions off, the semantic report keeps its window across a cooldown.

The **Jev** screen (under Settings in the sidebar) shows the monitor as a table, one row per model, and Health sums it up in one line. While a model is above the baseline, a red banner on Health says so, and says whether the controller acted. Keep semantic actions off until the baseline comes from dev data: a wrong baseline would take a healthy model out of service. The defaults are placeholders: the baseline, margin and coverage minimum should be set from dev data before the final test. In mock mode, Jev and both models share one keyword classifier, so a healthy mock always agrees and its baseline is 0. A disagreement rate measured on mocks says nothing about real model quality. With Postgres, the windows are rebuilt after a restart, like the failure monitor's.

To see it work, use the label-swap override. In `config/backends.labelswap.json`, the small model has `label_swap_rate: 1`: it answers every matched message with the next intent's label and policy card. The override also sets the mock baseline of 0 and turns semantic actions on:

```bash
docker compose -f compose.yml -f compose.labelswap.yml up -d --build --wait
```

Send one complex message first, such as "My card was stolen", so the controller has seen `qwen3-4b` answer. Then send ten standard messages, such as "My card has not arrived". Each one gets a well-formed reply about a lost or stolen card, and every format check passes. The tenth puts `qwen3-1.7b` at a disagreement rate of 1.0, status `above_baseline`, and the controller disables it. The eleventh is answered correctly by `qwen3-4b`, with `fallback_reason: "selected_backend_disabled"`. The **Health** screen shows the banner, the disabled model and the intervention. To watch the monitor only report, add `APP_SEMANTIC_ACTIONS_ENABLED: "false"` to the override. Return to normal with `docker compose up -d --wait`.

### Releases and rollback

Each model serves a **release**: a named version of its config. Every model starts on `base`, its entry in `APP_BACKENDS_PATH`. The catalog in [`config/releases.json`](config/releases.json) (`APP_RELEASES_PATH`) lists the other versions per model, each a set of changes to `base`. With the mock backends a version can only change mock settings (latency and the three simulated faults), so a release is simulated; once the Qwen backends are real it should also carry a prompt version. The shipped catalog has one good demo release per model, `v2-faster`, and three bad ones, `v2-bad-format`, `v2-outage` and `v2-label-swap`.

- **Deploy:** an operator deploys a version with `POST /v1/operator/models/{name}/release` and `{"version": "v2-faster", "reason": "..."}`. The model's failure and semantic windows start empty, since calls to the old version say nothing about the new one. A version is the whole config, so a deploy also replaces any fault set with `/v1/faults`.
- **Watch:** for the next `APP_RELEASE_WATCH_SAMPLES` calls to the model on its own route (default 20, never fewer than `APP_MONITOR_MIN_SAMPLES`, nor than `APP_SEMANTIC_MIN_SAMPLES` while semantic actions are on), the release is `watching`. Rerouted calls can still roll a release back, but they don't count toward the watch, because the semantic check never sees them. A call that started before a deploy or rollback still answers its customer, but the monitors skip it: it ran on the old version. If the model's failure rate reaches the threshold in that time, the controller **rolls the release back** instead of disabling the model: the model serves its rollback target again at once, with empty windows, and the intervention log says `rolled_back`. With semantic actions on, a model above the semantic baseline is rolled back the same way. When semantic actions apply to the model, confirmation waits for enough comparable intent replies within the configured baseline. The release then becomes `stable`, and a later failure uses the usual disable rules.
- **Last usable model:** the controller never disables the last usable model, but it can roll one back. A bad release on the only model left ends after `APP_MONITOR_MIN_SAMPLES` failed calls, instead of lasting until an operator acts.
- **Rollback target:** the last version known to be good. A deploy sets it to the current version if that one is `stable` or `rolled_back`; a release still under watch is no target, so deploying over it keeps the target it had. So every release under watch has a target. A rollback, by the controller or by an operator with `POST /v1/operator/models/{name}/rollback`, leaves the model with no target. Deploying the target while a release is under watch is a rollback.
- **History and restarts:** every deploy, confirmation and rollback is saved as a release event (see [Storage](#storage)). An operator's change is saved before it applies; if the save fails, the route answers 503 and nothing changes. A save that times out is read back first: if the store has it, the change applies. If it can't be read back, the route answers 503 with "Could not confirm": the running gateway doesn't change, and it saves the release it kept as a newer change once the store answers. Until that save works, the kept release is only in memory, so if the gateway stops first, a restart may serve the change the operator was told wasn't made. Chats never wait for an operator's save. If the controller rolls back or confirms the model during the save, the change is planned again on the new state and saved again, so the operator's answer is what the store holds. The controller's rollbacks apply at once and are saved with its interventions. With Postgres, a restarted gateway serves the release each model had. Each release event carries a revision number per model, taken when the change is planned, and a restart serves the event with the highest revision, whatever order the writes reached the store in. The counter starts from the saved revisions, so if the gateway can't read them at startup, it serves `base` and answers release changes with 503 until a read works. The read is tried again on each release change, and when it works the model goes back to its saved release before the change is made. A different change already saved under the same revision, for example by another gateway on the same store, is refused with 503 and nothing changes; the next try gets a newer revision. A release that was still under watch is watched again from zero. A saved version that is no longer in the catalog is skipped with a warning, and that model starts on `base`.
- **Canary:** an operator can send a share of a model's requests to another of its versions with `POST /v1/operator/models/{name}/canary`, and promote it by deploying that version. Canary calls never reach the controller or the watch, and the gateway stops a canary that keeps failing. See [docs/CANARY.md](docs/CANARY.md).
- **Visibility:** `GET /v1/health` has `releases` (per model: `version`, `status`, `rollback_target`, `watched_samples` of `watch_samples`, and the versions it can be deployed to) and `release_history`, the last 20 events. The reasons are public, like the intervention reasons. `/metrics` has `gateway_model_release{model, version, status}`, and rollbacks count in `gateway_controller_interventions_total{action="rolled_back"}`. The **Health** screen has a Releases card.

To see a rollback, start the stack with an operator token in `env/.env`, deploy a bad release to the small model, and send five standard messages. All five fail the format check, and the fifth rolls `qwen3-1.7b` back to `base`. The sixth is answered by `qwen3-1.7b` again, and passes:

```bash
TOKEN='your-operator-token'
curl -fsS -X POST http://localhost:8080/v1/operator/models/qwen3-1.7b/release \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"version": "v2-bad-format", "reason": "rollback demo"}'
```

Compare with the chaos override above, where the same fault on `base` gets the model disabled for the cooldown. This is a mock: the release, the fault and the timing are all simulated, and nothing here has been measured on a real model.

### Operator routes

Operators can act on the models without restarting the stack. Every operator route needs the header `Authorization: Bearer <APP_OPERATOR_TOKEN>`. While `APP_OPERATOR_TOKEN` is unset, which is the default, the routes answer 403. A missing or wrong token gets 401. Caddy proxies `/v1`, so the token is the only guard: set a long random one (at least 16 characters; leading and trailing spaces are dropped) only in `env/.env`, and never share it with testers.

- `POST /v1/operator/models/{name}/disable` holds a model disabled until an operator enables it. There is no cooldown. Like the controller, it refuses to disable the last usable model (409). Traffic moves with `fallback_reason: "selected_backend_disabled"`.
- `POST /v1/operator/models/{name}/enable` lifts an operator hold, and also ends a controller cooldown early. The model starts with an empty window.
- With Postgres, a hold survives a restart: the gateway reads the last operator action for each model from the intervention log, however old. With the memory store, every held model serves again after a restart; disable it again.
- Both take an optional JSON body `{"reason": "..."}` (up to 200 characters), saved in the intervention log as `operator_disabled` or `operator_enabled`. The reason is public: `GET /v1/health` lists it without a token. Do not put customer data or anything private in it. Both return the monitor rows; `disabled_by_operator` shows a hold.
- `POST /v1/operator/models/{name}/release` deploys a version and `/rollback` puts the model back on its rollback target; see [Releases and rollback](#releases-and-rollback). Both take a public `reason` too.
- `POST /v1/faults` sets a simulated fault on a mock model while it runs, in place of restarting with a Compose override. The body is `{"model": "qwen3-1.7b", "fault": "outage", "rate": 1}`. `fault` is one of these:
  - `outage` (sets `error_rate`): calls raise.
  - `bad_format` (`fault_rate`): replies fail the format check.
  - `label_swap` (`label_swap_rate`): replies carry the wrong intent.
  - `hang` (`hang_rate`): the call never answers until the gateway cuts it off.
  - `slow` (`slow_rate` and `slow_seconds`): calls are held for `seconds` more, above 0 and up to 120, which `slow` requires. The first model gets the request deadline minus the reserve for the other model (`APP_REQUEST_DEADLINE_SECONDS` minus `APP_ALTERNATE_RESERVE_SECONDS`, 30 s by default), so a longer hold makes it a failed call and the other model answers.
  - `bad_prompt` (`bad_prompt_rate`): replies are a well-formed `unknown`, as a broken prompt would give. They pass the format check, so only the semantic monitor sees them, and nothing disables the model unless semantic actions are on.
  - `none`: clears them all.

  `rate` is 0–1 and defaults to 1. It returns the model's config. Faults reset when the gateway restarts.
- `POST /v1/faults/jev` does the same for the mock Jev router. The body is `{"fault": "outage", "rate": 1}`. `fault` is `outage` (sets `error_rate`: the call fails, the gateway uses the rule router with `fallback_reason: "jev_error"`, and 5 failures in a row open the circuit breaker), `slow` (sets `slow_rate` and `slow_seconds`: each call it hits is held for `seconds` more, above 0 and up to 120, which `slow` requires; past `APP_JEV_TIMEOUT_SECONDS`, 2 s by default, the gateway uses the rule router with `jev_timeout`) or `none` (clears both). It returns the Jev fault settings. With `APP_JEV_MODE=real` it answers 409: real Jev can't be faulted.

```bash
TOKEN='your-operator-token'
curl -fsS -X POST http://localhost:8080/v1/faults \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"model": "qwen3-1.7b", "fault": "outage"}'
curl -fsS -X POST http://localhost:8080/v1/operator/models/qwen3-1.7b/enable \
  -H "Authorization: Bearer $TOKEN"
```

## Run with Docker Compose

Requires Docker with Compose **2.24.0 or newer** for the optional env-file syntax. The clone commands use `main` and apply after this prototype PR is merged.

```bash
git clone https://github.com/sv642-hub/app-assignment-1.git
cd app-assignment-1
docker compose up -d --build --wait
```

Open [the chat](http://localhost:8080) and click an example or type your own message, then press Enter. The **Health** screen is in the sidebar. [API documentation](http://localhost:8080/docs) and the [health endpoint](http://localhost:8080/v1/health) use the same port.

The stack runs `proxy`, `gateway` and `postgres` for the app. `postgres` keeps request history and the controller's interventions (see [Storage](#storage)). `proxy` is Caddy (pinned to 2.11.7 and the tested multi-platform image digest) with the built React app baked in: [`frontend/Dockerfile`](frontend/Dockerfile) builds it with Node, then copies only the static files into the Caddy image. Caddy serves the app at `/` and proxies `/v1/*`, `/docs`, `/redoc` and `/openapi.json` to `gateway`. Only Caddy publishes a host port (`8080`); gateway port `8000` and Postgres port `5432` stay inside the Compose network. All services restart unless stopped. The gateway starts once Postgres is healthy, and the proxy once the gateway is healthy. A fourth service, `prometheus`, collects gateway metrics; see [Metrics and Prometheus](#metrics-and-prometheus).

```bash
docker compose ps
python3 scripts/smoke_compose.py http://localhost:8080
docker compose logs --tail=100
# Stop the prototype when finished:
docker compose down
```

In Compose, request history and interventions are kept in Postgres and survive a gateway restart. Run one gateway worker: the monitor's windows are still per process. [docs/KUBERNETES.md](docs/KUBERNETES.md) lists what would break with two copies, how to move that state out, and how Kubernetes could run the stack (not implemented). No model volume is needed for this prototype. JSON configuration persists in the repository and is mounted read-only.

## Storage

The gateway keeps three kinds of records behind a small `Store` interface ([`store.py`](src/app_assignment_1/store.py)):

- **Completed requests:** each `ChatResponse` (reply, intent, policy facts, trace), which `GET /v1/requests/{id}` and the Health screen's recent requests read. Postgres keeps every request, so they can be analysed later; set `APP_POSTGRES_REQUEST_LIMIT` to keep only the newest ones. The memory store keeps the most recent `APP_REQUEST_STORE_LIMIT` (default 1,000). Requests that end in a 503 are not stored. Each request's trace has `settings_version`, a short ID of the settings and config files that answered it, so statistics can be grouped by setup. A fault set through `/v1/faults` changes it, and clearing the fault changes it back. Secrets, the user and password in a URL, and how a config path is spelled are left out of it.
- **Controller interventions:** every `disabled`, `re-enabled`, `kept_last_backend` and `rolled_back` entry, and the operator's holds. `GET /v1/health` shows the last 50.
- **Release events:** every deploy, confirmation and rollback, in the `model_releases` table. The one with the highest revision per model is what a restarted gateway serves; writing the same event again is ignored, and a different event under a saved revision is refused. Postgres keeps them all; the memory store keeps the last 200.
- **Jev assessments:** two per request, one for the route question and one for the intent question, for the semantic monitor. They are saved in the same write as their request, so a request that ends in a 503 or is cancelled saves none. Postgres keeps them all, also after their request is deleted; the memory store keeps the last 2 × `APP_REQUEST_STORE_LIMIT`. The route record has `option_order`, the order Jev was shown the route options in, for the position-bias study (#86). The intent options follow `config/labels.json`, whose order is part of `option_set_version`.
- **Export for analysis:** `APP_DATABASE_URL=... uv run python scripts/export_analysis.py --out exports/<name>` writes `requests.jsonl` and `jev_assessments.jsonl`, which join on the request ID. Reply text and policy facts are left out. `exports/` is ignored by git.

The customer's message is not stored: `ChatResponse` has no message field. The monitor's windows and which backends are disabled live in process memory. With Postgres, the window samples are saved to `monitor_samples` (model, monitor, outcome, traffic and time, no message text), and the gateway rebuilds the windows and running cooldowns from them and the intervention log at startup. The backend response records for the monitor are not stored yet; they will get their own store methods and migration once their schema is agreed.

There are two stores, chosen with `APP_STORE`:

- `memory` (the default, and what the tests use): process memory, lost when the gateway restarts.
- `postgres`: a Postgres database at `APP_DATABASE_URL`. Compose uses this. If `APP_STORE=postgres` and the URL is missing, the gateway refuses to start with a clear error.

If a write to the store fails or takes longer than `APP_STORE_TIMEOUT_SECONDS` (default 2), the customer still gets the reply and the gateway logs a warning with the error type only; that reply then cannot be looked up by id. A request makes at most two writes (interventions, then the request), and the limit applies to each write, not to the whole wait. Intervention writes run one at a time. During a database outage, once an intervention batch fails it goes back into the queue, so every later request finds interventions to save and waits for the requests ahead of it: with k requests waiting at once, the last reply is delayed by about k times the limit. In a test with a 0.2 s limit and 6 requests at once, the replies came back after 0.2, 0.4, 0.6, 0.8, 1.0 and 1.2 s. A request that is cancelled during this wait still finishes its writes first. Interventions that fail to save are retried on the next request, health check or shutdown, in their original order. If Postgres is unreachable, `GET /v1/health` and `GET /v1/requests/{id}` return an error.

The database URL holds the password, so the gateway keeps it out of its logs and error messages: psycopg's own connection warnings are turned off, a malformed URL fails startup without being quoted, and settings errors do not print input values.

**Driver and schema.** The Postgres store uses [psycopg 3](https://www.psycopg.org/psycopg3/) with its connection pool and plain SQL. The schema lives in numbered SQL files in [`src/app_assignment_1/migrations/`](src/app_assignment_1/migrations/). At startup the gateway applies any file not yet listed in the `schema_migrations` table, each in one transaction, under a lock so two processes cannot apply the same file. To change the schema, add the next numbered file (for example `002_monitor_records.sql`); never edit a file that has already run.

**Password.** [`env/compose.defaults.env`](env/compose.defaults.env) holds a throwaway password so `docker compose up` and the CI smoke test work with no private files. **It is public and not for deployment.** The gateway logs a warning when it uses it, and refuses to start with it when `APP_ENVIRONMENT` is `staging` or `production`. The database port is not published, so only containers on the Compose network can reach it. Before deploying, set your own password in two private files that Git ignores. Do this before the first start: Postgres reads the password only when its volume is first created.

```bash
PW=$(openssl rand -hex 24)
if [ ! -e env/postgres.env ]; then
  printf 'POSTGRES_PASSWORD=%s\n' "$PW" > env/postgres.env
  # Edit the line instead if env/.env already sets APP_DATABASE_URL.
  printf 'APP_DATABASE_URL=postgresql://gateway:%s@postgres:5432/gateway\n' "$PW" >> env/.env
  chmod 600 env/postgres.env env/.env
fi
```

To change the password of an existing volume, run `ALTER USER gateway PASSWORD '...'` in `docker compose exec postgres psql -U gateway`, then update both files and run `docker compose up -d --force-recreate`. `docker compose down` keeps the `postgres-data` volume. `docker compose down -v` deletes it and all stored history.

To look at the data:

```bash
docker compose exec postgres psql -U gateway -c 'SELECT completed_at, route, model, intent, format_check FROM requests ORDER BY seq DESC LIMIT 5'
```

## Metrics and Prometheus

The gateway serves Prometheus metrics at `GET /metrics` on port 8000. This path is internal: it is not under `/v1`, it is not in the API docs, and Caddy does not proxy it, so `http://localhost:8080/metrics` returns the React app. The smoke test checks this.

The `prometheus` service (Prometheus 3.15.1, config in [`prometheus/prometheus.yml`](prometheus/prometheus.yml)) scrapes `gateway:8000/metrics` every 15 seconds over the Compose network. It publishes no port. Its data is kept in the `prometheus-data` volume until you run `docker compose down -v`.

| Metric | Labels | Meaning |
| --- | --- | --- |
| `gateway_chat_requests_total` | `route`, `model`, `reply_source`, `format_check` | Chat requests that got a reply |
| `gateway_chat_unavailable_total` | none | Chat requests that got a 503 |
| `gateway_chat_latency_seconds` | none | Histogram of time spent in the gateway per chat request, including 503s |
| `gateway_backend_calls_attempted_total`, `_completed_total`, `_failed_total` | `model` | Backend calls, the same numbers as `usage` in `/v1/health` |
| `gateway_jev_fallbacks_total` | `reason` (`jev_timeout`, `jev_error`, `jev_invalid_route`) | Requests routed by the rule router because Jev failed or its route answer was invalid |
| `gateway_empty_unknown_filled_total` | `model` | Replies with intent `unknown`, no text and no policy facts; the gateway sends the standard no-match text and the reply passes |
| `gateway_discarded_text_problems_total` | `model`, `problem` (`empty_reply`, `reply_too_long`, `unfilled_placeholder`) | Problems in the model's own reply text, which the gateway discards; these replies still pass if the intent and facts are valid. One reply can count under more than one problem |
| `gateway_uncarded_facts_dropped_total` | `model` | Replies for an intent with no policy card that listed policy facts anyway; the facts are dropped and the reply still passes |
| `gateway_model_disabled` | `model` | 1 while the controller has the model disabled |
| `gateway_monitor_failure_rate`, `gateway_monitor_window_samples` | `model` | Failure rate and number of calls in the monitor window (rate is 0 when the window is empty) |
| `gateway_controller_interventions_total` | `action`, `model` | Controller and operator actions: `disabled`, `re-enabled`, `kept_last_backend`, `rolled_back`, `operator_disabled`, `operator_enabled` |
| `gateway_model_release` | `model`, `version`, `status` | 1 for the version each model serves now, with `stable`, `watching` or `rolled_back`; versions come from the release catalog |
| `gateway_chat_answer_latency_seconds` | `route`, `model` | Histogram of time per answered request (no 503s); buckets include 2 s and 4 s for the latency targets |
| `gateway_backend_call_latency_seconds` | `model`, `outcome` (`ok`, `failed`) | Histogram of one Qwen call; a failed call that waited for a timeout shows its wait |
| `gateway_jev_call_latency_seconds` | `outcome` (`ok`, `timeout`, `error`) | Histogram of one Jev call; calls skipped by the open breaker are not counted |
| `gateway_chat_in_flight` | none | Chat requests being handled now; a hung call shows here before it shows in any histogram |
| `gateway_operator_auth_failures_total` | `reason` (`operator_disabled`, `missing_or_wrong_token`) | Operator route calls refused with 403 or 401 |
| `gateway_jev_answered_calls_total` | `mocked` | Jev calls that returned an answer; each call counts once, not once per question |
| `gateway_jev_tokens_total` | `direction`, `mocked` | Input and output tokens of answered Jev calls |
| `gateway_jev_estimated_cost_usd_total` | `mocked` | Input tokens times `APP_JEV_INPUT_PRICE_PER_MILLION_USD`; absent while the price is unset, so an unknown price never reads as $0 |

Labels only take values from fixed lists. Message text, replies and request IDs are never labels; a test checks this. All values are in memory and reset when the gateway restarts. A re-enable is counted when the gateway next checks the model (a request, `/v1/health` or a scrape), not at the exact end of the cooldown. With the mock backends, latency includes the simulated delay and says nothing about real model speed. Jev tokens and estimated cost are counted since the gateway started; mock Jev reports 0 tokens. `/v1/health` has the same totals in `jev_usage`, and the Jev screen shows them on the Jev card when Jev is real (with the mock it shows the calls answered). There are no Qwen token or cost metrics yet, and Prometheus does not scrape vLLM or a separate monitor because neither runs with the gateway yet.

### Grafana dashboard

The `grafana` service (Grafana 12.3.0) shows the metrics as plots, in a light theme. The app's **Metrics** screen (under Settings in the sidebar) embeds a summary of eight panels: gateway up, models disabled, traffic, answered share, p95 latency, traffic by model, model health and reply quality. Open the full dashboard from that screen, or at `http://localhost:8080/grafana/` directly. Caddy proxies `/grafana` to it; it publishes no port. Anyone who reaches the proxy is an anonymous **viewer**: there is no login form and no admin account to use, and the dashboard cannot be edited in the browser. Dashboards and data sources are loaded from the repo's [`grafana/`](grafana/) folder at startup.

- Data sources: Prometheus, and Postgres through a read-only role, `grafana_ro`, that the one-off `grafana-db-setup` service creates (SELECT on `requests`, `jev_assessments`, `interventions` and `model_releases`). Its password is `GRAFANA_DB_PASSWORD`; `env/compose.defaults.env` holds a public throwaway, so set your own in `env/grafana.env` (template `env/grafana.env.example`) for a deployment, before the first start.
- Both dashboards open on the last 15 minutes. The full one opens with the overview and one latency chart (p50 and p95 per model); the other rows start collapsed.
- Anonymous viewers can still send their own queries to the data sources through Grafana's API (open-source Grafana has no per-data-source permissions; the dashboard's own panels need that path). Nothing private is stored, so the limit is load: `grafana_ro` has a 5 s statement timeout and 5 connections, and the Explore screen is off. Prometheus has no such limit.
- Check the limits on a running stack. This sends a raw query as an anonymous viewer, so it should return rows (that path is open by design) and a slow one should be cut off after 5 s:

  ```bash
  curl -s -X POST http://localhost:8080/grafana/api/ds/query -H 'Content-Type: application/json' \
    -d '{"queries":[{"refId":"A","datasource":{"uid":"postgres"},"rawSql":"SELECT pg_sleep(10)","format":"table"}]}'
  # expect an error mentioning "statement timeout"; the datasource uid is in grafana/provisioning/datasources/
  ```

  Not run yet on a live stack. If you would rather put `/grafana` behind the operator token, say so.
- Deploying on a host that starts with `--pull never` (the boot units): run `docker compose -p app-assignment-1 pull grafana` once first, or the next boot fails for lack of the Grafana image.
- Rows: overview; latency; latency detail, with percentiles (p50, p90, p95, p99) per model, route and for Qwen calls alone; traffic, errors and saturation (in-flight requests, escalation rate and large-model share); SLOs and error budget; reply quality (format checks, Qwen vs Jev intent agreement); self-healing and releases; Jev latency, tokens, cost, cost per request, skipped share and route choices, with the primacy-bias split by option order; security (operator auth failures).
- Interventions from Postgres are drawn as annotations on every graph.
- Prometheus keeps 30 days of data, so the SLO panels have a month to read. They use the dashboard's selected time range, not a fixed 30 days.
- The latency targets (small under 2 s, large under 4 s at p95) are proposals chosen from the real-Qwen medians; p95 has not been measured. The availability target is 99% answered.
- *Controller interventions* and *Operator actions* count the events saved in Postgres, one bar per minute.
- The gateway makes one Jev call per request, before the model answers. The agreement panels compare the model's intent label with Jev's intent answer; Jev does not score the model's reply. The standard-first vs complex-first panel shows one bar until requests are sent with both option orders (the order-swap run, PRs #89 and #90).
- Edit panels in `scripts/build_grafana_dashboard.py` and run it; the JSON is generated and a test fails if it is stale. The builder reads its targets, models and PromQL for the catalog's metrics from the catalog (below), so change a target or formula in `config/metrics.yaml` and regenerate.
- Targets and metric definitions are in the metrics catalog, [`config/metrics.yaml`](config/metrics.yaml), with a generated page, [docs/METRICS.md](docs/METRICS.md). A test fails if the dashboard, the alert rules or these docs disagree with it. It defines the "answer latency" p95 (answered requests, per model, the 2 s and 4 s targets) and the "request latency" p95 (503s included, the alert's 10 s) as two different metrics.

### Alerts

[`prometheus/alerts.yml`](prometheus/alerts.yml) has 8 alert rules, and [docs/MONITORING.md](docs/MONITORING.md) says what to do for each one. Prometheus evaluates the rules every 15 seconds. There is no Alertmanager yet, so nothing is sent anywhere: firing alerts show in Prometheus's `/alerts` page and `/api/v1/alerts`. The thresholds are starting points for the mock prototype, not measured values.

| Alert | Severity | Fires when |
| --- | --- | --- |
| `GatewayDown` | critical | Prometheus can't scrape the gateway for 1 minute |
| `ModelDisabledByController` | warning | The controller has a model disabled |
| `ModelFailureRateRising` | warning | A model fails 25% or more of the calls in its window, with at least 5 calls, for 2 minutes. The controller acts at 50% by default |
| `PossibleWrongIntents` | warning | A model is above the semantic baseline for 5 minutes |
| `ChatRequestsFailing` | warning | Any chat request got a 503 in the last 5 minutes |
| `ChatMostlyFailing` | critical | More than 20% of chat requests get a 503 for 5 minutes |
| `JevMostlySkipped` | warning | The rule router routes more than half of messages for 5 minutes, because Jev fails or its breaker is open |
| `ChatLatencyHigh` | warning | The request latency p95 (503s included) is above 10 s for 10 minutes |

**Hard failures and slow drift.** `ModelFailureRateRising` and `PossibleWrongIntents` are for problems the controller does not act on: a model failing some calls but below the 50% threshold, or wrong intents while semantic actions are off or the other model can't take over. For a hard failure, the controller disables the model within a few requests, and `ModelDisabledByController` fires. The re-enable then clears the window, which restarts the `for:` timer of the two slower alerts, so they may never fire during a hard failure. `PossibleWrongIntents` also needs `APP_SEMANTIC_BASELINE_DISAGREEMENT_RATE`: without a baseline, its gauge stays 0 at any disagreement rate.

`ChatMostlyFailing` and `JevMostlySkipped` divide by the number of replies, and `gateway_chat_requests_total` has no series until the first reply. Each rule adds `or vector(0)` to that term, so a full outage right after a restart still fires.

`prometheus/alerts_test.yml` tests each alert with promtool, including cases that must not fire. CI runs it, and checks that Compose's Prometheus loaded the rules. `tests/test_alert_rules.py` checks that every metric the rules use is one the gateway serves. To run the promtool tests locally:

```bash
docker run --rm -v "$PWD/prometheus:/etc/prometheus:ro" -w /etc/prometheus --entrypoint promtool prom/prometheus:v3.15.1@sha256:fa3302279710be2f21a8301ec17a8b4f2301fd829bd113839b3b6b02b6f191a2 test rules alerts_test.yml
```

To see firing alerts in the running stack:

```bash
docker compose exec prometheus wget -qO- http://127.0.0.1:9090/api/v1/alerts
```

To look at metrics without publishing a port:

```bash
# Raw gateway metrics
docker compose exec gateway python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/metrics').read().decode())"

# Is Prometheus scraping the gateway? Look for "health":"up".
docker compose exec prometheus wget -qO- http://127.0.0.1:9090/api/v1/targets

# Query Prometheus, e.g. chat requests per model
docker compose exec prometheus wget -qO- 'http://127.0.0.1:9090/api/v1/query?query=sum%20by%20(model)%20(gateway_chat_requests_total)'
```

Prometheus has no published port, including on your own machine. Use the `docker compose exec` commands above to read metrics and run queries.

## Configuration and env files

Defaults work without an env file. To create optional overrides **without replacing an existing file**:

```bash
if [ ! -e env/.env ]; then
  cp env/.env.example env/.env
fi
```

Review an existing file before using it. Old Assignment 2 keys such as `APP_LLM_MODEL_NAME`, `APP_LLM_MAX_NEW_TOKENS`, `APP_API_KEY`, `APP_DEBUG`, `APP_HOST`, `APP_PORT` and `APP_LOG_LEVEL` no longer belong to this prototype. Remove obsolete keys manually; do not overwrite your existing file. Unknown dotenv keys fail validation.

Pydantic Settings reads `.env` then `env/.env` in native local runs. Process environment variables take precedence. Compose injects `env/.env` at runtime; no real env file is copied into the image. The frontend needs no settings: it calls the API on its own origin.

| Setting | Default | Purpose |
| --- | --- | --- |
| `APP_ENVIRONMENT` | `local` | `local`, `staging` or `production` |
| `APP_INTENTS_PATH` | `config/intents.json` | Intent keywords and mock complexity |
| `APP_LABELS_PATH` | `config/labels.json` | The 77 Banking77 intents plus `unknown` that Jev and Qwen classify into; every intent with a policy card must be one of them |
| `APP_POLICY_CARDS_PATH` | `config/policy_cards.json` | Fictional facts and `{facts}` reply templates |
| `APP_BACKENDS_PATH` | `config/backends.json` | Backend names, routes, delay and availability; each model's `base` release |
| `APP_RELEASES_PATH` | `config/releases.json` | Versions an operator can deploy to each model; a missing file means `base` only |
| `APP_REQUEST_STORE_LIMIT` | `1000` | Number of successful requests the memory store keeps |
| `APP_POSTGRES_REQUEST_LIMIT` | unset | Unset keeps every request in Postgres, for analysis; a number keeps only the newest ones |
| `APP_JEV_TIMEOUT_SECONDS` | `2` | Wait for the Jev routing call before using the rule router |
| `APP_RULE_ROUTER_COMPLEX_MIN_WORDS` | `20` | Rule router sends messages this long or longer to `complex` |
| `APP_MONITOR_WINDOW` | `20` | Recent calls per backend that the monitor keeps |
| `APP_MONITOR_MIN_SAMPLES` | `5` | Calls needed before the controller may act; at most the window |
| `APP_MONITOR_FAILURE_THRESHOLD` | `0.5` | Failure rate (failed format checks plus failed calls) that disables a backend |
| `APP_CONTROLLER_COOLDOWN_SECONDS` | `60` | How long a disabled backend stays out |
| `APP_RELEASE_WATCH_SAMPLES` | `20` | Minimum own-route calls before a release can be confirmed. Never fewer than `APP_MONITOR_MIN_SAMPLES` or the semantic minimum when semantic actions are on |
| `APP_STORE` | `memory` | `memory` (lost on restart) or `postgres`; Compose sets `postgres` |
| `APP_DATABASE_URL` | none | Postgres URL, required when `APP_STORE=postgres`; a secret, hidden in logs and settings output |
| `APP_STORE_TIMEOUT_SECONDS` | `2` | Longest wait for one store write before the reply goes out without it |
| `APP_JEV_MODE` | `mock` | `mock` or `real`. Real sends each chat message to TypeSafe for the route and intent answers; it needs `APP_JEV_API_KEY` and an `https` `APP_JEV_BASE_URL` |
| `APP_PROVIDER_MODE` | `mock` | `mock` or `real` for the Qwen backends. Real calls the two vLLM servers and needs `APP_VLLM_SMALL_BASE_URL`, `APP_VLLM_LARGE_BASE_URL` and `APP_VLLM_API_KEY` |
| `APP_JEV_BASE_URL` | `https://api.typesafe.ai` | TypeSafe API, used when `APP_JEV_MODE=real` |
| `APP_JEV_API_KEY` | unset | Server-side TypeSafe key; set only in the real env file |
| `APP_JEV_MODEL` | `jev-1.14.0` | Pinned Jev version, not an alias such as `jev-latest` |
| `APP_JEV_INPUT_PRICE_PER_MILLION_USD` | unset | Jev input token price for cost estimates; Jev does not charge for output tokens. Cost stays null while unset |
| `APP_JEV_BREAKER_FAILURES` | `5` | Consecutive Jev failures before the circuit breaker skips Jev |
| `APP_JEV_BREAKER_COOLDOWN_SECONDS` | `30` | How long the breaker skips Jev |
| `APP_OPERATOR_TOKEN` | unset | Bearer token for the operator routes, at least 16 characters; unset turns them off (403). Set it only in `env/.env` |
| `APP_VLLM_SMALL_BASE_URL` | unset | Qwen3-1.7B server on the GPU host's private IP, for example `http://10.0.12.34:8001`; read when `APP_PROVIDER_MODE=real` |
| `APP_VLLM_LARGE_BASE_URL` | unset | Qwen3-4B server on the GPU host's private IP, for example `http://10.0.12.34:8002`; read when `APP_PROVIDER_MODE=real` |
| `APP_VLLM_API_KEY` | unset | The key both vLLM servers require (`VLLM_API_KEY` in `env/gpu.env`), sent as a bearer token when `APP_PROVIDER_MODE=real`. Never write it to an env file: on the CPU instance it stays in `~/.vllm_api_key`, and `compose.real.yml` passes it in from the shell (see [Real Qwen in Compose](#real-qwen-in-compose)). Spaces and line endings around it are dropped; inside, it must be printable ASCII with no spaces |
| `APP_REQUEST_DEADLINE_SECONDS` | `45` | Total time for one chat request, including the Jev call. A first attempt that runs out of time counts as a failed call; an alternate cut short gives a 503 with `deadline_exceeded` |
| `APP_ALTERNATE_RESERVE_SECONDS` | `15` | Part of the deadline held back from the first attempt for the other backend, only when the other backend is usable; with the Jev timeout, must stay below the deadline |

Paths are relative to the working directory: run native commands from the repo root. In Docker the working directory is `/app`; use paths under the mounted `config/` directory. The gateway validates JSON and matching intent/policy-card coverage at startup. Both mock backends must be configured. Set `available` to `false` in `config/backends.json` to try fallback.

Settings are cached and JSON files are loaded once at startup. After editing JSON files run `docker compose restart gateway`. After changing env values run `docker compose up -d --force-recreate`. Tests may call `get_settings.cache_clear()` to reread settings. Changing a model label does not run a real model.

Use public or fictional demo messages. The mock does not send messages to Jev or another model provider. It has no user authentication. It stores responses (not messages) in process memory or, in Compose, in Postgres.

## Run natively with uv

Use Python 3.13 as in CI. Install [uv](https://docs.astral.sh/uv/) first.

```bash
uv sync --frozen
uv run uvicorn app_assignment_1.api:app --host 127.0.0.1 --port 8000
```

Native runs use the memory store unless you set `APP_STORE=postgres` and an `APP_DATABASE_URL` your machine can reach. The Compose database is not reachable from the host, by design.

In another terminal, start the React app with Node 22:

```bash
cd frontend
npm ci
npm run dev
```

Open the address Vite prints (usually `http://localhost:5173`). The dev server reloads on every save and proxies `/v1`, `/docs`, `/redoc` and `/openapi.json` to the gateway on port 8000, so the app uses the same paths as behind Caddy. Set `GATEWAY_URL` to point it at another gateway.

## API examples

```bash
curl -fsS http://localhost:8080/v1/health

curl -fsS http://localhost:8080/v1/chat \
  -H 'Content-Type: application/json' \
  -d '{"message":"My card has not arrived"}'

curl -fsS http://localhost:8080/v1/chat \
  -H 'Content-Type: application/json' \
  -d '{"message":"I lost my card"}'

curl -fsS http://localhost:8080/v1/chat \
  -H 'Content-Type: application/json' \
  -d '{"message":"Tell me about the weather"}'
```

A standard response has this shape (ID and measured latency vary):

```json
{
  "id": "d966fd25-4630-4289-8ce4-7a8c4a2afc6a",
  "intent": "card_arrival",
  "reply": "For this fictional DemoBank scenario: DemoBank standard cards arrive within 5 business days. Track delivery in the Cards section of the fictional app.",
  "policy_facts": [
    "DemoBank standard cards arrive within 5 business days.",
    "Track delivery in the Cards section of the fictional app."
  ],
  "trace": {
    "router": "mock_jev",
    "jev_choice": "standard",
    "route": "standard",
    "model": "qwen3-1.7b",
    "reply_source": "policy_template",
    "confidence": 0.87,
    "latency_ms": 121.4,
    "simulated_latency_ms": 120,
    "format_check": "passed",
    "format_errors": [],
    "fallback_reason": null,
    "controller_action": null,
    "mocked": true
  }
}
```

Retrieve a response using its returned ID:

```bash
REQUEST_ID='paste-the-returned-id-here'
curl -fsS "http://localhost:8080/v1/requests/$REQUEST_ID"
```

| Endpoint | Behavior |
| --- | --- |
| `POST /v1/chat` | 200 validated reply; 422 invalid input; 503 no backend available or able to answer, or `deadline_exceeded` |
| `GET /v1/requests/{id}` | 200 stored response; 404 missing, evicted, or lost in a restart with the memory store; 422 invalid UUID |
| `GET /v1/health` | Typed Pydantic response documented in OpenAPI; 200 with backend config, monitor statistics, recent interventions, recent requests (`recent_requests`) and per-model call totals (`usage`); `degraded` when any backend is unavailable or disabled by the controller or an operator |
| `POST /v1/operator/models/{name}/disable`, `/enable` | Operator token required. 200 monitor rows; 401 missing or wrong token; 409 last usable model (disable); 422 unknown model; 403 `APP_OPERATOR_TOKEN` unset |
| `GET`, `POST /v1/operator/escalation` | Operator token required. 200 the escalation setting; 409 `probe` with no probe scorer installed; 422 bad signal or threshold; 401 and 403 as above |
| `POST /v1/operator/models/{name}/release` | Operator token required. 200 the model's release; 404 no such version; 409 already serving it; 503 not saved, or saved releases not read yet; nothing changed; 401, 403 and 422 as above |
| `POST /v1/operator/models/{name}/rollback` | Operator token required. 200 the model's release; 409 nothing to roll back to; 503 not saved, or saved releases not read yet; nothing changed |
| `POST /v1/faults` | Operator token required. 200 the model's config; 401, 403 and 422 as above |
| `POST /v1/faults/jev` | Operator token required. 200 the Jev fault settings; 409 when Jev is real; 401, 403 and 422 as above |
| `GET /docs`, `/redoc`, `/openapi.json` | Interactive documentation and API schema |

Messages must contain 1–2,000 characters and cannot be whitespace-only. Extra request fields are rejected.

## Deploy on Jetstream2

Unshelve the instance and confirm its current public IP first. Replace `YOUR_INSTANCE_IP` below with its current public IP. SSH username is `exouser`. The following assumes Docker with Compose 2.24+ is already installed and your account can run Docker.

From your laptop:

```bash
ssh exouser@YOUR_INSTANCE_IP
```

Before building, inspect disk usage and stop the old Assignment 2 stack from its checkout. This stops that earlier service; do this only when it is no longer needed for grading.

```bash
docker compose ls
docker system df
# Change to the actual old checkout shown by docker compose ls.
cd /path/to/old/assignment-checkout
docker compose images
docker compose down
```

Stopping containers does not reclaim their images or model cache. If space is still short, inspect resources before optionally deleting the old ones:

```bash
docker image ls
docker volume ls
# Substitute verified old resource names/IDs; do not use these placeholders literally.
docker image inspect OLD_IMAGE_ID
docker volume inspect OLD_MODEL_VOLUME
# Optional: only after confirming these belong to the retired assignment stack.
docker image rm OLD_IMAGE_ID
# Permanently deletes that model cache. Skip if you need to preserve it.
docker volume rm OLD_MODEL_VOLUME
docker system df
df -h /
```

Do not use a global prune command or delete resources belonging to other projects. Return to your home directory and use a separate checkout for this prototype:

```bash
cd ~
```

On the instance:

```bash
df -h /
git clone --branch main --single-branch \
  https://github.com/sv642-hub/app-assignment-1.git
cd app-assignment-1
docker compose version
```

Before starting Compose, set your own database password as described in [Storage](#storage) and set `APP_ENVIRONMENT=production` in `env/.env`. The production template sets this for you. The gateway then refuses the public database password and demo operator token. Keep `compose.demo.yml` on the local demo stack.

```bash
docker compose -p app-assignment-1 up -d --build --wait
docker compose -p app-assignment-1 ps
curl -fsS http://127.0.0.1:8080/v1/health
python3 scripts/smoke_compose.py http://127.0.0.1:8080
```

The smoke test reads the modes from `/v1/health`. With real Jev, it sends three chats, so three paid TypeSafe calls. It checks that each reply came from Jev, not the rule router, and from the model on the route Jev chose; it does not check which route that was. With real Qwen, it prints each intent and format check instead of checking them, since a real model can be wrong.

These deployment commands target `main` after this PR is merged. For updates:

```bash
cd ~/app-assignment-1
git pull --ff-only
docker compose -p app-assignment-1 up -d --build --wait
```

If the host has been deployed with `deploy/deploy.sh`, or `env/deploy.env` sets `SITE_ADDRESS` or `COMPOSE_EXTRA_FILES`, update with `docker compose -p app-assignment-1 build && deploy/start.sh start` instead: the plain `up` leaves out `compose.https.yml`, `compose.real.yml` and the release images, so it would bring back the mocks and port 8080 until the next boot.

Allow inbound TCP **8080** in the instance's security group and host firewall. Keep the existing SSH access rule. Do not publish the gateway or database ports. If 8080 is already occupied, identify that service before stopping anything.

To have the stack come back by itself after the instance is shelved and unshelved, install the [start-at-boot unit](#start-at-boot).

Back on your laptop, verify external access:

```bash
curl -fsS http://YOUR_INSTANCE_IP:8080/v1/health
curl -fsS http://YOUR_INSTANCE_IP:8080/v1/chat \
  -H 'Content-Type: application/json' \
  -d '{"message":"My card has not arrived"}'
```

Open `http://YOUR_INSTANCE_IP:8080` and send a chat message. Leave Compose running for grading. Local verification does not confirm instance deployment or external reachability.

## GPU host (vLLM)

The two Qwen models run on a separate Jetstream2 GPU instance, using [`compose.gpu.yml`](compose.gpu.yml). The gateway calls them when `APP_PROVIDER_MODE=real` (see [Real Qwen in Compose](#real-qwen-in-compose)); Compose and CI use the mock backends by default. [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) says which mode each instance runs now. This section sets up the servers.

| Server | Model and pinned revision | Served name | Address |
| --- | --- | --- | --- |
| `vllm-small` | `Qwen/Qwen3-1.7B` @ `70d244cc86ccca08cf5af4e1e306ecf908b1ad5e` | `qwen3-1.7b` | `http://GPU_PRIVATE_IP:8001` |
| `vllm-large` | `Qwen/Qwen3-4B` @ `1cfa9a7208912126459214e8b04321603b3df60c` | `qwen3-4b` | `http://GPU_PRIVATE_IP:8002` |

Both run vLLM `v0.33.0` (image pinned by digest) with `--max-model-len 4096` on one GPU. The served names match `config/backends.json`.

**Network.** vLLM is reachable only from the CPU instance, over the Jetstream2 private network. Each server binds to the GPU host's private IP (`VLLM_BIND_IP`), and Compose will not start without it. Do not bind to `0.0.0.0` or the public IP. Do not open 8001–8002 to the internet.

**API key.** Every `/v1` request must also send `Authorization: Bearer <key>`, with the key from `VLLM_API_KEY` in `env/gpu.env`. Compose will not start without it. The network rules stay the main protection; the key covers a security group that gets loosened by mistake. `/health` and `/metrics` need no key. The gateway sends the same value, from `APP_VLLM_API_KEY`, when `APP_PROVIDER_MODE=real`. The gateway calls vLLM over plain HTTP on the private network, so the key is not encrypted in transit.

**Allocate the instance** (once):

1. Create a GPU instance in the same project and private network as the CPU instance. Pick a GPU with at least 20 GB of memory: the two models' bf16 weights are about 12 GB together, and the rest goes to KV cache. The settings in `compose.gpu.yml` are sized for the GRID A100X-20C vGPU, where about 2.16 GiB of the 20 GiB is reserved and not shown by `nvidia-smi`. The vLLM image alone takes about 37 GB of the root disk, so attach a separate Jetstream2 volume (50 GB is plenty) for the model weights, for example at `/media/volume/gpu-models`.
2. Add a security group that keeps SSH and allows TCP 8001–8002 **only from the CPU instance's private IP**.
3. Install Docker with Compose 2.24+ and the NVIDIA Container Toolkit. Check with `docker run --rm --gpus all ubuntu nvidia-smi`.

**Start the servers** on the GPU instance:

```bash
git clone --branch main --single-branch \
  https://github.com/sv642-hub/app-assignment-1.git ~/app-assignment-1
cd ~/app-assignment-1
cp env/gpu.env.example env/gpu.env   # set VLLM_BIND_IP (ip -4 addr) and MODEL_CACHE_DIR (the attached volume)
sed -i "s/^VLLM_API_KEY=$/VLLM_API_KEY=$(openssl rand -hex 32)/" env/gpu.env
docker compose -f compose.gpu.yml --env-file env/gpu.env -p smart-gateway-gpu up -d --wait
docker compose -f compose.gpu.yml --env-file env/gpu.env -p smart-gateway-gpu ps
nvidia-smi
```

The first start downloads both models (about 12 GB) into `MODEL_CACHE_DIR`, which can take several minutes. `vllm-large` starts only after `vllm-small` is healthy. If `vllm-small` runs out of GPU memory, add `--enforce-eager` to it, or adjust `--gpu-memory-utilization` (0.33 and 0.54; together they must fit in the memory CUDA reports free, not the full 20 GiB), in `compose.gpu.yml` through a pull request.

After the first download, set `HF_HUB_OFFLINE=1` in `env/gpu.env` so later starts never contact Hugging Face.

The memory margin is tiny: `vllm-large` starts with about 0.02 GiB to spare. If one container restarts while the other is running, its memory check can fail. Restart both together with `down` and then `up -d --wait`, not one at a time. Docker's own restart at boot starts both at once, so after an unshelve they may not come back; install the [start-at-boot unit](#start-at-boot) so they start in order.

**Share the key with the CPU instance.** The key lives in two places only: `env/gpu.env` on the GPU host, and `~/.vllm_api_key` on the CPU instance (readable only by `exouser`). Copy it from your laptop; it goes straight from one host to the other and never shows on screen:

```bash
ssh exouser@GPU_PUBLIC_IP 'sed -n "s/^VLLM_API_KEY=//p" ~/app-assignment-1/env/gpu.env' \
  | ssh exouser@CPU_PUBLIC_IP 'umask 077; cat > ~/.vllm_api_key'
ssh exouser@CPU_PUBLIC_IP 'wc -c < ~/.vllm_api_key'   # 65: 64 characters and a newline
```

Change `~/app-assignment-1` if you cloned somewhere else. Do not send the key through GitHub, team chat or email. To change it, set a new `VLLM_API_KEY` in `env/gpu.env`, restart both servers (`down`, then `up -d --wait`) and copy it again.

**Check from the CPU instance**, in a checkout with `uv sync --frozen`:

```bash
export VLLM_API_KEY=$(cat ~/.vllm_api_key)
curl -fsS -H "Authorization: Bearer $VLLM_API_KEY" http://GPU_PRIVATE_IP:8001/v1/models
uv run python scripts/smoke_vllm.py --route standard --base-url http://GPU_PRIVATE_IP:8001 --model qwen3-1.7b
uv run python scripts/smoke_vllm.py --route complex  --base-url http://GPU_PRIVATE_IP:8002 --model qwen3-4b
```

#### Real Qwen in Compose

To have the gateway call the two servers, put `APP_VLLM_SMALL_BASE_URL=http://GPU_PRIVATE_IP:8001` and `APP_VLLM_LARGE_BASE_URL=http://GPU_PRIVATE_IP:8002` in `env/.env` on the CPU instance; they are not secret. The key is not written there: `compose.real.yml` sets `APP_PROVIDER_MODE=real` and passes the key in from the shell, and Compose refuses to start without it:

```bash
APP_VLLM_API_KEY="$(cat ~/.vllm_api_key)" \
  docker compose -p PROJECT -f compose.yml -f compose.real.yml up -d --wait
```

Use the project name the stack already runs as (`docker compose ls`). Without `compose.real.yml`, the gateway goes back to the mock backends. That one-off command lasts only until the next boot or deploy. To keep real Qwen, put `COMPOSE_EXTRA_FILES=compose.real.yml` in `env/deploy.env` and run `deploy/start.sh start`; the boot unit, `deploy/deploy.sh` and a rollback then all keep it. The key is read from `~/.vllm_api_key` (`VLLM_KEY_FILE`) unless `APP_VLLM_API_KEY` is set.

**Check that the servers are not public**, from your laptop. This must fail:

```bash
curl --max-time 5 http://GPU_PUBLIC_IP:8001/health
```

**Stop the servers**, or shelve the instance to save allocation when nobody is using it:

```bash
docker compose -f compose.gpu.yml --env-file env/gpu.env -p smart-gateway-gpu down
```

`down` leaves `MODEL_CACHE_DIR` alone, so the next start skips the download. With the start-at-boot unit installed, use `sudo systemctl stop smart-gateway-gpu` instead; it runs the same `down`.

## Start at boot

Both instances get shelved to save allocation. A systemd unit on each starts its Compose stack when the instance boots, including after an unshelve, so nobody has to SSH in first. The units are in [`deploy/autostart/`](deploy/autostart/).

| Instance | Unit | What it starts |
| --- | --- | --- |
| CPU | `smart-gateway-cpu.service` | `deploy/start.sh start`: the same Compose files `deploy/deploy.sh` uses (HTTPS, the release images of the last deploy, `COMPOSE_EXTRA_FILES`), no build, no pull |
| GPU | `smart-gateway-gpu.service` | `compose.gpu.yml` as project `smart-gateway-gpu`, `vllm-small` first, then `vllm-large` |

Each unit runs `down` and then `up -d --wait` (the CPU unit through `deploy/start.sh`), so Compose starts the services in order and waits until they are healthy. That matters most on the GPU host. Docker restarts containers at boot by itself, but all at once and ignoring `depends_on`, so both vLLM servers would claim GPU memory together. Before starting, the GPU unit runs [`gpu-preflight.sh`](deploy/autostart/gpu-preflight.sh), which checks three things:
- `VLLM_BIND_IP` is still this host's address
- `MODEL_CACHE_DIR` is mounted and holds both pinned models in full: every file of the revisions in `compose.gpu.yml`, with no unfinished download
- `nvidia-smi` sees the GPU

It gives the IP, the volume and the GPU up to 5 minutes to appear after boot. If they don't, or a stack doesn't get healthy (5 minutes on the CPU instance, 20 on the GPU host), the unit tries again 30 seconds later, 3 tries in all, and then stops. A stopped unit needs `sudo systemctl reset-failed` before it can be started by hand. The units never build or pull images: they start the ones from the last deploy, and fail if one is missing. Each unit also runs `down` at shutdown.

**Install**, once per instance, from its checkout. Starting the unit restarts that stack once: a few seconds on the CPU instance, a few minutes on the GPU host while the models load.

On the CPU instance, first run `docker compose ls`. Note the stack's NAME, and the folder in CONFIG FILES. The unit must use both, or its `down` misses the running stack and its `up` fails on its port. It runs as the account that runs `deploy/deploy.sh`, because the deploy state (`~/.smart-gateway`) and `env/deploy.env` belong to that account.

```bash
# CPU instance, in the folder that `docker compose ls` shows; PROJECT is its NAME
PROJECT=app-assignment-1
sed -e "s|CHECKOUT_DIR|$PWD|g" -e "s|PROJECT_NAME|$PROJECT|g" -e "s|USER_NAME|$(id -un)|g" \
  deploy/autostart/smart-gateway-cpu.service \
  | sudo tee /etc/systemd/system/smart-gateway-cpu.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable --now smart-gateway-cpu

# GPU instance, in ~/app-assignment-1
sed "s|CHECKOUT_DIR|$PWD|g" deploy/autostart/smart-gateway-gpu.service \
  | sudo tee /etc/systemd/system/smart-gateway-gpu.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable --now smart-gateway-gpu
```

**Check** after an install or an unshelve. `active (exited)` means the stack is up and healthy.

```bash
systemctl status smart-gateway-gpu --no-pager      # or smart-gateway-cpu
sudo journalctl -u smart-gateway-gpu -b --no-pager # what happened at this boot (needs sudo)
```

If the unit failed, the log names the reason, for example `VLLM_BIND_IP=... is not an address of this host`. Fix it, then start it again:

```bash
sudo systemctl reset-failed smart-gateway-gpu   # clears the 3-try limit
sudo systemctl restart smart-gateway-gpu
```

To run the GPU checks by hand, from the checkout: `deploy/autostart/gpu-preflight.sh && echo ready`.

To deploy an update by hand: `git pull --ff-only && docker compose -p app-assignment-1 build && deploy/start.sh start`, which starts the new images with the same files as the boot unit. The next boot starts them too. To stop a stack until the next boot, run `sudo systemctl stop smart-gateway-cpu` (or `-gpu`). To stop it starting at boot, run `sudo systemctl disable smart-gateway-cpu`.

## Offline evaluation

[`scripts/run_eval.py`](scripts/run_eval.py) measures intent accuracy on a fixed set of messages. The primary set is the official [Banking77](https://github.com/PolyAI-LDN/task-specific-datasets) test set (3,080 messages, 40 per intent; PolyAI, CC BY 4.0). The script downloads it at a pinned commit, checks its SHA-256 and caches it in `data/cache/`. `--dataset-csv` takes any CSV with `text` and `intent` columns instead, such as the fresh set once it exists. For a CSV that holds several splits in a `split` column, such as the Banking77 dev split, add `--split dev` to keep only those rows; results keep each row's number in the whole file. The files are sorted by intent, so `--limit N` covers only the first few intents. For a quick check across all of them, use `--sample N`: N messages spread evenly over the intents, the same ones every time for the same `--seed` (6700 by default). `--sample 154` gives two per intent.

Targets:

| Target | What it measures |
| --- | --- |
| `small`, `large` | One model called directly: the always-small and always-large baselines. Real vLLM with `--base-url` and `VLLM_API_KEY`, or `--mock` |
| `gateway` | The whole system through `POST /v1/chat`: routing, fallbacks and format checks. Only a stack you run yourself; it refuses other hosts unless `--allow-remote` |
| `oracle` | Worked out from the small and large results, with no calls: the large model only where it is right and the small model is wrong. The best any router over these two models could do |

**The gateway target and the rate limit.** Since #156, `/v1/chat` allows each client 120 requests a minute (a burst of 30), and the runner counts as one client. So on a stack with the default settings, most of a gateway run gets a 429 and has to be sent again. On the stack you run it against, put `APP_RATE_LIMIT_PER_MINUTE=0` in `env/.env` and start it again; `score` says so when a run hit the limit. Never change it on the deployment testers use.

On the real models, from the CPU instance (the GPU servers accept no other host):

```bash
export VLLM_API_KEY=$(cat ~/.vllm_api_key)
uv run python scripts/run_eval.py run --target small --base-url http://GPU_PRIVATE_IP:8001 --out eval/test-small.jsonl
uv run python scripts/run_eval.py run --target large --base-url http://GPU_PRIVATE_IP:8002 --out eval/test-large.jsonl
uv run python scripts/run_eval.py score eval/test-small.jsonl eval/test-large.jsonl --top 10
uv run python scripts/run_eval.py oracle eval/test-small.jsonl eval/test-large.jsonl
```

How it scores, following the integration plan:
- **Accuracy.** A failed call counts as wrong. A model called directly gets the gateway's format checks, so a reply that fails them counts as the fallback apology a customer would see, which carries `unknown`. `unknown` is wrong for a Banking77 message, and right only where the gold label is `unknown` (the fresh set has some).
- **Macro F1** averages F1 over the Banking77 intents with at least one gold message in the run; `unknown` is never one of them. On the full official test set that is all 77. On `--limit`, the dev split or the fresh set, the classes depend only on the gold labels, so every target on the same rows is averaged over the same classes, and a wrong guess outside the gold set can't score below answering `unknown`. `score --json` gives the count as `macro_f1_classes`.
- **Per class:** `score --json` adds recall per intent. With 40 messages per intent in the official test set, one miss moves a class by 2.5 points.
- Accuracy comes with a 95% Wilson interval, so small runs (`--limit`) show their uncertainty.
- **What the format check cost.** For the small and large targets, `score` also prints the format failures by type, the intent accuracy before the check (the model's own intent, as if every reply passed), and how many right intents the check turned into the apology. The gateway target only returns the checked intent, so it shows the failures by type alone.
- **Where it goes wrong:** `score --top N` lists the N intents with the lowest recall and the N most common mistakes, as gold intent and the model's own answer. `score --json` includes the top 20 mistakes (or `--top N`).

**Escalation threshold.** With `APP_ESCALATION_ENABLED`, the gateway sends a standard message to the large model too when the small model's reply passes the format check but its intent confidence is below `APP_ESCALATION_THRESHOLD`, and uses the large reply if that passes the check. The default threshold, 0.5, almost never escalates on the real models (1% of dev messages); the measured candidates are below, under [Results on the real models](#results-on-the-real-models). The small and large targets save each reply's confidence, so `escalation` can replay that rule offline over a small and a large run of the same messages, at several thresholds, with no new calls:

```bash
uv run python scripts/run_eval.py run --target small --base-url http://GPU_PRIVATE_IP:8001 \
  --dataset-csv data/banking77_split.csv --split dev --out eval/dev-small.jsonl
uv run python scripts/run_eval.py run --target large --base-url http://GPU_PRIVATE_IP:8002 \
  --dataset-csv data/banking77_split.csv --split dev --out eval/dev-large.jsonl
uv run python scripts/run_eval.py escalation eval/dev-small.jsonl eval/dev-large.jsonl
```

For each threshold it prints accuracy, macro F1, how many messages went to the large model, and how many of those the large model got right where the small one was wrong (`gained`) or the reverse (`lost`). `--thresholds 0.2,0.4` picks the thresholds and `--json` gives the same as JSON. Pick the threshold on the dev split (1,989 messages) and check it once on the test set; the command says so when it is given test-set results. The replay assumes the large model is usable and has time left, which a live request may not. A failed small call is the same at every threshold: the gateway tries the large model for it as a fallback, not an escalation. Results from before the runner saved confidence are refused; run the small target again into a new file.

The PIN description for `get_physical_card` changes the shared Jev and Qwen option set from `labels-56bbb4503e71` to `labels-9d8ce218d535` (#164). Keep before-and-after evaluation files separate.

Results are JSONL: a `run` line with the dataset's SHA-256, the target, the model, `option_set_version` and the git commit, then one line per message keyed by its row in the dataset. They hold **no message or reply text**. A stopped run continues when you rerun the same command from the same git commit; a different commit is refused, so one file never mixes two versions of the code. A cut-off last line (after a kill or a full disk) is dropped and that message sent again.

Failed calls come in two kinds, and both count as wrong:
- **Kept**, because they are what a customer would have got: invalid output from the model (`BackendOutputError`), or an error status from the gateway (`unavailable` for a 503, `HTTP422` for a message it refuses). A rerun does not send these again.
- **Retried**, because they are harness problems: timeouts, refused connections, a 502 from the proxy. `score` says how many are left; rerun the same command to retry them before reporting numbers.

On the mock models, both score about 4% on the official test set: the mock matches keywords for 10 intents and answers `unknown` to the rest. That checks the runner, not the models.

### Results on the real models

**Measured on November 29, 2026,** on main at `e8646cd` plus the confidence fix in #167 (commit `f24747b`). That fix changes only the saved confidence, not the intent or the format check. The runs used the official Banking77 test set (3,080 messages) and the Banking77 dev split (1,989 messages), each model called directly, one run per model per set, temperature 0, from the CPU instance.

| | Qwen3-1.7B (small) | Qwen3-4B (large) |
| --- | --- | --- |
| Test set accuracy (95% CI) | 0.537 (0.519–0.554) | 0.658 (0.642–0.675) |
| Test set macro F1 | 0.545 | 0.667 |
| Test set format failures | 27 (0.9%), all `unknown_policy_facts` | 0 |
| Test set failed calls | 1 `BackendOutputError` | 0 |
| Dev split accuracy (95% CI) | 0.518 (0.496–0.540) | 0.644 (0.622–0.664) |
| Dev split format failures | 25 (22 `unknown_policy_facts`, 3 `missing_policy_facts`) | 0 |

The oracle router over the two scores 0.697 on the test set (macro F1 0.711), with the large model on 495 of the 3,080 messages (16%). That is the most any router choosing between these two models could reach on this set.

**The November 26 run** (commit `e2db4fd`, test set only, [#109](https://github.com/sv642-hub/app-assignment-1/pull/109#issuecomment-7184466422) and [#125](https://github.com/sv642-hub/app-assignment-1/issues/125#issuecomment-7199504690)) gave 0.536 and 0.658, with 25 and 1 format failures and the same oracle (0.697, large on 494). So main reproduces it within a point. The large model's one failure then was an `empty_reply`, which #131 no longer fails.

**With #161's reply schema** (merged November 30). #161 limits each carded intent to its own card's facts, lets intents with no card list up to 3 facts, which the gateway drops (#127), and still gives `unknown` an empty fact list. The test set, run on the same night with the schema that merged, applied to `5c80fa4`:

| Test set | Qwen3-1.7B (small) | Qwen3-4B (large) |
| --- | --- | --- |
| Accuracy (95% CI) | 0.544 (0.527–0.562) | 0.658 (0.642–0.675) |
| Macro F1 | 0.551 | 0.667 |
| Format failures | 0 (27 in the table above) | 0 |
| Failed calls | 0 | 0 |

So the schema removes the small model's format failures and gains it 0.7 points, and leaves the large model where it was. The first version of #161 forced an empty fact list on intents with no card. The large model then wrote whitespace after `"policy_facts": [` until it ran out of tokens: 91 failed calls and 0.637. Allowing a few facts fixed that (#161, comment of November 30). These runs saved no confidence scores, so the escalation numbers below are from the schema before #161, and the dev split was not rerun.

**Escalation threshold, picked on the dev split.** The gateway's rule replayed over the dev runs (`run_eval.py escalation`). The share is the messages that also went to the large model. `Gained` is messages the large model got right where the small one was wrong; `lost` is the reverse.

| Threshold | Dev accuracy | Share to large | Gained / lost |
| --- | --- | --- | --- |
| none (small alone) | 0.518 | 0% | |
| 0.5 (the default) | 0.519 | 1% | 5 / 2 |
| 0.9 | 0.543 | 11% | 71 / 20 |
| 0.99 | 0.562 | 22% | 125 / 38 |
| 0.999 | 0.574 | 31% | 163 / 51 |
| 0.9999 | 0.587 | 41% | 197 / 60 |
| 0.99999 | 0.609 | 58% | 254 / 73 |
| 0.999999 | 0.619 | 70% | 286 / 84 |
| always large | 0.644 | 100% | |

Checked once on the test set: 0.99 gives 0.582 with 22% sent to the large model, and 0.999 gives 0.597 with 31%. That's +4.5 and +6.0 points over the small model alone, close to the dev split's +4.4 and +5.6.

What it shows:
- **The token confidence carries a little signal.** Escalating that share of messages at random would give about 0.546 at 22% and 0.557 at 31% on dev (and 0.564 and 0.574 on the test set). The confidence beats that by 1.5 to 2.5 points; the rest of the gain comes from using the large model more.
- **The scores sit very close to 1.** Of the 1,961 scored dev replies, 58% score 0.9999 or more and 13% of all dev replies score exactly 1.0; the lowest is 0.34. So a useful threshold is 0.99 or higher; at the default of 0.5, escalation almost never happens.
- **Escalation costs a second model call.** An escalated message waits for both models. Whether +4 to +6 points is worth 22–31% more large-model calls is a choice for the team. `APP_ESCALATION_ENABLED` stays off and the default stays 0.5 until then.
- **Until #167 merges,** the gateway gets no score on real vLLM. vLLM's logprobs end with `<|im_end|>`, which `label_confidence` did not expect, so escalation never fires.

Other things these runs show (from `score --top 10`; the November 26 run showed the same):
- **The remaining format failures** are all on the small model. On the test set they are all facts that are not on the chosen card (`unknown_policy_facts`); on the dev split 3 of the 25 are a carded reply with no facts (`missing_policy_facts`). #161's schema rules them out on the test set (above).
- **`get_physical_card` is never right** on either model, mostly answered `change_pin` (25 and 33 times). Its label description doesn't match the Banking77 messages under it (#164).
- **The commonest mistakes are near-synonym Banking77 pairs,** such as `unable_to_verify_identity` and `why_verify_identity` answered `verify_my_identity`, and `getting_virtual_card` answered `get_disposable_virtual_card`.
- **Latency is not comparable** between these runs: small and large ran at the same time on the shared GPU, and four requests at a time each.

From the November 26 run, not re-checked here: wrong answers lean toward the 10 carded intents (30% and 29% of wrong answers, against 13% of labels). That may be the card facts in the prompt; it hasn't been tested.

**The whole gateway on real Qwen, with routing.** Measured on December 2, 2026, on main at `8f486d8` (#161's schema included), on a separate stack on the CPU instance with real Jev and real Qwen, escalation off, Postgres store, rate limit off. One run of the Banking77 dev split (1,989 messages) through `POST /v1/chat` (`run_eval.py --target gateway`, four at a time):

| Dev split | Gateway (Jev routes) | Small alone | Large alone |
| --- | --- | --- | --- |
| Accuracy (95% CI) | 0.549 (0.527–0.571) | 0.518 (0.496–0.540) | 0.644 (0.622–0.664) |
| Macro F1 | 0.569 | | |
| Messages per model | small 1,444, large 545 (27%) | | |
| Format failures, errors | 0, 0 | | |
| Latency p50, p95 | 578 ms, 1,633 ms | | |

The small and large columns are the November 29 runs above, before #161's schema, so the gap between columns mixes the routing gain with the schema change. Jev's route sends 27% of messages to the large model and gains 3.1 points over the small model alone. The 0.99 escalation threshold sends a similar share (22%) and gained 4.4 points on the same split. The lowest-recall intents and the commonest mistakes are the same as above (`get_physical_card` 0.00, `pending_card_payment` answered `pending_transfer` 23 times).

Not measured yet: latency on its own, escalation running live in the gateway, the escalation sweep with #161's schema, and the fresh set through these runs (#163 ran it end to end once).

### Jev route-order result

On November 29, 2026, `scripts/evaluate_jev_order.py` sent all 1,989 dev-split messages to the real Jev four times each, twice with the `standard` route option listed first and twice with `complex` first (7,956 calls, none failed). Swapping the order changed the route on 1.76% of messages (95% CI 1.28–2.26), against 1.03% (0.70–1.38) for two calls in the same order. The difference, 0.73 points (0.35–1.13), is real but small. Jev picked the option listed first 50.0% of the time (49.8–50.3), so there is no detectable first-position preference in the route chosen. The probability `p_standard` moved 0.35 points (0.14–0.56) towards the option listed first, too small to matter, so the gateway's option order can stay. Only the route question was tested in that run.

On December 3, 2026 (UTC) the run was repeated, and the same test ran on the reply check (the second Jev call), 7,956 calls each, none failed. The first call's difference was 1.26 points (0.75–1.81). The reply check's was 2.54 points (1.89–3.27), with the option listed first picked 49.4% of the time (49.0–49.8). Most replies in that run were the fixed "no policy card" text (1,307 of 1,989), and it reversed the `route` and `fit` options together. Data, settings, the full summaries and the limits: [`results/`](results/README.md).

## Tests and project layout

```bash
uv run ruff check
uv run ruff format --check
uv run mypy src/
uv run pytest
cd frontend && npm test
```

The store tests in `tests/test_store.py` always run against the memory store, and also against Postgres when `TEST_DATABASE_URL` is set; otherwise those cases are skipped. CI sets it with a throwaway Postgres service. Each Postgres test uses its own new schema and drops it afterwards. To run them locally against a throwaway container:

```bash
docker run --rm -d --name gateway-test-db -p 127.0.0.1:55432:5432 \
  -e POSTGRES_PASSWORD=test postgres:18.6-alpine
TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55432/postgres uv run pytest
docker stop gateway-test-db
```

CI runs these checks, the frontend tests and build, a Compose smoke test through port 8080, and a check that Prometheus reports the gateway target as up. Frontend tests (Vitest and Testing Library, with `fetch` stubbed) cover the chat round trip, the details panel, error messages, and the Health screen in healthy and degraded states. Tests cover all ten intents, unknown messages, Jev failure and timeout, the rule router, backend fallback, label checks, the monitor and controller rules, request validation, policy grounding, settings overrides, bounded history, health responsiveness during simulated inference, the Prometheus metrics (values after requests, no message text, not served through Caddy) and the store contract.

- `src/app_assignment_1/`: settings, API contracts, routing interface, mock service, the monitor and controller, Prometheus metrics, and the request store (`store.py`, with SQL migrations in `migrations/`).
- `frontend/`: the React + Vite app (`src/components/ChatView.jsx`, `HealthView.jsx`, `JevView.jsx`, `DeploymentsView.jsx`, `MetricsView.jsx`, `Sidebar.jsx`) and its Dockerfile. The Jev screen shows mock or real mode, the circuit breaker, token usage and intent agreement, refreshed every five seconds. Failed polls hide stale readings until recovery. The Deployments screen (under Settings) shows release status and history. On a mock-Qwen gateway, operators can deploy a catalog version or roll back using their operator token over HTTPS or localhost (including an SSH tunnel). The Chaos mode screen remains planned.
- `config/`: validated mock behavior, editable without Python changes.
- `Dockerfile` (gateway), `frontend/Dockerfile` (proxy and app), `compose.yml` (gateway, postgres, proxy, prometheus), `Caddyfile`, `prometheus/prometheus.yml`: deployment with one published port. `compose.gpu.yml` (vllm-small, vllm-large): the GPU host, bound to its private IP.
- `tests/`: unit and API tests. `scripts/smoke_compose.py`: public-proxy smoke test.
- `discussion.md`, `problem2-local-run.md`, benchmark results: historical Assignment 2 records. The original SmolLM2 implementation and measurement scripts remain in Git history before this prototype.

`Router` is a small async interface returning a validated `JevResult`: the route and intent answers, each checked on its own, plus the model and token counts. `TypeSafeJevRouter` implements it for real Jev (`APP_JEV_MODE=real`), and `VLLMBackend` implements `Backend` (returning intent, reply and facts) for real Qwen (`APP_PROVIDER_MODE=real`). `Store` works the same way for storage. The rest of the planned architecture is follow-up work.
