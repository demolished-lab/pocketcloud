CREATE TABLE peer_cursors_migrated (
    id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
    local_device_id VARCHAR(128) NOT NULL,
    peer_device_id VARCHAR(128) NOT NULL,
    session_id VARCHAR(128) NOT NULL,
    last_sequence INTEGER NOT NULL,
    updated_at DATETIME NOT NULL,
    CONSTRAINT uq_peer_cursor_session UNIQUE (local_device_id, peer_device_id, session_id),
    FOREIGN KEY(local_device_id) REFERENCES distributed_devices (id) ON DELETE CASCADE,
    FOREIGN KEY(peer_device_id) REFERENCES distributed_devices (id) ON DELETE CASCADE,
    FOREIGN KEY(session_id) REFERENCES distributed_sessions (id) ON DELETE CASCADE
);
INSERT INTO peer_cursors_migrated (
    local_device_id,
    peer_device_id,
    session_id,
    last_sequence,
    updated_at
)
SELECT
    local_device_id,
    peer_device_id,
    id,
    receive_sequence,
    COALESCE(last_seen_at, created_at)
FROM distributed_sessions
WHERE receive_sequence > 0;
DROP TABLE peer_cursors;
ALTER TABLE peer_cursors_migrated RENAME TO peer_cursors;
