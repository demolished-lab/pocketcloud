"""Phone-authoritative distributed job store and assignment coordinator."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Mapping

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from pocketcloud.distributed.events import (
    append_event,
    event_body,
    event_matches_stored,
    validate_event_body,
    validate_remote_origin_sequence,
)
from pocketcloud.distributed.models import (
    DistributedJob,
    DomainEvent,
    EventInbox,
    EventOutbox,
    JobAssignment,
    JobCheckpoint,
    SessionOutbox,
    TrustedDevice,
    TrustRecord,
    WorkerAttempt,
    WorkerCapability,
)
from pocketcloud.distributed.protocol import canonical_json_text
from pocketcloud.distributed.scheduler import (
    MAX_CAPABILITY_OBSERVATION_AGE_SECONDS,
    capability_fits_requirements,
    capability_handles,
    validate_capability_requirements,
)
from pocketcloud.distributed.session import SessionError, SessionManager, db_utcnow
from pocketcloud.distributed.workloads import (
    WorkloadNotRegisteredError,
    WorkloadValidationError,
    get_workload,
    validate_workload_payload,
)
from pocketcloud.jobs import IdempotencyConflict
from pocketcloud.models import Job, JobEvent


MAX_CAPABILITY_TTL_SECONDS = 24 * 60 * 60
MAX_CAPABILITY_FUTURE_SKEW_SECONDS = 5 * 60
SUPPORTED_CAPABILITY_SCHEMA_VERSIONS = frozenset({"1", "1.0.0"})
MAX_LEASE_LIFETIME_SECONDS = 24 * 60 * 60


class AuthorityError(RuntimeError):
    pass


class StaleLeaseError(AuthorityError):
    pass


class UnknownJobError(AuthorityError):
    pass


class InvalidWorkloadError(AuthorityError):
    pass


def _sha256_json(value: Any) -> str:
    return hashlib.sha256(canonical_json_text(value).encode("utf-8")).hexdigest()


def _epoch(value: datetime) -> int:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return int(value.timestamp())


def _stored_event_body(event: DomainEvent) -> dict[str, Any]:
    """Serialize a previously committed event without changing its identity."""
    return event_body(
        {
            "event_id": event.event_id,
            "origin_device_id": event.origin_device_id,
            "origin_sequence": event.origin_sequence,
            "event_type": event.event_type,
            "aggregate_id": event.aggregate_id,
            "aggregate_version": event.aggregate_version,
            "payload": json.loads(event.payload_json),
            "created_at": event.created_at,
            "checksum_sha256": event.checksum_sha256,
        }
    )


def _parse_timestamp(value: Any) -> datetime:
    if not isinstance(value, str):
        raise InvalidWorkloadError("invalid_capability_timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise InvalidWorkloadError("invalid_capability_timestamp") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).replace(tzinfo=None)


def _validate_capability_snapshot(
    snapshot: Mapping[str, Any],
    *,
    expected_worker_id: str,
    received_at: datetime,
) -> tuple[datetime, datetime, str, str]:
    """Validate one capability snapshot against authority receipt time."""
    required = {"schema_version", "worker_id", "observed_at", "expires_at"}
    if not required.issubset(snapshot):
        raise InvalidWorkloadError("invalid_capability_snapshot")
    schema_version = snapshot["schema_version"]
    if (
        not isinstance(schema_version, str)
        or schema_version not in SUPPORTED_CAPABILITY_SCHEMA_VERSIONS
    ):
        raise InvalidWorkloadError("unsupported_capability_schema_version")
    if snapshot["worker_id"] != expected_worker_id:
        raise InvalidWorkloadError("capability_worker_mismatch")
    observed_at = _parse_timestamp(snapshot["observed_at"])
    expires_at = _parse_timestamp(snapshot["expires_at"])
    if expires_at <= observed_at:
        raise InvalidWorkloadError("invalid_capability_expiry")
    if (expires_at - observed_at).total_seconds() > MAX_CAPABILITY_TTL_SECONDS:
        raise InvalidWorkloadError("invalid_capability_expiry")
    if expires_at > received_at + timedelta(seconds=MAX_CAPABILITY_TTL_SECONDS):
        raise InvalidWorkloadError("invalid_capability_expiry")
    if observed_at > received_at + timedelta(
        seconds=MAX_CAPABILITY_FUTURE_SKEW_SECONDS
    ):
        raise InvalidWorkloadError("invalid_capability_observation_time")
    if observed_at < received_at - timedelta(seconds=MAX_CAPABILITY_OBSERVATION_AGE_SECONDS):
        raise InvalidWorkloadError("stale_capability_observation")
    snapshot_text = canonical_json_text(dict(snapshot))
    snapshot_hash = hashlib.sha256(snapshot_text.encode("utf-8")).hexdigest()
    return observed_at, expires_at, snapshot_hash, snapshot_text


class AuthorityStore:
    """Own desired state, assignment, leases, and durable acknowledgements."""

    def __init__(
        self,
        factory: sessionmaker[Session],
        *,
        authority_device_id: str,
    ) -> None:
        self.factory = factory
        self.authority_device_id = authority_device_id
        self.sessions = SessionManager(factory)

    def schedule_job(
        self,
        *,
        handler_id: str,
        handler_version: str,
        payload_schema_version: str,
        idempotency_key: str,
        payload: Mapping[str, Any],
        priority: int = 0,
        deadline_at: datetime | None = None,
        requirements: Mapping[str, Any] | None = None,
        now: datetime | None = None,
    ) -> tuple[str, bool]:
        """Persist canonical desired state before any assignment is exposed."""
        try:
            descriptor = get_workload(handler_id)
        except WorkloadNotRegisteredError as exc:
            raise InvalidWorkloadError("handler_not_registered") from exc
        if (
            handler_version != descriptor.version
            or payload_schema_version != descriptor.payload_schema_version
        ):
            raise InvalidWorkloadError("unsupported_handler_version")
        try:
            payload_copy = validate_workload_payload(handler_id, payload)
        except WorkloadValidationError as exc:
            raise InvalidWorkloadError("invalid_payload") from exc
        if not idempotency_key or len(idempotency_key) > 128:
            raise InvalidWorkloadError("invalid_idempotency_key")
        if isinstance(priority, bool) or not isinstance(priority, int):
            raise InvalidWorkloadError("invalid_priority")

        timestamp = db_utcnow(now)
        payload_text = canonical_json_text(payload_copy)
        payload_hash = hashlib.sha256(payload_text.encode("utf-8")).hexdigest()
        try:
            requirements_copy = validate_capability_requirements(
                requirements or {}
            )
        except ValueError as exc:
            raise InvalidWorkloadError("invalid_requirements") from exc
        requirements_text = canonical_json_text(requirements_copy)
        if deadline_at is None:
            deadline_copy = None
        elif not isinstance(deadline_at, datetime):
            raise InvalidWorkloadError("invalid_deadline")
        else:
            deadline_copy = db_utcnow(deadline_at)
        job_id = str(uuid.uuid4())

        try:
            with self.factory.begin() as session:
                existing = session.scalar(
                    select(Job).where(
                        Job.handler_id == handler_id,
                        Job.idempotency_key == idempotency_key,
                    )
                )
                if existing is not None:
                    distributed = session.get(DistributedJob, existing.id)
                    if distributed is None:
                        raise AuthorityError(
                            "job_already_exists_outside_distributed_scheduler"
                        )
                    same_desired_state = (
                        existing.payload_sha256 == payload_hash
                        and distributed.handler_version == handler_version
                        and distributed.payload_schema_version
                        == payload_schema_version
                        and distributed.priority == priority
                        and distributed.deadline_at == deadline_copy
                        and distributed.requirements_json == requirements_text
                    )
                    if not same_desired_state:
                        raise IdempotencyConflict(
                            "idempotency_key_reused_with_different_desired_state"
                        )
                    return existing.id, False

                job = Job(
                    id=job_id,
                    handler_id=handler_id,
                    idempotency_key=idempotency_key,
                    payload_sha256=payload_hash,
                    payload_json=payload_text,
                    status="pending",
                    attempt=1,
                    created_at=timestamp,
                    updated_at=timestamp,
                )
                distributed = DistributedJob(
                    job_id=job_id,
                    handler_id=handler_id,
                    handler_version=handler_version,
                    payload_schema_version=payload_schema_version,
                    priority=priority,
                    deadline_at=deadline_copy,
                    requirements_json=requirements_text,
                    status="pending",
                    assigned_worker_id=None,
                    assignment_id=None,
                    lease_id=None,
                    lease_epoch=0,
                    lease_expires_at=None,
                    result_sha256=None,
                    acknowledged_at=None,
                    created_at=timestamp,
                    updated_at=timestamp,
                )
                session.add(job)
                # The distributed model uses a separate SQLAlchemy metadata
                # registry, so establish the referenced canonical job row
                # before inserting the distributed aggregate.
                session.flush()
                session.add(distributed)
                session.add(
                    JobEvent(
                        job_id=job_id,
                        status="pending",
                        diagnostic_code="distributed_job_persisted",
                        created_at=timestamp,
                    )
                )
                append_event(
                    session,
                    origin_device_id=self.authority_device_id,
                    event_type="job.created",
                    aggregate_id=job_id,
                    aggregate_version=1,
                    payload={
                        "job_id": job_id,
                        "handler_id": handler_id,
                        "handler_version": handler_version,
                        "payload_schema_version": payload_schema_version,
                        "idempotency_key": idempotency_key,
                        "payload_sha256": payload_hash,
                        "priority": priority,
                    },
                    now=timestamp,
                )
            return job_id, True
        except IntegrityError:
            with self.factory() as session:
                existing = session.scalar(
                    select(Job).where(
                        Job.handler_id == handler_id,
                        Job.idempotency_key == idempotency_key,
                    )
                )
                if existing is not None and existing.payload_sha256 == payload_hash:
                    distributed = session.get(DistributedJob, existing.id)
                    if distributed is not None and (
                        distributed.handler_version == handler_version
                        and distributed.payload_schema_version
                        == payload_schema_version
                        and distributed.priority == priority
                        and distributed.deadline_at == deadline_copy
                        and distributed.requirements_json == requirements_text
                    ):
                        return existing.id, False
                    if distributed is not None:
                        raise IdempotencyConflict(
                            "idempotency_key_reused_with_different_desired_state"
                        )
            raise

    def register_capability(
        self,
        snapshot: Mapping[str, Any],
        *,
        worker_id: str | None = None,
    ) -> str:
        """Persist the latest observed worker capability snapshot."""
        if not isinstance(snapshot, Mapping):
            raise InvalidWorkloadError("invalid_capability_snapshot")
        worker_id = worker_id or snapshot.get("worker_id")
        if not isinstance(worker_id, str) or not worker_id:
            raise InvalidWorkloadError("invalid_capability_worker_id")
        with self.factory.begin() as session:
            device = session.get(TrustedDevice, worker_id)
            if device is None:
                raise AuthorityError("worker_not_registered")
            timestamp = db_utcnow()
            observed_at, expires_at, snapshot_hash, snapshot_text = (
                _validate_capability_snapshot(
                    snapshot,
                    expected_worker_id=worker_id,
                    received_at=timestamp,
                )
            )
            if (
                device.revoked_at is not None
                or device.status != "active"
                or device.role != "worker"
            ):
                raise AuthorityError("worker_not_trusted")
            record = session.get(WorkerCapability, worker_id)
            if record is None:
                session.add(
                    WorkerCapability(
                        worker_id=worker_id,
                        schema_version=str(snapshot["schema_version"]),
                        snapshot_json=snapshot_text,
                        snapshot_sha256=snapshot_hash,
                        observed_at=observed_at,
                        expires_at=expires_at,
                        received_at=timestamp,
                    )
                )
            else:
                if record.observed_at > observed_at:
                    raise InvalidWorkloadError("stale_capability_observation")
                if (
                    record.observed_at == observed_at
                    and record.snapshot_sha256 != snapshot_hash
                ):
                    raise InvalidWorkloadError("capability_observation_conflict")
                record.schema_version = str(snapshot["schema_version"])
                record.snapshot_json = snapshot_text
                record.snapshot_sha256 = snapshot_hash
                record.observed_at = observed_at
                record.expires_at = expires_at
                record.received_at = timestamp
            device.last_seen_at = timestamp
            device.updated_at = timestamp
        return snapshot_hash

    def issue_assignment(
        self,
        *,
        session_id: str,
        job_id: str,
        worker_id: str,
        lease_seconds: int = 60,
        allow_reconciliation: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Issue one fenced lease and return a signed-event-ready assignment body."""
        if lease_seconds < 1 or lease_seconds > 24 * 60 * 60:
            raise ValueError("lease_seconds_out_of_range")
        assignment_id = str(uuid.uuid4())
        lease_id = str(uuid.uuid4())
        with self.factory.begin() as session:
            job = session.get(Job, job_id)
            distributed = session.get(DistributedJob, job_id)
            if job is None or distributed is None:
                raise UnknownJobError("job_not_found")
            # Sample the decision time only after the write transaction owns
            # SQLite's writer reservation; a blocked writer may otherwise
            # cross a deadline while retaining a pre-lock timestamp.
            timestamp = db_utcnow(now)
            expires_at = timestamp + timedelta(seconds=lease_seconds)
            if distributed.deadline_at is not None and distributed.deadline_at <= timestamp:
                raise AuthorityError("job_deadline_expired")
            if distributed.status == "completed":
                raise AuthorityError("job_already_completed")
            if distributed.status == "needs_reconciliation" and not allow_reconciliation:
                raise AuthorityError("job_requires_reconciliation")
            if job.status == "needs_reconciliation" and distributed.status != "needs_reconciliation":
                raise AuthorityError("job_requires_reconciliation")
            if distributed.status == "pending" and job.status != "pending":
                raise AuthorityError("job_not_assignable")
            previous_lease_id = distributed.lease_id
            previous_lease_epoch = distributed.lease_epoch
            previous_worker_id = distributed.assigned_worker_id
            previous_assignment_id = distributed.assignment_id
            previous_assignment = (
                session.get(JobAssignment, previous_assignment_id)
                if previous_assignment_id
                else None
            )
            if distributed.status in {"assigned", "running"}:
                if not distributed.lease_expires_at:
                    raise AuthorityError("job_already_assigned")
                if distributed.lease_expires_at > timestamp:
                    raise AuthorityError("job_already_assigned")
                raise AuthorityError("lease_requires_expiry_sweep")
            if distributed.status not in {"pending", "needs_reconciliation"}:
                raise AuthorityError("job_not_assignable")
            reconciliation_required = distributed.status == "needs_reconciliation"
            previous_expiry_event = None
            previous_issued_event = None
            if reconciliation_required:
                if (
                    previous_assignment is None
                    or not previous_assignment_id
                    or not isinstance(previous_worker_id, str)
                    or not previous_worker_id
                    or not isinstance(previous_lease_id, str)
                    or not previous_lease_id
                    or isinstance(previous_lease_epoch, bool)
                    or not isinstance(previous_lease_epoch, int)
                    or previous_lease_epoch < 1
                ):
                    raise AuthorityError("reconciliation_context_missing")
                previous_assignment.status = "expired"
                previous_attempts = list(
                    session.scalars(
                        select(WorkerAttempt).where(
                            WorkerAttempt.assignment_id == previous_assignment_id,
                            WorkerAttempt.worker_id == previous_worker_id,
                        )
                    )
                )
                for previous_attempt in previous_attempts:
                    previous_attempt.status = "needs_reconciliation"
                    previous_attempt.error_code = "authority_reconciled_assignment"
                    previous_attempt.updated_at = timestamp
                previous_expiry_event = session.scalar(
                    select(DomainEvent).where(
                        DomainEvent.origin_device_id == self.authority_device_id,
                        DomainEvent.event_type == "assignment.expired",
                        DomainEvent.aggregate_id == previous_assignment_id,
                        DomainEvent.aggregate_version == previous_lease_epoch,
                    )
                )
                if previous_expiry_event is not None and previous_worker_id == worker_id:
                    previous_issued_event = session.scalar(
                        select(DomainEvent).where(
                            DomainEvent.origin_device_id == self.authority_device_id,
                            DomainEvent.event_type == "assignment.issued",
                            DomainEvent.aggregate_id == previous_assignment_id,
                            DomainEvent.aggregate_version == previous_lease_epoch,
                        )
                    )
                    if previous_issued_event is None:
                        raise AuthorityError("reconciliation_assignment_event_missing")
            capability = session.get(WorkerCapability, worker_id)
            if capability is None or capability.expires_at <= timestamp:
                raise AuthorityError("worker_capability_unavailable")
            if capability.observed_at > timestamp + timedelta(
                seconds=MAX_CAPABILITY_FUTURE_SKEW_SECONDS
            ) or capability.observed_at < timestamp - timedelta(
                seconds=MAX_CAPABILITY_OBSERVATION_AGE_SECONDS
            ):
                raise AuthorityError("worker_capability_unavailable")
            try:
                snapshot = json.loads(capability.snapshot_json)
                requirements = json.loads(distributed.requirements_json)
            except (TypeError, json.JSONDecodeError) as exc:
                raise AuthorityError("worker_capability_invalid") from exc
            if not isinstance(snapshot, dict) or not isinstance(requirements, dict):
                raise AuthorityError("worker_capability_invalid")
            snapshot_hash = hashlib.sha256(
                canonical_json_text(snapshot).encode("utf-8")
            ).hexdigest()
            if snapshot_hash != capability.snapshot_sha256:
                raise AuthorityError("worker_capability_checksum_mismatch")
            if not capability_handles(
                snapshot,
                distributed.handler_id,
                distributed.handler_version,
                distributed.payload_schema_version,
            ):
                raise AuthorityError("worker_handler_incompatible")
            if not capability_fits_requirements(snapshot, requirements):
                raise AuthorityError("worker_resources_insufficient")
            device = session.get(TrustedDevice, worker_id)
            if (
                device is None
                or device.revoked_at is not None
                or device.status != "active"
                or device.role != "worker"
            ):
                raise AuthorityError("worker_not_trusted")
            trust = session.scalar(
                select(TrustRecord).where(
                    TrustRecord.local_device_id == self.authority_device_id,
                    TrustRecord.peer_device_id == worker_id,
                    TrustRecord.revoked_at.is_(None),
                )
            )
            if trust is None or trust.role != "worker":
                raise AuthorityError("worker_not_trusted")
            try:
                allowed_handler_values = json.loads(trust.allowed_handlers_json)
            except (TypeError, json.JSONDecodeError) as exc:
                raise AuthorityError("worker_handler_grant_invalid") from exc
            if not isinstance(allowed_handler_values, list) or not all(
                isinstance(value, str) for value in allowed_handler_values
            ):
                raise AuthorityError("worker_handler_grant_invalid")
            allowed_handlers = set(allowed_handler_values)
            if distributed.handler_id not in allowed_handlers:
                raise AuthorityError("worker_not_authorized_for_handler")

            epoch = distributed.lease_epoch + 1
            assignment = JobAssignment(
                id=assignment_id,
                job_id=job_id,
                worker_id=worker_id,
                lease_id=lease_id,
                lease_epoch=epoch,
                status="issued",
                issued_at=timestamp,
                expires_at=expires_at,
                completed_at=None,
            )
            distributed.status = "assigned"
            distributed.assigned_worker_id = worker_id
            distributed.assignment_id = assignment_id
            distributed.lease_id = lease_id
            distributed.lease_epoch = epoch
            distributed.lease_expires_at = expires_at
            distributed.updated_at = timestamp
            job.status = "assigned"
            job.updated_at = timestamp
            session.add(assignment)
            if reconciliation_required:
                if (
                    previous_expiry_event is not None
                    and previous_issued_event is not None
                    and previous_worker_id == worker_id
                ):
                    # A rotated worker may have missed the original assignment
                    # as well as its expiry. Carry both exact historical events
                    # before the reconciliation and replacement. Never append
                    # unseen history behind a later origin on the target stream.
                    routed_events = session.execute(
                        select(
                            SessionOutbox.event_id,
                            DomainEvent.origin_sequence,
                        )
                        .join(
                            DomainEvent,
                            DomainEvent.event_id == SessionOutbox.event_id,
                        )
                        .where(SessionOutbox.session_id == session_id)
                    ).all()
                    routed_event_ids = {row.event_id for row in routed_events}
                    routed_origins = [int(row.origin_sequence) for row in routed_events]
                    historical_events = (
                        (previous_issued_event, "assignment"),
                        (previous_expiry_event, "event"),
                    )
                    for historical_event, _kind in historical_events:
                        if historical_event.event_id in routed_event_ids:
                            continue
                        if any(
                            origin >= int(historical_event.origin_sequence)
                            for origin in routed_origins
                        ):
                            raise AuthorityError(
                                "reconciliation_history_unreplayable"
                            )
                    for historical_event, historical_kind in historical_events:
                        self.sessions.sign_persisted_in_session(
                            session,
                            session_id=session_id,
                            kind=historical_kind,
                            body=_stored_event_body(historical_event),
                            event_id=str(historical_event.event_id),
                            recipient_device_id=worker_id,
                            sent_at=_epoch(timestamp),
                        )
                reason = (
                    "lease_expired"
                    if (
                        previous_expiry_event is not None
                        and previous_worker_id == worker_id
                    )
                    else (
                        "failover"
                        if previous_worker_id != worker_id
                        else "uncertain_previous_attempt"
                    )
                )
                reconciliation_event = append_event(
                    session,
                    origin_device_id=self.authority_device_id,
                    event_type="assignment.reconciled",
                    aggregate_id=assignment_id,
                    aggregate_version=epoch,
                    payload={
                        "job_id": job_id,
                        "assignment_id": assignment_id,
                        "worker_id": worker_id,
                        "previous_assignment_id": previous_assignment_id,
                        "previous_worker_id": previous_worker_id,
                        "previous_lease_id": previous_lease_id,
                        "previous_lease_epoch": previous_lease_epoch,
                        "expiry_event_id": (
                            str(previous_expiry_event.event_id)
                            if previous_expiry_event is not None
                            else None
                        ),
                        "new_lease_id": lease_id,
                        "new_lease_epoch": epoch,
                        "reason": reason,
                        "decision": "retry_with_new_epoch",
                    },
                    now=timestamp,
                )
                self.sessions.sign_persisted_in_session(
                    session,
                    session_id=session_id,
                    kind="event",
                    body=event_body(reconciliation_event),
                    event_id=str(reconciliation_event["event_id"]),
                    recipient_device_id=worker_id,
                    sent_at=_epoch(timestamp),
                )
            event = append_event(
                session,
                origin_device_id=self.authority_device_id,
                event_type="assignment.issued",
                aggregate_id=assignment_id,
                aggregate_version=epoch,
                payload={
                    "job_id": job_id,
                    "assignment_id": assignment_id,
                    "worker_id": worker_id,
                    "handler_id": distributed.handler_id,
                    "handler_version": distributed.handler_version,
                    "payload_schema_version": distributed.payload_schema_version,
                    "payload": json.loads(job.payload_json),
                    "payload_sha256": job.payload_sha256,
                    "lease_id": lease_id,
                    "lease_epoch": epoch,
                    "expires_at": _epoch(expires_at),
                },
                now=timestamp,
            )
            envelope = self.sessions.sign_persisted_in_session(
                session,
                session_id=session_id,
                kind="assignment",
                body=event_body(event),
                event_id=str(event["event_id"]),
                recipient_device_id=worker_id,
                sent_at=_epoch(timestamp),
            )
        return envelope

    def expire_lease(
        self, job_id: str, *, now: datetime | None = None
    ) -> bool:
        """Fence an expired lease and quarantine its uncertain outcome."""
        with self.factory.begin() as session:
            distributed = session.get(DistributedJob, job_id)
            if distributed is None:
                raise UnknownJobError("job_not_found")
            # Sample the decision time only after BEGIN IMMEDIATE has acquired
            # the writer reservation. A blocked writer must not cross a lease
            # boundary while retaining a timestamp captured before the wait.
            timestamp = db_utcnow(now)
            if distributed.status not in {"assigned", "running"} or not distributed.lease_expires_at:
                return False
            if distributed.lease_expires_at > timestamp:
                return False
            assignment = session.get(JobAssignment, distributed.assignment_id)
            if assignment is not None:
                assignment.status = "expired"
            attempt = session.scalar(
                select(WorkerAttempt).where(
                    WorkerAttempt.assignment_id == distributed.assignment_id,
                    WorkerAttempt.worker_id == distributed.assigned_worker_id,
                    WorkerAttempt.lease_id == distributed.lease_id,
                )
            )
            if attempt is not None:
                attempt.status = "needs_reconciliation"
                attempt.error_code = "lease_expired"
                attempt.updated_at = timestamp
            distributed.status = "needs_reconciliation"
            distributed.updated_at = timestamp
            job = session.get(Job, job_id)
            if job is not None:
                job.status = "needs_reconciliation"
                job.error_code = "lease_expired"
                job.updated_at = timestamp
            issued_event = session.scalar(
                select(DomainEvent).where(
                    DomainEvent.origin_device_id == self.authority_device_id,
                    DomainEvent.event_type == "assignment.issued",
                    DomainEvent.aggregate_id == distributed.assignment_id,
                    DomainEvent.aggregate_version == distributed.lease_epoch,
                )
            )
            expiry_event = append_event(
                session,
                origin_device_id=self.authority_device_id,
                event_type="assignment.expired",
                aggregate_id=distributed.assignment_id,
                aggregate_version=distributed.lease_epoch,
                payload={
                    "job_id": job_id,
                    "assignment_id": distributed.assignment_id,
                    "worker_id": distributed.assigned_worker_id,
                    "lease_id": distributed.lease_id,
                    "lease_epoch": distributed.lease_epoch,
                },
                now=timestamp,
            )
            if issued_event is not None and distributed.assigned_worker_id:
                # Persist the expiry envelope on the same session stream that
                # received the assignment. A later reconciliation or
                # replacement must not be sent first, because the receiver
                # requires strictly increasing origin sequences.
                session_ids = list(
                    session.scalars(
                        select(SessionOutbox.session_id).where(
                            SessionOutbox.event_id == issued_event.event_id
                        )
                    )
                )
                for session_id in session_ids:
                    try:
                        self.sessions.sign_persisted_in_session(
                            session,
                            session_id=session_id,
                            kind="event",
                            body=event_body(expiry_event),
                            event_id=str(expiry_event["event_id"]),
                            recipient_device_id=distributed.assigned_worker_id,
                            sent_at=_epoch(timestamp),
                        )
                    except SessionError:
                        # Expiry is an authority safety transition and must stay
                        # durable even if one delivery session was revoked.
                        # Other live session routes still receive the event.
                        continue
            return True

    def expire_due_leases(
        self,
        *,
        now: datetime | None = None,
        limit: int = 100,
    ) -> list[str]:
        """Fence every due assigned/running lease and return affected job IDs."""
        if limit < 1 or limit > 1000:
            raise ValueError("limit_must_be_between_1_and_1000")
        selection_timestamp = db_utcnow(now)
        with self.factory() as session:
            job_ids = list(
                session.scalars(
                    select(DistributedJob.job_id)
                    .where(
                        DistributedJob.status.in_(("assigned", "running")),
                        DistributedJob.lease_expires_at.is_not(None),
                        DistributedJob.lease_expires_at <= selection_timestamp,
                    )
                    .order_by(DistributedJob.lease_expires_at)
                    .limit(limit)
                )
            )
        expired: list[str] = []
        for job_id in job_ids:
            # With no explicit test/control clock, let each expiry transaction
            # sample time only after it owns SQLite's writer reservation. A
            # sweep that waited behind another writer must not commit a stale
            # pre-lock lease decision.
            if self.expire_lease(job_id, now=now):
                expired.append(str(job_id))
        return expired

    def apply_worker_event(
        self, body: Mapping[str, Any], *, now: datetime | None = None
    ) -> dict[str, Any]:
        """Apply one authenticated worker event idempotently."""
        with self.factory.begin() as session:
            return self.apply_worker_event_in_session(
                session,
                body,
                now=now,
            )

    def apply_worker_event_in_session(
        self,
        session: Session,
        body: Mapping[str, Any],
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Apply one worker event in a caller-owned atomic transaction."""
        event = validate_event_body(body)
        existing = session.get(EventInbox, str(event["event_id"]))
        if existing is not None:
            stored = session.get(DomainEvent, str(event["event_id"]))
            if stored is None or not event_matches_stored(stored, event):
                raise AuthorityError("event_id_reused_with_different_event")
            return {"accepted": True, "duplicate": True}
        # The transaction has now acquired the writer reservation. Sample
        # receipt time after that point so a blocked writer cannot commit
        # an event using a stale lease decision.
        timestamp = db_utcnow(now)
        try:
            validate_remote_origin_sequence(session, event)
        except ValueError as exc:
            raise AuthorityError(str(exc)) from exc
        remote = DomainEvent(
            event_id=str(event["event_id"]),
            origin_device_id=str(event["origin_device_id"]),
            origin_sequence=int(event["origin_sequence"]),
            event_type=str(event["event_type"]),
            aggregate_id=str(event["aggregate_id"]),
            aggregate_version=int(event["aggregate_version"]),
            payload_json=canonical_json_text(event["payload"]),
            checksum_sha256=str(event["checksum_sha256"]),
            created_at=datetime.fromtimestamp(
                int(event["created_at"]), tz=UTC
            ).replace(tzinfo=None),
        )
        session.add(remote)
        session.add(
            EventInbox(
                event_id=str(event["event_id"]),
                received_at=timestamp,
                applied_at=timestamp,
            )
        )
        event_type = str(event["event_type"])
        if event_type == "capability.registered":
            self._apply_capability_event(session, event, timestamp)
        elif event_type == "assignment.received":
            self._apply_receipt_event(session, event, timestamp)
        elif event_type == "assignment.completed":
            self._apply_completion_event(session, event, timestamp)
        elif event_type == "assignment.checkpointed":
            self._apply_checkpoint_event(session, event, timestamp)
        elif event_type == "assignment.failed":
            self._apply_failure_event(session, event, timestamp)
        elif event_type == "worker.heartbeat":
            self._apply_heartbeat_event(session, event, timestamp)
        elif event_type == "worker.attempt_interrupted":
            self._apply_interruption_event(session, event, timestamp)
        else:
            raise AuthorityError("unsupported_worker_event")
        return {"accepted": True, "duplicate": False}

    def _apply_capability_event(
        self,
        session: Session,
        event: Mapping[str, Any],
        timestamp: datetime,
    ) -> None:
        payload = event["payload"]
        if not isinstance(payload, dict) or "snapshot" not in payload:
            raise InvalidWorkloadError("invalid_capability_event")
        snapshot = payload["snapshot"]
        if not isinstance(snapshot, dict):
            raise InvalidWorkloadError("invalid_capability_event")
        origin_device_id = str(event["origin_device_id"])
        if (
            event["aggregate_id"] != origin_device_id
            or event["aggregate_version"] != 1
        ):
            raise InvalidWorkloadError("capability_event_aggregate_mismatch")
        if payload.get("worker_id") not in (None, origin_device_id):
            raise InvalidWorkloadError("capability_worker_mismatch")
        worker = session.get(TrustedDevice, origin_device_id)
        if (
            worker is None
            or worker.status != "active"
            or worker.revoked_at is not None
            or worker.role != "worker"
        ):
            raise AuthorityError("worker_not_trusted")
        observed_at, expires_at, snapshot_hash, snapshot_text = (
            _validate_capability_snapshot(
                snapshot,
                expected_worker_id=origin_device_id,
                received_at=timestamp,
            )
        )
        if payload.get("snapshot_sha256") != snapshot_hash:
            raise InvalidWorkloadError("capability_checksum_mismatch")
        record = session.get(WorkerCapability, worker.id)
        if record is None:
            session.add(
                WorkerCapability(
                    worker_id=worker.id,
                    schema_version=str(snapshot["schema_version"]),
                    snapshot_json=snapshot_text,
                    snapshot_sha256=snapshot_hash,
                    observed_at=observed_at,
                    expires_at=expires_at,
                    received_at=timestamp,
                )
            )
        else:
            if record.observed_at > observed_at:
                raise InvalidWorkloadError("stale_capability_observation")
            if (
                record.observed_at == observed_at
                and record.snapshot_sha256 != snapshot_hash
            ):
                raise InvalidWorkloadError("capability_observation_conflict")
            record.schema_version = str(snapshot["schema_version"])
            record.snapshot_json = snapshot_text
            record.snapshot_sha256 = snapshot_hash
            record.observed_at = observed_at
            record.expires_at = expires_at
            record.received_at = timestamp

    def _apply_receipt_event(
        self, session: Session, event: Mapping[str, Any], timestamp: datetime
    ) -> None:
        payload = event["payload"]
        required = {"job_id", "assignment_id", "worker_id", "lease_id", "lease_epoch"}
        if not isinstance(payload, dict) or not required.issubset(payload):
            raise InvalidWorkloadError("invalid_receipt_event")
        assignment = session.get(JobAssignment, str(payload["assignment_id"]))
        if assignment is None:
            raise UnknownJobError("assignment_not_found")
        self._validate_current_lease(assignment, payload)
        self._validate_assignment_event_aggregate(event, assignment)
        distributed = session.get(DistributedJob, assignment.job_id)
        if (
            assignment.status in {"completed", "failed", "needs_reconciliation"}
            or (distributed is not None and distributed.status in {
                "completed",
                "failed",
                "needs_reconciliation",
            })
        ):
            # Delivery order is not state order. A delayed receipt is durable
            # evidence that work started, but it must never regress a terminal
            # or quarantined authority state.
            return
        self._validate_authority_lease(session, assignment)
        self._validate_lease_active(assignment, timestamp)
        assignment.status = "received"
        issued_event = session.scalar(
            select(DomainEvent).where(
                DomainEvent.origin_device_id == self.authority_device_id,
                DomainEvent.event_type == "assignment.issued",
                DomainEvent.aggregate_id == assignment.id,
                DomainEvent.aggregate_version == assignment.lease_epoch,
            )
        )
        if issued_event is not None:
            session_routes = list(
                session.scalars(
                    select(SessionOutbox).where(
                        SessionOutbox.event_id == issued_event.event_id,
                        SessionOutbox.delivered_at.is_(None),
                    )
                )
            )
            for route in session_routes:
                route.delivered_at = timestamp
                route.delivery_attempts += 1
            session.flush()
            remaining_routes = session.scalar(
                select(func.count(SessionOutbox.id)).where(
                    SessionOutbox.event_id == issued_event.event_id,
                    SessionOutbox.delivered_at.is_(None),
                )
            )
            if int(remaining_routes or 0) == 0:
                outbox = session.get(EventOutbox, issued_event.event_id)
                if outbox is not None and outbox.published_at is None:
                    outbox.published_at = timestamp
                    outbox.publish_attempts += 1
        attempt = session.scalar(
            select(WorkerAttempt).where(
                WorkerAttempt.worker_id == assignment.worker_id,
                WorkerAttempt.lease_id == assignment.lease_id,
            )
        )
        if attempt is None:
            attempt = WorkerAttempt(
                id=str(uuid.uuid4()),
                assignment_id=assignment.id,
                job_id=assignment.job_id,
                worker_id=assignment.worker_id,
                lease_id=assignment.lease_id,
                lease_epoch=assignment.lease_epoch,
                status="running",
                receipt_at=timestamp,
                result_json=None,
                result_sha256=None,
                error_code=None,
                acknowledged_at=None,
                created_at=timestamp,
                updated_at=timestamp,
            )
            session.add(attempt)
        distributed = session.get(DistributedJob, assignment.job_id)
        if distributed is not None:
            distributed.status = "running"
            distributed.updated_at = timestamp
        job = session.get(Job, assignment.job_id)
        if job is not None:
            job.status = "running"
            job.updated_at = timestamp

    def _apply_completion_event(
        self, session: Session, event: Mapping[str, Any], timestamp: datetime
    ) -> None:
        payload = event["payload"]
        required = {
            "job_id",
            "assignment_id",
            "worker_id",
            "lease_id",
            "lease_epoch",
            "result",
            "result_sha256",
            "completed_at",
        }
        if not isinstance(payload, dict) or not required.issubset(payload):
            raise InvalidWorkloadError("invalid_completion_event")
        assignment = session.get(JobAssignment, str(payload["assignment_id"]))
        if assignment is None:
            raise UnknownJobError("assignment_not_found")
        self._validate_current_lease(assignment, payload)
        self._validate_assignment_event_aggregate(event, assignment)
        self._validate_authority_lease(session, assignment)
        self._validate_lease_active(assignment, timestamp)
        completed_at = payload["completed_at"]
        if (
            isinstance(completed_at, bool)
            or not isinstance(completed_at, int)
            or completed_at < 0
        ):
            raise InvalidWorkloadError("invalid_completion_time")
        if completed_at < _epoch(assignment.issued_at):
            raise InvalidWorkloadError("invalid_completion_time")
        if completed_at > _epoch(timestamp) + MAX_CAPABILITY_FUTURE_SKEW_SECONDS:
            raise InvalidWorkloadError("invalid_completion_time")
        if completed_at > _epoch(assignment.expires_at):
            raise StaleLeaseError("result_completed_after_lease_expiry")
        result = payload["result"]
        if not isinstance(result, dict):
            raise InvalidWorkloadError("invalid_result")
        digest = _sha256_json(result)
        if not isinstance(payload["result_sha256"], str) or payload[
            "result_sha256"
        ] != digest:
            raise InvalidWorkloadError("result_checksum_mismatch")
        attempt = session.scalar(
            select(WorkerAttempt).where(
                WorkerAttempt.worker_id == assignment.worker_id,
                WorkerAttempt.lease_id == assignment.lease_id,
            )
        )
        if attempt is None:
            attempt = WorkerAttempt(
                id=str(uuid.uuid4()),
                assignment_id=assignment.id,
                job_id=assignment.job_id,
                worker_id=assignment.worker_id,
                lease_id=assignment.lease_id,
                lease_epoch=assignment.lease_epoch,
                status="completed",
                receipt_at=None,
                result_json=None,
                result_sha256=None,
                error_code=None,
                acknowledged_at=None,
                created_at=timestamp,
                updated_at=timestamp,
            )
            session.add(attempt)
        attempt.status = "completed"
        attempt.result_json = canonical_json_text(result)
        attempt.result_sha256 = digest
        attempt.acknowledged_at = timestamp
        attempt.updated_at = timestamp
        assignment.status = "completed"
        assignment.completed_at = timestamp
        distributed = session.get(DistributedJob, assignment.job_id)
        if distributed is not None:
            distributed.status = "completed"
            distributed.result_sha256 = digest
            distributed.acknowledged_at = timestamp
            distributed.updated_at = timestamp
        job = session.get(Job, assignment.job_id)
        if job is not None:
            job.status = "completed"
            job.result_json = canonical_json_text(result)
            job.error_code = None
            job.updated_at = timestamp
        append_event(
            session,
            origin_device_id=self.authority_device_id,
            event_type="assignment.acknowledged",
            aggregate_id=assignment.id,
            aggregate_version=assignment.lease_epoch,
            payload={
                "job_id": assignment.job_id,
                "assignment_id": assignment.id,
                "worker_id": assignment.worker_id,
                "lease_id": assignment.lease_id,
                "lease_epoch": assignment.lease_epoch,
                "result_sha256": digest,
                "worker_event_id": str(event["event_id"]),
                "acknowledged_at": _epoch(timestamp),
            },
            now=timestamp,
        )

    def _apply_checkpoint_event(
        self, session: Session, event: Mapping[str, Any], timestamp: datetime
    ) -> None:
        payload = event["payload"]
        required = {
            "job_id",
            "assignment_id",
            "worker_id",
            "lease_id",
            "lease_epoch",
            "sequence",
            "state",
            "state_sha256",
        }
        if not isinstance(payload, dict) or not required.issubset(payload):
            raise InvalidWorkloadError("invalid_checkpoint_event")
        assignment = session.get(JobAssignment, str(payload["assignment_id"]))
        if assignment is None:
            raise UnknownJobError("assignment_not_found")
        self._validate_current_lease(assignment, payload)
        self._validate_assignment_event_aggregate(event, assignment)
        self._validate_authority_lease(session, assignment)
        self._validate_lease_active(assignment, timestamp)
        sequence = payload["sequence"]
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 1:
            raise InvalidWorkloadError("invalid_checkpoint_sequence")
        state = payload["state"]
        if not isinstance(state, dict):
            raise InvalidWorkloadError("invalid_checkpoint_state")
        state_hash = _sha256_json(state)
        if payload["state_sha256"] != state_hash:
            raise InvalidWorkloadError("checkpoint_checksum_mismatch")
        attempt = session.scalar(
            select(WorkerAttempt).where(
                WorkerAttempt.worker_id == assignment.worker_id,
                WorkerAttempt.lease_id == assignment.lease_id,
            )
        )
        if attempt is None:
            attempt = WorkerAttempt(
                id=str(uuid.uuid4()),
                assignment_id=assignment.id,
                job_id=assignment.job_id,
                worker_id=assignment.worker_id,
                lease_id=assignment.lease_id,
                lease_epoch=assignment.lease_epoch,
                status="running",
                receipt_at=timestamp,
                result_json=None,
                result_sha256=None,
                error_code=None,
                acknowledged_at=None,
                created_at=timestamp,
                updated_at=timestamp,
            )
            session.add(attempt)
            session.flush()
        existing = session.scalar(
            select(JobCheckpoint).where(
                JobCheckpoint.attempt_id == attempt.id,
                JobCheckpoint.sequence == sequence,
            )
        )
        if existing is None:
            last_sequence = session.scalar(
                select(func.max(JobCheckpoint.sequence)).where(
                    JobCheckpoint.attempt_id == attempt.id
                )
            )
            expected_sequence = int(last_sequence or 0) + 1
            if sequence != expected_sequence:
                raise InvalidWorkloadError("checkpoint_sequence_gap")
            session.add(
                JobCheckpoint(
                    id=str(uuid.uuid4()),
                    attempt_id=attempt.id,
                    sequence=sequence,
                    state_json=canonical_json_text(state),
                    checksum_sha256=state_hash,
                    created_at=timestamp,
                )
            )
        elif existing.checksum_sha256 != state_hash:
            raise InvalidWorkloadError("checkpoint_sequence_conflict")

    def _apply_failure_event(
        self, session: Session, event: Mapping[str, Any], timestamp: datetime
    ) -> None:
        payload = event["payload"]
        required = {
            "job_id",
            "assignment_id",
            "worker_id",
            "lease_id",
            "lease_epoch",
            "error_code",
        }
        if not isinstance(payload, dict) or not required.issubset(payload):
            raise InvalidWorkloadError("invalid_failure_event")
        assignment = session.get(JobAssignment, str(payload["assignment_id"]))
        if assignment is None:
            raise UnknownJobError("assignment_not_found")
        self._validate_current_lease(assignment, payload)
        self._validate_assignment_event_aggregate(event, assignment)
        self._validate_authority_lease(session, assignment)
        self._validate_lease_active(assignment, timestamp)
        assignment.status = "failed"
        assignment.completed_at = timestamp
        attempt = session.scalar(
            select(WorkerAttempt).where(
                WorkerAttempt.worker_id == assignment.worker_id,
                WorkerAttempt.lease_id == assignment.lease_id,
            )
        )
        if attempt is None:
            attempt = WorkerAttempt(
                id=str(uuid.uuid4()),
                assignment_id=assignment.id,
                job_id=assignment.job_id,
                worker_id=assignment.worker_id,
                lease_id=assignment.lease_id,
                lease_epoch=assignment.lease_epoch,
                status="failed",
                receipt_at=timestamp,
                result_json=None,
                result_sha256=None,
                error_code=str(payload["error_code"])[:80],
                acknowledged_at=None,
                created_at=timestamp,
                updated_at=timestamp,
            )
            session.add(attempt)
        else:
            attempt.status = "failed"
            attempt.error_code = str(payload["error_code"])[:80]
            attempt.updated_at = timestamp
        distributed = session.get(DistributedJob, assignment.job_id)
        if distributed is not None:
            distributed.status = "needs_reconciliation"
            distributed.updated_at = timestamp
        job = session.get(Job, assignment.job_id)
        if job is not None:
            job.status = "needs_reconciliation"
            job.error_code = str(payload["error_code"])[:80]
            job.updated_at = timestamp

    def _apply_interruption_event(
        self, session: Session, event: Mapping[str, Any], timestamp: datetime
    ) -> None:
        payload = event["payload"]
        required = {
            "job_id",
            "assignment_id",
            "worker_id",
            "lease_id",
            "lease_epoch",
            "error_code",
        }
        if not isinstance(payload, dict) or not required.issubset(payload):
            raise InvalidWorkloadError("invalid_interruption_event")
        assignment = session.get(JobAssignment, str(payload["assignment_id"]))
        if assignment is None:
            raise UnknownJobError("assignment_not_found")
        self._validate_current_lease(assignment, payload)
        self._validate_assignment_event_aggregate(event, assignment)
        self._validate_authority_lease(session, assignment)
        assignment.status = "needs_reconciliation"
        assignment.completed_at = timestamp
        attempt = session.scalar(
            select(WorkerAttempt).where(
                WorkerAttempt.worker_id == assignment.worker_id,
                WorkerAttempt.lease_id == assignment.lease_id,
            )
        )
        if attempt is None:
            attempt = WorkerAttempt(
                id=str(uuid.uuid4()),
                assignment_id=assignment.id,
                job_id=assignment.job_id,
                worker_id=assignment.worker_id,
                lease_id=assignment.lease_id,
                lease_epoch=assignment.lease_epoch,
                status="needs_reconciliation",
                receipt_at=timestamp,
                result_json=None,
                result_sha256=None,
                error_code="worker_process_interrupted",
                acknowledged_at=None,
                created_at=timestamp,
                updated_at=timestamp,
            )
            session.add(attempt)
        else:
            attempt.status = "needs_reconciliation"
            attempt.error_code = "worker_process_interrupted"
            attempt.updated_at = timestamp
        distributed = session.get(DistributedJob, assignment.job_id)
        if distributed is not None:
            distributed.status = "needs_reconciliation"
            distributed.updated_at = timestamp
        job = session.get(Job, assignment.job_id)
        if job is not None:
            job.status = "needs_reconciliation"
            job.error_code = "worker_process_interrupted"
            job.updated_at = timestamp

    def _apply_heartbeat_event(
        self, session: Session, event: Mapping[str, Any], timestamp: datetime
    ) -> None:
        payload = event["payload"]
        required = {"job_id", "lease_id", "lease_epoch", "expires_at"}
        if not isinstance(payload, dict) or not required.issubset(payload):
            raise InvalidWorkloadError("invalid_heartbeat_event")
        assignment = session.get(JobAssignment, str(payload["assignment_id"])) if "assignment_id" in payload else None
        distributed = session.get(DistributedJob, str(payload["job_id"]))
        if assignment is None and distributed is not None:
            assignment = session.get(JobAssignment, distributed.assignment_id)
        if assignment is None:
            raise UnknownJobError("assignment_not_found")
        self._validate_current_lease(assignment, payload)
        self._validate_assignment_event_aggregate(event, assignment)
        self._validate_authority_lease(session, assignment)
        self._validate_lease_active(assignment, timestamp)
        expires_at = payload["expires_at"]
        if isinstance(expires_at, bool) or not isinstance(expires_at, int):
            raise InvalidWorkloadError("invalid_heartbeat_expiry")
        if expires_at <= _epoch(timestamp):
            raise StaleLeaseError("heartbeat_expired")
        if expires_at < _epoch(assignment.expires_at):
            raise InvalidWorkloadError("heartbeat_shortens_lease")
        if expires_at > _epoch(timestamp) + MAX_LEASE_LIFETIME_SECONDS:
            raise InvalidWorkloadError("heartbeat_expiry_out_of_range")
        if expires_at > _epoch(assignment.issued_at) + MAX_LEASE_LIFETIME_SECONDS:
            raise InvalidWorkloadError("heartbeat_expiry_out_of_range")
        assignment.expires_at = datetime.fromtimestamp(expires_at, tz=UTC).replace(
            tzinfo=None
        )
        distributed = session.get(DistributedJob, assignment.job_id)
        if distributed is not None:
            distributed.lease_expires_at = assignment.expires_at
            distributed.updated_at = timestamp

    @staticmethod
    def _validate_assignment_event_aggregate(
        event: Mapping[str, Any], assignment: JobAssignment
    ) -> None:
        if (
            event.get("aggregate_id") != assignment.id
            or event.get("aggregate_version") != assignment.lease_epoch
        ):
            raise InvalidWorkloadError("event_aggregate_mismatch")

    @staticmethod
    def _validate_current_lease(
        assignment: JobAssignment, payload: Mapping[str, Any]
    ) -> None:
        if (
            payload.get("job_id") != assignment.job_id
            or payload.get("worker_id") != assignment.worker_id
            or payload.get("lease_id") != assignment.lease_id
            or payload.get("lease_epoch") != assignment.lease_epoch
        ):
            raise StaleLeaseError("stale_lease_epoch")

    @staticmethod
    def _validate_lease_active(
        assignment: JobAssignment, timestamp: datetime
    ) -> None:
        if assignment.expires_at <= timestamp:
            raise StaleLeaseError("lease_expired")

    @staticmethod
    def _validate_authority_lease(
        session: Session, assignment: JobAssignment
    ) -> None:
        distributed = session.get(DistributedJob, assignment.job_id)
        if (
            distributed is None
            or distributed.status not in {"assigned", "running"}
            or distributed.lease_id != assignment.lease_id
            or distributed.lease_epoch != assignment.lease_epoch
            or distributed.assignment_id != assignment.id
        ):
            raise StaleLeaseError("stale_lease_epoch")

    def job_state(self, job_id: str) -> dict[str, Any]:
        with self.factory() as session:
            job = session.get(Job, job_id)
            distributed = session.get(DistributedJob, job_id)
            if job is None or distributed is None:
                raise UnknownJobError("job_not_found")
            return {
                "job_id": job_id,
                "status": distributed.status,
                "stage1_status": job.status,
                "worker_id": distributed.assigned_worker_id,
                "assignment_id": distributed.assignment_id,
                "lease_id": distributed.lease_id,
                "lease_epoch": distributed.lease_epoch,
                "result_sha256": distributed.result_sha256,
                "acknowledged_at": distributed.acknowledged_at,
            }
