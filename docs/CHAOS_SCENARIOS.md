# Chaos scenarios

The list of faults the gateway should survive, what it should do in each, and what to measure. It turns the diagram's "About 20 scenarios; detection and recovery times over many runs; false interventions" into a plan.

**Status: groups A to E are built and measured once on a local stack with the mock models (C ten times); see [Measured on November 27](#measured-on-november-27-2026).** `scripts/measure_recovery.py` runs each of A1–E4 by name (`--scenario D4`, or `--group C`); `scripts/chaos_demo.py` still runs the three original faults once each, for the demo. F and G are built and measured (December 2 and 3, below); H1 to H4 were measured on the real models on December 2 (below).

Owner: Pavlos (scenarios and fault hooks). The other owners are named where a scenario touches their area.

## What the gateway does today

This is from the code on `main` at `1ed9c0b`. Each "Expected" below follows from these rules.

- **Detection.** The controller keeps each model's last 20 calls (`APP_MONITOR_WINDOW`). It disables a model when at least half of them failed (`APP_MONITOR_FAILURE_THRESHOLD=0.5`), checked from the 5th call on (`APP_MONITOR_MIN_SAMPLES=5`).
  - A failure is a failed format check or a call that raised.
  - Wrong intents count only through the semantic monitor, which acts only with `APP_SEMANTIC_ACTIONS_ENABLED`.
- **Recovery.** A disabled model comes back 60 s later (`APP_CONTROLLER_COOLDOWN_SECONDS`), on the first request after that, with an empty window.
- **Never the last model.** A model is disabled only if the other one is usable. Otherwise the controller logs `kept_last_backend` and keeps both.
- **Customers see these differently:**
  - **A call that raises** is retried on the other model, so the customer still gets a good reply, just slower (`selected_backend_error`).
  - **A reply that fails the format check is not retried.** The customer gets the apology until the model is disabled.
  - **When neither model answers,** the gateway returns 503.
- **Deadline.** Each request has 45 s (`APP_REQUEST_DEADLINE_SECONDS`). The first model gets that time minus 15 s, which is kept back for the second (`APP_ALTERNATE_RESERVE_SECONDS`).
- **Jev.** Each call has a 2 s timeout (`APP_JEV_TIMEOUT_SECONDS`). After 5 failures in a row, the breaker opens for 30 s, and the rule router takes over.
- **Store.** If Postgres is down, the customer still gets the reply, but it isn't saved. Each save waits up to 2 s (`APP_STORE_TIMEOUT_SECONDS`), and saves queue behind each other.
- **Memory.** Monitor and controller state live in the gateway's memory, so a gateway restart forgets every window and disable.

## What every run records

For each scenario and each run:
- **Detection:** time and requests from the fault to the disable, and bad replies customers saw before it.
- **Recovery:** time from clearing the fault to the model answering again.
- **503s:** how many requests got one.
- **False interventions:** disables with no fault, or a disable of the model that wasn't faulted.
- **Latency:** p50 before the fault, during it, and after the disable.

Repeat each scenario enough times to give a rate, not one example. At least 10 runs where the outcome is random: partial faults and anything near the threshold.

## The scenarios

**Hook** says what's needed to inject the fault:
- **existing:** `/v1/faults` with a fault kind, a rate and a model, or a plain Docker command
- **new:** a fault hook to add
- **real:** needs the gateway calling vLLM

### A. Baselines

| # | Scenario | Inject | Expected | Hook |
|---|---|---|---|---|
| A1 | Healthy | Nothing, mixed traffic for 10 minutes | No interventions at all. Any disable is a false intervention | existing |
| A2 | Healthy after a disable | A1 straight after a scenario that disabled a model | No new disable once the model is back: the window starts empty | existing |

### B. One model, the full fault (the three built so far)

| # | Scenario | Inject | Expected | Hook |
|---|---|---|---|---|
| B1 | Small model down | `outage`, rate 1, small | Disabled after 5 calls. Customers see no apology; replies come from the large model and are slower | existing |
| B2 | Small model malformed | `bad_format`, rate 1, small | Disabled after 5 calls. Customers see the apology on those 5 | existing |
| B3 | Small model wrong intents | `label_swap`, rate 1, small, semantic actions on | Disabled by the semantic monitor after about 10 replies. Customers see wrong answers until then | existing |
| B4 | Large model down | `outage`, rate 1, large, complex traffic | Like B1 the other way round: the large model is disabled and the small one answers complex messages | existing |
| B5 | Large model malformed | `bad_format`, rate 1, large, complex traffic | Like B2 the other way round | existing |

### C. Partial faults: where the threshold matters

The controller checks from the 5th call, when the window holds only 5 calls. So a fault below 50% can still trip it early. The chance that 3 or more of the first 5 calls fail is about 1% at a 10% fault rate, 16% at 30%, and 50% at 50% (binomial). Over a longer run, the chance of a disable is higher than that.

| # | Scenario | Inject | Expected | Hook |
|---|---|---|---|---|
| C1 | Light | `bad_format`, rate 0.1, small | Rarely disabled | existing |
| C2 | Below threshold | `bad_format`, rate 0.3, small | Usually not disabled, but sometimes, often in the first calls. **Measure how often.** It decides whether `APP_MONITOR_MIN_SAMPLES=5` is too low | existing |
| C3 | At threshold | `bad_format`, rate 0.5, small | Disabled in most runs, after a varying number of calls | existing |
| C4 | Above threshold | `bad_format`, rate 0.7, small | Disabled in nearly every run, a little later than B2 | existing |
| C5 | Partial outage | `outage`, rate 0.3, small | Like C2 in how often it trips, but customers see no apology: each failed call is retried on the large model | existing |

### D. Both models, and the last model

| # | Scenario | Inject | Expected | Hook |
|---|---|---|---|---|
| D1 | Both down | `outage`, rate 1, both | Every request gets a 503. The first model to trip is disabled, then the other is kept (`kept_last_backend`). Both back once the faults clear | existing |
| D2 | Both malformed | `bad_format`, rate 1, both | No 503s, but every reply is the apology. One model disabled, the other kept | existing |
| D3 | One down, one malformed | `outage` on small, `bad_format` on large | Customers get apologies from the large model, since it's the only one left. The malformed large model can trip first and be disabled; when the dead small model then trips with nobody else left, the controller brings the large one back and disables the small one (a 503 for a few requests, then apologies). Checked in process by the D3 test; also run on a local stack, see the D3 note under the measurements | existing |
| D4 | Operator hold, then a fault | Operator disables the large model, then `outage` on small | The small model is never disabled, because it's the last usable one, so every request gets a 503. Checks that an operator hold counts as "not usable" | existing |

### E. Timing and flapping

| # | Scenario | Inject | Expected | Hook |
|---|---|---|---|---|
| E1 | Fault returns after recovery | B2, clear it, then the same fault again right after the re-enable | Disabled again after 5 more calls, because the window was reset | existing |
| E2 | Fault cleared during the cooldown | B1, cleared 10 s into the 60 s cooldown | The model stays out for the full cooldown: there's no early return. Recovery is about the cooldown, not the fault | existing |
| E3 | Flapping | `bad_format` on for 10 s, off for 10 s, over 5 minutes | Count disables and how much of the time each model was out. Shows whether the controller keeps up or lags | existing |
| E4 | Fault with no traffic | `outage` on small, only complex messages for 2 minutes, then standard ones | No disable while no standard traffic reaches the small model. Detection starts with the first standard message | existing |

### F. Parts around the models

| # | Scenario | Inject | Expected | Hook |
|---|---|---|---|---|
| F1 | Postgres down | `docker compose stop postgres` for 1 minute (`--docker`) | Customers still get replies, but none are saved. Latency rises by up to 2 s per save, more as saves queue. History is back when Postgres is. The script counts, after Postgres is back, how many of the replies sent while it was stopped `/v1/requests/{id}` finds. Meaningful only on the Postgres store: the memory store saves them all | existing |
| F2 | Gateway restart during a disable | B2, then `docker compose restart gateway` (`--docker`) during the cooldown, then the same fault again (faults set through `/v1/faults` are lost on a restart) | **Measured, not asserted.** With Postgres, the cooldown resumes and the large model answers (`disable_survived_restart` true, no bad replies). With the memory store the disable is forgotten and the faulty model answers at once, then is disabled again after 5 more calls. That is **the known gap**: the monitor state is in memory unless there is a store (docs/MONITORING.md, Per process). The run passes either way, since which one you get depends on the store | existing |
| F3 | Prometheus down | `docker compose stop prometheus` for 1 minute (`--docker`) | No effect on customers. Only the metrics have a gap | existing |
| F4 | Jev down | `/v1/faults/jev` `outage`, rate 1 | Each failed call falls back to the rule router, so customers see no 503. The breaker opens after 5 failures (read from `/v1/health`) and closes about 30 s after the clear. No Qwen model is disabled. Verness owns the router | existing |
| F5 | Jev slow | `/v1/faults/jev` `slow`, rate 1, 2.5 s | Every call hits the 2 s timeout, so the same as F4, but each request waits 2 s first until the breaker opens; the script reports latency before and after it opens | existing |

### G. New fault hooks

| # | Scenario | Inject | Expected | Hook |
|---|---|---|---|---|
| G1 | Slow model | `slow`, rate 1, small, 3 s | Answers, under the 6 s per-attempt cap (`APP_ATTEMPT_TIMEOUT_SECONDS`). Latency only; no disable, because slow isn't a failure. The script reports the added latency. (The first version of this plan used 20 s against a 30 s budget; the cap is 6 s now, and a slow call over it is a timeout, as in G2) | existing |
| G2 | Hung model | `hang`, rate 1, small | Each call is cut off at 6 s and the large model answers. Three timeouts in a row (`APP_MONITOR_TIMEOUT_STREAK`) disable the small model, in about 18 s, with no apology to customers | existing |
| G3 | Bad prompt | `bad_prompt`, rate 1, small, semantic actions on | Every reply is a well-formed `unknown`. It passes the format check, so the failure monitor sees nothing; the semantic monitor sees it disagree with Jev and disables the model (the run fails if the failure monitor did it). Skipped without semantic actions and a baseline, like B3 | existing |

### H. Real models

These are the faults that matter in deployment, and they belong to the GPU host.

| # | Scenario | Inject | Expected | Hook |
|---|---|---|---|---|
| H1 | One vLLM server stopped | `docker compose ... stop vllm-small` on the GPU host | Like B1, with real latencies | real |
| H2 | GPU host down | Shelve the GPU instance, or stop both servers | Every request gets a 503, as in the diagram's red note. Back once the start-at-boot unit has both servers up, about 3 minutes | real |
| H3 | Wrong API key | A wrong `APP_VLLM_API_KEY` on the gateway | Every call gets a 401 and fails, so the same as H2. Shows a config mistake looks like an outage | real, measured December 2 (below) |
| H4 | One server restarts while the other runs | Restart `vllm-large` alone | It may fail its memory check, because the margin is about 0.02 GiB, and stay down. The real version of D1's half. Fix: restart both together | real |
| H5 | Real format failures | None: run normal traffic | Measured on the full test set (README, [Results on the real models](../README.md#results-on-the-real-models)). On November 26, 25 of 3,080 small replies (0.8%) and 1 large reply failed the check, the small model's on `pending_transfer` and `wrong_amount_of_cash_received`. On November 29, on main, 27 small (0.9%) and 0 large; with #161's schema (merged November 30), 0 and 0. That is far below the 50% a disable needs. Not measured: whether traffic on one of those two intents trips the controller on its own | real |

That's 33 scenarios. 28, groups A to G, need only what exists today and are in `scripts/measure_recovery.py`; 5 (H) need the real models. F1 to F3 run Docker commands, so they run only with `--docker` (and `--compose-file` for the stack's files), on the machine that runs the stack; without it the script skips them. F and G ran on live stacks on December 2 ([below](#measured-on-december-2-2026-f-and-g-on-running-stacks)); that day only F1 and F3 ran with real Jev and real Qwen. The other six ran on real Jev and real Qwen later, [with network faults](#measured-on-december-23-2026-f2-f4-f5-and-g-with-network-faults-on-real-jev-and-qwen).

## Order

1. ~~After #104 merges: add A, B4–B5, C, D and E to its script as named scenarios.~~ Done, and run once on a local stack (C ten times). More runs of C2 and C5 would narrow their rates.
2. ~~**F1–F3** are Docker commands around the same measurement loop.~~ Built (`--docker`); run on December 2 (below).
3. ~~**G1–G3 and F4–F5**: the hooks exist (`hang`, `slow`, `bad_prompt`, `/v1/faults/jev`).~~ Built in `scripts/measure_recovery.py`; run on December 2 (below).
4. **H**, once Verness has the gateway calling vLLM.

## Measured on November 27, 2026

Local Compose stack on a Mac, mock models and mock Jev, `compose.measure.yml` (semantic actions on, baseline 0), default controller settings (window 20, 5 samples minimum, 50% threshold, 60 s cooldown), one message every 0.5 s. Groups A, B, D and E ran once each and every run showed what its scenario expects; group C ran 10 times per scenario. "Requests" counts the requests on the faulted model's route, from the fault to the disable. These are mocks: the numbers show how the controller's rules play out, not how real models behave.

| # | Disabled | Requests | Time to disable | Bad replies before it | 503s | Back after the clear | Notes |
|---|---|---|---|---|---|---|---|
| A1 | none | | | 0 | 0 | | 1,199 healthy messages in 10 minutes, no intervention |
| A2 | small | 6 | 3.2 s | 6 | 0 | 58.1 s | Then 60 healthy messages, no intervention |
| B1 | small | 6 | 3.5 s | 0 | 0 | 58.2 s | The large model answered every failed call |
| B2 | small | 6 | 3.2 s | 6 | 0 | 57.8 s | |
| B3 | small | 4 | 2.2 s | 4 | 0 | 58.3 s | Semantic monitor |
| B4 | large | 6 | 3.5 s | 0 | 0 | 58.5 s | The small model answered every failed call |
| B5 | large | 6 | 3.4 s | 6 | 0 | 58.7 s | |
| D1 | large first | 3 | 1.5 s | 3 | 13 of 13 | 55.8 s | Small kept as the last model; every request a 503 |
| D2 | small first | 7 | 3.2 s | 7 | 0 | 55.0 s | Large kept; 17 apologies, no 503s |
| D3 | large first | 3 | 1.5 s | 3 | 10 of 13 | 55.7 s | Small (down) kept. Nov 27 run, before #149; re-run below |
| D4 | none during the hold | | | 20 | 20 of 20 | | Small kept; then disabled 0.1 s after the hold was released. Nov 27 run, before #144; re-run below |
| E1 | small, twice | 6, then 4 | 3.2 s | 6 | 0 | 58.1 s | |
| E2 | small | 6 | 3.5 s | 0 | 0 | 48.0 s | Cleared 10 s into the cooldown: back only when it ended |
| E3 | small, 5 times | 6 | 3.2 s | 33 in all | 0 | 28.8 s | Out 90% of the 5 minutes of flapping (272 of 302 s) |
| E4 | small | 6 | 124.3 s | 0 | 0 | 58.0 s | No disable in the 2 minutes with no standard traffic; then 6 requests |

Group C, 10 runs each, a fixed 60 messages (45 to the small model):

| # | Fault | Runs with a disable | Median requests to it | Fault rate the mock drew, until any disable |
|---|---|---|---|---|
| C1 | `bad_format` 10% | 0 of 10 | | 9.8% |
| C2 | `bad_format` 30% | 5 of 10 | 30 (19 to 41) | 35% |
| C3 | `bad_format` 50% | 10 of 10 | 28 (16 to 44) | 47% |
| C4 | `bad_format` 70% | 10 of 10 | 12 (6 to 17) | 73% |
| C5 | `outage` 30% | 5 of 10 | 40 (33 to 45) | 31% |

How to read them:
- **"Disabled after 5 calls" holds only from an empty window.** Each run sends 8 healthy messages first, which leaves 6 good calls on the faulted route, so it takes 6 failures. E1's second disable takes 4: the reply that showed the model was back is a good call in the fresh window, and 1 good plus 4 failures reaches the 5-call minimum at 80%.
- **C2 and C5 answer the open question on `APP_MONITOR_MIN_SAMPLES`.** At 30% faults, every disable came after 19 or more requests, once the 20-call window was full, never in the first calls. So raising the minimum to 10 would not change them; the window, the threshold and how long the fault lasts do. Replaying each run's failures through the rule gave the same disable, at the same request, in all 20 runs. The runs that tripped drew more faults than 30%: 43–53% in 4 of the 5 C2 runs, and 33–39% in the C5 runs. A simulation of the rule at exactly 30% gives about 22% of 45-call runs; 5 of 10 runs is too few to tell the two apart.
- **D1: which model goes first depends on the traffic, not the fault.** Both models fail every request, but mixed traffic left the large model only 2 good calls, against 6 for the small one, so it reached 50% first. The request that disabled it still ended in a 503, which has no trace; the script found the disable in the intervention log.
- **D3: the controller swaps the dead model out.** The first run (Nov 27) kept the dead small model as the last one: the large model's window filled twice as fast, because every failed small call is retried on it, so it was disabled first and 10 of 13 requests got a 503. The controller now swaps: when the dead small model reaches the threshold as the last model, it brings the large model back and disables the small one. Re-run on November 28 on main (e287493, with #149), 3 runs on the same local stack: each time the large model was disabled first, after 3 requests, then brought back when the small model tripped. 2 of 13 requests got a 503, then the large model's apologies; the small model served again 56.5 s after the clear.
- **D4: the kept model's window is cleared when the hold ends.** During the hold the small model is kept as the last usable one and every request gets a 503, as expected. In the first run (Nov 27), after the fault cleared and the hold was released, the small model's window was still full of outage failures, so the next call to it disabled it (0.1 s after the release), and it stayed out for the full cooldown while the large model answered. #144 clears the kept model's window when the other model is usable again. Re-run on November 28 on main (e287493), 3 runs: the same 20 of 20 503s during the hold, then the first call to the small model after the release was answered and nothing was disabled.
- **E2 and E3: recovery is about the cooldown.** Clearing a fault early doesn't bring the model back sooner. With a fault flapping every 10 s, the model is disabled again about 3 s after each return while the fault is on, so it was out 90% of the time.

The tests in `tests/test_measure_recovery.py` check the same rules in process, with a 1 s cooldown.

## Open questions

- **C2:** ~~should `APP_MONITOR_MIN_SAMPLES` rise to 10?~~ Measured: the 30% trips all came with a full window, so the minimum is not what causes them. If 30% faults should never disable a model, that needs a longer window or a higher threshold. Sebastian owns the monitor.
- **D4:** ~~should the kept model's window be cleared when the other model is usable again?~~ Done in #144; see the D4 note under the measurements.
- **F2:** ~~losing state on restart~~. With Postgres, #100 restores windows, cooldowns and holds, so the gap is left for the memory store (tests and native runs), where it is expected. F2 measures which one a stack gives.
- **H5:** ~~real format failures may be common enough to matter more than any injected fault~~. Not on the full test set: 0.8% and 0.03% on November 26, 0.9% and 0% on November 29, and none with #161's schema. The small model's earlier failures sat on two intents, and the schema removes them; a burst of real format failures is untested.

## Measured on December 2, 2026: H3 on the real models

A separate stack on the CPU instance, main at `8f486d8`, real Jev and real Qwen, default controller settings. The gateway was restarted with a wrong `APP_VLLM_API_KEY` (`deploy/start.sh start` with the key set in the shell), then sent 6 chat messages, one at a time. Run once.

- All 6 chats answered 503 "No model is available", in 0.07–0.15 s. The gateway logs show the 401s from vLLM.
- `/v1/health` counted 6 failed calls on each model (`call_failed`) and 0 completed.
- `/v1/ready` answered 503 with both models `unreachable`. **`/v1/health` still said `status: ok`**, so a check on health alone misses this fault.
- The controller disabled nothing. Each failure window still held 14 healthy samples from before the restart (the windows are rebuilt from Postgres), so the failure rate was 6 of 20 (0.3), under the 0.5 threshold. Disabling both models would change nothing for customers anyway.
- With the right key, the stack was back in 8 s: `/v1/ready` 200 and the next chat 200.

## Measured on December 2, 2026: H1, H2 and H4 on the real models

The same `live-dev` stack, real Jev and real Qwen, default controller settings (window 20, 5 samples minimum, 50% threshold, 60 s cooldown). A probe sent one chat every 5 s (2 of 3 standard, 1 complex) and read `/v1/ready`. The testers' stack uses the same GPU servers and had no traffic in the 24 hours before. Each scenario ran once. Times are UTC.

| # | What was done | Chats | Result |
| --- | --- | --- | --- |
| baseline | nothing | 28 | all 200; small 19, large 9; p50 481 ms |
| H1 | `docker compose stop vllm-small` at 07:53:14, `start` at 07:56:15 | 124 | all 200, all from the large model; p50 about 810 ms, max 2.2 s. The controller disabled the small model at 07:54:29 (75 s; 10 of 20 calls failed) |
| H1 restart | the small server started alone | | **It never came back.** vLLM refused to start: 6.43 GiB free, 6.6 GiB needed (`gpu_memory_utilization` 0.33), because the running large server held its memory. Docker restarted it 14 times in about 7 minutes. Each 60 s cooldown re-enabled the small model, 5 failed calls disabled it again: 7 cycles |
| H2 | `systemctl restart smart-gateway-gpu` at 08:03:34: both servers down, then started in order | 35 | 18 chats got 503, 17 got 200. The first 200 came 95 s in, once the small server was up; the unit finished at 178 s. This is also the fix for the H1 restart |
| H4 | `docker restart` of the large server alone at 08:06:42 | 9 | all 200 from the small model. The large server was healthy again in 43 s, with no memory error |

What it shows:
- **Losing one server is invisible to customers** as long as the other runs: the gateway falls back on the same request, and the cost is latency (p50 481 to about 810 ms).
- **The memory risk is real, but on the small server.** The plan expected `vllm-large` to fail on a lone restart. In this run, the large one restarted alone without trouble and the small one could not. One run each, so either may fail on another day. The safe recovery for either server is to restart both through the unit (H2), at the cost of about 95 s of 503s.
- **The controller cycles against a dead server.** It re-enables after each cooldown, so it spends 5 failed calls per minute rediscovering the outage. Each failed call falls back within the same request, so customers did not see errors. No alert fired, because no Alertmanager exists yet.


## Measured on December 2, 2026: F and G on running stacks

Compose stacks on the CPU instance, main at `b5f63b9`, with Postgres and default controller settings. The script was main's plus one fix: it no longer fails when clearing faults on a real model (the first try failed every F run on that, before any chat). `/v1/faults` only breaks mock models and `/v1/faults/jev` only the mock Jev, so **only F1 and F3 could run on the all-real stack**.

| Setup | Stack | Scenarios | Runs |
| --- | --- | --- | --- |
| real | `live-dev`: real Jev, real Qwen, one message every 2 s | F1, F3 | 1 each |
| mock Jev | throwaway `chaos-fg`, fresh database: mock Jev, real Qwen | F4, F5 | 3 each |
| mocks | throwaway `chaos-fg`, fresh database, `compose.measure.yml` (semantic actions on, baseline 0): mock Jev, mock models | F2, G1, G2, G3 | 3 each |

No run reported a problem, a 503 or a false intervention.

| # | Setup | Disabled | Time to disable | Bad replies | What happened |
| --- | --- | --- | --- | --- | --- |
| F1 | real | none | | 0 | Postgres stopped for 60 s: 14 of 14 chats got 200, **none of the 14 was saved**. Each round trip took about 4.5 s. The trace's `latency_ms` did not show the wait (p50 452 ms, against 567 ms before) |
| F3 | real | none | | 0 | Prometheus stopped for 60 s: 30 of 30 chats got 200, p50 449 ms against 451 ms |
| F4 | mock Jev | none | | 0 | Breaker open after 5 requests (2.5 s); the rule router answered; Jev back 27.9 to 28.3 s after the clear |
| F5 | mock Jev | none | | 0 | Breaker open after 5 requests (12.0 s). p50 about 2,376 ms before it opened and 355 ms after. Jev back 28.4 s after the clear |
| F2 | mocks | small | 3.1 s | 6 | Gateway restarted during the cooldown (1.7 s): the disable survived, 0 bad replies after it. Model back 52.6 s after the clear |
| G1 | mocks | none | | 0 | 3.0 s added to each small reply |
| G2 | mocks | small | 19.1 s (3 requests) | 0 | Timed-out calls were answered by the large model, about 6.35 s each. Back 57.9 to 58.6 s after the clear |
| G3 | mocks | small | 2.1 s (4 requests) | 4 | The semantic monitor disabled it. Back 58.0 to 58.2 s after the clear |

What it shows:
- **A Postgres outage loses history and slows customers.** Nothing sent during the outage was saved. The extra wait is outside `latency_ms`, so the latency metrics from the trace understate it.
- **During a Jev outage, every test message went to the small model.** In F4 and F5 the rule router sent the complex test message there too. This is a few fixed test sentences, not a routing accuracy measurement.
- **G2 and G3 say nothing about real vLLM.** A real hung server and a real bad prompt have no injection hook.

Run files are in `~/live-dev/eval/fg/` on the instance.

## Measured on December 2–3, 2026: F2, F4, F5 and G with network faults on real Jev and Qwen

A throwaway stack, `chaos-real`, on the CPU instance: main at `b5f63b9`, real Jev, real Qwen, Postgres, default controller settings, one message every 2 s, one run each. `/v1/faults` cannot break a real model, so each fault was injected outside the app:

| # | Injected as |
| --- | --- |
| F2 | TCP connections to the small vLLM server rejected (an outage, **not** the plan's badly formatted replies), then a gateway restart during the cooldown |
| F4 | Connections to Jev rejected |
| F5 | 2.5 s network delay towards Jev |
| G1 | Network delay towards the small server: 3.0 s, then a second run at 1.5 s |
| G2 | Packets to the small server dropped |
| G3 | A proxy in front of the small server swapped the system prompt for one that asks for `unknown`. Semantic actions on, baseline 0.384 |

The network rules (`iptables`, `tc netem`) applied only inside the throwaway gateway container. Every chat got 200, with no 503 and no false intervention.

| # | Disabled | Time to disable | Bad replies | What happened |
| --- | --- | --- | --- | --- |
| F2 | small | 12.9 s (6 requests) | 0 | The disable survived the restart (2.7 s), 0 bad replies after it. Back 34.4 s after the clear |
| F4 | none | | 0 | Breaker open after 5 requests (10.1 s); the rule router answered. Jev back 20.8 s after the clear |
| F5 | none | | 0 | Breaker open after 5 requests (12.1 s). p50 2,380 ms before it opened, 358 ms after. Jev back 22.5 s after the clear |
| G1, 3.0 s delay | **small** | 20.4 s (3 requests) | 0 | Replies were 6.3 s slower, not 3 s: calls passed the 6 s cap and counted as timeouts. So this run behaved like G2 |
| G1, 1.5 s delay | none | | 0 | Replies were 1.46 s slower; 1 of 12 chats fell back to the large model. The script flagged "not slower" because its limit is 1.5 s |
| G2 | small | 20.5 s (3 requests) | 0 | 3 timeouts in a row; the large model answered. Back 52.5 s after the clear |
| G3 | small | 16.9 s (7 requests) | 7 | Semantic disable. Back 54.4 s after the clear |

What to keep in mind:
- **G3 did not produce `unknown` replies.** Under the swapped prompt, the small model answered `card_not_working` to all 7 `card_arrival` messages. The semantic monitor still caught it, but barely: 54% disagreement over 13 scored replies, against a limit of 53.4% (baseline 38.4% plus 0.15).
- **A network delay is not a slow model.** The added latency was not the injected delay in the 3.0 s run, and the cause was not checked.
- **The rule router sent every message to the small model** during F4 and F5, including the complex test message, as in the earlier mock-Jev runs.
- One run per scenario, on a few fixed test sentences.

The wrapper that injects these faults (`real_faults.py`, `badprompt.py`) and the run files are in `~/live-dev/eval/fg/` on the instance, not in the repo.
