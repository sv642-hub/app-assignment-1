// The gateway is always reached on the page's own origin: Caddy in Docker,
// the Vite dev proxy locally.

export class GatewayError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

async function request(path, options) {
  let response;
  try {
    response = await fetch(path, options);
  } catch {
    throw new GatewayError("Couldn't reach the gateway. Check that it is running.", 0);
  }
  if (!response.ok) {
    const message =
      response.status === 503
        ? "No model is available right now. Try again in a minute."
        : response.status === 422
          ? "That message can't be sent. Messages need 1 to 2,000 characters."
          : `The gateway answered with an error (${response.status}).`;
    throw new GatewayError(message, response.status);
  }
  return response.json();
}

export function sendChat(message) {
  return request("/v1/chat", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ message }),
  });
}

export function sendFeedback(id, rating) {
  return request(`/v1/requests/${encodeURIComponent(id)}/feedback`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ rating }),
  });
}

export function getHealth() {
  return request("/v1/health");
}

export async function changeRelease(model, action, payload, token) {
  let response;
  try {
    response = await fetch(`/v1/operator/models/${encodeURIComponent(model)}/${action}`, {
      method: "POST",
      redirect: "error",
      headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
  } catch {
    throw new GatewayError("Could not confirm the change. Check release history before trying again.", 0);
  }
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new GatewayError(typeof body.detail === "string" ? body.detail : `Release request failed (HTTP ${response.status}).`, response.status);
  }
  return response.json();
}

export function getRuns() {
  return request("/v1/faults/runs");
}

// The operator routes report their refusals in `detail`, so show that text.
async function operatorRequest(path, token, options = {}) {
  let response;
  try {
    response = await fetch(path, {
      redirect: "error",
      ...options,
      headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
    });
  } catch {
    throw new GatewayError("Couldn't reach the gateway. Check that it is running.", 0);
  }
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new GatewayError(typeof body.detail === "string" ? body.detail : `Request failed (HTTP ${response.status}).`, response.status);
  }
  return response.json();
}

export function startRun(scenario, durationSeconds, token) {
  return operatorRequest("/v1/faults/runs", token, {
    method: "POST",
    body: JSON.stringify({ scenario, duration_seconds: durationSeconds }),
  });
}

export function stopRun(token) {
  return operatorRequest("/v1/faults/runs/active", token, { method: "DELETE" });
}
