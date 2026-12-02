import { useState } from "react";

const ACTION_LABELS = {
  disabled: "disabled",
  "re-enabled": "re-enabled",
  kept_last_backend: "kept last backend",
  operator_disabled: "disabled by operator",
  operator_enabled: "enabled by operator",
  rolled_back: "rolled back",
};

const RELEASE_STATUS = {
  stable: { label: "Stable", tone: "good" },
  watching: { label: "Watching", tone: "neutral" },
  rolled_back: { label: "Rolled back", tone: "watch" },
};

const LOG_ROWS = 5;

// What one release event did, in the release history. Canary events keep the
// model's version in `version`; the canary is in `canary`.
function releaseChange(e) {
  switch (e.action) {
    case "confirmed":
      return `confirmed ${e.version}`;
    case "deployed":
      return `deployed ${e.version}`;
    case "rolled_back":
      return `rolled back to ${e.version}`;
    case "canary_set":
      return `canary ${e.canary} on ${e.canary_percent}% of requests`;
    case "canary_stopped":
      return "canary stopped";
    default:
      return `${e.action} ${e.version}`;
  }
}

// A longer explanation, closed until asked for.
function About({ label = "About this table", children }) {
  return (
    <details className="about">
      <summary>{label}</summary>
      {children}
    </details>
  );
}

// The first LOG_ROWS rows of a log, and the button that shows the rest.
function useShortLog(rows, noun) {
  const [open, setOpen] = useState(false);
  const button = rows.length > LOG_ROWS && (
    <button type="button" className="link-button show-more" aria-expanded={open} onClick={() => setOpen(!open)}>
      {open ? `Show the newest ${LOG_ROWS} ${noun}` : `Show all ${rows.length} ${noun}`}
    </button>
  );
  return [open ? rows : rows.slice(0, LOG_ROWS), button];
}

