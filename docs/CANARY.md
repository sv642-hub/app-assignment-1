# Canary releases

A canary sends a share of one model's requests to a new version of that model, so the team can compare it with the version the model serves before switching everyone over. It builds on the model releases from #107 (`src/app_assignment_1/releases.py`): the same catalog, the same operator token and the same saved history. The per-request split is in `src/app_assignment_1/release.py`. Nothing here has been measured on real models: the versions in the catalog only change mock settings.

## Versions

Each model's versions are in `config/releases.json` (`APP_RELEASES_PATH`), next to `base`, its entry in `APP_BACKENDS_PATH`. A canary can be any version of the model except the one it serves. There is no separate list of canary versions.

## The split

Each request gets a bucket from 0 to 99, taken from a hash of its request ID. For each model, requests with a bucket below that model's canary share go to its canary. So:

- raising the share only moves stable requests to the canary;
- the choice can be worked out again from a saved request;
- both models use the same bucket, so at the same share a request goes to both canaries or to neither.

A request picks its versions once, when it starts, so a request in flight keeps them while an operator changes a canary. There is no login or session, so one customer's requests can land on different versions.

Every reply's trace records `version_id` (the version of the model that answered) and `canary` (whether that was the model's canary). `/v1/health` shows them for recent requests, and each model's `canary` and `canary_percent` under `releases`. `/metrics` counts requests by version, role (stable or canary), the model that answered and format check (`gateway_version_requests_total`). Compare one model at a time: if a model's call fails, the other one answers its route, so a canary that breaks one model can look healthy in the totals.

## Starting, promoting and stopping a canary

The routes are operator routes, so they need `Authorization: Bearer $APP_OPERATOR_TOKEN`.

```bash
H="Authorization: Bearer $APP_OPERATOR_TOKEN"

# Send 10% of the small model's requests to v2-faster
curl -X POST http://localhost:8080/v1/operator/models/qwen3-1.7b/canary -H "$H" \
  -H "Content-Type: application/json" \
  -d '{"version": "v2-faster", "percent": 10, "reason": "Try v2-faster"}'

# Change the share: post again with the new percent

# Promote: deploy the canary's version. This ends the canary, and the
# controller watches the new release as it does any deploy.
curl -X POST http://localhost:8080/v1/operator/models/qwen3-1.7b/release -H "$H" \
  -H "Content-Type: application/json" -d '{"version": "v2-faster"}'

# Stop: every request gets the model's release again
curl -X POST http://localhost:8080/v1/operator/models/qwen3-1.7b/canary/stop -H "$H"
```

The canary route answers 404 for a version the model doesn't have. It answers 409 if the model already serves that version or runs it at that share, or if the model's release is under watch. Stopping with no canary is a 409. A deploy or a rollback of the model also ends its canary.

Each change is a release event (`canary_set` or `canary_stopped`) and goes through the same path as a deploy. It is saved before it applies, a failed save is read back, and a cancel waits for the save to finish. Every event records the canary in effect after it, so a restarted gateway brings the canary back from the newest event per model. A saved canary whose version is no longer in the catalog is skipped with a warning, as #107 does for a release, and the model starts on `base`.

## Limits

- **The controller never sees canary requests.** The monitor and controller count failures per model, so canary calls are left out of them. A bad canary cannot disable the model or roll back its release. A canary reply also adds no semantic sample and does not count toward confirming a release. The usage on `/v1/health` counts stable traffic only; canary calls are counted apart. The Qwen token and cost metrics (`gateway_qwen_tokens`, `gateway_qwen_estimated_cost_usd`) add both, because canary calls are real spend. The cost is that the controller's windows describe stable traffic only.
- **No canary during a watch.** A release under watch is judged on its own traffic, so a canary can start only once the release is confirmed or rolled back.
- **The canary stops itself.** The gateway keeps a separate window of canary calls per model (failed calls and failed format checks), using the monitor's window size, minimum samples and failure threshold. When it shows the canary failing, the gateway stops the canary at once, like the controller's rollbacks, and saves a `canary_stopped` event by `controller`. The model keeps serving its release. This only catches failed calls and failed format checks, not wrong intents. A call that started on an older canary is not counted against a newer one.
- **Real models.** A version changes only mock settings today, so with `APP_PROVIDER_MODE=real` a canary calls the same model as stable. Once a version carries a prompt, the canary will differ.
- **Rolling back the gateway image.** Every request saved from this version on has `version_id` and `canary` in its trace. A gateway image from before the canary splitter rejects those fields, so after rolling back to one, `/v1/requests/{id}` and the recent requests on `/v1/health` fail for those rows. From this version on, rows are read leniently: fields a newer gateway added are ignored.
- **One gateway process.** Each process holds the releases in memory and loads them only at startup, so a change made through one process does not reach another.
- **Shown, not set, on screen.** The Health screen's Releases tab and the Deployments screen show each model's canary and its share, and name canary changes in the release history. Starting or stopping a canary is only through the routes above.
- **Offline analysis.** `scripts/semantic_baseline.py` groups replies by model and does not separate canary replies, so measure a baseline while no canary runs.
