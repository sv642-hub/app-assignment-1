-- The release epoch of each monitor sample: the revision of the model's last
-- deploy or rollback when the sample was taken (NULL before any). Restore
-- drops samples from an epoch the store no longer ends on.

ALTER TABLE monitor_samples ADD COLUMN epoch integer;