export function ReleasesPanel({ releases, history }) {
  const log = [...(history ?? [])].reverse();
  const [shown, showMore] = useShortLog(log, "release changes");
  return (
    <>
      <div className="table-scroll">
        <table className="log" aria-label="Releases">
          <thead>
            <tr>
              <th scope="col">Model</th>
              <th scope="col">Version</th>
              <th scope="col">Status</th>
              <th scope="col">Canary</th>
              <th scope="col">Rollback target</th>
            </tr>
          </thead>
          <tbody>
            {releases.map((r) => {
              const status = RELEASE_STATUS[r.status] ?? { label: r.status, tone: "neutral" };
              return (
                <tr key={r.name}>
                  <td className="mono">{r.name}</td>
                  <td className="mono">{r.version}</td>
                  <td>
                    <span className={`pill pill-${status.tone}`}>{status.label}</span>
                    {r.status === "watching" && <span className="muted small"> {r.watched_samples} of {r.watch_samples} calls</span>}
                  </td>
                  <td className="mono">{r.canary ? `${r.canary} on ${r.canary_percent}%` : "none"}</td>
                  <td className="mono">{r.rollback_target ?? "none"}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      {log.length > 0 && (
        <div className="table-scroll">
          <table className="log" aria-label="Release history">
            <thead>
              <tr>
                <th scope="col">Time</th>
                <th scope="col">Model</th>
                <th scope="col">Change</th>
                <th scope="col">By</th>
                <th scope="col">Reason</th>
              </tr>
            </thead>
            <tbody>
              {shown.map((e) => (
                <tr key={`${e.at}-${e.backend}-${e.action}`}>
                  <td className="mono">{formatTime(e.at)}</td>
                  <td className="mono">{e.backend}</td>
                  <td>
                    {releaseChange(e)}
                    {e.from_version && (e.action === "deployed" || e.action === "rolled_back") && <span className="muted small"> (was {e.from_version})</span>}
                  </td>
                  <td>{e.actor}</td>
                  <td>{e.reason}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {showMore}
      <About>
        <p>The version each model serves. After a deploy the controller watches the model; if it crosses the failure threshold before the watch ends, the controller rolls it back to the last good version instead of disabling it. Versions change mock settings only.</p>
      </About>
    </>
  );
}

function percent(value) {
  return `${Math.round(value * 100)}%`;
}

// One decimal unless it is a whole number, so a rate just above a threshold
// (15.2% against 15%) does not round to look equal to it.
function finePercent(value) {
  const tenths = Math.round(value * 1000) / 10;
  return Number.isInteger(tenths) ? `${tenths}%` : `${tenths.toFixed(1)}%`;
}

// Rerouted replies: how many differ from Jev, and how many had no Jev answer.
function reroutedText(m) {
  const scoredRerouted = m.rerouted_agreements + m.rerouted_disagreements;
  const parts = [];
  if (scoredRerouted) parts.push(`${m.rerouted_disagreements} of ${scoredRerouted} differ`);
  if (m.rerouted_no_signal) parts.push(`${m.rerouted_no_signal} without a Jev answer`);
  return parts.join("; ") || "none";
}

function formatTime(iso) {
  return new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

// Combine each backend's config with its monitor entry, and work out which
// model is covering for which.
export function describeModels(health) {
  const monitors = Object.fromEntries(health.monitor.map((m) => [m.name, m]));
  const models = health.backends.map((b) => {
    const m = monitors[b.name] ?? { samples: 0, format_failures: 0, call_errors: 0, failure_rate: null, answering: false };
    const usable = b.available && !m.disabled_by_controller && !m.disabled_by_operator;
    return { ...b, ...m, usable };
  });
  return models.map((model) => {
    const covering = models.filter((other) => other !== model && !other.usable).map((other) => other.route);
    return { ...model, covering: model.usable ? covering : [] };
  });
}

const BREAKER_PILLS = {
  closed: { tone: "good", text: "Calling Jev" },
  open: { tone: "bad", text: "Skipped" },
  // After the cool-off, the breaker waits for the next message, which can be
  // hours on a quiet gateway. Nothing is failing meanwhile.
  half_open: { tone: "neutral", text: "Waiting for next message" },
};

function breakerText(breaker) {
  if (!breaker || breaker.state === "closed") return null;
  if (breaker.state === "open") {
    return `Jev failed ${breaker.consecutive_failures} calls in a row, so the gateway is skipping it. Keyword rules route every message until the ${breaker.cooldown_seconds} s cool-off ends.`;
  }
  return "The Jev cool-off has ended. The next message tries Jev again. Until a call succeeds, keyword rules route messages.";
}

const SEMANTIC_PILLS = {
  normal: { tone: "good", text: "Normal" },
  above_baseline: { tone: "bad", text: "Above baseline" },
  collecting: { tone: "neutral", text: "Collecting" },
  no_baseline: { tone: "neutral", text: "No baseline set" },
  low_coverage: { tone: "neutral", text: "Low coverage" },
};

function scored(model) {
  return model.agreements + model.disagreements;
}

// One sentence per model whose disagreement with Jev is above the baseline,
// plus what the controller did about it.
function semanticText(health, models) {
  const rules = health.semantic_rules;
  const disabled = new Set(models.filter((m) => m.disabled_by_controller).map((m) => m.name));
  return (health.semantic ?? [])
    .filter((m) => m.status === "above_baseline")
    .map((m) => {
      const found = `${m.name}'s intent differs from Jev's on ${finePercent(m.disagreement_rate)} of recent replies (${m.disagreements} of ${scored(m)}), above the ${finePercent(rules.baseline_disagreement_rate)} baseline.`;
      if (!rules.actions_enabled) return `${found} These replies pass the format check, and semantic actions are off, so the controller takes no action.`;
      // The model-down sentence already says the controller disabled it.
      if (disabled.has(m.name)) return found;
      // The controller only acts while the other model is serving and has
      // answered recently without failing. The gateway reports that as
      // `answering`, so the banner never works it out from a rounded rate.
      const other = models.find((o) => o.name !== m.name);
      if (!other?.usable) return `${found} The controller keeps it in service because the other model is not available.`;
      if (!other.answering) {
        return `${found} The controller keeps it in service until ${other.name} has answered recently without failing.`;
      }
      return `${found} The controller takes it out of service on its next reply.`;
    })
    .join(" ");
}

function bannerFor(health, models) {
  // `status` is about the models only. A skipped Jev is a neutral note: the
  // models still answer, and keyword rules pick the route.
  const jev = breakerText(health.jev_breaker);
  const semantic = semanticText(health, models);
  if (health.status === "ok") {
    if (semantic) return { tone: "bad", title: "Possible wrong intents", text: [semantic, jev].filter(Boolean).join(" ") };
    if (jev) return { tone: "note", title: "Keyword rules are routing while Jev is skipped", text: `Both models are serving. ${jev}` };
    return { tone: "good", title: "All systems normal", text: "Both models are serving their routes. No controller action is in effect." };
  }
  const down = models.filter((m) => !m.usable);
  if (down.length === models.length) {
    return { tone: "bad", title: "No model available", text: "Chat requests return an error until a model comes back." };
  }
  const up = models.find((m) => m.usable);
  const parts = down.map((m) => {
    const route = m.route[0].toUpperCase() + m.route.slice(1);
    if (m.disabled_by_operator) return `${m.name} was disabled by an operator. ${route} requests are going to ${up.name} until an operator enables it.`;
    if (!m.disabled_by_controller) return `${m.name} is marked unavailable in the config. Its requests are going to ${up.name}.`;
    const moved = `${m.name} was disabled by the controller. ${route} requests are going to ${up.name} until the cooldown ends.`;
    // Disabled only for its intents: it still answers when the other model fails.
    return m.disabled_for === "semantic" ? `${moved} If ${up.name} fails a request, the gateway still sends it to ${m.name} as a last resort.` : moved;
  });
  if (semantic) parts.push(semantic);
  if (jev) parts.push(jev);
  return { tone: "bad", title: "Degraded", text: parts.join(" ") };
}

export function SemanticCard({ semantic, rules }) {
  const baseline = rules.baseline_disagreement_rate;
  return (
    <section className="card" aria-label="Semantic monitor">
      <div className="model-head">
        <h2>Semantic monitor</h2>
        <span className="pill pill-neutral">{rules.actions_enabled ? "Actions on" : "Report only"}</span>
      </div>
      <p className="muted small">
        {baseline === null
          ? "No healthy baseline is set yet, so rates are shown but never flagged."
          : `Flagged above ${finePercent(baseline + rules.alert_margin)}: the ${finePercent(baseline)} baseline plus a ${finePercent(rules.alert_margin)} margin.`}{" "}
        Agreement with Jev is a monitoring signal, not a measured accuracy score.
      </p>
      <div className="table-scroll">
        <table className="log" aria-label="Semantic monitor">
          <thead>
            <tr>
              <th scope="col">Model</th>
              <th scope="col">Status</th>
              <th scope="col">Differs from Jev</th>
              <th scope="col">Had a Jev answer</th>
              <th scope="col">Rerouted traffic</th>
            </tr>
          </thead>
          <tbody>
            {semantic.map((m) => {
              const pill = SEMANTIC_PILLS[m.status] ?? { tone: "neutral", text: m.status };
              return (
                <tr key={m.name}>
                  <td className="mono">{m.name}</td>
                  <td>
                    <span className={`pill pill-${pill.tone}`}>{pill.text}</span>
                  </td>
                  <td>{m.disagreement_rate === null ? "no data yet" : `${finePercent(m.disagreement_rate)} (${m.disagreements} of ${scored(m)})`}</td>
                  <td>{m.coverage === null ? "no data yet" : `${percent(m.coverage)} (${scored(m)} of ${m.samples})`}</td>
                  <td>{reroutedText(m)}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      {semantic.some((m) => m.not_compared) ? (
        <p className="muted small">
          Not compared since the gateway started:{" "}
          {semantic
            .filter((m) => m.not_compared)
            .map((m) => `${m.not_compared} from ${m.name}`)
            .join(", ")}
          . One of Jev and the model is a mock and the other is real, so their intents differ by design and would say nothing about the model.
        </p>
      ) : null}
      <About label="About this monitor">
        <p>
          A model can give a well-formed reply for the wrong intent, which the format check cannot see. For each reply that passed the format check, the
          monitor compares the model&apos;s intent with Jev&apos;s, over the last {rules.window} replies per model.{" "}
          {rules.actions_enabled
            ? "Semantic actions are on: when a model is above the baseline, the controller takes it out of service, with the same cooldown and last-model rule as format failures."
            : "Semantic actions are off, so it only reports and the controller takes no action."}
        </p>
        <p>
          {baseline === null && "The baseline should come from dev data. "}
          A model needs {rules.min_samples} scored replies first, and at least {percent(rules.min_coverage)} of its replies need a Jev answer, so a Jev
          outage does not look like a healthy model. In mock mode, Jev and both models use the same keyword matcher, so a healthy model always agrees.
        </p>
      </About>
    </section>
  );
}

function usageText(usage) {
  if (!usage.answered_calls) return "none yet";
  return `${usage.input_tokens.toLocaleString()} in, ${usage.output_tokens.toLocaleString()} out (${usage.answered_calls} calls)`;
}

function costText(usage) {
  const cost = usage.estimated_cost_usd;
  if (cost === null) return "price not set";
  if (cost === 0) return "$0";
  // Four decimals would show a cost under $0.0001 as $0.0000, so show three
  // significant figures instead.
  if (cost < 0.0001) return "$" + cost.toFixed(Math.ceil(-Math.log10(cost)) + 2);
  return "$" + cost.toFixed(4);
}

export function JevCard({ breaker, usage }) {
  const pill = BREAKER_PILLS[breaker.state];
  return (
    <section className="card model-card" aria-label="Jev router">
      {/* The subtitle sits under the row, not beside the pill: the half-open
          pill is long enough to squeeze it onto three lines. */}
      <div>
        <div className="model-head">
          <h2>Jev router</h2>
          <span className={`pill pill-${pill.tone}`}>{pill.text}</span>
        </div>
        <span className="muted small">Picks the route for each message</span>
      </div>
      <div className="rules">
        <div className="stat">
          <div className="muted">Failed calls in a row</div>
          <strong>
            {breaker.consecutive_failures} of {breaker.failure_limit}
          </strong>
        </div>
        <div className="stat">
          <div className="muted">Cool-off</div>
          <strong>{breaker.cooldown_seconds} s</strong>
        </div>
        {/* Mock Jev reports no tokens and has no price, so only its calls show. */}
        {usage?.mocked && (
          <div className="stat">
            <div className="muted">Calls answered since start</div>
            <strong>{usage.answered_calls.toLocaleString()}</strong>
          </div>
        )}
        {usage && !usage.mocked && (
          <>
            <div className="stat">
              <div className="muted">Tokens since start</div>
              <strong>{usageText(usage)}</strong>
            </div>
            <div className="stat">
              <div className="muted">Estimated cost</div>
              <strong>{costText(usage)}</strong>
            </div>
          </>
        )}
      </div>
      <About label="About the router">
        <p>
          After {breaker.failure_limit} failed Jev calls in a row, the gateway skips Jev for {breaker.cooldown_seconds} s and routes by keyword rules. Then one
          trial call decides whether Jev comes back. A wrong answer from Jev does not count as a failed call.
        </p>
        <p>
          If a call fails or Jev is skipped, keyword rules choose the route. Show details on a Chat reply names the router used for that request.
        </p>
        <p>
          {usage?.mocked
            ? "Mock Jev reports no tokens, so tokens and cost show once real Jev is on."
            : "Usage counters restart with the gateway. Cost is an estimate when provider prices are configured."}
        </p>
      </About>
    </section>
  );
}

// What the usage table can and cannot show, for mock or real Jev and Qwen.
function usageNote(health) {
  const jev = health.jev_mode === "real";
  const qwen = health.mode === "real";
  if (!jev && !qwen) {
    return "Mock mode: token usage and estimated cost are unavailable. No model-provider inference calls are made.";
  }
  return [
    jev ? "Jev calls go to TypeSafe; their tokens and cost are on the Jev screen." : "Jev is a mock.",
    qwen
      ? "The Qwen models run on vLLM. Token counts appear when available, and configured rates give a cost estimate for priced calls."
      : "The Qwen models are mocks, so their token usage and cost are unavailable.",
  ].join(" ");
}

function ModelCard({ model, threshold }) {
  const rate = model.failure_rate ?? 0;
  const disabled = model.disabled_by_controller || model.disabled_by_operator;
  const status = disabled ? "Disabled" : model.available ? "Serving" : "Unavailable";
  const note = model.disabled_by_operator
    ? ["Re-enables", "when an operator enables it"]
    : model.disabled_by_controller
    ? ["Re-enables in", `${Math.ceil(model.disabled_for_seconds ?? 0)} s`]
    : model.covering.length
      ? ["Also serving", `${model.covering.join(", ")} (rerouted)`]
      : null;
  return (
    <section className="card model-card" aria-label={model.name}>
      <div className="model-head">
        <div>
          <h2 className="mono">{model.name}</h2>
          <span className="muted small">Serves {model.route} requests</span>
        </div>
        <span className={`pill ${model.usable ? "pill-good" : "pill-bad"}`}>{status}</span>
      </div>
      <div className="meter-block">
        <div className="meter-label">
          <span className="muted">Failures (last {model.samples})</span>
          <strong>
            {model.failure_rate === null ? "no data yet" : `${percent(rate)} (${model.format_failures + model.call_errors} of ${model.samples})`}
          </strong>
        </div>
        <div className="meter" aria-hidden="true" title={`Marker: ${percent(threshold)} threshold`}>
          <div className={`meter-fill ${rate >= threshold ? "meter-bad" : ""}`} style={{ width: `${Math.max(rate * 100, 2)}%` }} />
          <div className="meter-mark" style={{ left: `${threshold * 100}%` }} />
        </div>
        {model.call_errors > 0 && (
          <span className="muted small">
            Failed calls: {model.call_errors}. Format failures: {model.format_failures}.
          </span>
        )}
      </div>
      {note && (
        <p className="small">
          <span className="muted">{note[0]}</span> <strong>{note[1]}</strong>
        </p>
      )}
    </section>
  );
}

// One line for what the Jev screen shows in full.
function JevSummary({ breaker, semantic }) {
  if (!breaker && !semantic?.length) return null;
  const jev = breaker && BREAKER_PILLS[breaker.state];
  return (
    <section className="card summary-line" aria-label="Jev summary">
      {jev && (
        <span>
          <strong>Jev router</strong> <span className={`pill pill-${jev.tone}`}>{jev.text}</span>
        </span>
      )}
      {semantic?.length > 0 && (
        <span>
          <strong>Intent check</strong>
          {semantic.map((m) => {
            const pill = SEMANTIC_PILLS[m.status] ?? { tone: "neutral", text: m.status };
            return (
              <span key={m.name} className="summary-model">
                <span className="mono">{m.name}</span> <span className={`pill pill-${pill.tone}`}>{pill.text}</span>
              </span>
            );
          })}
        </span>
      )}
      <a href="#/jev">Open Jev</a>
    </section>
  );
}

function InterventionsPanel({ interventions }) {
  const log = [...interventions].reverse();
  const [shown, showMore] = useShortLog(log, "interventions");
  return (
    <>
      {log.length === 0 ? (
        <p className="muted small">No interventions recorded.</p>
      ) : (
        <div className="table-scroll">
          <table className="log" aria-label="Interventions">
            <thead>
              <tr>
                <th scope="col">Time</th>
                <th scope="col">Model</th>
                <th scope="col">Action</th>
                <th scope="col">Reason</th>
              </tr>
            </thead>
            <tbody>
              {shown.map((entry) => (
                <tr key={`${entry.at}-${entry.backend}-${entry.action}`}>
                  <td className="mono">{formatTime(entry.at)}</td>
                  <td className="mono">{entry.backend}</td>
                  <td>
                    <span className={`pill action-${entry.action}`}>{ACTION_LABELS[entry.action] ?? entry.action}</span>
                  </td>
                  <td>{entry.reason}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {showMore}
      <About>
        <p>With Postgres, as in Compose, this log is kept across gateway restarts. A restart puts every model back in service, so an entry may say disabled for a model that is serving now.</p>
      </About>
    </>
  );
}

function RequestsPanel({ requests }) {
  const [shown, showMore] = useShortLog(requests, "requests");
  return (
    <>
      {!requests.length ? (
        <p className="muted small">No retained completed requests.</p>
      ) : (
        <div className="table-scroll">
          <table className="log" aria-label="Recent completed requests">
            <thead>
              <tr>
                <th scope="col">Completed</th>
                <th scope="col">Route</th>
                <th scope="col">Actual model</th>
                <th scope="col">Fallback</th>
                <th scope="col">Format check</th>
              </tr>
            </thead>
            <tbody>
              {shown.map((r, i) => (
                <tr key={`${r.completed_at}-${i}`}>
                  <td className="mono">{new Date(r.completed_at).toLocaleString()}</td>
                  <td>{r.route}</td>
                  <td className="mono">{r.model}</td>
                  <td>{r.fallback_reason ?? "none"}</td>
                  <td>{r.format_check}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {showMore}
      <About>
        <p>Up to 20 retained requests that got a reply, newest first, including replies that failed the format check. Requests that got no reply (HTTP 503) are not listed. Kept across gateway restarts when it uses Postgres, as in Compose.</p>
      </About>
    </>
  );
}

function UsagePanel({ health }) {
  return (
    <>
      <div className="table-scroll">
        <table className="log" aria-label="Usage since gateway startup">
          <thead>
            <tr>
              <th scope="col">Model</th>
              <th scope="col">Attempted calls</th>
              <th scope="col">Completed calls</th>
              <th scope="col">Failed calls</th>
              {health.mode === "real" && <>
                <th scope="col">Input tokens</th>
                <th scope="col">Output tokens</th>
                <th scope="col">Estimated Qwen cost</th>
              </>}
            </tr>
          </thead>
          <tbody>
            {(health.usage ?? []).map((u) => (
              <tr key={u.name}>
                <td className="mono">{u.name}</td>
                <td>{u.attempted_calls}</td>
                <td>{u.completed_calls}</td>
                <td>{u.failed_calls}</td>
                {health.mode === "real" && <>
                  <td>{u.input_tokens?.toLocaleString() ?? "—"}</td>
                  <td>{u.output_tokens?.toLocaleString() ?? "—"}</td>
                  <td>{u.estimated_cost_usd == null ? "—" : `${costText(u)} (${u.priced_calls} calls)`}</td>
                </>}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="muted small">Counted since the gateway started.</p>
      <About>
        <p>
          {usageNote(health)}{" "}
          Infrastructure costs are not measured; these figures cannot establish routing savings.
        </p>
        <p>Totals include fallback attempts and do not expire with the monitoring window. A completed call may still fail the format check. In-flight or cancelled calls can leave attempts greater than completed plus failed calls. Resets on restart.</p>
      </About>
    </>
  );
}

function RulesPanel({ health }) {
  const rules = health.controller;
  return (
    <div className="rules-panel">
      <h2>Controller rules</h2>
      <p className="muted small">
        A model is taken out of service when its failure rate (failed format checks and failed calls) crosses the threshold. The last working model is never disabled.
      </p>
      <div className="rules">
        <div className="stat">
          <div className="muted">Window</div>
          <strong>last {rules.window} calls per model</strong>
        </div>
        <div className="stat">
          <div className="muted">Minimum samples</div>
          <strong>{rules.min_samples}</strong>
        </div>
        <div className="stat">
          <div className="muted">Failure threshold</div>
          <strong>{percent(rules.failure_threshold)}</strong>
        </div>
        <div className="stat">
          <div className="muted">Cooldown</div>
          <strong>{rules.cooldown_seconds} s</strong>
        </div>
      </div>

      <details className="about">
        <summary>Try a simulated failure</summary>
        <p>Normal questions never inject faults. The team runs this as a demo, on a host testers do not use. The demo starts the gateway with the README's chaos override, which corrupts every small-model reply.</p>
        <ol>
          <li>In Chat, send “My card has not arrived” {rules.min_samples} times.</li>
          <li>Open Show details: each reply fails its format check. After {rules.min_samples} failed replies, the controller disables qwen3-1.7b.</li>
          <li>Send it once more: qwen3-4b answers. Health shows the format failures, the disabled small model and an intervention.</li>
          <li>Finish within {rules.cooldown_seconds} s. After the cooldown, the small model is enabled again and fails again.</li>
        </ol>
        <p>
          This tests format failures and rerouting only.{" "}
          {health.semantic_rules?.actions_enabled
            ? "A wrong answer that passes the format check is caught separately: semantic actions are on, so the controller takes a model out of service when it differs from Jev above the baseline. The Jev screen shows this."
            : "A wrong answer that passes the format check is not caught by the controller. The semantic monitor on the Jev screen reports it: the README's label-swap override shows how."}
        </p>
      </details>
    </div>
  );
}

// The logs and reference text, one at a time. Arrow keys move between tabs.
function HealthTabs({ health }) {
  const tabs = [
    ["interventions", "Interventions", () => <InterventionsPanel interventions={health.interventions} />],
    health.releases?.length > 0 && ["releases", "Releases", () => <ReleasesPanel releases={health.releases} history={health.release_history} />],
    ["requests", "Recent requests", () => <RequestsPanel requests={health.recent_requests ?? []} />],
    ["usage", "Usage", () => <UsagePanel health={health} />],
    ["rules", "Rules", () => <RulesPanel health={health} />],
  ].filter(Boolean);
  const [chosen, setChosen] = useState("interventions");
  const [id, , panel] = tabs.find(([tab]) => tab === chosen) ?? tabs[0];

  const onKeyDown = (event) => {
    const step = { ArrowRight: 1, ArrowLeft: -1 }[event.key];
    if (!step) return;
    event.preventDefault();
    const at = tabs.findIndex(([tab]) => tab === id);
    const next = tabs[(at + step + tabs.length) % tabs.length][0];
    setChosen(next);
    event.currentTarget.querySelector(`#tab-${next}`).focus();
  };

  return (
    <section className="card tabs-card">
      <div className="tabs" role="tablist" aria-label="Health details" onKeyDown={onKeyDown}>
        {tabs.map(([tab, label]) => (
          <button
            key={tab}
            id={`tab-${tab}`}
            type="button"
            role="tab"
            aria-selected={tab === id}
            aria-controls="health-panel"
            tabIndex={tab === id ? 0 : -1}
            onClick={() => setChosen(tab)}
          >
            {label}
          </button>
        ))}
      </div>
      {/* Keyed by tab, so "Show all" starts closed on each visit. */}
      <div key={id} id="health-panel" className="tab-panel" role="tabpanel" aria-labelledby={`tab-${id}`}>
        {panel()}
      </div>
    </section>
  );
}

export default function HealthView({ health, error }) {
  return (
    <div className="health health-compact">
      <div className="health-column">
        <header className="health-head">
          <h1>Health</h1>
          <p className="muted small">Updates every 5 s.</p>
        </header>

        {error && (
          <div className="banner banner-bad" role="alert">
            <span className="dot dot-bad" aria-hidden="true" />
            <div>
              <strong>Gateway unreachable</strong>
              <span>{error}</span>
            </div>
          </div>
        )}
        {!health && !error && <p className="muted">Loading health…</p>}
        {health && !error && <HealthBody health={health} />}
      </div>
    </div>
  );
}

function HealthBody({ health }) {
  const models = describeModels(health);
  const banner = bannerFor(health, models);
  const rules = health.controller;

  return (
    <>
      <div className={`banner banner-${banner.tone}`} role="status">
        <span className={`dot dot-${banner.tone}`} aria-hidden="true" />
        <div>
          <strong>{banner.title}</strong>
          <span>{banner.text}</span>
        </div>
      </div>

      <div className="model-grid">
        {models.map((model) => (
          <ModelCard key={model.name} model={model} threshold={rules.failure_threshold} />
        ))}
      </div>

      <JevSummary breaker={health.jev_breaker} semantic={health.semantic} />

      <HealthTabs health={health} />
    </>
  );
}
