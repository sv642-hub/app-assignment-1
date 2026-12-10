# Jev order bias: from class result to portfolio piece and startup plan

Dec 10, 2026 · Verness Chin

## Summary

The current result is a clean, well-measured null: on 1,989 Banking77 messages, swapping the order of two options changed Jev's answer 2.0% of the time for routing and 3.6% for the reply check, only 1.3 to 2.5 points above its own same-order noise, and it picked the first option 50.2% and 49.4% of the time. That is a real finding, but a small one, because two well-separated options are an easy task for a judge.

The plan has three layers, each built on the last (v2 also has a follow-on experiment, v3, where Jev picks a skill or tool from a list of 4 to 16):

1. **Experiment v2.** Make the task hard enough that bias can show: 4 options, near-tie items, standard position-bias benchmarks, prompt variants, and then measure how much order-shuffling, ensembling and calibration buy back per dollar.
2. **Portfolio piece.** Package v2 as an open-source audit tool (`judge-audit`), a public leaderboard of judge models, a short paper or arXiv preprint, and a live demo inside Forseti's Jev screen.
3. **Startup.** A reliability and bias-audit layer for LLM judges and routers, sold to teams that already use LLM-as-a-judge in evaluation or production routing. This space is crowded and well funded, so the plan names a narrow wedge and is blunt about the odds.

| Run (Dec 2–3, 2026) | Flip rate | Same-order noise | Flip minus noise (95% CI) | First-position rate |
| --- | --- | --- | --- | --- |
| Routing (message only) | 2.0% | 0.75% | 1.3% (0.8 to 1.8) | 50.2% |
| Reply check, route question | 3.6% | 1.0% | 2.5% (1.9 to 3.3) | 49.4% |
| Reply check, fit question | 0.65% | 0.38% | 0.28% (0.03 to 0.58) | 50.1% |

Source: `jev_order_1202_summary.json` and `jev_order_reply_1202_summary.json` in the project files; 7,956 calls per run, all answered.

## Experiment v2: make the task hard enough for bias to show

