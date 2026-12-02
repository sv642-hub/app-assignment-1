import { act, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import App from "./App.jsx";
import ChaosView, { TRAFFIC_MS } from "./components/ChaosView.jsx";
import { healthyHealth } from "./test/fixtures.js";

const settings = { window: 20, min_samples: 5, failure_threshold: 0.5, cooldown_seconds: 60, semantic_actions_enabled: false, semantic_baseline: null };
const scenarios = [
  { id: "small_outage", ref: "B1", title: "Small model down", expected: "The 1.7B fails and the 4B answers.", faulted_models: ["qwen3-1.7b"], available: true, unavailable_reason: null },
  { id: "small_label_swap", ref: "B3", title: "Small model wrong intents", expected: "Only the semantic monitor sees it.", faulted_models: ["qwen3-1.7b"], available: false, unavailable_reason: "Needs a semantic baseline." },
];
const run = (extra = {}) => ({
  id: "run-0001", scenario: "small_outage", state: "ended", started_at: new Date().toISOString(), ended_at: new Date().toISOString(),
  duration_seconds: 120, end_reason: "duration", faulted_models: ["qwen3-1.7b"], starting_disabled: [], settings,
  events: [{ at: new Date().toISOString(), seconds: 0, kind: "fault_started", model: null, detail: "Small model down" }],
  replies: 10, format_failed: 0, unavailable: 0, failed_replies: 0,
  detection_seconds: 3.2, intervention_seconds: 3.5, recovery_seconds: 3.6, false_interventions: 0, ...extra,
});

function gateway(overview) {
  const state = { overview };
  const calls = [];
  const fetch = vi.spyOn(globalThis, "fetch").mockImplementation((url, options = {}) => {
    calls.push([url, options.method ?? "GET"]);
    const ok = (body) => Promise.resolve(new Response(JSON.stringify(body), { status: 200 }));
    if (url === "/v1/faults/runs" && options.method === "POST") {
      state.overview = { ...state.overview, active: run({ state: "active", end_reason: null, ended_at: null }) };
      return ok(state.overview.active);
    }
    if (url === "/v1/faults/runs/active" && options.method === "DELETE") {
      const ended = run({ end_reason: "stopped" });
      state.overview = { ...state.overview, active: null, runs: [ended] };
      return ok(ended);
    }
    if (url === "/v1/faults/runs") return ok(state.overview);
    if (url === "/v1/health") return ok(healthyHealth);
    return ok({});
  });
  return { fetch, calls };
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.useRealTimers();
});

it("opens Chaos mode from the sidebar and stays read-only without a token", async () => {
  gateway({ scenarios, active: null, runs: [] });
  const user = userEvent.setup();
  render(<App />);
  await user.click(screen.getByRole("button", { name: "Chaos mode" }));
  expect(window.location.hash).toBe("#/chaos");
  expect(await screen.findByText(/read-only/)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Start" })).toBeDisabled();
  expect(screen.getByText("No runs yet.")).toBeInTheDocument();
});

it("starts a run with the token, then stops it", async () => {
  const { fetch } = gateway({ scenarios, active: null, runs: [] });
  const user = userEvent.setup();
  render(<ChaosView health={healthyHealth} />);
  await user.type(await screen.findByLabelText("Operator token"), "demo");
  await user.click(screen.getByRole("button", { name: "Start" }));
  expect(fetch).toHaveBeenCalledWith("/v1/faults/runs", expect.objectContaining({
    method: "POST",
    headers: { Authorization: "Bearer demo", "Content-Type": "application/json" },
    body: JSON.stringify({ scenario: "small_outage", duration_seconds: 120 }),
  }));
  const active = await screen.findByRole("region", { name: "Active run" });
  expect(within(active).getByText(/Active run: small_outage/)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Start" })).toBeDisabled();
  await user.click(within(active).getByRole("button", { name: "Stop now" }));
  expect(fetch).toHaveBeenCalledWith("/v1/faults/runs/active", expect.objectContaining({ method: "DELETE" }));
  const past = await screen.findByRole("table", { name: "Past runs" });
  expect(within(past).getByText("stopped")).toBeInTheDocument();
});

it("shows a dash for a time that never happened and refuses an unavailable scenario", async () => {
  gateway({ scenarios, active: null, runs: [run({ detection_seconds: null, intervention_seconds: null, recovery_seconds: null })] });
  const user = userEvent.setup();
  render(<ChaosView health={healthyHealth} />);
  const past = await screen.findByRole("table", { name: "Past runs" });
  expect(within(past).getAllByText("–")).toHaveLength(3);
  await user.selectOptions(screen.getByLabelText("Scenario"), "small_outage");
  expect(screen.getByRole("option", { name: /B3/ })).toBeDisabled();
});

it("sends test traffic only while a run is active and a token is entered", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const { calls } = gateway({ scenarios, active: run({ state: "active", end_reason: null, ended_at: null }), runs: [] });
  render(<ChaosView health={healthyHealth} />);
  await screen.findByRole("region", { name: "Active run" });
  // A read-only viewer sends nothing.
  await act(() => vi.advanceTimersByTimeAsync(TRAFFIC_MS * 2 + 50));
  expect(calls.filter(([url]) => url === "/v1/chat")).toHaveLength(0);
  fireEvent.change(screen.getByLabelText("Operator token"), { target: { value: "demo" } });
  await act(() => vi.advanceTimersByTimeAsync(TRAFFIC_MS * 2 + 50));
  expect(calls.filter(([url]) => url === "/v1/chat").length).toBeGreaterThanOrEqual(2);
});
