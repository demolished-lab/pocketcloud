INSERT INTO worker_lease_epoch_watermarks (
    job_id,
    worker_id,
    highest_lease_epoch,
    assignment_id,
    lease_id,
    updated_at
)
SELECT
    attempt.job_id,
    attempt.worker_id,
    attempt.lease_epoch,
    attempt.assignment_id,
    attempt.lease_id,
    attempt.updated_at
FROM worker_attempts AS attempt
WHERE NOT EXISTS (
    SELECT 1
    FROM worker_attempts AS newer
    WHERE newer.job_id = attempt.job_id
      AND newer.worker_id = attempt.worker_id
      AND newer.lease_epoch > attempt.lease_epoch
)
AND NOT EXISTS (
    SELECT 1
    FROM worker_attempts AS tied
    WHERE tied.job_id = attempt.job_id
      AND tied.worker_id = attempt.worker_id
      AND tied.lease_epoch = attempt.lease_epoch
      AND tied.id < attempt.id
)
ON CONFLICT(job_id, worker_id) DO UPDATE SET
    highest_lease_epoch = CASE
        WHEN excluded.highest_lease_epoch
            > worker_lease_epoch_watermarks.highest_lease_epoch
        THEN excluded.highest_lease_epoch
        ELSE worker_lease_epoch_watermarks.highest_lease_epoch
    END,
    assignment_id = CASE
        WHEN excluded.highest_lease_epoch
            > worker_lease_epoch_watermarks.highest_lease_epoch
        THEN excluded.assignment_id
        ELSE worker_lease_epoch_watermarks.assignment_id
    END,
    lease_id = CASE
        WHEN excluded.highest_lease_epoch
            > worker_lease_epoch_watermarks.highest_lease_epoch
        THEN excluded.lease_id
        ELSE worker_lease_epoch_watermarks.lease_id
    END,
    updated_at = CASE
        WHEN excluded.highest_lease_epoch
            > worker_lease_epoch_watermarks.highest_lease_epoch
        THEN excluded.updated_at
        ELSE worker_lease_epoch_watermarks.updated_at
    END;
