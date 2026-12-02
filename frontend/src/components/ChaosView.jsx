import { useEffect, useState } from "react";

import { getRuns, sendChat, startRun, stopRun } from "../api.js";

export const RUNS_POLL_MS = 2000;
export const TRAFFIC_MS = 2000;

// Ordinary banking messages the mock Jev routes to each model, so a fault on
// either model gets traffic. They are real chat requests: they show up in
// history and metrics like any others.
export const TEST_MESSAGES = [
  "My card has not arrived",
  "My card was stolen",
  "What is the exchange rate",
  "My top up failed",
  "I have a pending transfer",
  "My refund is not showing",
];

const dash = "–";
const seconds = (value) => (value == null ? dash : `${value.toFixed(1)} s`);
const clock = (iso) => new Date(iso).toLocaleTimeString([], { hour12: false });

function RunSettings({ settings }) {
  return (
    <p className="muted">
      Controller: window {settings.window}, at least {settings.min_samples} samples, threshold{" "}
      {Math.round(settings.failure_threshold * 100)}%, cooldown {settings.cooldown_seconds} s.
    </p>
  );
}

function Measures({ run }) {
  return (
    <dl className="chaos-measures">
      <div><dt>Detected</dt><dd>{seconds(run.detection_seconds)}</dd></div>
      <div><dt>Intervened</dt><dd>{seconds(run.intervention_seconds)}</dd></div>
      <div><dt>Customers served again</dt><dd>{seconds(run.recovery_seconds)}</dd></div>
      <div><dt>Failed replies</dt><dd>{run.failed_replies}</dd></div>
    </dl>
  );
}

function ActiveRun({ run, health, token, onStop, stopping }) {
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  const left = Math.max(0, Math.round(run.duration_seconds - (now - new Date(run.started_at).getTime()) / 1000));
  return (
    <section className="card" aria-label="Active run">
      <header className="chaos-head">
        <h2>Active run: {run.scenario} · {left} s left</h2>
        <button type="button" onClick={onStop} disabled={!token || stopping}>Stop now</button>
      </header>
      {run.starting_disabled.length > 0 && (
        <p role="note">{run.starting_disabled.join(" and ")} was already out when this run started, so it cannot be detected again.</p>
      )}
      <Measures run={run} />
      <p>
        Requests {run.replies + run.unavailable} · format failed {run.format_failed} · no model available {run.unavailable}
      </p>
      <p>
        {(health?.monitor ?? []).map((m) => (
          <span key={m.name} className="chaos-model">
            {m.name} {m.disabled_by_operator ? "held by operator" : m.disabled_by_controller ? "disabled" : "ok"}
          </span>
        ))}
        {health?.jev_breaker && <span className="chaos-model">Jev breaker {health.jev_breaker.state}</span>}
      </p>
      <ol className="chaos-events" aria-label="Run events">
        {run.events.map((e, i) => (
          <li key={i}>
            <time>{clock(e.at)}</time> {e.kind.replace(/_/g, " ")}
            {e.model ? ` · ${e.model}` : ""}
            {e.detail ? ` · ${e.detail}` : ""}
          </li>
        ))}
      </ol>
      <RunSettings settings={run.settings} />
    </section>
  );
}

