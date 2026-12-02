# Linear probe

The probe reads Qwen3-1.7B activations and estimates whether the model's output is correct. Under the proposed label (see "Proposed decisions"), that means whether it classified the message's intent correctly, and reply quality would stay with the format checks and the judge. The probe has to beat the model's own token-probability confidence on the dev set (see "Probe gate" in `docs/TEAM_PLAN.md`). Until it does, it stays out of the live system.

**Status: the gate passed on 2026-11-30, offline** (see "Result"). `src/app_assignment_1/probe.py` holds the gate, `src/app_assignment_1/probe_modellens.py` reads real activations with ModelLens, and `scripts/probe_gate.py` runs the gate on them (see "Running the gate"). `scripts/run_probe.py` (#181) runs the activation smoke test and a smaller gate recipe (see "Which runner"). The probe is not in the live system, the gateway imports none of these modules, and the gateway's escalation still uses token confidence.

## How it fits together

1. `ProbeExample` holds a prompt, a reply, a correct/wrong label and the token confidence. Its fields are strict: `correct` must be a real `True` or `False`, and `token_confidence` a number from 0 to 1, not `True` or a string. A prompt that is empty after `normalize_prompt` is rejected. `GateRunInfo` and `GateReport` are strict in the same way, and `GateRunInfo` strips its strings, so whitespace alone counts as empty.
2. An `ActivationExtractor` turns each prompt and reply into one vector. `MockActivationExtractor` uses hashes, so it carries no signal.
3. `train_probe` fits a logistic regression, giving a `LinearProbe`. `LinearProbe.score` gives a probability, and `LinearProbe.logit` gives the log odds before the sigmoid.
4. `run_gate` compares both scores on the dev set with `auroc`. It ranks the probe by logit, not probability: the sigmoid rounds to exactly 1.0 once the logit passes about 37, which would turn different outputs into ties. AUROC only uses the order, so the logit gives the same result wherever the probability doesn't round. It returns a `GateReport` with both AUROCs, the interval on their difference, the interval on the probe's own AUROC, and a `GateRunInfo`: the model, layer, pooling, token confidence method and dataset version.

## Pass rule

The probe passes only if all three of these hold (`gate_passes`):

- The activations are real, so a mock run can never pass. `mocked` is true for any report built on mock activations.
- The 95% interval on the AUROC difference (probe minus token confidence) stays above zero. `auroc_difference_interval` gets this from a paired bootstrap: 2,000 resamples with a fixed seed, using the same examples for both scores and resampling each class on its own.
- The 95% interval on the probe's own AUROC stays above 0.5 (`probe_auroc_low` > 0.5). Without this, a broken extractor that returns the same vector every time scores exactly 0.5 and would pass whenever token confidence ranks worse than chance. The interval comes from the same bootstrap, run against a constant score, whose AUROC is always 0.5.

`GateReport` checks this rule when a report is built or loaded with `model_validate_json`: it rejects a report where `passed` disagrees with the rule, or where an interval's low end is above its high end. The report is frozen, so its fields cannot be changed afterwards. `model_construct` skips all checks, so do not use it for reports.

`run_gate` compares prompts after `normalize_prompt`, so it does not depend on how the dev split was cleaned. `normalize_prompt` applies Unicode NFKC, drops invisible characters, ignores case and collapses whitespace. The invisible characters it drops are format characters (such as zero-width spaces, byte order marks and soft hyphens), control characters other than whitespace, variation selectors, the combining grapheme joiner, Hangul fillers and the blank braille pattern. This list covers known cases, not every possible one. Look-alike letters from other scripts (such as Cyrillic "о" for Latin "o") and paraphrases are not caught. After normalizing, `run_gate` raises an error if:

- a prompt appears in both sets, because it would inflate the probe's score;
- a prompt appears twice in the same set, because the bootstrap and the 20-per-class check would count the copies as independent examples. In synthetic no-signal runs reported in the review of #62 (not rerun here), one wrong prompt copied 20 times passed the old gate in 37.4% of runs.

`train_probe` raises an error if the training set has only one class. `auroc` and `auroc_difference_interval` raise an error for a score that is NaN or infinite. A NaN used to make `auroc` loop forever, because NaN never equals itself.

`run_gate` also raises an error if the dev set has fewer than 20 correct or 20 wrong examples, because the interval is overconfident on small or lopsided dev sets. The number 20 is a judgment from the simulation below, not a published threshold.

`scripts/probe_false_pass.py` measures how often the gate passes when neither score carries any signal (uniform random scores, seeds 0 onward). If an interval behaves, it should clear zero in about 2.5% of runs. These are simulations of the gate's statistics, not results on any model:

| Dev set (correct, wrong) | Condition | Runs | Passed |
|---|---|---|---|
| 20, 20 | Full rule | 4,000 | 0.95% |
| 20, 20 | Difference interval only (the old rule) | 4,000 | 3.15% |
| 20, 20 | Probe-above-chance interval only | 4,000 | 2.35% |
| 100, 20 | Full rule | 4,000 | 1.12% |
| 100, 3 | Full rule | 2,000 | 4.90% |

The standard error is about 0.2 to 0.3 points at 4,000 runs and 0.5 at 2,000. So at the floor, the difference interval alone passes slightly too often, about 3% against 2.5%, which matches the review of #62. The full rule passes less often, because both intervals must clear zero. The worst case is token confidence ranking below chance: then only the probe-above-chance interval matters, at about 2.35%. A lopsided set like 100 and 3 passes about twice as often as it should, even under the full rule, which is why the floor exists. To rerun one row: `uv run python scripts/probe_false_pass.py --correct 20 --wrong 20 --runs 4000 --condition difference`.

## Live escalation (token confidence for now)

The gateway can already escalate a message from the small model to the large one when the small model looks unsure (`confidence.py`, README "Escalation"). It is off by default. Today the score is token confidence: the joint probability of the intent label's tokens, from vLLM's logprobs. These are raw probabilities, before the JSON schema constrains the output, as vLLM returns them by default. The probe would replace that score only if it passes the gate below. The 0.5 threshold is a placeholder until the escalation curve on dev data picks one.

## Collecting the dev data

The probe trains on the small model's replies to the `train` rows of `data/banking77_split.csv` (7,960 messages) and is judged on the `dev` rows (1,989). The two never share a message: `run_gate` refuses a prompt in both. For each message it needs the gold intent, whether the reply was correct, the token confidence, and the reply exactly as vLLM generated it. `scripts/run_eval.py` saves all four with `--save-completion`; run it once per split (shown for `dev`; use `--split train --out eval/train-small-completions.jsonl` for train):

```bash
export VLLM_API_KEY="$(cat ~/.vllm_api_key)"
uv run python scripts/run_eval.py run --target small \
    --base-url http://GPU_PRIVATE_IP:8001 --dataset-csv data/banking77_split.csv \
    --split train --save-completion --out eval/train-small-completions.jsonl
uv run python scripts/run_eval.py run --target small \
    --base-url http://GPU_PRIVATE_IP:8001 --dataset-csv data/banking77_split.csv \
    --split dev --save-completion --out eval/dev-small-completions.jsonl
```

Each item then has `completion`, the raw output, and `completion_tokens`, the text of each generated token from vLLM's logprobs. These hold reply text, so keep the files out of git: `.gitignore` skips any `*completions*.jsonl`. The earlier dev runs (for the escalation threshold) were made without this option. The dev split was run again with it on 2026-11-30, on the CPU instance: 1,989 messages, accuracy 0.525 (95% CI 0.503 to 0.547), no format failures and 3 failed calls. The 1,986 other replies each have a completion whose tokens join back to it exactly, plus `<|im_end|>`.

## Reading real activations with ModelLens

[ModelLens](https://github.com/SebastianVillalobosAlva/ModelLens) is Sebastian's interpretability toolkit. It captures a PyTorch model's layer outputs with forward hooks, and it supports Qwen3. It also has its own linear probes (`modellens.analysis.probing`: `train_probe`, `probe_sweep`, `apply_probe`), which help with exploring, for example choosing a layer with `probe_sweep`.

`src/app_assignment_1/probe_modellens.py` uses it for the real extractor, `ModelLensExtractor`. The extractor captures one Qwen3 decoder layer (`model.layers.N`) and supports three pooling modes. `last` keeps the final token, `mean` averages over all tokens, and `intent_last` stops at the final intent-label token (used by `run_probe.py`). `read`, used by `probe_gate.py`, takes several layers and positions in one pass (see the notes below). It rebuilds the text the way vLLM builds it for the gateway: the gateway's system prompt (`gateway_system_prompt`, from the same labels and policy cards), the customer message, the chat template's generation prompt, and then the reply. Nothing follows the reply, so `last` lands on the reply's final token, today the closing `}` of the JSON, not on the template's closing tokens. Pass the reply exactly as the model generated it (the raw completion, including any thinking block), so the tokens match. `from_pretrained` defaults to the model revision vLLM serves. The gate itself stays here (`train_probe` and `run_gate` in `probe.py`), because ModelLens's probes report accuracy, while the gate compares AUROC against token confidence.

ModelLens, torch and transformers are in the optional `probe` extra, pinned to one ModelLens commit. The gateway image and CI never install it. Install it on the GPU host, or on any machine with enough memory for Qwen3-1.7B:

```bash
uv sync --extra probe
```

```python
from app_assignment_1.probe import train_probe
from app_assignment_1.probe_modellens import ModelLensExtractor

# Uses the gateway's system prompt and vLLM's model revision by default.
extractor = ModelLensExtractor.from_pretrained(layer=14, pooling="last", device="cuda")
features = [extractor.extract(e.prompt, e.reply) for e in train_examples]
probe = train_probe(features, [e.correct for e in train_examples])
```

CI runs the intent-token smoke assertions with a fake lens and tokenizer. The real smoke command above loads the pinned model and can run on GPU or CPU.

A local CPU smoke on November 30, 2026 loaded the pinned Qwen3-1.7B embedding
and decoder block 0. Two prompts produced distinct 2,048-dimensional vectors
at the final intent token. The test also confirmed that changing the reply
suffix left the causal prefix unchanged. The full gate on real vLLM captures
ran with `scripts/probe_gate.py` (see "Result").

Notes:

- The vector is the raw layer output. For the last layer, that is before the final norm, so it differs from the last entry of transformers' `hidden_states`.
- `last` pooling takes the final position, so pass one example at a time (as `extract` does), not a padded batch.
- `mean` averages over every token the model read, and the gateway's system prompt is most of them (about 7,500 characters, against a reply of about 100). The system prompt is the same for every request, so `mean` mostly measures it. A `mean` over the reply alone needs the reply's token offsets, like the intent-label position, and is not built.
- The prompt and the reply are tokenized separately and their IDs joined, the way vLLM saw them, so no token merges across the boundary. Re-encoding the reply text can still differ from the tokens the model actually generated. `run_probe.py`'s gate verifies saved vLLM token boundaries against local tokenizer offsets through the last intent token on every included example. End-of-turn tokens are outside this prefix.
- The template must render the same text vLLM rendered. `CHAT_TEMPLATE_KWARGS` holds the `chat_template_kwargs` the backend sends, and a test compares the two. The backend turns Qwen3's thinking off (`enable_thinking: False`), so the extractor does too.
- `extract_positions` reads several layers in one pass, at two positions: `last` (as above) and `label`, the last token of the intent value, the proposed primary position. It finds that token by decoding the reply's tokens one prefix at a time until the decoded text reaches the end of the value, so it needs no offset mapping. A reply with no intent value has no `label` vector.
- Record the model revision, layer and pooling in `GateRunInfo`.

## Running the gate

`scripts/probe_gate.py` runs on the GPU host with the probe extra, after both completions files are there (copy them from the CPU instance over the private network; they hold reply text, so never into git). Qwen3-1.7B needs about 3.5 GiB of GPU memory, and the two vLLM servers leave under 0.5 GiB free (`compose.gpu.yml`), so stop `vllm-large` first and start it again afterwards (note both in `docs/DEPLOYMENT.md`).

```bash
uv sync --extra probe
uv run python scripts/probe_gate.py extract eval/train-small-completions.jsonl \
    --device cuda --out data/cache/probe/train.npz
uv run python scripts/probe_gate.py extract eval/dev-small-completions.jsonl \
    --device cuda --out data/cache/probe/dev.npz
uv run python scripts/probe_gate.py gate data/cache/probe/train.npz \
    data/cache/probe/dev.npz --out eval/probe-gate.json
```

`extract` checks that the completions file is a real small-model run with `--save-completion` on the same split file (its SHA-256), and that its system prompt is the one this checkout builds: by the run's `system_prompt_sha256`, or for older runs without it by `option_set_version`, which covers the labels but not the policy cards. Otherwise it stops and asks for the run's commit. It skips failed calls, and saves layers 4, 8, 12, 14, 16, 18, 20, 22, 24 and 27 (`--layers` to change) at both positions as float16, with each row's number, label and token confidence. The `.npz` holds no text; `data/cache/` is ignored by git. It also counts the replies whose re-encoded tokens differ from the ones vLLM generated (the token check above) and prints a warning if any do.

`gate`, with the `label` position by default:

1. Refuses unless the first file is the `train` split and the second `dev`, both were served as `qwen3-1.7b` (the small model in `config/backends.json`), and both have the same prompt hash and option set. vLLM reports only the served name, so the weights' revision is not checked; the result says so (`served_revision`).
2. Drops replies without an intent value, rows with an infinite activation (a float16 overflow, counted apart as `non_finite`), later copies of a repeated prompt, and train prompts that are also in dev, and counts each.
3. Picks the layer and the L2 penalty (0.001, 0.01, 0.1 or 1) by 5-fold stratified cross-validation AUROC on train only (`probe_fit.choose_layer`).
4. Runs `run_gate` once on dev with that layer, fitting the probe with `probe_fit.fit_probe`: logistic regression in numpy, on standardized features, folded back to the raw vector.
5. Runs the same gate again without the replies the model called `unknown` (see "Proposed decisions"). If that leaves too few of a class, it records why instead.

The output JSON has both `GateReport`s, the cross-validation table, the counts of what was dropped, and what `extract` recorded. Only the primary report decides the gate. Token confidence is the one score the gateway uses today (the joint probability of the intent label's tokens), not the strongest of the candidates listed below; the other candidates are not saved by the dev run.

## Result

Run on 2026-11-30: Qwen3-1.7B at the revision vLLM serves, activations at the intent label's last token, trained on the 7,958 usable `train` replies and judged once on the 1,986 usable `dev` replies. The full output is `docs/probe_gate_2026-11-30.json` (numbers only).

| | Probe AUROC (95% CI) | Token confidence AUROC | Difference (95% CI) | Passed |
|---|---|---|---|---|
| Primary: all replies | 0.981 (0.976 to 0.986) | 0.681 | 0.276 to 0.323 | yes |
| Without replies the model called `unknown` (1,779 dev) | 0.976 (0.969 to 0.982) | 0.724 | 0.230 to 0.276 | yes |

- **Layer:** 16 of 0 to 27, with an L2 penalty of 0.01, both chosen by cross-validation on train (AUROC 0.980). Every saved layer from 12 to 27 scored between 0.976 and 0.980, so the choice of layer barely matters past the middle of the model.
- **Data:** the small model was right on 4,040 of the 7,958 train replies and 1,045 of the 1,986 dev replies. No reply lacked an intent value, and no prompt was repeated or shared between the sets.
- **Tokens:** 130 train and 42 dev replies re-encode to different tokens than vLLM generated, and in every one the difference starts after the intent label. The model is causal, so the label-position activations come from exactly the tokens vLLM generated.

### Controls (2026-12-01)

A second GPU pass saved two more things: the activation at the last token before the reply, and four token confidence candidates computed from the model's own logits. Its primary gate is identical to the first run's. The full output is `docs/probe_gate_2026-12-01.json`. None of these controls changes the pass rule.

- **What the model knew before it answered** (the `prompt` position, the text-only control): a probe on the last token before the reply, with its layer chosen the same way (layer 24), scores **0.868** (0.852 to 0.883) on dev. So much of the signal is already in how the model reads the message, before it writes a label. Reading at the label adds a lot: 0.868 becomes 0.981. A classifier on the message text alone (no model) is still not run.
- **Per-intent accuracy prior:** scoring each reply by its predicted intent's accuracy on train gives AUROC 0.834.
- **Within each predicted intent** (weighted by size, over the 1,533 dev replies whose predicted intent has both right and wrong replies): probe 0.955, token confidence 0.776. So the probe's lead is not just knowing which intents are usually right.
- **Token confidence candidates**, AUROC on train: the gateway's joint label probability from vLLM 0.686, the mean over the label's tokens 0.686, the joint and the lowest from the model's logits 0.670 each, and the mean over every reply token 0.533. The gateway's score ties for the strongest, so the primary gate already compares with it, and no second gate was run.
- **The two engines' label probabilities:** over the 1,986 dev replies, the median gap between the joint label probability from transformers and from vLLM is 0.00002, but 11% differ by more than 0.05 (95th percentile 0.15). Same weights and tokens; different numerics in bf16.
- **Escalation curve** (dev): escalating the lowest-scored replies, the probe sends 10.5%, 21.1%, 42.1%, 62.6% and 94.7% of the wrong replies to the large model at escalation rates of 5%, 10%, 20%, 30% and 50%; token confidence sends 8.6%, 15.8%, 30.2%, 43.5% and 64.7%. About 47% of the small model's dev replies are wrong, so up to 20% the probe is at the most possible: every reply it escalates is a wrong one.
- **Routing with Qwen3-4B** (the dev run of 2026-12-01, accuracy 0.642): on the 1,986 replies, the small model alone is right on 0.526 and the large model alone on 0.642; the best any router could do is 0.695. Escalating would fix 336 replies and break 105. Accuracy when escalating the lowest-scored replies:

| Escalated | 5% | 10% | 20% | 30% | 50% |
|---|---|---|---|---|---|
| By the probe | 0.542 | 0.562 | 0.607 | 0.644 | 0.674 |
| By token confidence | 0.537 | 0.550 | 0.567 | 0.581 | 0.607 |

  Escalating 30% of replies by the probe matches the large model answering everything (0.644 against 0.642), and 50% beats it. This replays saved answers; it is not a live measurement, and latency and cost are not counted.

The trained probe (layer 16 `label` weights and bias) is saved on the GPU host at `/media/volume/gpu-models/probe-run/data/cache/probe/probe.npz`.

What this does not show: a classifier on the message text alone is not run. The labels are Banking77's, which may be wrong on up to 14% of messages (see "Proposed decisions"); no wrong cases were checked by hand. It is one model and one split. Using the probe live would need the activations from the serving path, which vLLM does not return; that is not built.

## Which runner

Two runners exist; use `scripts/probe_gate.py` for the gate.

- **`scripts/probe_gate.py`** made the result above. It fits on every usable train reply (7,958), saves several layers and positions once (`extract`), and picks the layer and penalty by cross-validation on train. It checks the split file's SHA-256, the small target, the dataset names on both files and their option set (see `gate`).
- **`scripts/run_probe.py`** (#181) runs the real-model smoke test (two prompts give different vectors; the reply's suffix does not change the intent-token input), which `probe_gate.py` does not. Its `gate` is a smaller, pre-registered recipe: a 385-message train sample (five per intent, seed 6700), layer 14 and `intent_last` pooling, with no layer choice. It checks the split hash, a prompt fingerprint and vLLM's token boundaries. It has not been run on real captures, and its result would not replace the one above.

## Live spike (#185, option A)

Option A reads the activations from vLLM itself, with its hidden-state extraction (`--speculative-config` with `extract_hidden_states`, and `--kv-transfer-config` with `ExampleHiddenStatesConnector`), instead of a second forward pass. Before building anything, a spike checks on the dev split that it is safe and gives the same vectors. Run on 2026-12-01 (results below).

- `compose.gpu-spike.yml`: a second Qwen3-1.7B with extraction on, at layer IDs 15, 16 and 17 (the docs do not say whether IDs count from 0), bound to the GPU host's loopback at port 8003. It needs `vllm-large` stopped, for about an hour; the served `vllm-small` is not touched. Each request's states go to `/dev/shm/probe-spike` (RAM).
- `scripts/spike_hidden_states.py run` resends the saved dev run's messages through the gateway's own `VLLMBackend`, adding only `kv_transfer_params`. For each reply it reads vLLM's file, keeps the vector at the intent label's last token, and deletes the file at once. Run it again with `--no-extract` against the served `vllm-small` (a few hundred rows) as the control: how much a plain rerun moves on its own.
- `compare` reports, against the saved run and the control: identical replies, tokens and intents, and token confidence gaps; which vLLM layer ID matches transformers' `model.layers.16` (cosine similarity on rows whose reply is unchanged); the saved probe's AUROC on vLLM's vectors next to its AUROC on transformers' and token confidence's; and latency and file size.

Option A goes ahead only if extraction changes the replies no more than the control does, a layer ID matches, and the probe keeps its AUROC. Otherwise option B. To run it, on the GPU host, from the probe checkout:

```bash
mkdir -p /dev/shm/probe-spike
(cd ~/app-assignment-1 && docker compose -f compose.gpu.yml --env-file env/gpu.env -p smart-gateway-gpu stop vllm-large)
docker compose -f compose.gpu-spike.yml --env-file ~/app-assignment-1/env/gpu.env -p probe-spike up -d --wait
export VLLM_API_KEY="$(sed -n 's/^VLLM_API_KEY=//p' ~/app-assignment-1/env/gpu.env)"
uv run --extra probe python scripts/spike_hidden_states.py run eval/dev-small-completions.jsonl \
    --base-url http://127.0.0.1:8003 --out eval/spike-dev-completions.jsonl \
    --vectors data/cache/probe/spike-dev.npz
docker compose -f compose.gpu-spike.yml --env-file ~/app-assignment-1/env/gpu.env -p probe-spike down
(cd ~/app-assignment-1 && docker compose -f compose.gpu.yml --env-file env/gpu.env -p smart-gateway-gpu start vllm-large)
uv run --extra probe python scripts/spike_hidden_states.py run eval/dev-small-completions.jsonl \
    --base-url http://GPU_PRIVATE_IP:8001 --no-extract --limit 400 \
    --out eval/control-dev-completions.jsonl
uv run python scripts/spike_hidden_states.py compare eval/dev-small-completions.jsonl \
    --spike eval/spike-dev-completions.jsonl --vectors data/cache/probe/spike-dev.npz \
    --control eval/control-dev-completions.jsonl --dev-npz data/cache/probe/dev.npz \
    --probe data/cache/probe/probe.npz --out eval/spike.json
```

### Spike result (2026-12-01)

Run on the GPU host from 23:50 to 00:33 UTC: all 1,986 usable dev replies through a second Qwen3-1.7B with extraction on, with no failed reads and no file left behind, then 400 of them through the served `vllm-small` without extraction as the control. The full output is `docs/probe_spike_2026-12-01.json` (numbers only).

| | Extraction on (1,985 replies) | Control rerun (400) |
|---|---|---|
| Reply identical to the saved run | 82.4% (85.0% on the control's rows) | 88.8% |
| Intent changed | 9 (0.45%): 1 fixed, 2 broken, 6 wrong both times | 0 |
| Token confidence moved by more than 0.05 | 4.2% | 1.5% |
| Accuracy | 0.526, as saved (0.526) | 0.520, as saved on its rows |
| Latency per reply, median (p95) | 826 ms (1,194) | 392 ms (563); saved run 404 ms (565) |

- **The probe works on vLLM's own activations.** vLLM's layer ID **17** is transformers' `model.layers.16` (median cosine 0.9998), so IDs count from 1, with each naming a layer's output. The probe trained on transformers' activations, unchanged, scores **AUROC 0.980** on vLLM's against 0.979 on transformers' for the same replies, and 0.682 for token confidence. Its logits correlate at 0.991. Retraining on vLLM's activations (step 4 of #185) is not needed.
- **It works with the gateway's request.** The JSON schema, logprobs and the template are unchanged, and every reply passed the format checks. Each file's token IDs spell the reply exactly. A file holds the prompt and every generated token but the last (the end-of-turn token, which is never fed back).
- **It changes outputs slightly more than a rerun does.** 17.6% of replies differ from the saved run against 11.3% for the control. 340 of those 349 differences start after the intent label, in the reply text, but 9 intents changed, and token confidence moves more. Accuracy did not change. A likely cause, not tested: with the speculative path on, vLLM runs different kernels (it reports falling back from full to piecewise CUDA graphs).
- **It doubles latency:** median 826 ms against about 400 ms, measured around the model call, before the file is read. Not yet known whether the cause is the speculative step, the piecewise graphs or the blocking 21 MB write per request.
- **Cost:** 21 MB per request in `/dev/shm` (3 layers; one layer would be about 7 MB), about 21 ms to wait for the write and 6 ms to read it. GPU memory was 6,845 MiB against 6,673 MiB for the served `vllm-small`, within the same 0.33 share. The KV cache was 2.63 GiB against 3.15 GiB, still room for 5.4 full-length requests.

Against the rule set before the run (extraction changes replies no more than the control does), **option A does not pass as is**: the replies change somewhat more, and latency doubles. The probe itself carries over to the serving path exactly. How to move ahead is for the team to decide in #185.

## Live probe: Jev's fallback and support

The probe's role in the gateway is to back Jev up, not to replace it (`docs/architecture.yaml`). `APP_PROBE_MODE` sets it (`src/app_assignment_1/probe_live.py`):

- `off` (default): not used.
- `shadow`: after the customer has the reply, the gateway scores each small-model reply that passed the format check, in the background. The score is saved in `probe_scores` with the small model's intent and Jev's, and counted in `gateway_probe_score` by whether Jev agreed. The customer never waits for it.
- `fallback`: as `shadow`, and also when Jev is out (the rule router routed the message), the gateway scores the small model's reply on the request path, at most `APP_PROBE_TIMEOUT_SECONDS` (default 1 s). Below the threshold the large model answers too, as with escalation, even with `APP_ESCALATION_ENABLED` off. If the probe fails or times out, token confidence decides, as configured. The trace shows `probe_score` and `escalation_signal` (`probe` or `token_confidence`), and `fallback_reason` has `probe_escalation`.

**The escalation switch, at runtime.** What decides escalation can change without a redeploy, through an operator route (needs `APP_OPERATOR_TOKEN`):

```bash
curl -H "Authorization: Bearer $TOKEN" http://localhost:8080/v1/operator/escalation
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"signal": "probe", "reason": "demo"}' http://localhost:8080/v1/operator/escalation
```

- `signal`, for every small-model reply: `off` (never escalate; a low token score still counts as `shadow`), `token_confidence` (token confidence below `APP_ESCALATION_THRESHOLD`) or `probe` (the probe's score below its threshold, with token confidence as the backup).
- `probe_fallback`: while Jev is out, the probe decides, whatever `signal` says.

A field left out keeps its value. The change applies from the next request, is logged and counted (`gateway_escalation_switch_changes_total`), and gives later requests a new `settings_version`. `/v1/health` shows the switch under `escalation`. The switch is kept in memory, so a restart goes back to the settings: `APP_ESCALATION_SIGNAL` (unset means `token_confidence` with `APP_ESCALATION_ENABLED`, else `off`) and `APP_PROBE_MODE=fallback` for the fallback. The route refuses the probe (409) when no scorer is configured: with real Qwen, that means `APP_PROBE_BASE_URL` is unset. A request-path score is saved with `use` `decision` (switch on probe) or `fallback` (Jev out).

With the mock models the mock scorer returns the mock's keyword confidence (0.9 or 0.3, threshold 0.5). It measures nothing, but it lets both paths run on the all-mock stack.

**How the score is made.** Option C from #185: a separate vLLM server in pooling mode (`compose.gpu-probe.yml`, `vllm-probe`). The small model's server returns its prompt and reply token IDs (`return_token_ids`, asked for only when the probe is on; checked against v0.33.0 on 2026-12-01). The gateway sends the prompt's IDs and the reply's up to the intent label's last token to `/v1/embeddings`, and LAST pooling returns that token's hidden state. The model is causal, so this is the state the small model had there. The gateway applies the 2,048 weights in `config/probe.json` itself. No text is sent, and the served models are not changed, so their replies and latency are not either.

**The probe for that server.** vLLM's pooling runner returns a hidden state after the model's final RMSNorm. `scripts/probe_live_fit.py normalize` applies that norm (weights from the pinned checkpoint) to the saved train and dev activations, `probe_gate.py gate` fits and judges the probe on them, and `probe_live_fit.py export` writes `config/probe.json`. Run 2026-12-02 on the GPU host's CPU:

| Layer | Train CV AUROC | Dev AUROC (95% interval) | Token confidence | Threshold (30% of dev escalated) |
|---|---|---|---|---|
| 16 (server cut to 17 layers) | 0.980 | 0.981 (0.976–0.986) | 0.681 | 0.051 |
| 27 (the full model's last layer) | 0.976 | 0.980 (0.975–0.985) | 0.681 | 0.046 |

Both pass the gate; the normalization changed nothing measurable. `config/probe.json` is layer 16; `config/probe-layer27.json` is the fallback if vLLM will not load the model cut to 17 layers. The threshold is the score below which 30% of dev replies fall, the share that matched the large model answering everything (#185). The weights file is refused at startup if its gate did not pass.

**Not yet run.** The scoring server has not started anywhere. Before `APP_PROBE_MODE` goes on with real Qwen, a spike must show, on the GPU host:

1. that v0.33.0 loads Qwen3-1.7B with `--hf-overrides '{"num_hidden_layers": 17}'` in the pooling runner (else use layer 27);
2. that its vectors match transformers' normalized layer 16 on saved dev replies (cosine near 1), and the probe's AUROC on them;
3. its latency with prefix caching (the 1,670-token system prompt is shared), against the 1 s limit;
4. its memory. 0.33 + 0.54 for the served models leaves about 0.4 GiB, so their shares must come down first. That is Pavlos's decision.

## Still to build

- A classifier on the message text alone (no model), and a hand check of a sample of the wrong cases.
- The scoring server spike above, then the live probe with real Qwen.

## Proposed decisions

These are proposals for team review, fixed before any real run. Nothing here has been measured on Qwen3-1.7B.

- **Label:** "correct" means the predicted intent equals the gold intent. Banking77 has no gold `unknown`, so a prediction of `unknown` is always wrong on this data; report results with and without those cases. An automated study estimated that up to 14% of the training labels may be wrong (Ying and Thomas, 2022), so check a sample of the wrong cases by hand.
- **Activations:** the last intent-label token is primary, and the end of the question is secondary, saved in the same pass. The layer is chosen by cross-validation on training data, never on dev. A live version would be cheap only if `intent` comes first in the JSON, which needs checking with Yanzhen.
- **Token confidence:** fix a short list of candidates in advance: mean log probability and minimum probability over the label tokens, joint label probability, and mean over all output tokens. Choose the strongest on training data and use only that one on dev. Record whether it uses raw or constrained probabilities. `token_confidence` must be between 0 and 1, so a mean log probability is exponentiated first, which does not change AUROC.
- **Controls:** the report adds a text-only classifier, a per-intent accuracy prior and AUROC within each intent. They do not change the pass rule. They decide what a pass may claim, because a text-only classifier can match a probe on in-distribution data (Moreno Cencerrado et al., 2025).
- **Routing analysis:** alongside the gate, also score the cases where the small model is wrong and the large model is right, because escalating only helps there. This needs Qwen3-4B outputs on the same dev data. It does not change the pass rule.
- **Escalation curve:** report the share of wrong outputs caught at each escalation rate, alongside AUROC. AUROC shows the ranking is good, but not what a threshold would do in a live system.
- **Data split:** Eric owns the Banking77 development split (`docs/TEAM_PLAN.md`; proposed in #89). Use one fixed, seeded split, stratified by intent. The human grades draw from the same data, so agree it once with Sebastian and Yanzhen.

## Gate date

The gate run is due **within one week after both of these are ready**, as set in `docs/TEAM_PLAN.md`: Qwen3-1.7B runs on the GPU host, and the Banking77 development split exists. If the probe does not pass by then, it is reported as an offline result and stays out of the live system. The earlier date, Friday, November 20, 2026, moved because the GPU host is not deployed yet.
