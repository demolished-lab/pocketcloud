"""SQLAlchemy models for durable distributed-runtime state.

Every device owns a separate database. These tables describe the local view
of devices, trust, sessions, assignments, attempts, checkpoints, and events;
they never imply a shared network database.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class DistributedBase(DeclarativeBase):
    pass


class TrustedDevice(DistributedBase):
    __tablename__ = "distributed_devices"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    role: Mapped[str] = mapped_column(String(24), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class TrustRecord(DistributedBase):
    __tablename__ = "distributed_trust"
    __table_args__ = (
        UniqueConstraint(
            "local_device_id", "peer_device_id", name="uq_distributed_trust_pair"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    local_device_id: Mapped[str] = mapped_column(
        ForeignKey("distributed_devices.id", ondelete="CASCADE"), nullable=False
    )
    peer_device_id: Mapped[str] = mapped_column(
        ForeignKey("distributed_devices.id", ondelete="CASCADE"), nullable=False
    )
    role: Mapped[str] = mapped_column(String(24), nullable=False)
    allowed_handlers_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class DistributedSession(DistributedBase):
    __tablename__ = "distributed_sessions"
    __table_args__ = (
        Index("ix_distributed_sessions_peer", "peer_device_id", "revoked_at"),
    )

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    local_device_id: Mapped[str] = mapped_column(
        ForeignKey("distributed_devices.id", ondelete="CASCADE"), nullable=False
    )
    peer_device_id: Mapped[str] = mapped_column(
        ForeignKey("distributed_devices.id", ondelete="CASCADE"), nullable=False
    )
    send_key: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    receive_key: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    send_sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    receive_sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SessionReceipt(DistributedBase):
    __tablename__ = "distributed_session_receipts"
    __table_args__ = (
        UniqueConstraint("session_id", "sequence", name="uq_session_receipt_sequence"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("distributed_sessions.id", ondelete="CASCADE"), nullable=False
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    body_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    envelope_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class WorkerCapability(DistributedBase):
    __tablename__ = "worker_capabilities"

    worker_id: Mapped[str] = mapped_column(
        ForeignKey("distributed_devices.id", ondelete="CASCADE"), primary_key=True
    )
    schema_version: Mapped[str] = mapped_column(String(24), nullable=False)
    snapshot_json: Mapped[str] = mapped_column(Text, nullable=False)
    snapshot_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class DistributedJob(DistributedBase):
    __tablename__ = "distributed_jobs"

    # The canonical Stage 1 job row is owned by pocketcloud.models.Base. This
    # table keeps its UUID in a separate metadata registry; migration 0002
    # enforces the cross-registry jobs(id) foreign key directly in SQLite.
    job_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    handler_id: Mapped[str] = mapped_column(String(80), nullable=False)
    handler_version: Mapped[str] = mapped_column(String(32), nullable=False)
    payload_schema_version: Mapped[str] = mapped_column(String(32), nullable=False)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    requirements_json: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    assigned_worker_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    assignment_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    lease_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    lease_epoch: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    result_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class JobAssignment(DistributedBase):
    __tablename__ = "job_assignments"
    __table_args__ = (
        UniqueConstraint("job_id", "lease_epoch", name="uq_job_assignment_epoch"),
        UniqueConstraint("lease_id", name="uq_job_assignment_lease"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    job_id: Mapped[str] = mapped_column(String(36), nullable=False)
    worker_id: Mapped[str] = mapped_column(String(128), nullable=False)
    lease_id: Mapped[str] = mapped_column(String(36), nullable=False)
    lease_epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class WorkerLeaseEpochWatermark(DistributedBase):
    """Highest lease epoch durably committed by one worker for one job."""

    __tablename__ = "worker_lease_epoch_watermarks"

    job_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    worker_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    highest_lease_epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    assignment_id: Mapped[str] = mapped_column(String(36), nullable=False)
    lease_id: Mapped[str] = mapped_column(String(36), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class WorkerAttempt(DistributedBase):
    __tablename__ = "worker_attempts"
    __table_args__ = (
        UniqueConstraint("worker_id", "lease_id", name="uq_worker_attempt_lease"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    assignment_id: Mapped[str] = mapped_column(
        ForeignKey("job_assignments.id", ondelete="CASCADE"), nullable=False
    )
    job_id: Mapped[str] = mapped_column(String(36), nullable=False)
    worker_id: Mapped[str] = mapped_column(String(128), nullable=False)
    lease_id: Mapped[str] = mapped_column(String(36), nullable=False)
    lease_epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    receipt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    result_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    result_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class JobCheckpoint(DistributedBase):
    __tablename__ = "job_checkpoints"
    __table_args__ = (
        UniqueConstraint("attempt_id", "sequence", name="uq_job_checkpoint_sequence"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    attempt_id: Mapped[str] = mapped_column(
        ForeignKey("worker_attempts.id", ondelete="CASCADE"), nullable=False
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    state_json: Mapped[str] = mapped_column(Text, nullable=False)
    checksum_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class DomainEvent(DistributedBase):
    __tablename__ = "domain_events"
    __table_args__ = (
        UniqueConstraint(
            "origin_device_id", "origin_sequence", name="uq_domain_event_origin_sequence"
        ),
        Index("ix_domain_events_aggregate", "aggregate_id", "aggregate_version"),
    )

    event_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    origin_device_id: Mapped[str] = mapped_column(String(128), nullable=False)
    origin_sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    event_type: Mapped[str] = mapped_column(String(80), nullable=False)
    aggregate_id: Mapped[str] = mapped_column(String(128), nullable=False)
    aggregate_version: Mapped[int] = mapped_column(Integer, nullable=False)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    checksum_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class EventOutbox(DistributedBase):
    __tablename__ = "event_outbox"

    event_id: Mapped[str] = mapped_column(
        ForeignKey("domain_events.event_id", ondelete="CASCADE"), primary_key=True
    )
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    publish_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class EventCursor(DistributedBase):
    __tablename__ = "event_cursors"

    origin_device_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    last_sequence: Mapped[int] = mapped_column(Integer, nullable=False)


class EventInbox(DistributedBase):
    __tablename__ = "event_inbox"

    event_id: Mapped[str] = mapped_column(
        ForeignKey("domain_events.event_id", ondelete="CASCADE"), primary_key=True
    )
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SessionOutbox(DistributedBase):
    __tablename__ = "session_outbox"
    __table_args__ = (
        UniqueConstraint("session_id", "event_id", name="uq_session_outbox_event"),
        Index("ix_session_outbox_pending", "session_id", "delivered_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("distributed_sessions.id", ondelete="CASCADE"), nullable=False
    )
    event_id: Mapped[str] = mapped_column(
        ForeignKey("domain_events.event_id", ondelete="CASCADE"), nullable=False
    )
    recipient_device_id: Mapped[str] = mapped_column(String(128), nullable=False)
    envelope_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    delivered_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    delivery_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class WorkerRuntimeIdentity(DistributedBase):
    __tablename__ = "worker_runtime_identity"
    __table_args__ = (
        UniqueConstraint("worker_id", name="uq_worker_runtime_identity_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    worker_id: Mapped[str] = mapped_column(String(128), nullable=False)
    worker_name: Mapped[str] = mapped_column(String(80), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class PeerCursor(DistributedBase):
    __tablename__ = "peer_cursors"
    __table_args__ = (
        UniqueConstraint(
            "local_device_id",
            "peer_device_id",
            "session_id",
            name="uq_peer_cursor_session",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    local_device_id: Mapped[str] = mapped_column(
        ForeignKey("distributed_devices.id", ondelete="CASCADE"), nullable=False
    )
    peer_device_id: Mapped[str] = mapped_column(
        ForeignKey("distributed_devices.id", ondelete="CASCADE"), nullable=False
    )
    session_id: Mapped[str] = mapped_column(
        ForeignKey("distributed_sessions.id", ondelete="CASCADE"), nullable=False
    )
    last_sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
