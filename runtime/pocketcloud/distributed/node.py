"""Small node adapters that connect durable stores to authenticated envelopes."""

from __future__ import annotations

from datetime import UTC, datetime
import json
from typing import Any, Callable, Mapping

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pocketcloud.distributed.authority import AuthorityStore
from pocketcloud.distributed.events import (
    mark_session_delivered,
    pending_session_envelopes,
)
from pocketcloud.distributed.models import DomainEvent, EventOutbox, SessionOutbox
from pocketcloud.distributed.protocol import (
    ENVELOPE_KIND_ASSIGNMENT,
    ENVELOPE_KIND_EVENT,
    envelope_kind_for_event_body,
)
from pocketcloud.distributed.scheduler import Scheduler
from pocketcloud.distributed.session import SessionError, SessionManager
from pocketcloud.distributed.worker_store import WorkerStore, WorkerStoreError


def _epoch(value: datetime) -> int:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return int(value.timestamp())


_WORKER_TO_AUTHORITY_EVENTS = frozenset(
    {
        "capability.registered",
        "assignment.received",
        "assignment.completed",
        "assignment.checkpointed",
        "assignment.failed",
        "worker.heartbeat",
        "worker.attempt_interrupted",
    }
)
_AUTHORITY_TO_WORKER_EVENTS = frozenset(
    {
        "assignment.issued",
        "assignment.acknowledged",
        "assignment.expired",
        "assignment.reconciled",
    }
)


def _event_recipient(
    event: Mapping[str, Any],
    *,
    local_device_id: str,
    peer_device_id: str,
) -> str | None:
    """Return the sole trusted recipient for one locally originated event."""
    if event["origin_device_id"] != local_device_id:
        return None
    event_type = str(event["event_type"])
    if event_type in _AUTHORITY_TO_WORKER_EVENTS:
        payload = event["payload"]
        worker_id = payload.get("worker_id") if isinstance(payload, Mapping) else None
        return worker_id if isinstance(worker_id, str) else None
    if event_type in _WORKER_TO_AUTHORITY_EVENTS:
        return peer_device_id
    return None


def _validate_event_pull_kind(
    kind: str,
    event_types: tuple[str, ...] | None,
) -> None:
    """Validate that a filtered event pull cannot request the wrong kind."""
    if kind not in {ENVELOPE_KIND_EVENT, ENVELOPE_KIND_ASSIGNMENT}:
        raise ValueError("invalid_envelope_kind")
    if event_types is None:
        return
    expected_kinds = {
        (
            ENVELOPE_KIND_ASSIGNMENT
            if event_type == "assignment.issued"
            else ENVELOPE_KIND_EVENT
        )
        for event_type in event_types
    }
    if len(expected_kinds) != 1:
        raise ValueError("event_types_must_share_envelope_kind")
    if kind not in expected_kinds:
        raise ValueError("envelope_kind_mismatch")


def _sign_pending_local_events(
    factory: sessionmaker[Session],
    sessions: SessionManager,
    *,
    session_id: str,
    local_device_id: str,
    peer_device_id: str,
    kind: str,
    event_types: tuple[str, ...] | None,
    limit: int,
) -> list[dict[str, Any]]:
    """Sign the next contiguous local event segment in one write transaction.

    The event scan and session-envelope allocation must share the SQLite writer
    reservation. Keeping a read transaction open while a second connection
    signs can deadlock in rollback-journal mode. The scan also refuses to skip
    an earlier routable event when a caller requests a filtered event type;
    doing so would make the skipped event fail the receiver's monotonic
    origin-sequence check forever.
    """
    if limit < 1 or limit > 1000:
        raise ValueError("limit_must_be_between_1_and_1000")
    with factory.begin() as session:
        pending = session.scalar(
            select(SessionOutbox.id)
            .where(
                SessionOutbox.session_id == session_id,
                SessionOutbox.delivered_at.is_(None),
            )
            .limit(1)
        )
        if pending is not None:
            return []
        existing_event_ids = set(
            session.scalars(
                select(SessionOutbox.event_id).where(
                    SessionOutbox.session_id == session_id
                )
            )
        )
        rows = session.execute(
            select(DomainEvent, EventOutbox)
            .join(EventOutbox, EventOutbox.event_id == DomainEvent.event_id)
            .where(
                DomainEvent.origin_device_id == local_device_id,
                EventOutbox.published_at.is_(None),
            )
            .order_by(DomainEvent.origin_sequence)
        ).all()
        candidates: list[dict[str, Any]] = []
        for event, _outbox in rows:
            if event.event_id in existing_event_ids:
                continue
            event_document = {
                "event_id": event.event_id,
                "origin_device_id": event.origin_device_id,
                "origin_sequence": event.origin_sequence,
                "event_type": event.event_type,
                "aggregate_id": event.aggregate_id,
                "aggregate_version": event.aggregate_version,
                "payload": json.loads(event.payload_json),
                "created_at": _epoch(event.created_at),
                "checksum_sha256": event.checksum_sha256,
            }
            recipient = _event_recipient(
                event_document,
                local_device_id=local_device_id,
                peer_device_id=peer_device_id,
            )
            if recipient != peer_device_id:
                continue
            derived_kind = envelope_kind_for_event_body(event_document)
            if derived_kind != kind:
                # The session stream is ordered across envelope kinds too. Do
                # not expose a later assignment around an earlier event (or
                # vice versa).
                break
            if event_types is not None and event.event_type not in event_types:
                # Do not bypass an earlier event merely because the caller
                # asked for a different type. The caller must drain the stream
                # in origin order first.
                break
            candidates.append(event_document)
            if len(candidates) >= limit:
                break
        envelopes: list[dict[str, Any]] = []
        for event_document in candidates:
            envelopes.append(
                sessions.sign_persisted_in_session(
                    session,
                    session_id=session_id,
                    kind=kind,
                    body=event_document,
                    event_id=str(event_document["event_id"]),
                    recipient_device_id=peer_device_id,
                )
            )
        return envelopes


