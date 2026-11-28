CREATE TABLE distributed_devices (
    id VARCHAR(128) NOT NULL PRIMARY KEY,
    name VARCHAR(80) NOT NULL,
    role VARCHAR(24) NOT NULL,
    status VARCHAR(24) NOT NULL,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    last_seen_at DATETIME,
    revoked_at DATETIME
);
CREATE TABLE distributed_trust (
    id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
    local_device_id VARCHAR(128) NOT NULL,
    peer_device_id VARCHAR(128) NOT NULL,
    role VARCHAR(24) NOT NULL,
    allowed_handlers_json TEXT NOT NULL,
    created_at DATETIME NOT NULL,
    revoked_at DATETIME,
    CONSTRAINT uq_distributed_trust_pair UNIQUE (local_device_id, peer_device_id),
    FOREIGN KEY(local_device_id) REFERENCES distributed_devices (id) ON DELETE CASCADE,
    FOREIGN KEY(peer_device_id) REFERENCES distributed_devices (id) ON DELETE CASCADE
);
CREATE TABLE distributed_sessions (
    id VARCHAR(128) NOT NULL PRIMARY KEY,
    local_device_id VARCHAR(128) NOT NULL,
    peer_device_id VARCHAR(128) NOT NULL,
    send_key BLOB NOT NULL,
    receive_key BLOB NOT NULL,
    send_sequence INTEGER NOT NULL,
    receive_sequence INTEGER NOT NULL,
    created_at DATETIME NOT NULL,
    expires_at DATETIME NOT NULL,
    revoked_at DATETIME,
    last_seen_at DATETIME,
    FOREIGN KEY(local_device_id) REFERENCES distributed_devices (id) ON DELETE CASCADE,
    FOREIGN KEY(peer_device_id) REFERENCES distributed_devices (id) ON DELETE CASCADE
);
CREATE INDEX ix_distributed_sessions_peer ON distributed_sessions (peer_device_id, revoked_at);
CREATE TABLE distributed_session_receipts (
    id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
    session_id VARCHAR(128) NOT NULL,
    sequence INTEGER NOT NULL,
    body_sha256 VARCHAR(64) NOT NULL,
    envelope_sha256 VARCHAR(64) NOT NULL,
    received_at DATETIME NOT NULL,
    CONSTRAINT uq_session_receipt_sequence UNIQUE (session_id, sequence),
    FOREIGN KEY(session_id) REFERENCES distributed_sessions (id) ON DELETE CASCADE
);
CREATE TABLE worker_capabilities (
    worker_id VARCHAR(128) NOT NULL PRIMARY KEY,
    schema_version VARCHAR(24) NOT NULL,
    snapshot_json TEXT NOT NULL,
    snapshot_sha256 VARCHAR(64) NOT NULL,
    observed_at DATETIME NOT NULL,
    expires_at DATETIME NOT NULL,
    received_at DATETIME NOT NULL,
    FOREIGN KEY(worker_id) REFERENCES distributed_devices (id) ON DELETE CASCADE
);
CREATE TABLE distributed_jobs (
    job_id VARCHAR(36) NOT NULL PRIMARY KEY,
    handler_id VARCHAR(80) NOT NULL,
    handler_version VARCHAR(32) NOT NULL,
    payload_schema_version VARCHAR(32) NOT NULL,
    priority INTEGER NOT NULL,
    deadline_at DATETIME,
    requirements_json TEXT NOT NULL,
    status VARCHAR(32) NOT NULL,
    assigned_worker_id VARCHAR(128),
    assignment_id VARCHAR(36),
    lease_id VARCHAR(36),
    lease_epoch INTEGER NOT NULL,
    lease_expires_at DATETIME,
    result_sha256 VARCHAR(64),
    acknowledged_at DATETIME,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    FOREIGN KEY(job_id) REFERENCES jobs (id) ON DELETE CASCADE
);
CREATE TABLE job_assignments (
    id VARCHAR(36) NOT NULL PRIMARY KEY,
    job_id VARCHAR(36) NOT NULL,
    worker_id VARCHAR(128) NOT NULL,
    lease_id VARCHAR(36) NOT NULL,
    lease_epoch INTEGER NOT NULL,
    status VARCHAR(32) NOT NULL,
    issued_at DATETIME NOT NULL,
    expires_at DATETIME NOT NULL,
    completed_at DATETIME,
    CONSTRAINT uq_job_assignment_epoch UNIQUE (job_id, lease_epoch),
    CONSTRAINT uq_job_assignment_lease UNIQUE (lease_id)
);
CREATE TABLE worker_attempts (
    id VARCHAR(36) NOT NULL PRIMARY KEY,
    assignment_id VARCHAR(36) NOT NULL,
    job_id VARCHAR(36) NOT NULL,
    worker_id VARCHAR(128) NOT NULL,
    lease_id VARCHAR(36) NOT NULL,
    lease_epoch INTEGER NOT NULL,
    status VARCHAR(32) NOT NULL,
    receipt_at DATETIME,
    result_json TEXT,
    result_sha256 VARCHAR(64),
    error_code VARCHAR(80),
    acknowledged_at DATETIME,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    CONSTRAINT uq_worker_attempt_lease UNIQUE (worker_id, lease_id),
    FOREIGN KEY(assignment_id) REFERENCES job_assignments (id) ON DELETE CASCADE
);
CREATE TABLE job_checkpoints (
    id VARCHAR(36) NOT NULL PRIMARY KEY,
    attempt_id VARCHAR(36) NOT NULL,
    sequence INTEGER NOT NULL,
    state_json TEXT NOT NULL,
    checksum_sha256 VARCHAR(64) NOT NULL,
    created_at DATETIME NOT NULL,
    CONSTRAINT uq_job_checkpoint_sequence UNIQUE (attempt_id, sequence),
    FOREIGN KEY(attempt_id) REFERENCES worker_attempts (id) ON DELETE CASCADE
);
CREATE TABLE domain_events (
    event_id VARCHAR(36) NOT NULL PRIMARY KEY,
    origin_device_id VARCHAR(128) NOT NULL,
    origin_sequence INTEGER NOT NULL,
    event_type VARCHAR(80) NOT NULL,
    aggregate_id VARCHAR(128) NOT NULL,
    aggregate_version INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    checksum_sha256 VARCHAR(64) NOT NULL,
    created_at DATETIME NOT NULL,
    CONSTRAINT uq_domain_event_origin_sequence UNIQUE (origin_device_id, origin_sequence)
);
CREATE INDEX ix_domain_events_aggregate ON domain_events (aggregate_id, aggregate_version);
CREATE TABLE event_outbox (
    event_id VARCHAR(36) NOT NULL PRIMARY KEY,
    available_at DATETIME NOT NULL,
    published_at DATETIME,
    publish_attempts INTEGER NOT NULL,
    FOREIGN KEY(event_id) REFERENCES domain_events (event_id) ON DELETE CASCADE
);
CREATE TABLE event_cursors (
    origin_device_id VARCHAR(128) NOT NULL PRIMARY KEY,
    last_sequence INTEGER NOT NULL
);
CREATE TABLE event_inbox (
    event_id VARCHAR(36) NOT NULL PRIMARY KEY,
    received_at DATETIME NOT NULL,
    applied_at DATETIME,
    FOREIGN KEY(event_id) REFERENCES domain_events (event_id) ON DELETE CASCADE
);
CREATE TABLE session_outbox (
    id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
    session_id VARCHAR(128) NOT NULL,
    event_id VARCHAR(36) NOT NULL,
    recipient_device_id VARCHAR(128) NOT NULL,
    envelope_json TEXT NOT NULL,
    created_at DATETIME NOT NULL,
    delivered_at DATETIME,
    delivery_attempts INTEGER NOT NULL,
    CONSTRAINT uq_session_outbox_event UNIQUE (session_id, event_id),
    FOREIGN KEY(session_id) REFERENCES distributed_sessions (id) ON DELETE CASCADE,
    FOREIGN KEY(event_id) REFERENCES domain_events (event_id) ON DELETE CASCADE
);
CREATE INDEX ix_session_outbox_pending ON session_outbox (session_id, delivered_at);
CREATE TABLE worker_runtime_identity (
    id INTEGER NOT NULL PRIMARY KEY CHECK (id = 1),
    worker_id VARCHAR(128) NOT NULL,
    worker_name VARCHAR(80) NOT NULL,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    CONSTRAINT uq_worker_runtime_identity_id UNIQUE (worker_id)
);
CREATE TABLE peer_cursors (
    id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
    local_device_id VARCHAR(128) NOT NULL,
    peer_device_id VARCHAR(128) NOT NULL,
    last_sequence INTEGER NOT NULL,
    updated_at DATETIME NOT NULL,
    CONSTRAINT uq_peer_cursor_pair UNIQUE (local_device_id, peer_device_id),
    FOREIGN KEY(local_device_id) REFERENCES distributed_devices (id) ON DELETE CASCADE,
    FOREIGN KEY(peer_device_id) REFERENCES distributed_devices (id) ON DELETE CASCADE
);
