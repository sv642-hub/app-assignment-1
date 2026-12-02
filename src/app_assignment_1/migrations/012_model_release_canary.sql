-- Numbered 012, not 009: main took 009 (monitor sample epoch), and open
-- PRs take 010 (#187, probe scores) and 011 (#188, reply feedback).
-- A model's canary: another version of the model that answers a share of
-- requests (release.py). Every release event records the canary in effect
-- after it, so the newest event per model is still all a restart needs.
-- status is set only on canary events (canary_set, canary_stopped), which
-- leave the model's release status as it was.

ALTER TABLE model_releases
    ADD COLUMN canary text,
    ADD COLUMN canary_percent integer NOT NULL DEFAULT 0
        CHECK (canary_percent BETWEEN 0 AND 100),
    ADD COLUMN status text,
    ADD CHECK ((canary IS NULL) = (canary_percent = 0));
