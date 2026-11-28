"""Worker-local durable receipt, execution, result, and acknowledgement store."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Callable, Mapping

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, sessionmaker

from pocketcloud.distributed.events import (
    append_event,
    event_body,
    event_matches_stored,
    validate_event_body,
    validate_remote_origin_sequence,
)
from pocketcloud.distributed.models import (
    DomainEvent,
    EventInbox,
    EventOutbox,
    JobAssignment,
    JobCheckpoint,
    SessionOutbox,
    TrustRecord,
    WorkerAttempt,
    WorkerLeaseEpochWatermark,
)
from pocketcloud.distributed.protocol import canonical_json_text
from pocketcloud.distributed.session import db_utcnow
from pocketcloud.distributed.workloads import (
    WorkloadNotRegisteredError,
    WorkloadValidationError,
    get_workload,
    validate_workload_payload,
)


MAX_LEASE_LIFETIME_SECONDS = 24 * 60 * 60


class WorkerStoreError(RuntimeError):
    pass


class UnknownAssignmentError(WorkerStoreError):
    pass


def _sha256_json(value: Any) -> str:
    return hashlib.sha256(canonical_json_text(value).encode("utf-8")).hexdigest()


def _epoch(value: datetime) -> int:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return int(value.timestamp())


class WorkerStore:
    """Persist every safety boundary before reporting it to the authority."""

    def __init__(
        self,
        factory: sessionmaker[Session],
        *,
        worker_device_id: str,
    ) -> None:
        self.factory = factory
        self.worker_device_id = worker_device_id

    def accept_assignment(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """Durably record an assignment and receipt before any execution."""
        with self.factory.begin() as session:
            return self.accept_assignment_in_session(session, body)

    def accept_assignment_in_session(
        self,
        session: Session,
        body: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Record an assignment in a caller-owned atomic transaction."""
        event = validate_event_body(body)
        if event["event_type"] != "assignment.issued":
            raise WorkerStoreError("not_an_assignment_event")
        payload = event["payload"]
        required = {
            "job_id",
            "assignment_id",
            "worker_id",
            "handler_id",
            "handler_version",
            "payload_schema_version",
            "payload",
            "payload_sha256",
            "lease_id",
            "lease_epoch",
            "expires_at",
        }
        if not isinstance(payload, dict) or not required.issubset(payload):
            raise WorkerStoreError("invalid_assignment_event")
        if payload["worker_id"] != self.worker_device_id:
            raise WorkerStoreError("assignment_not_for_this_worker")
        lease_epoch = payload["lease_epoch"]
        if (
            isinstance(lease_epoch, bool)
            or not isinstance(lease_epoch, int)
            or lease_epoch < 1
        ):
            raise WorkerStoreError("invalid_assignment_lease_epoch")
        if (
            event["aggregate_id"] != payload["assignment_id"]
            or event["aggregate_version"] != lease_epoch
        ):
            raise WorkerStoreError("assignment_event_aggregate_mismatch")
        try:
            descriptor = get_workload(str(payload["handler_id"]))
        except WorkloadNotRegisteredError as exc:
            raise WorkerStoreError("handler_not_registered") from exc
        if payload["handler_version"] != descriptor.version or payload[
            "payload_schema_version"
        ] != descriptor.payload_schema_version:
            raise WorkerStoreError("unsupported_handler_version")
        trust = session.scalar(
            select(TrustRecord).where(
                TrustRecord.local_device_id == self.worker_device_id,
                TrustRecord.peer_device_id == event["origin_device_id"],
                TrustRecord.revoked_at.is_(None),
            )
        )
        if trust is None or trust.role != "authority":
            raise WorkerStoreError("authority_not_trusted")
        try:
            allowed_handler_values = json.loads(trust.allowed_handlers_json)
        except (TypeError, json.JSONDecodeError) as exc:
            raise WorkerStoreError("handler_grant_invalid") from exc
        if not isinstance(allowed_handler_values, list) or not all(
            isinstance(value, str) for value in allowed_handler_values
        ):
            raise WorkerStoreError("handler_grant_invalid")
        if str(payload["handler_id"]) not in set(allowed_handler_values):
            raise WorkerStoreError("handler_not_authorized")
        try:
            validated_payload = validate_workload_payload(
                str(payload["handler_id"]), payload["payload"]
            )
        except WorkloadValidationError as exc:
            raise WorkerStoreError("invalid_payload") from exc
        payload_json = canonical_json_text(validated_payload)
        payload_hash = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
        if payload_hash != payload["payload_sha256"]:
            raise WorkerStoreError("payload_checksum_mismatch")
        expires_at = payload["expires_at"]
        if isinstance(expires_at, bool) or not isinstance(expires_at, int):
            raise WorkerStoreError("invalid_assignment_expiry")

        receipt_event: dict[str, Any] | None = None
        duplicate_assignment = False
        existing_inbox = session.get(EventInbox, str(event["event_id"]))
        if existing_inbox is not None:
            stored = session.get(DomainEvent, str(event["event_id"]))
            if stored is None or not event_matches_stored(stored, event):
                raise WorkerStoreError("event_id_reused_with_different_event")
            return {"accepted": True, "duplicate": True}
        timestamp = db_utcnow()
        assignment = session.get(JobAssignment, str(payload["assignment_id"]))
        self._require_applied_reconciliation(session, event, payload)
        if assignment is None:
            assignment = JobAssignment(
                id=str(payload["assignment_id"]),
                job_id=str(payload["job_id"]),
                worker_id=self.worker_device_id,
                lease_id=str(payload["lease_id"]),
                lease_epoch=int(payload["lease_epoch"]),
                status="received",
                issued_at=datetime.fromtimestamp(
                    int(event["created_at"]), tz=UTC
                ).replace(tzinfo=None),
                expires_at=datetime.fromtimestamp(expires_at, tz=UTC).replace(
                    tzinfo=None
                ),
                completed_at=None,
            )
            session.add(assignment)
            attempt = WorkerAttempt(
                id=str(uuid.uuid4()),
                assignment_id=assignment.id,
                job_id=assignment.job_id,
                worker_id=assignment.worker_id,
                lease_id=assignment.lease_id,
                lease_epoch=assignment.lease_epoch,
                status="received",
                receipt_at=timestamp,
                result_json=None,
                result_sha256=None,
                error_code=None,
                acknowledged_at=None,
                created_at=timestamp,
                updated_at=timestamp,
            )
            session.add(attempt)
            receipt_event = append_event(
                session,
                origin_device_id=self.worker_device_id,
                event_type="assignment.received",
                aggregate_id=assignment.id,
                aggregate_version=assignment.lease_epoch,
                payload={
                    "job_id": assignment.job_id,
                    "assignment_id": assignment.id,
                    "worker_id": assignment.worker_id,
                    "lease_id": assignment.lease_id,
                    "lease_epoch": assignment.lease_epoch,
                    "receipt_at": _epoch(timestamp),
                },
                now=timestamp,
            )
        else:
            duplicate_assignment = True
            if (
                assignment.lease_id != payload["lease_id"]
                or assignment.lease_epoch != payload["lease_epoch"]
                or assignment.job_id != payload["job_id"]
            ):
                raise WorkerStoreError("conflicting_assignment_receipt")
            issued_event = session.scalar(
                select(DomainEvent).where(
                    DomainEvent.event_type == "assignment.issued",
                    DomainEvent.aggregate_id == assignment.id,
                    DomainEvent.aggregate_version == assignment.lease_epoch,
                )
            )
            if issued_event is not None:
                issued_payload = json.loads(issued_event.payload_json)
                if not isinstance(issued_payload, dict) or issued_payload.get(
                    "payload_sha256"
                ) != payload["payload_sha256"]:
                    raise WorkerStoreError("conflicting_assignment_receipt")
            attempt = session.scalar(
                select(WorkerAttempt).where(
                    WorkerAttempt.worker_id == assignment.worker_id,
                    WorkerAttempt.lease_id == assignment.lease_id,
                )
            )
        try:
            validate_remote_origin_sequence(session, event)
        except ValueError as exc:
            raise WorkerStoreError(str(exc)) from exc
        session.add(
            DomainEvent(
                event_id=str(event["event_id"]),
                origin_device_id=str(event["origin_device_id"]),
                origin_sequence=int(event["origin_sequence"]),
                event_type=str(event["event_type"]),
                aggregate_id=str(event["aggregate_id"]),
                aggregate_version=int(event["aggregate_version"]),
                payload_json=canonical_json_text(payload),
                checksum_sha256=str(event["checksum_sha256"]),
                created_at=datetime.fromtimestamp(
                    int(event["created_at"]), tz=UTC
                ).replace(tzinfo=None),
            )
        )
        session.add(
            EventInbox(
                event_id=str(event["event_id"]),
                received_at=timestamp,
                applied_at=timestamp,
            )
        )
        return {
            "accepted": True,
            "duplicate": duplicate_assignment,
            "receipt_event": event_body(receipt_event) if receipt_event else None,
        }

    def _lease_epoch_watermark(
        self,
        session: Session,
        job_id: str,
    ) -> WorkerLeaseEpochWatermark | None:
        return session.get(
            WorkerLeaseEpochWatermark,
            (job_id, self.worker_device_id),
        )

    def _observe_lease_epoch(
        self,
        session: Session,
        *,
        job_id: str,
        assignment_id: str,
        lease_id: str,
        lease_epoch: int,
        timestamp: datetime,
    ) -> None:
        """Advance the durable highest-observed epoch for one worker/job."""
        if lease_epoch < 1:
            raise WorkerStoreError("invalid_assignment_lease_epoch")
        watermark = self._lease_epoch_watermark(session, job_id)
        if watermark is None:
            session.add(
                WorkerLeaseEpochWatermark(
                    job_id=job_id,
                    worker_id=self.worker_device_id,
                    highest_lease_epoch=lease_epoch,
                    assignment_id=assignment_id,
                    lease_id=lease_id,
                    updated_at=timestamp,
                )
            )
            return
        if lease_epoch < int(watermark.highest_lease_epoch):
            raise WorkerStoreError("lease_epoch_regression")
        if lease_epoch == int(watermark.highest_lease_epoch):
            if (
                watermark.assignment_id != assignment_id
                or watermark.lease_id != lease_id
            ):
                raise WorkerStoreError("lease_epoch_conflict")
            return
        watermark.highest_lease_epoch = lease_epoch
        watermark.assignment_id = assignment_id
        watermark.lease_id = lease_id
        watermark.updated_at = timestamp

    def _require_current_lease_watermark(
        self,
        session: Session,
        assignment: JobAssignment,
    ) -> None:
        """Require the assignment to be the worker's current lease context."""
        watermark = self._lease_epoch_watermark(session, assignment.job_id)
        if watermark is None:
            raise WorkerStoreError("assignment_epoch_not_current")
        if (
            int(watermark.highest_lease_epoch) != int(assignment.lease_epoch)
            or watermark.assignment_id != assignment.id
            or watermark.lease_id != assignment.lease_id
        ):
            raise WorkerStoreError("assignment_epoch_not_current")

    def _validate_reconciliation_binding(
        self,
        session: Session,
        reconciliation_payload: Mapping[str, Any],
        *,
        origin_device_id: str,
        job_id: str,
        assignment_id: str,
        lease_id: str,
        lease_epoch: int,
        require_quarantined_previous: bool,
    ) -> dict[str, Any]:
        """Validate one reconciliation decision against its prior attempt."""
        if not isinstance(reconciliation_payload, dict):
            raise WorkerStoreError("reconciliation_decision_invalid")
        previous_assignment_id = reconciliation_payload.get(
            "previous_assignment_id"
        )
        previous_worker_id = reconciliation_payload.get("previous_worker_id")
        previous_lease_id = reconciliation_payload.get("previous_lease_id")
        previous_epoch = reconciliation_payload.get("previous_lease_epoch")
        expiry_event_id = reconciliation_payload.get("expiry_event_id")
        reason = reconciliation_payload.get("reason")
        if (
            reconciliation_payload.get("job_id") != job_id
            or reconciliation_payload.get("assignment_id") != assignment_id
            or reconciliation_payload.get("worker_id")
            != self.worker_device_id
            or reconciliation_payload.get("new_lease_id") != lease_id
            or reconciliation_payload.get("new_lease_epoch") != lease_epoch
            or reconciliation_payload.get("decision")
            != "retry_with_new_epoch"
            or reason
            not in {"lease_expired", "failover", "uncertain_previous_attempt"}
            or not isinstance(previous_assignment_id, str)
            or not previous_assignment_id
            or not isinstance(previous_worker_id, str)
            or not previous_worker_id
            or not isinstance(previous_lease_id, str)
            or not previous_lease_id
            or isinstance(previous_epoch, bool)
            or not isinstance(previous_epoch, int)
            or previous_epoch < 1
            or previous_epoch >= lease_epoch
            or (
                expiry_event_id is not None
                and (
                    not isinstance(expiry_event_id, str)
                    or not expiry_event_id
                )
            )
        ):
            raise WorkerStoreError("reconciliation_decision_invalid")
        if previous_worker_id == self.worker_device_id:
            if reason == "failover":
                raise WorkerStoreError("reconciliation_decision_invalid")
            previous_attempt = session.scalar(
                select(WorkerAttempt).where(
                    WorkerAttempt.job_id == job_id,
                    WorkerAttempt.worker_id == self.worker_device_id,
                    WorkerAttempt.assignment_id == previous_assignment_id,
                    WorkerAttempt.lease_id == previous_lease_id,
                    WorkerAttempt.lease_epoch == previous_epoch,
                )
            )
            highest_local_epoch = int(
                session.scalar(
                    select(func.max(WorkerAttempt.lease_epoch)).where(
                        WorkerAttempt.job_id == job_id,
                        WorkerAttempt.worker_id == self.worker_device_id,
                        WorkerAttempt.lease_epoch < lease_epoch,
                    )
                )
                or 0
            )
            if (
                previous_attempt is None
                or highest_local_epoch != previous_epoch
                or (
                    require_quarantined_previous
                    and previous_attempt.status != "needs_reconciliation"
                )
            ):
                raise WorkerStoreError(
                    "reconciliation_previous_attempt_mismatch"
                )
        elif reason != "failover":
            raise WorkerStoreError("reconciliation_decision_invalid")
        if reason == "lease_expired":
            if not isinstance(expiry_event_id, str) or not expiry_event_id:
                raise WorkerStoreError("reconciliation_expiry_event_missing")
            expiry = session.get(DomainEvent, expiry_event_id)
            expiry_inbox = session.get(EventInbox, expiry_event_id)
            if (
                expiry is None
                or expiry.origin_device_id != origin_device_id
                or expiry.event_type != "assignment.expired"
                or expiry.aggregate_id != previous_assignment_id
                or expiry.aggregate_version != previous_epoch
                or expiry_inbox is None
                or expiry_inbox.applied_at is None
            ):
                raise WorkerStoreError("reconciliation_expiry_not_applied")
            try:
                expiry_payload = json.loads(expiry.payload_json)
            except (TypeError, json.JSONDecodeError) as exc:
                raise WorkerStoreError(
                    "reconciliation_expiry_not_applied"
                ) from exc
            if not isinstance(expiry_payload, dict) or (
                expiry_payload.get("job_id") != job_id
                or expiry_payload.get("assignment_id")
                != previous_assignment_id
                or expiry_payload.get("worker_id") != previous_worker_id
                or expiry_payload.get("lease_id") != previous_lease_id
                or expiry_payload.get("lease_epoch") != previous_epoch
            ):
                raise WorkerStoreError("reconciliation_expiry_not_applied")
        return dict(reconciliation_payload)

    def _require_applied_reconciliation(
        self,
        session: Session,
        event: Mapping[str, Any],
        payload: Mapping[str, Any],
        *,
        exclude_assignment_id: str | None = None,
    ) -> None:
        """Require a durable supersession decision before a replacement runs.

        Session authentication proves only that the authority sent an envelope.
        It does not prove that the worker durably applied the corresponding
        reconciliation and quarantined the earlier attempt. A replacement must
        therefore not become executable until that local state transition is
        present.
        """
        lease_epoch = int(payload["lease_epoch"])
        job_id = str(payload["job_id"])
        assignment_id = str(payload["assignment_id"])
        lease_id = str(payload["lease_id"])
        watermark = self._lease_epoch_watermark(session, job_id)
        if watermark is not None:
            highest_observed_epoch = int(watermark.highest_lease_epoch)
            if lease_epoch < highest_observed_epoch:
                raise WorkerStoreError("assignment_epoch_not_newer")
            if lease_epoch == highest_observed_epoch and (
                watermark.assignment_id != assignment_id
                or watermark.lease_id != lease_id
            ):
                raise WorkerStoreError("assignment_epoch_conflict")
        prior_conditions = [
            WorkerAttempt.job_id == job_id,
            WorkerAttempt.worker_id == self.worker_device_id,
            WorkerAttempt.lease_epoch < lease_epoch,
        ]
        if exclude_assignment_id is not None:
            prior_conditions.append(
                WorkerAttempt.assignment_id != exclude_assignment_id
            )
        prior_attempts = list(
            session.scalars(
                select(WorkerAttempt).where(*prior_conditions)
            )
        )
        if any(
            attempt.status != "needs_reconciliation"
            for attempt in prior_attempts
        ):
            raise WorkerStoreError("replacement_requires_reconciliation")
        if lease_epoch <= 1:
            self._observe_lease_epoch(
                session,
                job_id=job_id,
                assignment_id=assignment_id,
                lease_id=lease_id,
                lease_epoch=lease_epoch,
                timestamp=db_utcnow(),
            )
            return
        reconciliation = session.scalar(
            select(DomainEvent).where(
                DomainEvent.origin_device_id == event["origin_device_id"],
                DomainEvent.event_type == "assignment.reconciled",
                DomainEvent.aggregate_id == assignment_id,
                DomainEvent.aggregate_version == lease_epoch,
            )
        )
        if reconciliation is None:
            raise WorkerStoreError("replacement_requires_reconciliation")
        reconciliation_inbox = session.get(EventInbox, reconciliation.event_id)
        if reconciliation_inbox is None or reconciliation_inbox.applied_at is None:
            raise WorkerStoreError("reconciliation_not_applied")
        try:
            reconciliation_payload = json.loads(reconciliation.payload_json)
        except (TypeError, json.JSONDecodeError) as exc:
            raise WorkerStoreError("reconciliation_decision_invalid") from exc
        self._validate_reconciliation_binding(
            session,
            reconciliation_payload,
            origin_device_id=str(event["origin_device_id"]),
            job_id=job_id,
            assignment_id=assignment_id,
            lease_id=lease_id,
            lease_epoch=lease_epoch,
            require_quarantined_previous=True,
        )
        self._observe_lease_epoch(
            session,
            job_id=job_id,
            assignment_id=assignment_id,
            lease_id=lease_id,
            lease_epoch=lease_epoch,
            timestamp=db_utcnow(),
        )

    def execute_assignment(
        self,
        assignment_id: str,
        executor: Callable[[str, Mapping[str, Any], str, str], dict[str, Any]],
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Execute a registered workload once and persist its result first."""
        with self.factory.begin() as session:
            assignment = session.get(JobAssignment, assignment_id)
            if assignment is None:
                raise UnknownAssignmentError("assignment_not_found")
            # Sample the lease decision after the writer reservation is held.
            timestamp = db_utcnow(now)
            attempt = session.scalar(
                select(WorkerAttempt).where(
                    WorkerAttempt.assignment_id == assignment.id,
                    WorkerAttempt.worker_id == self.worker_device_id,
                )
            )
            if attempt is None:
                raise UnknownAssignmentError("attempt_not_found")
            if attempt.status == "completed":
                return {
                    "assignment_id": assignment.id,
                    "status": "completed",
                    "result_sha256": attempt.result_sha256,
                    "duplicate": True,
                }
            if attempt.status == "needs_reconciliation":
                raise WorkerStoreError("attempt_requires_reconciliation")
            if attempt.status == "executing":
                raise WorkerStoreError("attempt_already_executing")
            if attempt.status not in {"running", "received"}:
                raise WorkerStoreError("attempt_not_executable")
            self._require_current_lease_watermark(session, assignment)
            if assignment.expires_at <= timestamp:
                raise WorkerStoreError("assignment_lease_expired")
            details = self._assignment_details(session, assignment)
            if details is None:
                raise WorkerStoreError("assignment_payload_unavailable")
            if int(assignment.lease_epoch) > 1:
                issued_event = session.scalar(
                    select(DomainEvent).where(
                        DomainEvent.event_type == "assignment.issued",
                        DomainEvent.aggregate_id == assignment.id,
                        DomainEvent.aggregate_version == assignment.lease_epoch,
                    )
                )
                if issued_event is None:
                    raise WorkerStoreError("replacement_requires_reconciliation")
                try:
                    issued_payload = json.loads(issued_event.payload_json)
                except (TypeError, json.JSONDecodeError) as exc:
                    raise WorkerStoreError(
                        "reconciliation_decision_invalid"
                    ) from exc
                if not isinstance(issued_payload, dict):
                    raise WorkerStoreError("reconciliation_decision_invalid")
                self._require_applied_reconciliation(
                    session,
                    {"origin_device_id": issued_event.origin_device_id},
                    issued_payload,
                    exclude_assignment_id=assignment.id,
                )
            handler_id = details["handler_id"]
            payload_copy = dict(details["payload"])
            claimed = session.execute(
                update(WorkerAttempt)
                .where(
                    WorkerAttempt.id == attempt.id,
                    WorkerAttempt.status.in_(("running", "received")),
                )
                .values(status="executing", updated_at=timestamp)
            )
            if int(claimed.rowcount or 0) != 1:
                raise WorkerStoreError("attempt_already_executing")

        try:
            result = executor(
                handler_id,
                payload_copy,
                assignment.lease_id,
                str(assignment.lease_epoch),
            )
            if not isinstance(result, dict):
                raise ValueError("handler_result_must_be_object")
            result_json = canonical_json_text(result)
            result_hash = hashlib.sha256(result_json.encode("utf-8")).hexdigest()
        except Exception:
            failure_timestamp = db_utcnow()
            with self.factory.begin() as session:
                attempt = session.scalar(
                    select(WorkerAttempt).where(
                        WorkerAttempt.assignment_id == assignment_id,
                        WorkerAttempt.worker_id == self.worker_device_id,
                    )
                )
                assignment = session.get(JobAssignment, assignment_id)
                if attempt is None or assignment is None:
                    raise UnknownAssignmentError("attempt_not_found")
                if attempt.status != "executing":
                    return {
                        "assignment_id": assignment_id,
                        "status": attempt.status,
                        "discarded": True,
                    }
                attempt.status = "failed"
                attempt.error_code = "handler_failed"
                attempt.updated_at = failure_timestamp
                assignment.status = "failed"
                assignment.completed_at = failure_timestamp
                event = append_event(
                    session,
                    origin_device_id=self.worker_device_id,
                    event_type="assignment.failed",
                    aggregate_id=assignment.id,
                    aggregate_version=assignment.lease_epoch,
                    payload={
                        "job_id": assignment.job_id,
                        "assignment_id": assignment_id,
                        "worker_id": self.worker_device_id,
                        "lease_id": assignment.lease_id,
                        "lease_epoch": assignment.lease_epoch,
                        "error_code": "handler_failed",
                    },
                    now=failure_timestamp,
                )
            return {
                "assignment_id": assignment_id,
                "status": "failed",
                "event": event_body(event),
            }

        completed_timestamp = db_utcnow()
        with self.factory.begin() as session:
            attempt = session.scalar(
                select(WorkerAttempt).where(
                    WorkerAttempt.assignment_id == assignment_id,
                    WorkerAttempt.worker_id == self.worker_device_id,
                )
            )
            assignment = session.get(JobAssignment, assignment_id)
            if attempt is None or assignment is None:
                raise UnknownAssignmentError("attempt_not_found")
            if attempt.status == "completed":
                return {
                    "assignment_id": assignment_id,
                    "status": "completed",
                    "result_sha256": attempt.result_sha256,
                    "duplicate": True,
                }
            if attempt.status != "executing":
                raise WorkerStoreError("attempt_requires_reconciliation")
            attempt.status = "completed"
            attempt.result_json = result_json
            attempt.result_sha256 = result_hash
            attempt.error_code = None
            attempt.updated_at = completed_timestamp
            assignment.status = "completed"
            assignment.completed_at = completed_timestamp
            event = append_event(
                session,
                origin_device_id=self.worker_device_id,
                event_type="assignment.completed",
                aggregate_id=assignment.id,
                aggregate_version=assignment.lease_epoch,
                payload={
                    "job_id": assignment.job_id,
                    "assignment_id": assignment.id,
                    "worker_id": assignment.worker_id,
                    "lease_id": assignment.lease_id,
                    "lease_epoch": assignment.lease_epoch,
                    "result": result,
                    "result_sha256": result_hash,
                    "completed_at": _epoch(completed_timestamp),
                },
                now=completed_timestamp,
            )
        return {
            "assignment_id": assignment_id,
            "status": "completed",
            "result_sha256": result_hash,
            "event": event_body(event),
        }

    @staticmethod
    def _assignment_details(
        session: Session, assignment: JobAssignment
    ) -> dict[str, Any] | None:
        event = session.scalar(
            select(DomainEvent).where(
                DomainEvent.event_type == "assignment.issued",
                DomainEvent.aggregate_id == assignment.id,
                DomainEvent.aggregate_version == assignment.lease_epoch,
            )
        )
        if event is None:
            return None
        payload = json.loads(event.payload_json)
        if not isinstance(payload, dict):
            return None
        value = payload.get("payload")
        handler_id = payload.get("handler_id")
        if not isinstance(value, dict) or not isinstance(handler_id, str):
            return None
        return {"handler_id": handler_id, "payload": dict(value)}

    def persist_checkpoint(
        self,
        assignment_id: str,
        *,
        sequence: int,
        state: Mapping[str, Any],
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Persist a resumable checkpoint before reporting it to the authority."""
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 1:
            raise ValueError("checkpoint_sequence_must_be_positive")
        if not isinstance(state, Mapping):
            raise ValueError("checkpoint_state_must_be_object")
        state_text = canonical_json_text(dict(state))
        state_hash = hashlib.sha256(state_text.encode("utf-8")).hexdigest()
        with self.factory.begin() as session:
            assignment = session.get(JobAssignment, assignment_id)
            if assignment is None:
                raise UnknownAssignmentError("assignment_not_found")
            timestamp = db_utcnow(now)
            if assignment.expires_at <= timestamp:
                raise WorkerStoreError("assignment_lease_expired")
            attempt = session.scalar(
                select(WorkerAttempt).where(
                    WorkerAttempt.assignment_id == assignment.id,
                    WorkerAttempt.worker_id == self.worker_device_id,
                )
            )
            if attempt is None:
                raise UnknownAssignmentError("attempt_not_found")
            if attempt.status not in {"running", "received", "executing"}:
                raise WorkerStoreError("attempt_not_checkpointing")
            existing = session.scalar(
                select(JobCheckpoint).where(
                    JobCheckpoint.attempt_id == attempt.id,
                    JobCheckpoint.sequence == sequence,
                )
            )
            if existing is not None:
                if existing.checksum_sha256 != state_hash:
                    raise WorkerStoreError("checkpoint_sequence_conflict")
                return {
                    "attempt_id": attempt.id,
                    "sequence": sequence,
                    "checksum_sha256": state_hash,
                    "duplicate": True,
                }
            last_sequence = session.scalar(
                select(func.max(JobCheckpoint.sequence)).where(
                    JobCheckpoint.attempt_id == attempt.id
                )
            )
            expected_sequence = int(last_sequence or 0) + 1
            if sequence != expected_sequence:
                raise WorkerStoreError("checkpoint_sequence_gap")
            checkpoint = JobCheckpoint(
                id=str(uuid.uuid4()),
                attempt_id=attempt.id,
                sequence=sequence,
                state_json=state_text,
                checksum_sha256=state_hash,
                created_at=timestamp,
            )
            session.add(checkpoint)
            event = append_event(
                session,
                origin_device_id=self.worker_device_id,
                event_type="assignment.checkpointed",
                aggregate_id=assignment.id,
                aggregate_version=assignment.lease_epoch,
                payload={
                    "job_id": assignment.job_id,
                    "assignment_id": assignment.id,
                    "worker_id": assignment.worker_id,
                    "lease_id": assignment.lease_id,
                    "lease_epoch": assignment.lease_epoch,
                    "sequence": sequence,
                    "state": dict(state),
                    "state_sha256": state_hash,
                },
                now=timestamp,
            )
        return {
            "attempt_id": attempt.id,
            "sequence": sequence,
            "checksum_sha256": state_hash,
            "duplicate": False,
            "event": event_body(event),
        }

    def heartbeat(
        self,
        assignment_id: str,
        *,
        lease_seconds: int = 60,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Persist a lease heartbeat before reporting it to the authority."""
        if lease_seconds < 1 or lease_seconds > 24 * 60 * 60:
            raise ValueError("lease_seconds_out_of_range")
        with self.factory.begin() as session:
            assignment = session.get(JobAssignment, assignment_id)
            if assignment is None:
                raise UnknownAssignmentError("assignment_not_found")
            # Sample the heartbeat decision after the writer reservation is
            # held so a blocked writer cannot renew an already-expired lease.
            timestamp = db_utcnow(now)
            if assignment.worker_id != self.worker_device_id:
                raise UnknownAssignmentError("assignment_not_found")
            if assignment.expires_at <= timestamp:
                raise WorkerStoreError("assignment_lease_expired")
            attempt = session.scalar(
                select(WorkerAttempt).where(
                    WorkerAttempt.assignment_id == assignment.id,
                    WorkerAttempt.worker_id == self.worker_device_id,
                )
            )
            if attempt is None or attempt.status not in {
                "running",
                "received",
                "executing",
            }:
                raise WorkerStoreError("attempt_not_heartbeating")
            requested_expiry = timestamp + timedelta(seconds=lease_seconds)
            maximum_expiry = assignment.issued_at + timedelta(
                seconds=MAX_LEASE_LIFETIME_SECONDS
            )
            expires_at = min(requested_expiry, maximum_expiry)
            if expires_at <= timestamp:
                raise WorkerStoreError("assignment_lease_expired")
            # The worker-local lease follows the heartbeat it durably emits.
            # The authority independently validates and extends its copy; a
            # rejected heartbeat can only cause the authority to fence a
            # later result, never to grant the worker extra authority.
            assignment.expires_at = expires_at
            event = append_event(
                session,
                origin_device_id=self.worker_device_id,
                event_type="worker.heartbeat",
                aggregate_id=assignment.id,
                aggregate_version=assignment.lease_epoch,
                payload={
                    "job_id": assignment.job_id,
                    "assignment_id": assignment.id,
                    "worker_id": assignment.worker_id,
                    "lease_id": assignment.lease_id,
                    "lease_epoch": assignment.lease_epoch,
                    "expires_at": _epoch(expires_at),
                },
                now=timestamp,
            )
        return event_body(event)

    def acknowledge(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """Persist an authority acknowledgement for a worker result."""
        with self.factory.begin() as session:
            return self.acknowledge_in_session(session, body)

    def acknowledge_in_session(
        self,
        session: Session,
        body: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Persist an acknowledgement in a caller-owned atomic transaction."""
        event = validate_event_body(body)
        if event["event_type"] != "assignment.acknowledged":
            raise WorkerStoreError("not_an_acknowledgement_event")
        payload = event["payload"]
        required = {
            "job_id",
            "assignment_id",
            "worker_id",
            "lease_id",
            "lease_epoch",
            "result_sha256",
            "worker_event_id",
        }
        if not isinstance(payload, dict) or not required.issubset(payload):
            raise WorkerStoreError("invalid_acknowledgement_event")
        lease_epoch = payload["lease_epoch"]
        if (
            isinstance(lease_epoch, bool)
            or not isinstance(lease_epoch, int)
            or lease_epoch < 1
        ):
            raise WorkerStoreError("invalid_acknowledgement_lease_epoch")
        if (
            event["aggregate_id"] != payload["assignment_id"]
            or event["aggregate_version"] != lease_epoch
        ):
            raise WorkerStoreError("acknowledgement_event_aggregate_mismatch")
        existing = session.get(EventInbox, str(event["event_id"]))
        if existing is not None:
            stored = session.get(DomainEvent, str(event["event_id"]))
            if stored is None or not event_matches_stored(stored, event):
                raise WorkerStoreError("event_id_reused_with_different_event")
            return {"accepted": True, "duplicate": True}
        timestamp = db_utcnow()
        attempt = session.scalar(
            select(WorkerAttempt).where(
                WorkerAttempt.assignment_id == str(payload["assignment_id"]),
                WorkerAttempt.worker_id == self.worker_device_id,
                WorkerAttempt.lease_id == str(payload["lease_id"]),
                WorkerAttempt.lease_epoch == int(payload["lease_epoch"]),
            )
        )
        if attempt is None:
            raise UnknownAssignmentError("attempt_not_found")
        if payload["job_id"] != attempt.job_id:
            raise WorkerStoreError("acknowledgement_job_mismatch")
        if payload["worker_id"] != self.worker_device_id:
            raise WorkerStoreError("acknowledgement_worker_mismatch")
        if payload["result_sha256"] != attempt.result_sha256:
            raise WorkerStoreError("acknowledgement_result_mismatch")
        worker_event_id = str(payload["worker_event_id"])
        completion_event = session.get(DomainEvent, worker_event_id)
        if completion_event is None or completion_event.event_type != "assignment.completed":
            raise WorkerStoreError("acknowledgement_completion_event_missing")
        completion_payload = json.loads(completion_event.payload_json)
        if not isinstance(completion_payload, dict) or (
            completion_payload.get("result_sha256")
            != payload["result_sha256"]
            or completion_payload.get("assignment_id")
            != payload["assignment_id"]
            or completion_payload.get("lease_id")
            != payload["lease_id"]
            or completion_payload.get("lease_epoch")
            != payload["lease_epoch"]
        ):
            raise WorkerStoreError("acknowledgement_completion_event_mismatch")
        attempt.acknowledged_at = timestamp
        attempt.updated_at = timestamp
        worker_routes = list(
            session.scalars(
                select(SessionOutbox).where(
                    SessionOutbox.event_id == worker_event_id,
                    SessionOutbox.delivered_at.is_(None),
                )
            )
        )
        for route in worker_routes:
            route.delivered_at = timestamp
        session.flush()
        remaining_routes = session.scalar(
            select(func.count(SessionOutbox.id)).where(
                SessionOutbox.event_id == worker_event_id,
                SessionOutbox.delivered_at.is_(None),
            )
        )
        if int(remaining_routes or 0) == 0:
            worker_outbox = session.get(EventOutbox, worker_event_id)
            if worker_outbox is not None and worker_outbox.published_at is None:
                worker_outbox.published_at = timestamp
                worker_outbox.publish_attempts += 1
        try:
            validate_remote_origin_sequence(session, event)
        except ValueError as exc:
            raise WorkerStoreError(str(exc)) from exc
        session.add(
            DomainEvent(
                event_id=str(event["event_id"]),
                origin_device_id=str(event["origin_device_id"]),
                origin_sequence=int(event["origin_sequence"]),
                event_type=str(event["event_type"]),
                aggregate_id=str(event["aggregate_id"]),
                aggregate_version=int(event["aggregate_version"]),
                payload_json=canonical_json_text(payload),
                checksum_sha256=str(event["checksum_sha256"]),
                created_at=datetime.fromtimestamp(
                    int(event["created_at"]), tz=UTC
                ).replace(tzinfo=None),
            )
        )
        session.add(
            EventInbox(
                event_id=str(event["event_id"]),
                received_at=timestamp,
                applied_at=timestamp,
            )
        )
        return {"accepted": True, "duplicate": False}

    def apply_authority_expiry(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """Durably quarantine an assignment fenced by the authority."""
        with self.factory.begin() as session:
            return self.apply_authority_expiry_in_session(session, body)

    def apply_authority_expiry_in_session(
        self,
        session: Session,
        body: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Apply an expiry in a caller-owned atomic transaction."""
        event = validate_event_body(body)
        if event["event_type"] != "assignment.expired":
            raise WorkerStoreError("not_an_expiry_event")
        payload = event["payload"]
        required = {
            "job_id",
            "assignment_id",
            "worker_id",
            "lease_id",
            "lease_epoch",
        }
        if not isinstance(payload, dict) or not required.issubset(payload):
            raise WorkerStoreError("invalid_expiry_event")
        lease_epoch = payload["lease_epoch"]
        if (
            isinstance(lease_epoch, bool)
            or not isinstance(lease_epoch, int)
            or lease_epoch < 1
        ):
            raise WorkerStoreError("invalid_expiry_lease_epoch")
        if payload["worker_id"] != self.worker_device_id:
            raise WorkerStoreError("expiry_worker_mismatch")
        if (
            event["aggregate_id"] != payload["assignment_id"]
            or event["aggregate_version"] != lease_epoch
        ):
            raise WorkerStoreError("expiry_event_aggregate_mismatch")
        existing = session.get(EventInbox, str(event["event_id"]))
        if existing is not None:
            stored = session.get(DomainEvent, str(event["event_id"]))
            if stored is None or not event_matches_stored(stored, event):
                raise WorkerStoreError("event_id_reused_with_different_event")
            return {"accepted": True, "duplicate": True}
        timestamp = db_utcnow()
        try:
            validate_remote_origin_sequence(session, event)
        except ValueError as exc:
            raise WorkerStoreError(str(exc)) from exc
        assignment = session.scalar(
            select(JobAssignment).where(
                JobAssignment.id == str(payload["assignment_id"]),
                JobAssignment.worker_id == self.worker_device_id,
                JobAssignment.lease_id == str(payload["lease_id"]),
                JobAssignment.lease_epoch == lease_epoch,
            )
        )
        if assignment is None:
            raise UnknownAssignmentError("assignment_not_found")
        if payload["job_id"] != assignment.job_id:
            raise WorkerStoreError("expiry_job_mismatch")
        assignment.status = "expired"
        assignment.completed_at = timestamp
        attempt = session.scalar(
            select(WorkerAttempt).where(
                WorkerAttempt.assignment_id == assignment.id,
                WorkerAttempt.worker_id == self.worker_device_id,
            )
        )
        if attempt is not None:
            attempt.status = "needs_reconciliation"
            attempt.error_code = "assignment_lease_expired"
            attempt.updated_at = timestamp
        self._store_remote_event(session, event, timestamp)
        return {"accepted": True, "duplicate": False}

    def apply_authority_reconciliation(
        self, body: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Apply the authority's explicit reconciliation decision."""
        with self.factory.begin() as session:
            return self.apply_authority_reconciliation_in_session(session, body)

    def apply_authority_reconciliation_in_session(
        self,
        session: Session,
        body: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Apply reconciliation in a caller-owned atomic transaction."""
        event = validate_event_body(body)
        if event["event_type"] != "assignment.reconciled":
            raise WorkerStoreError("not_a_reconciliation_event")
        payload = event["payload"]
        required = {
            "job_id",
            "assignment_id",
            "worker_id",
            "previous_assignment_id",
            "previous_worker_id",
            "previous_lease_id",
            "previous_lease_epoch",
            "expiry_event_id",
            "new_lease_id",
            "new_lease_epoch",
            "reason",
            "decision",
        }
        if not isinstance(payload, dict) or not required.issubset(payload):
            raise WorkerStoreError("invalid_reconciliation_event")
        new_epoch = payload["new_lease_epoch"]
        if (
            isinstance(new_epoch, bool)
            or not isinstance(new_epoch, int)
            or new_epoch < 1
        ):
            raise WorkerStoreError("invalid_reconciliation_lease_epoch")
        if payload["worker_id"] != self.worker_device_id:
            raise WorkerStoreError("reconciliation_worker_mismatch")
        if (
            event["aggregate_id"] != payload["assignment_id"]
            or event["aggregate_version"] != new_epoch
        ):
            raise WorkerStoreError("reconciliation_event_aggregate_mismatch")
        existing = session.get(EventInbox, str(event["event_id"]))
        if existing is not None:
            stored = session.get(DomainEvent, str(event["event_id"]))
            if stored is None or not event_matches_stored(stored, event):
                raise WorkerStoreError("event_id_reused_with_different_event")
            return {"accepted": True, "duplicate": True}
        timestamp = db_utcnow()
        try:
            validate_remote_origin_sequence(session, event)
        except ValueError as exc:
            raise WorkerStoreError(str(exc)) from exc
        previous_worker_id = payload["previous_worker_id"]
        previous_assignment_id = payload["previous_assignment_id"]
        previous_lease_id = payload["previous_lease_id"]
        previous_epoch = payload["previous_lease_epoch"]
        reason = payload["reason"]
        new_lease_id = payload["new_lease_id"]
        job_id = str(payload["job_id"])
        assignment_id = str(payload["assignment_id"])
        if (
            isinstance(previous_epoch, bool)
            or not isinstance(previous_epoch, int)
            or previous_epoch < 1
            or new_epoch <= previous_epoch
            or not isinstance(new_lease_id, str)
            or not new_lease_id
            or not isinstance(previous_assignment_id, str)
            or not previous_assignment_id
            or reason
            not in {"lease_expired", "failover", "uncertain_previous_attempt"}
        ):
            raise WorkerStoreError("invalid_reconciliation_lease_epoch")
        watermark = self._lease_epoch_watermark(session, job_id)
        if watermark is not None:
            if new_epoch < int(watermark.highest_lease_epoch):
                raise WorkerStoreError("reconciliation_epoch_regression")
            if new_epoch == int(watermark.highest_lease_epoch) and (
                watermark.assignment_id != assignment_id
                or watermark.lease_id != new_lease_id
            ):
                raise WorkerStoreError("lease_epoch_conflict")
        self._validate_reconciliation_binding(
            session,
            payload,
            origin_device_id=str(event["origin_device_id"]),
            job_id=job_id,
            assignment_id=assignment_id,
            lease_id=new_lease_id,
            lease_epoch=new_epoch,
            require_quarantined_previous=False,
        )
        if previous_worker_id == self.worker_device_id:
            previous = session.scalar(
                select(JobAssignment).where(
                    JobAssignment.id == previous_assignment_id,
                    JobAssignment.worker_id == self.worker_device_id,
                    JobAssignment.lease_id == previous_lease_id,
                    JobAssignment.lease_epoch == previous_epoch,
                )
            )
            if previous is None:
                raise WorkerStoreError(
                    "reconciliation_previous_attempt_mismatch"
                )
            previous.status = "expired"
            previous.completed_at = timestamp
            previous_attempt = session.scalar(
                select(WorkerAttempt).where(
                    WorkerAttempt.assignment_id == previous.id,
                    WorkerAttempt.worker_id == self.worker_device_id,
                )
            )
            if previous_attempt is None:
                raise WorkerStoreError(
                    "reconciliation_previous_attempt_mismatch"
                )
            previous_attempt.status = "needs_reconciliation"
            previous_attempt.error_code = "authority_reconciled_assignment"
            previous_attempt.updated_at = timestamp
        other_local_conditions = [
            WorkerAttempt.job_id == job_id,
            WorkerAttempt.worker_id == self.worker_device_id,
            WorkerAttempt.lease_epoch < new_epoch,
        ]
        if previous_worker_id == self.worker_device_id:
            other_local_conditions.append(
                WorkerAttempt.assignment_id != previous_assignment_id
            )
        other_local_attempts = list(
            session.scalars(
                select(WorkerAttempt).where(*other_local_conditions)
            )
        )
        if any(
            attempt.status != "needs_reconciliation"
            for attempt in other_local_attempts
        ):
            raise WorkerStoreError("replacement_requires_reconciliation")
        self._observe_lease_epoch(
            session,
            job_id=job_id,
            assignment_id=assignment_id,
            lease_id=new_lease_id,
            lease_epoch=new_epoch,
            timestamp=timestamp,
        )
        self._store_remote_event(session, event, timestamp)
        return {"accepted": True, "duplicate": False}

    @staticmethod
    def _store_remote_event(
        session: Session,
        event: Mapping[str, Any],
        timestamp: datetime,
    ) -> None:
        session.add(
            DomainEvent(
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
        )
        session.add(
            EventInbox(
                event_id=str(event["event_id"]),
                received_at=timestamp,
                applied_at=timestamp,
            )
        )

    def reconcile_interrupted_attempts(self) -> int:
        """Quarantine attempts interrupted by worker restart; never replay blindly."""
        with self.factory.begin() as session:
            attempts = list(
                session.scalars(
                    select(WorkerAttempt).where(
                        WorkerAttempt.worker_id == self.worker_device_id,
                        WorkerAttempt.status.in_(("running", "received", "executing")),
                    )
                )
            )
            timestamp = db_utcnow()
            for attempt in attempts:
                attempt.status = "needs_reconciliation"
                attempt.error_code = "worker_process_interrupted"
                attempt.updated_at = timestamp
                assignment = session.get(JobAssignment, attempt.assignment_id)
                if assignment is not None:
                    assignment.status = "needs_reconciliation"
                    append_event(
                        session,
                        origin_device_id=self.worker_device_id,
                        event_type="worker.attempt_interrupted",
                        aggregate_id=assignment.id,
                        aggregate_version=assignment.lease_epoch,
                        payload={
                            "job_id": assignment.job_id,
                            "assignment_id": assignment.id,
                            "worker_id": assignment.worker_id,
                            "lease_id": assignment.lease_id,
                            "lease_epoch": assignment.lease_epoch,
                            "error_code": "worker_process_interrupted",
                        },
                        now=timestamp,
                    )
            return len(attempts)

    def attempt_state(self, assignment_id: str) -> dict[str, Any]:
        with self.factory() as session:
            attempt = session.scalar(
                select(WorkerAttempt).where(
                    WorkerAttempt.assignment_id == assignment_id,
                    WorkerAttempt.worker_id == self.worker_device_id,
                )
            )
            if attempt is None:
                raise UnknownAssignmentError("attempt_not_found")
            return {
                "assignment_id": assignment_id,
                "status": attempt.status,
                "result_sha256": attempt.result_sha256,
                "acknowledged_at": attempt.acknowledged_at,
                "error_code": attempt.error_code,
            }
