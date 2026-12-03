---
title: "Smart AI Gateway: Discussion"
---

**Team:** Sebastian Villalobos, Verness Chin, Pavlos Baffes, Yanzhen Gao, Jackson Howes, Eric Kim. DSAN 6700 final project, December 2026.

## What we set out to build

Our user is the support team at a bank. They want customers to get a correct, approved answer to a banking question quickly, without paying for a large language model on every message. A small model is fast and cheap but makes more mistakes; a large one is better but slower and more expensive. Our gateway sits in between. For each message it asks Jev, a TypeSafe model, two questions: is this a standard or a complex request, and which of the 77 Banking77 intents (or "unknown") does it belong to? Standard messages go to Qwen3-1.7B and complex ones to Qwen3-4B.

Early on we decided the more interesting problem was not routing but what happens when a model breaks in production. Models rarely crash cleanly. They hang, return malformed output, or confidently answer the wrong question. So the gateway watches its own models and takes a failing one out of service without a person stepping in. It is a showcase of that loop, not a general chatbot: every answer comes from one of ten approved policy cards for a fictional bank, and anything else gets a fixed "I can't help with that" reply.

## How it fits together

A message comes in through a Caddy proxy and reaches a FastAPI gateway. The gateway asks Jev for a route and an intent. If Jev is slow or down, a circuit breaker opens and a simple keyword router takes over, so a paid outside service never becomes a single point of failure. The message then goes to one of two vLLM servers on a separate GPU machine. The model's answer has to be valid JSON that names an intent and the facts it relies on; a schema enforces this, and each policy card has its own branch, so a model can only list facts from the card it chose. The gateway then throws away the model's own wording and builds the reply from the card. A failing model can therefore pick the wrong approved answer, but it can never invent one.

After each call, a monitor records whether it succeeded, timed out or failed the format check, over a rolling window of twenty calls. When a model's failure rate crosses half the window, a controller disables it for a cooldown and sends its traffic to the other model. A second, semantic monitor compares each model's intent with Jev's and can flag a model that has started answering the wrong question even though its output looks fine. New model releases can be rolled out to a share of traffic and rolled back on their own if they fail while watched. Every request is saved to Postgres (never the customer's message text), and Prometheus and Grafana show the whole thing on dashboards with alerts.

Two choices shaped everything else. First, every outside dependency (Jev and both models) sits behind an interface with a mock version, so we built and tested the monitor and controller weeks before the GPU machine existed. Second, we kept state small: the gateway runs as one process and rebuilds its monitor windows and cooldowns from Postgres when it restarts.

## Results

**Quality.** Called directly at temperature 0 on the official Banking77 test set (3,080 messages), Qwen3-1.7B reached 0.544 accuracy and Qwen3-4B 0.658. An oracle that picks the better model per message would reach 0.697 and need the large model for only about 16% of messages; that gap is the prize routing competes for. Our first run scored 0.344 and 0.387 because over a third of replies failed the format check. Building replies from the cards and tightening the schema brought format failures to zero. On December 2 we sent the 1,989-message development split through the full system with real Jev and real Qwen. Jev sent 27% of messages to the large model. Median latency was 578 ms (95th percentile 1.6 s), inside our targets of 2 s for the small model and 4 s for the large one.

| System | Messages | Accuracy | Note |
|---|---:|---:|---|
| Qwen3-1.7B alone | 3,080 | 0.544 | official test set |
| Qwen3-4B alone | 3,080 | 0.658 | official test set |
| Oracle (best of the two) | 3,080 | 0.697 | large on ~16% |
| Qwen3-1.7B alone | 1,989 | 0.518 | development split |
| Whole gateway | 1,989 | 0.549 | CI 0.527–0.571 |
| Probe escalation (replay) | 1,989 | 0.644 | 30% escalated |

The gateway's gain is modest, and part of it may come from the schema change, which the small-model baseline predates. Jev's routing helps a little and does not come close to the oracle. The probe row is a replay of saved answers, not a live measurement: the small model's own token probability separates right from wrong answers poorly (AUROC 0.681), while a linear probe on its internal activations reaches 0.981. Reading activations from the serving engine doubled latency, so the live version uses a separate scoring server; that code is merged and switched off, and the server has not run yet.