The published work says position bias grows as the options get closer in quality: [Judging the Judges](https://arxiv.org/html/2406.07791v9) (15 judges, 22 tasks, over 150,000 instances) found the quality gap between candidates is the main driver of position consistency. Two Banking77 options of "standard" versus "complex" are far apart, so a near-null was expected. v2 moves the test into the region where bias lives and then asks a question the literature answers less often: which mitigation pays for itself.

### Questions, written down before the runs

- **H1.** With 4 options, Jev's pick depends on position more than with 2 (position consistency below 90%, against 98% today).
- **H2.** Bias grows as the gap between the best and second-best option shrinks.
- **H3.** Part of the bias is the option label (A/B/C/D), not the slot, as [Zheng et al.](https://arxiv.org/abs/2309.03882v4) found for multiple-choice; swapping labels for numbers or names changes it.
- **H4.** Disagreement across rotations predicts a wrong answer, so it can work as a free confidence signal for the router.

### Task sets

| Set | Options | Why it is in | Gold answer |
| --- | --- | --- | --- |
| Banking77 confusable intents | 4 intents per message: the gold one plus the 3 the small Qwen model confuses it with most | Our own domain, and a direct upgrade of the current test | Banking77 label |
| [RewardBench 2](https://arxiv.org/abs/2506.01937v1) | 4 completions: 1 correct, 3 rejected; chance is 25% | Standard 4-way judge benchmark, six subsets including Ties | Built in |
| [JudgeBench](https://arxiv.org/abs/2410.12784) | 2 responses, hard pairs in knowledge, reasoning, math, code | Strong judges score near chance, so bias has room to act | Built in |
| MT-Bench human judgments | 2 responses with human votes | The set the position-bias papers use, so our numbers compare directly | Human vote |

### Design

- **Rotations, not random orders.** Each 4-option item runs in its 4 cyclic rotations, so every option sits in every slot once (a Latin square). A fifth call repeats one rotation to measure same-order noise, exactly as in the current runs. A 200-item subset gets all 24 orders.
- **Label formats.** A/B/C/D, 1/2/3/4, option names only, and the current TypeSafe option format. This separates slot bias from label bias (H3).
- **Prompt variants** (the first prompt work on Jev): the current prompt; reason-before-answer; a rubric per option; an explicit "the order of options is random" line; and options in a JSON list instead of prose.
- **Judges.** Jev, Qwen3-1.7B and Qwen3-4B on our own vLLM host (they return logprobs, which calibration needs), and one or two frontier API models as a reference.

### Metrics

Keep the four already in `evaluate_jev_order.py` (flip rate, same-order disagreement, their difference, first-position rate) and add:

- **Position consistency** over all rotations, and the per-slot pick rate against 25%.
- **Bias by quality gap**, with the gap from gold labels or the large model's score margin.
- **Accuracy against gold**, since a judge can be order-stable and still wrong.
- **Cost per correct pick** for each mitigation: calls, tokens and p95 latency.

Every number gets a paired bootstrap interval, as now. No message or reply text is saved, as now.

### Mitigations, ranked by cost

| Mitigation | Extra calls | What it does | Source |
| --- | --- | --- | --- |
| Prompt fix (random-order line, JSON list) | 0 | Cheapest possible fix; often small | This study |
| Prior debiasing (PriDe-style) | about 0 after a small calibration set | Estimates the model's prior for each label on a few permuted items, then removes it; needs logprobs | [Zheng et al.](https://arxiv.org/abs/2309.03882v4) |
| Shuffle and vote | k − 1 (k = 2 to 4) | Asks in k rotations and takes the majority | [Wang et al.](https://arxiv.org/abs/2305.17926v2), balanced position calibration |
| Disagreement to escalation | k − 1, only on uncertain items | Escalates to the large model or a human when rotations disagree; spends extra calls only where they matter | New for routers (H4) |
| Judge ensemble | 2 to 3 judges | Votes across different models | Common practice |

The headline output is one chart: accuracy against cost per item for each mitigation, with the frontier marked. That chart is what a hiring manager or a buyer remembers.

### Size and budget

The current runs used about 3,100 to 3,300 tokens per Jev call. A first pass of 300 items per set, 5 calls each, 2 prompt variants and 4 sets is 12,000 Jev calls, about 40 million tokens, roughly three times one December run. With 300 items, each slot's pick rate has a standard error near 1.3 points, enough to see a 5-point lean. Run the free Qwen judges on everything first, then spend Jev calls only on the variants that matter. Jev's per-token price is an open question to check before the run.

## Experiment v3: Jev picks the skill or tool

Routing between two models is the easy case. The more useful task is the one agents face all day: **given a message and a list of 4 to 10 or more skills or tools, pick the right one.** It is a real router job, it gives Jev many options instead of 2, and tool-selection bias is an active research topic: [BiasBusters](https://arxiv.org/html/2510.00307v1) studies bias in which tool an LLM picks, and [Tool Preferences in Agentic LLMs are Unreliable](https://arxiv.org/pdf/2505.18135) looks at how tool descriptions steer the choice. We have not checked how much of this work covers list order for a routing judge, so the first step is a short literature pass; that check is part of the plan, not a finding.

### Questions, written down before the runs

- **H5.** Jev's pick depends on where the correct skill sits in the list, and the dependence grows with list size (4, 8, 12 skills).
- **H6.** Bias is worse when two skills have overlapping descriptions (for example "card lost" and "card stolen").
- **H7.** Jev prefers skills whose descriptions are longer or sound more confident, apart from position (description-framing bias).
- **H8.** Disagreement across shuffled lists flags a wrong pick (the same signal as H4, now with many options).

### Task sets

| Set | Skills in the list | Gold answer |
| --- | --- | --- |
| Banking skills (own domain) | Each Banking77 intent becomes a skill with a one-line description ("freeze or replace a lost card"). Lists of 4, 8 and 16: the gold skill, its closest confusable skills, and random fillers. Add a "none of these" skill to test abstaining. | Banking77 label |
| Gateway skills | The gateway's real actions as skills: answer from policy card, escalate to the large model, hand off to a human, refuse, ask a clarifying question | Hand-labelled on 200 messages by two team members |
| Public tool-selection benchmark | One or two public tool-retrieval or function-calling sets (pick after the literature pass) | Built in |

### How to shuffle the option order

- **Cyclic rotations for small lists.** For 4 skills, run the 4 rotations, so the gold skill sits in each slot once. A fifth call repeats one order to measure same-order noise, as in the current runs.
- **Seeded random permutations for long lists.** For 8 and 16 skills, 24 cyclic or random permutations per item is too costly. Draw k = 8 permutations from a fixed seed, **balanced so the gold skill lands in each slot about equally often** (a Latin-square design, not plain random draws, otherwise slot counts drift and add noise). Store the seed and the permutation index, never the text.
- **Position and identity kept apart.** Log the gold skill's slot and its skill id on every call, so a result can be sliced by slot (position bias) or by skill (skill preference) without a rerun.
- **Name and ID swaps.** Run each list with skill names visible, with opaque ids (`skill_7`), and with descriptions only, to separate a preference for a name from a preference for a slot.
- **Held-out description edits.** For H7, rewrite one skill's description longer or more assertive with its meaning unchanged, and see if the pick moves.

### Metrics

The v2 metrics carry over (flip rate, same-order disagreement, their difference, accuracy against gold, bootstrap intervals), plus:

- **Pick rate by slot** against 1/n, and **accuracy by gold slot** (the "lost in the middle" curve, if there is one).
- **Position consistency** over the k permutations.
- **Skill-level stability:** share of permutations where the pick is unchanged, per item.
- **Abstention quality:** how often "none of these" is picked correctly and incorrectly.
- **Accuracy against list size**, and **cost per correct pick** for shuffle-and-vote and disagreement-to-escalation (k calls against 1).
- **Description-framing effect:** change in pick rate after the description edit in H7.

### How it fits the product and the pitch

- **Gateway:** a skill picker is a router with more branches. If H8 holds, Jev's disagreement across shuffled lists could decide when the gateway escalates to the large model, which is the router version of the confidence signal already used for token confidence.
- **Portfolio:** the leaderboard and `judge-audit` gain a "tool and skill selection" track, which is the topic hiring managers at agent companies ask about. One chart: accuracy and position consistency against list size, with and without shuffle-and-vote.
- **Startup:** it widens the product from judges to **any automated pick among options**: judges, routers, and agent tool choosers. A runtime guard that shuffles options and escalates on disagreement is the same code for all three, and "agents choose tools unreliably, here is the audit" is a clearer pitch than "judges have position bias". Whether buyers pay for it is still untested.

### Budget and next steps

Start with the free Qwen3-1.7B and Qwen3-4B judges on all lists. A Jev pass of 300 items, 3 list sizes and 5 calls each is 4,500 calls, below one December run (7,956), but prompts grow with the list, so check token counts and Jev's price first.

- [ ] Short literature pass on list-order bias in tool selection; cite what is found.
- [ ] Write skill descriptions for the Banking77 intents and build the 4, 8 and 16 skill lists with a fixed seed.
- [ ] Extend `evaluate_jev_order.py` to take n options and a permutation schedule.

## Portfolio piece: four artifacts from one study

The story that stands out is not "LLM judges are biased"; that has been published since 2023. It is: **we measured our production router's judge carefully, found it almost unbiased on the easy task, then found where it breaks and which fix is worth paying for.** Honest nulls plus a cost frontier read as senior work. Each artifact below reuses the same runs.

| Artifact | What it is | Why a reviewer cares | Effort |
| --- | --- | --- | --- |
| `judge-audit` (open source) | A Python CLI and library: point it at any judge (OpenAI-style endpoint or a Python function) and a dataset; it runs rotations, a same-order repeat, and the mitigations, then prints a report card with bootstrap intervals. A pytest plugin fails CI when position consistency drops below a set bar. | Shows you ship tools other people can use, not only notebooks | 2 weeks; much of it already exists in `evaluate_jev_order.py` |
| Judge bias leaderboard | A Hugging Face Space ranking 10 to 15 open and API judges on position consistency, label bias and accuracy across the four task sets, rerun when new models ship | Public, linkable, and it keeps getting traffic after launch | 1 week after the tool |
| Preprint | 6 to 8 pages on arXiv, aimed at an evaluation workshop. Working title: "Order disagreement is a free uncertainty signal for LLM routers" (H4 plus the cost frontier, in a live gateway) | The part that is new; a citable result | 2 weeks |
| Live demo | Forseti's Jev screen shows rotation agreement per request, and a new Chaos mode scenario injects an order-biased judge so viewers watch the controller catch it | A 2-minute video that runs the whole system end to end | 1 week |

A blog post ties them together. Working title: "We tried to catch our LLM judge playing favorites. It didn't, until we made the task hard." Lead with the chart of accuracy against cost.

### Turning it into interviews

- **Target roles:** ML evaluation or applied scientist, AI reliability or ML platform engineer, and solutions engineer at the evaluation companies in the next section, which all sell judge-based scoring.
- **Resume line:** "Designed a paired, pre-registered position-bias study of a production LLM router (7,956 calls per run, bootstrap CIs); built an open-source audit tool and leaderboard; showed rotation disagreement flags errors at X% precision for Y% extra cost." Fill X and Y only after v2 runs.
- **Distribution:** post the leaderboard and preprint in the same week; send them to the authors of the papers cited here, who often share follow-up work.

### Before publishing

- [ ] Agree with Jackson, Pavlos and Sebastian how the team project is credited, and who is an author.
- [ ] Check TypeSafe's terms before naming Jev in public benchmark results; if unclear, report Jev anonymously and name only open models.
- [ ] Keep the rule from the repo: no message or reply text in any released file.

## Startup: an assurance layer for automated AI decisions

As a company, "position-bias checking" is a feature that any evaluation platform can copy in a sprint. The version that can raise past Series A is wider: **independent assurance for every decision an LLM makes on its own, starting with judges and routers in regulated finance.** Forseti, the Norse god who settles disputes, is already a fitting name.

### Product, in the order it would ship

1. **Audit.** `judge-audit` as a paid report: position, label, length and self-preference bias, accuracy against the customer's own gold set, with a signed method. Sold as a fixed-fee engagement.
2. **Runtime guard.** An SDK or gateway plugin that wraps each judge or router call, runs extra rotations only when the first answer looks uncertain, calibrates, and escalates the rest. Priced per million judged decisions.
3. **Continuous monitoring.** Alerts when a vendor's model update shifts the judge's bias or accuracy, with an audit trail for model risk reviews. Priced per seat plus volume.

**Why finance first:** banks already validate every model that makes decisions, under model risk rules such as the US Federal Reserve's SR 11-7 guidance, and LLM judges and routers are new models they must validate. The project's Banking77 roots make that a credible first story. This wedge is an assumption to test with design partners, not a finding.

### The market as of December 2026

The evaluation and observability market is funded and consolidating fast. [Gartner](https://www.gartner.com/en/newsroom/press-releases/2026-05-12-gartner-predicts-40-percent-of-organizations-deploying-ai-will-use-ai-observability-to-monitor-model-performance-by-2028) predicts that by 2028, 40% of organizations deploying AI will use dedicated observability tools to monitor model performance, bias and outputs.

| Company | Latest event | Date | What it means for us | Source |
| --- | --- | --- | --- | --- |
| Arize AI | Acquired by Dynatrace for $915M (about $815M cash) | Announced Aug 13, 2026 | The best outcome so far for a pure eval and observability company was a sale after Series C | [Dynatrace](https://www.dynatrace.com/news/press-release/dynatrace-to-acquire-arize/) |
| Patronus AI | $50M Series B led by Greenfield Partners; $70M raised in total; now builds simulated worlds to stress-test agents | Jun 25, 2026 | Moved from judge models toward simulation | [TechCrunch](https://techcrunch.com/2026/06/25/patronus-ai-lands-50m-to-build-digital-worlds-that-stress-test-ai-agents/) |
| OpenRouter | $113M Series B led by CapitalG, about $1.3B valuation reported; 100 trillion tokens a month | May 26, 2026 | Routers are big; they are partners or buyers, not rivals | [TechCrunch](https://techcrunch.com/2026/05/26/openrouter-more-than-doubles-valuation-to-1-3b-in-a-year) |
| Galileo | Acquired by Cisco | Announced Apr 9, closed May 22, 2026 | Large security and network vendors are buying this category | [Cisco](https://blogs.cisco.com/news/cisco-announces-the-intent-to-acquire-galileo) |
| Promptfoo | Acquired by OpenAI | Mar 9, 2026 | Labs buy testing tools to make agents trustworthy | [TechCrunch](https://techcrunch.com/2026/03/09/openai-acquires-promptfoo-to-secure-its-ai-agents/embed/) |
| Braintrust | $80M Series B led by ICONIQ at $800M; customers include Notion, Replit, Ramp | Feb 17, 2026 | The independent leader; would add bias checks itself | [SiliconANGLE](https://siliconangle.com/2026/02/17/braintrust-breaks-80m-series-b-funding-round-become-observability-layer-ai/) |
| Langfuse | Acquired by ClickHouse; stays open source | Jan 2026 | Open source plus a data platform buyer is a known path | [Langfuse](https://langfuse.com/blog/announcing-acquisition) |
| Judgment Labs | Series A; Lightspeed invested; founded 2025 | 2026 | A direct, recent competitor in agent evaluation | [Lightspeed](https://lsvp.com/company/judgment-labs/) |
| Atla | Builds Selene, an LLM-as-a-judge model | 2025 | Sells a better judge; we would audit any judge, theirs included | [Hugging Face](https://huggingface.co/blog/AtlaAI/selene-1-mini) |

The gap these companies leave: they use LLM judges to score other models, but few sell an independent check of the judge itself, and none we found leads with routing decisions in regulated industries. That gap is real but narrow, and every name above could close it.

### Milestones and metrics by round

The round sizes and revenue bars are common venture rules of thumb for B2B software, not sourced figures; they move with the market.

| Round | When | Raise | What must be true to raise it |
| --- | --- | --- | --- |
| Pre-seed or seed | Months 0–12 | $1.5M–$3M | `judge-audit` above 2,000 GitHub stars; leaderboard cited by others; preprint out; 5 design partners, 2 of them banks or fintechs; 2 paid pilots; $100K–$300K ARR |
| Series A | Months 12–30 | $10M–$20M | $1.5M–$3M ARR, growing about 3x a year; net revenue retention above 120%; runtime guard in production at 15 or more customers; a validation report accepted by one bank's model risk team |
| Series B | Months 30–48 | $40M–$80M | $10M–$15M ARR, growing 2.5–3x; repeatable enterprise sales; integrations sold through gateways and eval platforms; SOC 2 and ISO/IEC 42001; product covers all judge failure modes and agent actions |
| Series C | Months 48–72 | $100M or more | $30M–$50M ARR, growing about 2x; the assurance method used by outside auditors; several regulated verticals (banking, insurance, health); international customers |

In 2026 the pattern in this category was acquisition around Series B or C, not independent growth to Series C and beyond. Plan for both endings: build toward Series C, and keep the product easy to plug into a buyer such as a gateway, an observability vendor or a lab.

## Risks, honest odds, and the next two weeks

The portfolio plan is low risk and worth doing whatever the v2 result is. The startup plan is high risk: most seed-stage companies never raise a Series A, and this category is crowded with companies that have raised tens of millions or been bought by large vendors.

| Risk | How likely | What would show it early | Response |
| --- | --- | --- | --- |
| v2 also finds little bias in Jev | Medium | Qwen judges stable on 4 options in week 1 | Still publish: a careful null plus the cost frontier is useful. Lead with H4 and the open-model judges |
| Feature, not a company | High | Design partners want a report once, not a subscription | Push the runtime guard and monitoring early; test willingness to pay before raising |
| Incumbents add the same check | High | Braintrust, Arize or Patronus ship a position-bias metric | Stay independent and vendor-neutral (audit their judges too); go deep on regulated finance |
| Bias shrinks as models improve | Medium | Frontier judges score near 100% position consistency on the leaderboard | Widen to other failure modes: label bias, length, self-preference, agent actions |
| Bank sales cycles are long | High | Pilots stall past 6 months | Pair banks with faster fintechs; sell the audit first, since it needs no integration |
| Team and IP | Medium | Disagreement over who owns the class project's code or results | Settle credit and ownership in writing before any public release or company |

### Next two weeks

- [ ] Pull the 3 most-confused intents per Banking77 class from the existing small-model eval runs, and build the 4-option set.
- [ ] Extend `evaluate_jev_order.py` to 4 rotations plus a repeat, and add position consistency and per-slot pick rate.
- [ ] Run Qwen3-1.7B and Qwen3-4B on all four sets (no Jev cost); decide which Jev runs are worth paying for.
- [ ] Check Jev's per-token price and TypeSafe's terms on publishing results.
- [ ] Agree on credit with the team.
- [ ] Talk to 5 people who run LLM judges in production, 2 of them in finance, and ask what a wrong judge has cost them.

### Sources

Papers: [Judging the Judges](https://arxiv.org/html/2406.07791v9) · [Large Language Models Are Not Robust Multiple Choice Selectors](https://arxiv.org/abs/2309.03882v4) · [Large Language Models are not Fair Evaluators](https://arxiv.org/abs/2305.17926v2) · [RewardBench 2](https://arxiv.org/html/2506.01937v1) · [JudgeBench](https://arxiv.org/abs/2410.12784).

Market: company and press pages linked in the market table, opened on December 10, 2026. Background on the trust problem in evaluation startups: [The Deep Feed](https://www.thedeepfeed.ai/posts/2026-06-25-agent-eval-startups-metric-nobody-trusts/).