function PastRuns({ runs }) {
  if (runs.length === 0) return <p className="muted">No runs yet.</p>;
  return (
    <div className="table-scroll">
      <table className="log" aria-label="Past runs">
        <thead>
          <tr>
            <th>Scenario</th><th>Detected</th><th>Intervened</th><th>Customers served again</th>
            <th>Failed replies</th><th>False interventions</th><th>Ended</th>
          </tr>
        </thead>
        <tbody>
          {runs.map((run) => (
            <tr key={run.id}>
              <td>{run.scenario}</td>
              <td>{seconds(run.detection_seconds)}</td>
              <td>{seconds(run.intervention_seconds)}</td>
              <td>{seconds(run.recovery_seconds)}</td>
              <td>{run.failed_replies}</td>
              <td>{run.false_interventions}</td>
              <td>{run.end_reason === "stopped" ? "stopped" : "duration"}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export default function ChaosView({ health }) {
  const [overview, setOverview] = useState(null);
  const [error, setError] = useState(null);
  const [token, setToken] = useState("");
  const [scenario, setScenario] = useState("small_outage");
  const [duration, setDuration] = useState(120);
  const [traffic, setTraffic] = useState(true);
  const [pending, setPending] = useState(false);
  const [feedback, setFeedback] = useState(null);

  const activeId = overview?.active?.id;

  const refresh = () =>
    getRuns().then(
      (data) => {
        setOverview(data);
        setError(null);
      },
      (e) => setError(e.message),
    );

  useEffect(() => {
    refresh();
    const timer = setInterval(refresh, RUNS_POLL_MS);
    return () => clearInterval(timer);
  }, []);

  // Detection needs requests, so while a run is active the screen sends a
  // steady trickle of test messages, but only from a browser with the operator
  // token entered, so read-only viewers add no traffic (each message is a paid
  // Jev call on the real stack). A 503 is an expected answer, not an error.
  const sending = Boolean(token.trim()) && traffic;
  useEffect(() => {
    if (!activeId || !sending) return undefined;
    let next = 0;
    const timer = setInterval(() => {
      sendChat(TEST_MESSAGES[next++ % TEST_MESSAGES.length]).catch(() => {});
    }, TRAFFIC_MS);
    return () => clearInterval(timer);
  }, [activeId, sending]);

  async function act(action) {
    setPending(true);
    setFeedback(null);
    try {
      await action();
      await refresh();
    } catch (e) {
      setFeedback(e.message);
    } finally {
      setPending(false);
    }
  }

  const scenarios = overview?.scenarios ?? [];
  const chosen = scenarios.find((s) => s.id === scenario);
  const active = overview?.active;
  const canStart = Boolean(token.trim()) && !active && !pending && chosen?.available;
  const latest = active ?? overview?.runs?.[0];

  return (
    <div className="health"><div className="health-column">
      <header className="health-head"><h1>Chaos mode</h1></header>
      {error ? <p role="alert">Chaos runs unavailable. {error}</p>
        : !overview ? <p role="status">Loading chaos runs…</p>
        : <>
          <p className="muted">
            For the team, not testers: a fault changes what every customer gets.{" "}
            {token.trim() ? "Operator token entered." : "Without the operator token this screen is read-only."}
          </p>
          <form className="card chaos-form" aria-label="Start a fault" onSubmit={(e) => {
            e.preventDefault();
            if (canStart) act(() => startRun(scenario, Number(duration), token.trim()));
          }}>
            <h2>Start a fault</h2>
            <fieldset disabled={pending}>
              <label>Scenario
                <select value={scenario} onChange={(e) => setScenario(e.target.value)}>
                  {scenarios.map((s) => (
                    <option key={s.id} value={s.id} disabled={!s.available}>{s.ref} · {s.title}</option>
                  ))}
                </select>
              </label>
              <label>Duration (seconds)
                <input type="number" min={5} max={600} value={duration} onChange={(e) => setDuration(e.target.value)} />
              </label>
              <label>Operator token
                <input type="password" autoComplete="off" value={token} onChange={(e) => setToken(e.target.value)} />
              </label>
              <label className="chaos-check">
                <input type="checkbox" checked={traffic} onChange={(e) => setTraffic(e.target.checked)} />
                Send test traffic during the run (needs the token)
              </label>
              <button type="submit" disabled={!canStart}>{pending ? "Working…" : "Start"}</button>
            </fieldset>
            {chosen && <p>Expected: {chosen.expected}</p>}
            {chosen && !chosen.available && <p role="note">{chosen.unavailable_reason}</p>}
            {active && <p role="note">A run is active. Stop it or wait for it to end.</p>}
            {feedback && <p role="alert">{feedback}</p>}
          </form>
          {active && (
            <ActiveRun run={active} health={health} token={token.trim()} stopping={pending}
              onStop={() => act(() => stopRun(token.trim()))} />
          )}
          <section className="card" aria-label="Past runs section">
            <h2>Past runs</h2>
            <p className="muted">A dash means it never happened, which is a result too.
              "Customers served again" is the first good reply from the other model after the controller acted; it is not the time until the faulted model answers again (docs/CHAOS_SCENARIOS.md). A run that ends without a disable leaves its failures in the monitor's window, so wait a minute before the next run.</p>
            <PastRuns runs={overview.runs} />
            {latest && <RunSettings settings={latest.settings} />}
          </section>
        </>}
    </div></div>
  );
}