**Primacy bias in Jev.** Because Jev reads two route options in a fixed order, we tested whether the order changes its answer. We sent each of the 1,989 development messages twice with each order (7,956 calls, 0 failures).

| Measure | Value (95% CI) |
|---|---:|
| Route flips when the order is swapped | 1.76% (1.28–2.26) |
| Disagreement between two same-order calls | 1.03% (0.70–1.38) |
| Difference (flips beyond noise) | 0.73 pts (0.35–1.13) |
| Rate of picking the option listed first | 50.0% (49.8–50.3) |

Swapping the order changes the route more often than repeat noise does, but by under one point (about 7 extra flips per 1,000 messages), and Jev shows no preference for the first option. We kept the current order. This tests routes only; the second Jev call that checks replies has not run against real Jev.

**Recovery.** We injected each fault and timed how long the controller took to disable the model.

| Fault | Time to disable | What customers saw |
|---|---|---|
| Any fault, mocks | ~6 requests (~3 s) | no false alarms |
| Outage, bad output, wrong intent (real) | 8.5–12.7 s | no 503 errors |
| Hang (real) | 186 s | ~31 s waits |
| Hang after fix (mocks) | ~19 s | not yet run on real |
| One GPU server lost | none needed | median 481 → ~810 ms |
| Jev outage (simulated) | 5 requests | no errors |

Time to disable is how long the controller took to take the model out of service; the Jev row is requests until the breaker opened. For the hang we added a 6 s per-call limit and a rule that disables a model after three timeouts in a row.

## What our testers told us

Homework 3 testers filed a handful of issues, and we sorted each into fixed, stated limit, or later work. The chat and an unsent draft disappeared on refresh, so the browser now keeps them, and we added a character counter, a short note on what the confidence score means, and a list of topics the bot covers. Testers asked for a login; we closed that as a stated limit, because the server stores no messages and each one stands alone, so there is no per-user data to protect. They pointed out we were serving plain HTTP. HTTPS support is now built, although the test deployment still runs on plain HTTP. A message with two questions got only one answer, because Banking77 gives each message one label. The gateway still answers one of them, but now notices the second and asks the customer to send it as its own message. Testers also wanted a way to rate answers, and replies now have thumbs up and down. We kept testers on the real Jev from the start, accepting a paid call per message, and moved them to the real Qwen models on December 2, so their feedback was about the system we actually describe.

## Analysis and reflections

The decision that paid off most was building the monitoring loop against mocks first and then running every fault against the real models. It is also how we found our worst problem. The hang had only ever been run on a mock, and on the real model it was fifteen times slower to catch than any other fault. No single setting was wrong. A 30 s budget for the first attempt, a controller that waited for five finished calls, and a monitor that only counted finished calls combined into three minutes of slow service. The lesson we took away is that a monitor must not depend on the thing it watches to finish.

Building replies from approved cards was the other good call. It turned a whole class of model failures, such as invented facts or off-topic text, into at worst a wrong but approved answer. It also made format failures easy to count, which is what exposed how much the first runs were losing.

Some results were humbling. Routing adds only three points, and the model's own confidence is close to useless as a signal. The probe is the most promising result we have, but it is one model on one dataset, and Banking77's labels are known to be noisy. Live testing also turned up gaps we had not planned for. When Postgres went down, customers still got answers, but none of those requests were saved. The small vLLM server could not restart on its own while the large one held the GPU's memory. And when we measured the semantic monitor's baseline (healthy models disagree with Jev on about 38% of messages), it became clear that at our default margin it would eventually flag a healthy model, so its automatic actions stay off.

If we started again, we would run every fault on the real models in the first week, set time limits from measured traffic rather than a single evaluation run, and agree on the evaluation set and how it is graded before building the monitors. Most numbers here come from single runs, and our 300-message fresh test set is still waiting for a human relabel, so we treat the results as evidence, not proof. Still, the core claim holds up under testing: when a model breaks, the gateway notices and routes around it within seconds for most faults, and customers keep getting approved answers.
