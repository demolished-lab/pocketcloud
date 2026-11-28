CREATE TABLE worker_lease_epoch_watermarks (
    job_id VARCHAR(36) NOT NULL,
    worker_id VARCHAR(128) NOT NULL,
    highest_lease_epoch INTEGER NOT NULL CHECK (highest_lease_epoch >= 1),
    assignment_id VARCHAR(36) NOT NULL,
    lease_id VARCHAR(36) NOT NULL,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (job_id, worker_id)
);