class AuthorityNode:
    """Phone-side protocol facade."""

    def __init__(
        self,
        factory: sessionmaker[Session],
        *,
        authority_device_id: str,
    ) -> None:
        self.factory = factory
        self.authority_device_id = authority_device_id
        self.sessions = SessionManager(factory)
        self.store = AuthorityStore(
            factory, authority_device_id=authority_device_id
        )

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
        """Persist an assignment and return the exact sendable stream head.

        Reconciliation may require older assignment/event envelopes first. The
        returned value is therefore always the oldest pending envelope across
        both kinds, never a later replacement that would cause a sequence gap.
        """
        self.sessions.assert_session_peer(
            session_id,
            worker_id,
            expected_role="worker",
        )
        replacement = self.store.issue_assignment(
            session_id=session_id,
            job_id=job_id,
            worker_id=worker_id,
            lease_seconds=lease_seconds,
            allow_reconciliation=allow_reconciliation,
            now=now,
        )
        pending = pending_session_envelopes(
            self.factory,
            session_id,
            kind=None,
            limit=1,
        )
        # A concurrent transport may have confirmed every pending route after
        # issuance. The exact persisted replacement remains safe as a replay.
        return pending[0] if pending else replacement

    def pending_assignment_envelopes(
        self,
        *,
        session_id: str,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Return persisted assignment envelopes for a failed/lost transport."""
        self.sessions.session_peer_device_id(
            session_id,
            expected_role="worker",
        )
        return pending_session_envelopes(
            self.factory,
            session_id,
            kind="assignment",
            event_types=("assignment.issued",),
            limit=limit,
        )

    def dispatch_next(
        self,
        *,
        session_id: str,
        lease_seconds: int = 60,
    ) -> dict[str, Any] | None:
        """Schedule eligible work and return the sendable session stream head."""
        worker_id = self.sessions.session_peer_device_id(
            session_id,
            expected_role="worker",
        )
        scheduler = Scheduler(
            self.factory,
            authority_device_id=self.authority_device_id,
        )
        for job in scheduler.pending_jobs():
            try:
                requirements = json.loads(job.requirements_json)
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(requirements, dict):
                continue
            match = scheduler.select_worker(
                handler_id=job.handler_id,
                handler_version=job.handler_version,
                payload_schema_version=job.payload_schema_version,
                requirements=requirements,
                worker_id=worker_id,
            )
            if match is None:
                continue
            return self.issue_assignment(
                session_id=session_id,
                job_id=job.job_id,
                worker_id=match.worker_id,
                lease_seconds=lease_seconds,
            )
        return None

    def accept_worker_event(
        self, envelope: Mapping[str, Any]
    ) -> dict[str, Any]:
        with self.factory.begin() as session:
            verification = self.sessions.verify_in_session(
                session,
                envelope,
                expected_peer_role="worker",
            )
            body = verification.envelope.body
            if verification.envelope.kind != "event":
                raise SessionError("unexpected_envelope_kind")
            if body.get("origin_device_id") != verification.envelope.sender_device_id:
                raise SessionError("event_origin_mismatch")
            result = self.store.apply_worker_event_in_session(session, body)
        result["session_duplicate"] = verification.duplicate
        return result

    def pending_event_envelopes(
        self,
        *,
        session_id: str,
        kind: str = "event",
        limit: int = 100,
        event_types: tuple[str, ...] | None = None,
    ) -> list[dict[str, Any]]:
        _validate_event_pull_kind(kind, event_types)
        peer_device_id = self.sessions.session_peer_device_id(
            session_id,
            expected_role="worker",
        )
        pending = pending_session_envelopes(
            self.factory,
            session_id,
            kind=kind,
            event_types=event_types,
            limit=limit,
        )
        if pending:
            return pending
        return _sign_pending_local_events(
            self.factory,
            self.sessions,
            session_id=session_id,
            local_device_id=self.authority_device_id,
            peer_device_id=peer_device_id,
            kind=kind,
            event_types=event_types,
            limit=limit,
        )

    def confirm_event_published(
        self,
        session_id: str,
        event_id: str,
    ) -> int:
        """Clear one session delivery only after the transport reports success."""
        return mark_session_delivered(self.factory, session_id, event_id)


class WorkerNode:
    """Worker-side protocol facade with durable receipt-before-execution."""

    def __init__(
        self,
        factory: sessionmaker[Session],
        *,
        worker_device_id: str,
    ) -> None:
        self.factory = factory
        self.worker_device_id = worker_device_id
        self.sessions = SessionManager(factory)
        self.store = WorkerStore(factory, worker_device_id=worker_device_id)

    def accept_assignment(
        self,
        envelope: Mapping[str, Any],
        executor: Callable[[str, Mapping[str, Any], str, str], dict[str, Any]],
    ) -> dict[str, Any]:
        with self.factory.begin() as session:
            verification = self.sessions.verify_in_session(
                session,
                envelope,
                expected_peer_role="authority",
            )
            body = verification.envelope.body
            if verification.envelope.kind != "assignment":
                raise SessionError("unexpected_envelope_kind")
            if body.get("origin_device_id") != verification.envelope.sender_device_id:
                raise SessionError("event_origin_mismatch")
            accepted = self.store.accept_assignment_in_session(session, body)
        if accepted["duplicate"]:
            return {
                "accepted": True,
                "duplicate": True,
                "session_duplicate": verification.duplicate,
                "executed": False,
            }
        assignment_id = str(verification.envelope.body["payload"]["assignment_id"])
        try:
            execution = self.store.execute_assignment(assignment_id, executor)
        except WorkerStoreError as exc:
            if str(exc) != "assignment_lease_expired":
                raise
            # Acceptance and the session receipt already committed. An expired
            # historical assignment is durably received but must not execute;
            # its following expiry/reconciliation envelopes can still drain.
            return {
                **accepted,
                "accepted": True,
                "duplicate": False,
                "session_duplicate": verification.duplicate,
                "executed": False,
                "assignment_id": assignment_id,
                "status": "lease_expired",
                "error_code": "assignment_lease_expired",
            }
        return {
            **accepted,
            "accepted": True,
            "duplicate": False,
            "session_duplicate": verification.duplicate,
            "executed": True,
            **execution,
        }

    def pending_event_envelopes(
        self,
        *,
        session_id: str,
        kind: str = "event",
        limit: int = 100,
        event_types: tuple[str, ...] | None = None,
    ) -> list[dict[str, Any]]:
        _validate_event_pull_kind(kind, event_types)
        peer_device_id = self.sessions.session_peer_device_id(
            session_id,
            expected_role="authority",
        )
        pending = pending_session_envelopes(
            self.factory,
            session_id,
            kind=kind,
            event_types=event_types,
            limit=limit,
        )
        if pending:
            return pending
        return _sign_pending_local_events(
            self.factory,
            self.sessions,
            session_id=session_id,
            local_device_id=self.worker_device_id,
            peer_device_id=peer_device_id,
            kind=kind,
            event_types=event_types,
            limit=limit,
        )

    def confirm_event_published(
        self,
        session_id: str,
        event_id: str,
    ) -> int:
        """Clear a non-result session delivery after successful transport."""
        with self.factory() as session:
            event = session.get(DomainEvent, event_id)
            if event is None:
                raise SessionError("event_not_found")
            if event.event_type == "assignment.completed":
                raise SessionError("durable_acknowledgement_required")
        return mark_session_delivered(self.factory, session_id, event_id)

    def apply_authority_event(
        self, envelope: Mapping[str, Any]
    ) -> dict[str, Any]:
        with self.factory.begin() as session:
            verification = self.sessions.verify_in_session(
                session,
                envelope,
                expected_peer_role="authority",
            )
            body = verification.envelope.body
            if verification.envelope.kind != "event":
                raise SessionError("unexpected_envelope_kind")
            if body.get("origin_device_id") != verification.envelope.sender_device_id:
                raise SessionError("event_origin_mismatch")
            event_type = str(body.get("event_type"))
            if event_type == "assignment.acknowledged":
                result = self.store.acknowledge_in_session(session, body)
            elif event_type == "assignment.expired":
                result = self.store.apply_authority_expiry_in_session(
                    session, body
                )
            elif event_type == "assignment.reconciled":
                result = self.store.apply_authority_reconciliation_in_session(
                    session, body
                )
            else:
                raise SessionError("unsupported_authority_event")
        result["session_duplicate"] = verification.duplicate
        return result
