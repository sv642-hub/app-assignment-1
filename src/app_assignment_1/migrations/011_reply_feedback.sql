-- Thumbs up or down on a reply: one row per request, the latest rating wins.
-- No text is stored. Numbered 011 because the canary PR (#84) takes 010.
-- No foreign key to requests: a retention limit may drop the request first.

CREATE TABLE reply_feedback (
    request_id uuid PRIMARY KEY,
    rating text NOT NULL CHECK (rating IN ('up', 'down')),
    updated_at timestamptz NOT NULL
);
