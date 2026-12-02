-- The live probe's scores (APP_PROBE_MODE, probe_live.py): one row per scored
-- small-model reply, saved after the request itself. `use` is decision (on the
-- request path with the escalation switch on probe), fallback (on the request
-- path while Jev was out) or support (in the background, next to Jev's intent
-- answer). Neither the customer's message
-- nor the reply is stored.
--
-- No foreign key to requests: requests are pruned to the retention limit.
-- jev_agrees is null when Jev gave no intent answer.

CREATE TABLE probe_scores (
    seq bigserial PRIMARY KEY,
    request_id uuid NOT NULL,
    finished_at timestamptz NOT NULL,
    use text NOT NULL,                   -- decision, fallback or support
    status text NOT NULL,                -- ok, no_input, timeout or error
    mocked boolean NOT NULL,
    latency_ms double precision NOT NULL,
    score double precision,
    threshold double precision NOT NULL,
    qwen_intent text NOT NULL,
    jev_intent text,
    jev_agrees boolean,
    escalated boolean NOT NULL DEFAULT false
);

CREATE INDEX probe_scores_request_id ON probe_scores (request_id);
CREATE INDEX probe_scores_finished_at ON probe_scores (finished_at);
