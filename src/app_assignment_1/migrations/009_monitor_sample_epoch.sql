-- The release epoch of each monitor sample: the revision of the model's last
-- deploy or rollback when the sample was taken (NULL before any). Restore
-- drops samples from an epoch the store no longer ends on.

ALTER TABLE monitor_samples ADD COLUMN epoch integer;

-- Samples saved before this migration have no epoch. Give each the revision
-- of its model's last deploy or rollback at or before the sample's time, so a
-- restart on an upgraded store keeps the samples taken after the latest change
-- and drops the ones taken before it. A model with no change stays NULL.
UPDATE monitor_samples AS s
SET epoch = (
    SELECT r.revision
    FROM model_releases AS r
    WHERE r.backend = s.model
        AND r.action <> 'confirmed'
        AND r.from_version IS NOT NULL
        -- Not a change that a kept record says was never made.
        AND NOT EXISTS (
            SELECT 1 FROM model_releases AS k
            WHERE k.backend = r.backend AND k.revision = r.revision + 1
                AND k.from_version IS NULL
                AND position('not confirmed as saved' IN k.reason) > 0
        )
        AND r.at <= s.at
    ORDER BY r.revision DESC
    LIMIT 1
);
