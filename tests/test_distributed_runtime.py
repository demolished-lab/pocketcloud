from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest import mock
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from pocketcloud.db import create_sqlite_engine, initialize_sqlite_file, make_session_factory
from pocketcloud.distributed.authority import AuthorityError, StaleLeaseError
from pocketcloud.distributed.bootstrap import establish_session_pair
from pocketcloud.distributed.events import event_checksum
from pocketcloud.distributed.node import AuthorityNode, WorkerNode
from pocketcloud.distributed.protocol import (
    ProtocolError,
    decode_envelope,
    sign_envelope,
)
from pocketcloud.distributed.scheduler import Scheduler
from pocketcloud.distributed.models import (
    DistributedSession,
    DomainEvent,
    EventInbox,
    JobAssignment,
    JobCheckpoint,
    SessionOutbox,
    WorkerAttempt,
    WorkerCapability,
    WorkerLeaseEpochWatermark,
)
from pocketcloud.distributed.session import SessionError, SessionManager
from pocketcloud.distributed.worker_store import WorkerStoreError
from pocketcloud.jobs import (
    IdempotencyConflict,
    create_job,
    reconcile_interrupted_jobs,
)
from pocketcloud.migrations import apply_migrations
from pocketcloud.models import Job

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS_DIR = REPOSITORY_ROOT / "runtime" / "pocketcloud" / "migrations"


def sign_unpersisted_for_test(
    manager: SessionManager,
    *,
    session_id: str,
    kind: str,
    body: dict[str, object],
    sent_at: int | None = None,
) -> dict[str, object]:
    """Create an adversarial test envelope without production outbox state."""
    with manager.factory.begin() as session:
        record = session.get(DistributedSession, session_id)
        if record is None:
            raise SessionError("session_not_found")
        record.send_sequence += 1
        timestamp = (
            sent_at
            if sent_at is not None
            else int(datetime.now(UTC).timestamp())
        )
        return sign_envelope(
            kind=kind,
            sender_device_id=record.local_device_id,
            session_id=session_id,
            sequence=int(record.send_sequence),
            sent_at=timestamp,
            body=body,
            key=bytes(record.send_key),
        )


def verify_in_session_for_test(
    manager: SessionManager,
    envelope: dict[str, object],
    *,
    expected_peer_role: str | None = None,
) -> object:
    """Advance a test receipt ledger without applying an event."""
    with manager.factory.begin() as session:
        return manager.verify_in_session(
            session,
            envelope,
            expected_peer_role=expected_peer_role,
        )


class DistributedRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(
            prefix="pocketcloud-distributed-", dir=Path.home()
        )
        self.root = Path(self.temporary.name)
        self.engines: list[object] = []
        self.authority_factory = self._factory("authority")
        self.worker_factory = self._factory("worker")
        self.authority_id = "phone-authority"
        self.worker_id = "windows-worker"
        self.session_id = establish_session_pair(
            self.authority_factory,
            self.worker_factory,
            authority_device_id=self.authority_id,
            authority_name="Test Phone",
            worker_device_id=self.worker_id,
            worker_name="Test Laptop",
            authority_handlers=("self_test.v1",),
            worker_handlers=("self_test.v1",),
        )
        self.authority = AuthorityNode(
            self.authority_factory, authority_device_id=self.authority_id
        )
        self.worker = WorkerNode(self.worker_factory, worker_device_id=self.worker_id)
        now = datetime.now(UTC)
        self.authority.store.register_capability(
            {
                "schema_version": "1",
                "worker_id": self.worker_id,
                "observed_at": now.isoformat().replace("+00:00", "Z"),
                "expires_at": (now + timedelta(minutes=10))
                .isoformat()
                .replace("+00:00", "Z"),
                "cpu": {
                    "logical_cores": {
                        "availability": "available",
                        "value": 12,
                    }
                },
                "ram": {
                    "available_bytes": {
                        "availability": "available",
                        "value": 8 * 1024 * 1024 * 1024,
                    }
                },
                "gpu": {
                    "device_count": {
                        "availability": "available",
                        "value": 1,
                    },
                    "vram_total_bytes": {
                        "availability": "available",
                        "value": 6 * 1024 * 1024 * 1024,
                    },
                },
                "load": {
                    "cpu_percent": {
                        "availability": "available",
                        "value": 5.0,
                    }
                },
                "handlers": [
                    {
                        "handler_id": "self_test.v1",
                        "version": "1",
                        "payload_schema_version": "1",
                    }
                ],
            }
        )

    def tearDown(self) -> None:
        for engine in self.engines:
            engine.dispose()
        self.temporary.cleanup()

    def _factory(self, name: str) -> sessionmaker[Session]:
        data_dir = self.root / name
        data_dir.mkdir(parents=True)
        database_path = data_dir / "state.sqlite3"
        engine = create_sqlite_engine(f"sqlite:///{database_path.as_posix()}")
        if os.name == "nt":
            # The production Stage 1 initializer intentionally enforces the
            # POSIX/Termux user model. The distributed authority is exercised
            # here as a host simulation, so Windows uses the same portable
            # engine without claiming Stage 1 phone-storage semantics.
            with engine.raw_connection() as raw_connection:
                cursor = raw_connection.cursor()
                try:
                    cursor.execute("PRAGMA journal_mode=WAL")
                    cursor.execute("PRAGMA synchronous=FULL")
                finally:
                    cursor.close()
        else:
            initialize_sqlite_file(engine, database_path)
        apply_migrations(engine, MIGRATIONS_DIR)
        self.engines.append(engine)
        return make_session_factory(engine)

    def _schedule(self, key: str = "distributed:1") -> str:
        job_id, created = self.authority.store.schedule_job(
            handler_id="self_test.v1",
            handler_version="1",
            payload_schema_version="1",
            idempotency_key=key,
            payload={"message": "hello from the phone"},
        )
        self.assertTrue(created)
        return job_id

    def _capability_snapshot(self, worker_id: str) -> dict[str, object]:
        now = datetime.now(UTC)
        return {
            "schema_version": "1.0.0",
            "worker_id": worker_id,
            "observed_at": now.isoformat().replace("+00:00", "Z"),
            "expires_at": (now + timedelta(minutes=10))
            .isoformat()
            .replace("+00:00", "Z"),
            "cpu": {
                "logical_cores": {
                    "availability": "available",
                    "value": 12,
                }
            },
            "ram": {
                "available_bytes": {
                    "availability": "available",
                    "value": 8 * 1024 * 1024 * 1024,
                }
            },
            "gpu": {
                "device_count": {
                    "availability": "available",
                    "value": 1,
                },
                "vram_total_bytes": {
                    "availability": "available",
                    "value": 6 * 1024 * 1024 * 1024,
                },
            },
            "load": {
                "cpu_percent": {
                    "availability": "available",
                    "value": 5.0,
                }
            },
            "handlers": [
                {
                    "handler_id": "self_test.v1",
                    "version": "1",
                    "payload_schema_version": "1",
                }
            ],
        }

    @staticmethod
    def _executor(
        calls: list[str],
    ) -> callable:
        def execute(
            handler_id: str,
            payload: dict[str, object],
            lease_id: str,
            lease_epoch: str,
        ) -> dict[str, object]:
            calls.append(lease_id)
            return {"handler": handler_id, "echo": payload["message"]}

        return execute

    def _next_authority_assignment(
        self,
        *,
        session_id: str | None = None,
    ) -> dict[str, object]:
        envelopes = self.authority.pending_assignment_envelopes(
            session_id=session_id or self.session_id,
            limit=1,
        )
        self.assertEqual(len(envelopes), 1)
        return envelopes[0]

    def _next_authority_event(
        self,
        session_id: str | None = None,
    ) -> dict[str, object]:
        envelopes = self.authority.pending_event_envelopes(
            session_id=session_id or self.session_id,
            limit=1,
        )
        self.assertEqual(len(envelopes), 1)
        return envelopes[0]

    def _next_worker_event(
        self,
        expected_type: str,
        *,
        node: WorkerNode | None = None,
    ) -> dict[str, object]:
        """Return the next worker event after enforcing stream contiguity.

        Worker event types share one ordered session stream. A filtered cold
        outbox request must not jump over an earlier receipt, interruption, or
        completion event, so tests intentionally drain one event at a time.
        """
        worker_node = node or self.worker
        envelopes = worker_node.pending_event_envelopes(
            session_id=self.session_id,
            limit=1,
        )
        self.assertEqual(len(envelopes), 1)
        self.assertEqual(envelopes[0]["body"]["event_type"], expected_type)
        return envelopes[0]

    def test_scheduler_requires_fresh_truthful_capability_observations(self) -> None:
        unavailable_worker = "unavailable-worker"
        self.authority.sessions.register_device(
            unavailable_worker, "Unavailable Worker", "worker"
        )
        now = datetime.now(UTC)
        self.authority.store.register_capability(
            {
                "schema_version": "1.0.0",
                "worker_id": unavailable_worker,
                "observed_at": now.isoformat().replace("+00:00", "Z"),
                "expires_at": (now + timedelta(minutes=10))
                .isoformat()
                .replace("+00:00", "Z"),
                "cpu": {
                    "logical_cores": {
                        "availability": "unavailable",
                        "value": None,
                        "reason": "probe_failed",
                    }
                },
                "ram": {
                    "available_bytes": {
                        "availability": "available",
                        "value": 1024,
                    }
                },
                "gpu": {
                    "device_count": {
                        "availability": "unavailable",
                        "value": None,
                    },
                    "vram_total_bytes": {
                        "availability": "unavailable",
                        "value": None,
                    },
                },
                "load": {
                    "cpu_percent": {
                        "availability": "unavailable",
                        "value": None,
                    }
                },
                "handlers": [
                    {
                        "handler_id": "self_test.v1",
                        "version": "1",
                        "payload_schema_version": "1",
                    }
                ],
            }
        )
        scheduler = Scheduler(
            self.authority_factory,
            authority_device_id=self.authority_id,
        )
        selected = scheduler.select_worker(
            handler_id="self_test.v1",
            handler_version="1",
            payload_schema_version="1",
            requirements={"min_logical_cores": 1},
        )
        self.assertIsNotNone(selected)
        self.assertEqual(selected.worker_id, self.worker_id)

        no_match = scheduler.select_worker(
            handler_id="self_test.v1",
            handler_version="1",
            payload_schema_version="1",
            requirements={"min_logical_cores": 999},
        )
        self.assertIsNone(no_match)

    def test_phone_preserves_pending_work_without_a_worker(self) -> None:
        job_id = self._schedule("distributed:phone-only")
        self.assertEqual(
            self.authority.store.job_state(job_id)["status"], "pending"
        )
        restarted_phone = AuthorityNode(
            self.authority_factory, authority_device_id=self.authority_id
        )
        state = restarted_phone.store.job_state(job_id)
        self.assertEqual(state["status"], "pending")
        self.assertIsNone(state["lease_id"])

    def test_checkpoint_is_persisted_before_it_is_reported(self) -> None:
        job_id = self._schedule("distributed:checkpoint")
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=60,
        )
        self.worker.store.accept_assignment(assignment["body"])
        checkpoint = self.worker.store.persist_checkpoint(
            str(assignment["body"]["payload"]["assignment_id"]),
            sequence=1,
            state={"progress": 50, "stage": "verified"},
        )
        self.assertEqual(len(checkpoint["checksum_sha256"]), 64)
        envelope = sign_unpersisted_for_test(self.worker.sessions,
            session_id=self.session_id,
            kind="event",
            body=checkpoint["event"],
        )
        self.assertTrue(self.authority.accept_worker_event(envelope)["accepted"])
        with self.authority_factory() as session:
            stored = session.query(JobCheckpoint).one()
            self.assertEqual(stored.sequence, 1)
            self.assertEqual(
                json.loads(stored.state_json),
                {"progress": 50, "stage": "verified"},
            )
            self.assertEqual(stored.checksum_sha256, checkpoint["checksum_sha256"])
        with self.assertRaisesRegex(
            WorkerStoreError,
            "checkpoint_sequence_conflict",
        ):
            self.worker.store.persist_checkpoint(
                str(assignment["body"]["payload"]["assignment_id"]),
                sequence=1,
                state={"progress": 51, "stage": "verified"},
            )

    def test_heartbeat_extends_only_the_current_lease(self) -> None:
        job_id = self._schedule("distributed:heartbeat")
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=5,
        )
        self.worker.store.accept_assignment(assignment["body"])
        heartbeat = self.worker.store.heartbeat(
            str(assignment["body"]["payload"]["assignment_id"]),
            lease_seconds=60,
        )
        envelope = sign_unpersisted_for_test(self.worker.sessions,
            session_id=self.session_id,
            kind="event",
            body=heartbeat,
        )
        self.assertTrue(self.authority.accept_worker_event(envelope)["accepted"])
        state = self.authority.store.job_state(job_id)
        self.assertEqual(state["status"], "assigned")

    def test_worker_persists_receipt_result_and_acknowledges_once(self) -> None:
        job_id = self._schedule()
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=60,
        )
        calls: list[str] = []
        accepted = self.worker.accept_assignment(assignment, self._executor(calls))
        self.assertTrue(accepted["accepted"])
        self.assertEqual(len(calls), 1)

        duplicate = self.worker.accept_assignment(assignment, self._executor(calls))
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(len(calls), 1, "a duplicate assignment must not execute twice")

        receipt_envelopes = self.worker.pending_event_envelopes(
            session_id=self.session_id,
            event_types=("assignment.received",),
        )
        self.assertEqual(len(receipt_envelopes), 1)
        self.assertTrue(
            self.authority.accept_worker_event(receipt_envelopes[0])["accepted"]
        )
        self.worker.confirm_event_published(
            self.session_id,
            str(receipt_envelopes[0]["body"]["event_id"]),
        )

        completion_envelopes = self.worker.pending_event_envelopes(
            session_id=self.session_id,
            event_types=("assignment.completed",),
        )
        self.assertEqual(len(completion_envelopes), 1)
        applied = self.authority.accept_worker_event(completion_envelopes[0])
        self.assertTrue(applied["accepted"])
        self.assertEqual(
            len(
                self.worker.pending_event_envelopes(
                    session_id=self.session_id,
                    event_types=("assignment.completed",),
                )
            ),
            1,
            "the result stays in the outbox until its durable authority acknowledgement",
        )
        state = self.authority.store.job_state(job_id)
        self.assertEqual(state["status"], "completed")
        self.assertIsNotNone(state["acknowledged_at"])

        replay = self.authority.accept_worker_event(completion_envelopes[0])
        self.assertTrue(replay["accepted"])
        self.assertTrue(replay["duplicate"])

        acknowledgements = self.authority.pending_event_envelopes(
            session_id=self.session_id,
            event_types=("assignment.acknowledged",),
        )
        self.assertEqual(len(acknowledgements), 1)
        acknowledged = self.worker.apply_authority_event(acknowledgements[0])
        self.assertTrue(acknowledged["accepted"])
        self.authority.confirm_event_published(
            self.session_id,
            str(acknowledgements[0]["body"]["event_id"]),
        )
        attempt = self.worker.store.attempt_state(
            str(assignment["body"]["payload"]["assignment_id"])
        )
        self.assertEqual(attempt["status"], "completed")
        self.assertIsNotNone(attempt["acknowledged_at"])
        self.assertEqual(
            self.worker.pending_event_envelopes(
                session_id=self.session_id,
                event_types=("assignment.completed",),
            ),
            [],
        )

    def test_offline_worker_restart_preserves_and_replays_result_once(self) -> None:
        job_id = self._schedule("distributed:offline")
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=60,
        )
        calls: list[str] = []
        self.worker.accept_assignment(assignment, self._executor(calls))

        restarted_worker = WorkerNode(
            self.worker_factory, worker_device_id=self.worker_id
        )
        self.assertEqual(restarted_worker.store.reconcile_interrupted_attempts(), 0)
        receipt = self._next_worker_event(
            "assignment.received", node=restarted_worker
        )
        self.assertTrue(self.authority.accept_worker_event(receipt)["accepted"])
        restarted_worker.confirm_event_published(
            self.session_id,
            str(receipt["body"]["event_id"]),
        )
        completion = self._next_worker_event(
            "assignment.completed", node=restarted_worker
        )
        self.assertTrue(self.authority.accept_worker_event(completion)["accepted"])
        self.assertEqual(self.authority.store.job_state(job_id)["status"], "completed")

        # A reconnect may sign the same durable event again. The event ID,
        # rather than transport delivery, is the idempotency authority.
        reconnect = sign_unpersisted_for_test(restarted_worker.sessions,
            session_id=self.session_id,
            kind="event",
            body=completion["body"],
        )
        replay = self.authority.accept_worker_event(reconnect)
        self.assertTrue(replay["accepted"])
        self.assertTrue(replay["duplicate"])
        self.assertEqual(len(calls), 1)

    def test_interrupted_worker_attempt_is_quarantined_not_replayed(self) -> None:
        job_id = self._schedule("distributed:interrupted")
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=60,
        )
        body = assignment["body"]
        self.worker.store.accept_assignment(body)

        restarted_worker = WorkerNode(
            self.worker_factory, worker_device_id=self.worker_id
        )
        self.assertEqual(restarted_worker.store.reconcile_interrupted_attempts(), 1)
        assignment_id = str(body["payload"]["assignment_id"])
        with self.assertRaisesRegex(Exception, "requires_reconciliation"):
            restarted_worker.store.execute_assignment(
                assignment_id, self._executor([])
            )
        self.assertEqual(
            restarted_worker.store.attempt_state(assignment_id)["status"],
            "needs_reconciliation",
        )
        receipt = self._next_worker_event(
            "assignment.received", node=restarted_worker
        )
        self.assertTrue(self.authority.accept_worker_event(receipt)["accepted"])
        restarted_worker.confirm_event_published(
            self.session_id,
            str(receipt["body"]["event_id"]),
        )
        interruption = self._next_worker_event(
            "worker.attempt_interrupted", node=restarted_worker
        )
        self.assertTrue(self.authority.accept_worker_event(interruption)["accepted"])
        self.assertEqual(
            self.authority.store.job_state(job_id)["status"],
            "needs_reconciliation",
        )
        with self.authority_factory() as session:
            mirrored = session.scalar(
                select(WorkerAttempt).where(
                    WorkerAttempt.lease_id == body["payload"]["lease_id"]
                )
            )
            self.assertIsNotNone(mirrored)
            self.assertEqual(mirrored.status, "needs_reconciliation")

    def test_expired_epoch_cannot_commit_after_worker_failover(self) -> None:
        job_id = self._schedule("distributed:stale")
        issued = datetime.now(UTC)
        first = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=60,
        )
        self.worker.store.accept_assignment(first["body"])
        self.assertTrue(
            self.authority.store.expire_lease(job_id, now=issued + timedelta(seconds=120))
        )
        self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=60,
            allow_reconciliation=True,
            now=issued + timedelta(seconds=120),
        )
        state = self.authority.store.job_state(job_id)
        self.assertEqual(state["lease_epoch"], 2)
        with self.authority_factory() as session:
            reconciliation = session.scalar(
                select(DomainEvent).where(
                    DomainEvent.event_type == "assignment.reconciled",
                    DomainEvent.aggregate_id == state["assignment_id"],
                )
            )
            self.assertIsNotNone(reconciliation)

        calls: list[str] = []
        old_result = self.worker.store.execute_assignment(
            str(first["body"]["payload"]["assignment_id"]), self._executor(calls)
        )
        self.assertEqual(len(calls), 1)
        stale_event = sign_unpersisted_for_test(self.worker.sessions,
            session_id=self.session_id,
            kind="event",
            body=old_result["event"],
        )
        with self.assertRaises(StaleLeaseError):
            self.authority.accept_worker_event(stale_event)

    def test_session_sequence_gap_is_rejected(self) -> None:
        first_job = self._schedule("distributed:sequence-1")
        second_job = self._schedule("distributed:sequence-2")
        first = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=first_job,
            worker_id=self.worker_id,
        )
        second_head = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=second_job,
            worker_id=self.worker_id,
        )
        self.assertEqual(second_head, first)
        self.authority.confirm_event_published(
            self.session_id,
            str(first["body"]["event_id"]),
        )
        second = self._next_authority_assignment()
        self.assertNotEqual(second, first)
        with self.assertRaisesRegex(SessionError, "sequence_gap"):
            verify_in_session_for_test(self.worker.sessions, second)
        self.assertFalse(verify_in_session_for_test(self.worker.sessions, first).duplicate)
        self.assertFalse(verify_in_session_for_test(self.worker.sessions, second).duplicate)

    def test_dispatch_is_bound_to_the_session_peer(self) -> None:
        second_factory = self._factory("second-worker")
        second_worker_id = "second-windows-worker"
        second_session = establish_session_pair(
            self.authority_factory,
            second_factory,
            authority_device_id=self.authority_id,
            authority_name="Test Phone",
            worker_device_id=second_worker_id,
            worker_name="Second Test Laptop",
            authority_handlers=("self_test.v1",),
            worker_handlers=("self_test.v1",),
        )
        self.authority.store.register_capability(
            self._capability_snapshot(second_worker_id)
        )
        job_id = self._schedule("distributed:session-peer")
        assignment = self.authority.dispatch_next(
            session_id=second_session,
            lease_seconds=60,
        )
        self.assertIsNotNone(assignment)
        self.assertEqual(
            assignment["body"]["payload"]["worker_id"],
            second_worker_id,
        )
        self.assertEqual(assignment["body"]["payload"]["job_id"], job_id)

        other_job = self._schedule("distributed:session-peer-mismatch")
        with self.assertRaisesRegex(SessionError, "session_peer_mismatch"):
            self.authority.issue_assignment(
                session_id=self.session_id,
                job_id=other_job,
                worker_id=second_worker_id,
            )

    def test_worker_event_cannot_claim_another_origin(self) -> None:
        job_id = self._schedule("distributed:origin-binding")
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=60,
        )
        accepted = self.worker.accept_assignment(assignment, self._executor([]))
        spoofed_body = dict(accepted["event"])
        spoofed_body["origin_device_id"] = "spoofed-worker"
        spoofed = sign_unpersisted_for_test(self.worker.sessions,
            session_id=self.session_id,
            kind="event",
            body=spoofed_body,
        )
        with self.assertRaisesRegex(SessionError, "event_origin_mismatch"):
            self.authority.accept_worker_event(spoofed)

    def test_expired_lease_requires_a_durable_sweep_before_replacement(self) -> None:
        job_id = self._schedule("distributed:expiry-sweep")
        issued = datetime.now(UTC)
        self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=1,
            now=issued,
        )
        with self.assertRaisesRegex(
            AuthorityError,
            "lease_requires_expiry_sweep",
        ):
            self.authority.issue_assignment(
                session_id=self.session_id,
                job_id=job_id,
                worker_id=self.worker_id,
                lease_seconds=60,
                allow_reconciliation=True,
                now=issued + timedelta(seconds=5),
            )
        self.assertEqual(
            self.authority.store.expire_due_leases(
                now=issued + timedelta(seconds=5)
            ),
            [job_id],
        )
        self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=60,
            allow_reconciliation=True,
            now=issued + timedelta(seconds=5),
        )
        self.assertEqual(self.authority.store.job_state(job_id)["lease_epoch"], 2)

    def test_result_arriving_after_authority_expiry_is_fenced(self) -> None:
        job_id = self._schedule("distributed:late-result")
        issued = datetime.now(UTC)
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=60,
            now=issued,
        )
        self.worker.store.accept_assignment(assignment["body"])
        execution = self.worker.store.execute_assignment(
            str(assignment["body"]["payload"]["assignment_id"]),
            self._executor([]),
        )
        self.assertTrue(
            self.authority.store.expire_lease(
                job_id,
                now=issued + timedelta(seconds=120),
            )
        )
        with self.assertRaisesRegex(StaleLeaseError, "stale_lease_epoch"):
            self.authority.store.apply_worker_event(
                execution["event"],
                now=issued + timedelta(seconds=120),
            )

    def test_running_lease_expiry_requires_reconciliation(self) -> None:
        job_id = self._schedule("distributed:running-expiry")
        issued = datetime.now(UTC)
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=60,
            now=issued,
        )
        accepted = self.worker.store.accept_assignment(assignment["body"])
        receipt = sign_unpersisted_for_test(self.worker.sessions,
            session_id=self.session_id,
            kind="event",
            body=accepted["receipt_event"],
        )
        self.assertTrue(self.authority.accept_worker_event(receipt)["accepted"])
        self.assertEqual(self.authority.store.job_state(job_id)["status"], "running")
        self.assertTrue(
            self.authority.store.expire_lease(
                job_id,
                now=issued + timedelta(seconds=120),
            )
        )
        self.assertEqual(
            self.authority.store.job_state(job_id)["status"],
            "needs_reconciliation",
        )

    def test_concurrent_event_allocation_keeps_origin_sequences_unique(self) -> None:
        def schedule(index: int) -> tuple[str, bool]:
            return self.authority.store.schedule_job(
                handler_id="self_test.v1",
                handler_version="1",
                payload_schema_version="1",
                idempotency_key=f"distributed:concurrent-event-{index}",
                payload={"message": f"event {index}"},
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(schedule, (1, 2)))
        self.assertTrue(all(created for _job_id, created in results))
        with self.authority_factory() as session:
            events = list(
                session.query(DomainEvent)
                .filter(DomainEvent.event_type == "job.created")
                .all()
            )
            self.assertEqual(len(events), 2)
            self.assertEqual(
                len({event.origin_sequence for event in events}),
                2,
            )

    def test_concurrent_worker_execution_claims_the_attempt_once(self) -> None:
        job_id = self._schedule("distributed:concurrent-execution")
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=60,
        )
        assignment_id = str(assignment["body"]["payload"]["assignment_id"])
        self.worker.store.accept_assignment(assignment["body"])
        entered = threading.Event()
        release = threading.Event()
        calls: list[str] = []

        def blocking_executor(
            handler_id: str,
            payload: dict[str, object],
            lease_id: str,
            lease_epoch: str,
        ) -> dict[str, object]:
            calls.append(lease_id)
            entered.set()
            release.wait(timeout=5)
            return {"handler": handler_id, "echo": payload["message"]}

        first_error: list[BaseException] = []

        def run_first() -> None:
            try:
                self.worker.store.execute_assignment(
                    assignment_id,
                    blocking_executor,
                )
            except BaseException as exc:  # pragma: no cover - asserted below
                first_error.append(exc)

        thread = threading.Thread(target=run_first)
        thread.start()
        self.assertTrue(entered.wait(timeout=5))
        with self.assertRaisesRegex(
            WorkerStoreError,
            "attempt_already_executing",
        ):
            self.worker.store.execute_assignment(
                assignment_id,
                self._executor(calls),
            )
        release.set()
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(first_error, [])
        self.assertEqual(len(calls), 1)

    def test_idempotency_key_covers_the_full_desired_state(self) -> None:
        job_id, created = self.authority.store.schedule_job(
            handler_id="self_test.v1",
            handler_version="1",
            payload_schema_version="1",
            idempotency_key="distributed:desired-state",
            payload={"message": "same payload"},
            requirements={"min_logical_cores": 1},
        )
        self.assertTrue(created)
        repeated_id, repeated_created = self.authority.store.schedule_job(
            handler_id="self_test.v1",
            handler_version="1",
            payload_schema_version="1",
            idempotency_key="distributed:desired-state",
            payload={"message": "same payload"},
            requirements={"min_logical_cores": 1},
        )
        self.assertEqual(repeated_id, job_id)
        self.assertFalse(repeated_created)
        with self.assertRaises(IdempotencyConflict):
            self.authority.store.schedule_job(
                handler_id="self_test.v1",
                handler_version="1",
                payload_schema_version="1",
                idempotency_key="distributed:desired-state",
                payload={"message": "same payload"},
                requirements={"min_logical_cores": 2},
            )

    def test_lost_assignment_envelope_is_retransmitted_with_same_sequence(self) -> None:
        first_job = self._schedule("distributed:outbox-first")
        first = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=first_job,
            worker_id=self.worker_id,
        )
        recovered_first = self.authority.pending_assignment_envelopes(
            session_id=self.session_id,
        )
        recovered_again = self.authority.pending_assignment_envelopes(
            session_id=self.session_id,
        )
        self.assertEqual(recovered_first, [first])
        self.assertEqual(recovered_again, [first])
        self.assertEqual(first["sequence"], recovered_first[0]["sequence"])
        self.assertFalse(verify_in_session_for_test(self.worker.sessions, recovered_first[0]).duplicate)

        second_job = self._schedule("distributed:outbox-second")
        second_head = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=second_job,
            worker_id=self.worker_id,
        )
        self.assertEqual(second_head, first)
        self.authority.confirm_event_published(
            self.session_id,
            str(first["body"]["event_id"]),
        )
        second = self._next_authority_assignment()
        self.assertNotEqual(second, first)
        self.assertFalse(verify_in_session_for_test(self.worker.sessions, second).duplicate)
        self.assertEqual(
            self.authority.pending_assignment_envelopes(
                session_id=self.session_id,
            ),
            [second],
        )
        self.authority.confirm_event_published(
            self.session_id,
            str(second["body"]["event_id"]),
        )
        self.assertEqual(
            self.authority.pending_assignment_envelopes(
                session_id=self.session_id,
            ),
            [],
        )

    def test_delayed_receipt_cannot_regress_a_completed_job(self) -> None:
        job_id = self._schedule("distributed:receipt-order")
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=60,
        )
        accepted = self.worker.store.accept_assignment(assignment["body"])
        execution = self.worker.store.execute_assignment(
            str(assignment["body"]["payload"]["assignment_id"]),
            self._executor([]),
        )
        completion = sign_unpersisted_for_test(self.worker.sessions,
            session_id=self.session_id,
            kind="event",
            body=execution["event"],
        )
        receipt = sign_unpersisted_for_test(self.worker.sessions,
            session_id=self.session_id,
            kind="event",
            body=accepted["receipt_event"],
        )
        self.assertTrue(self.authority.accept_worker_event(completion)["accepted"])
        self.assertEqual(self.authority.store.job_state(job_id)["status"], "completed")
        with self.assertRaisesRegex(
            AuthorityError,
            "origin_sequence_not_monotonic",
        ):
            self.authority.accept_worker_event(receipt)
        self.assertEqual(self.authority.store.job_state(job_id)["status"], "completed")

    def test_event_id_reuse_with_different_content_is_rejected(self) -> None:
        job_id = self._schedule("distributed:event-id-conflict")
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
        )
        accepted = self.worker.store.accept_assignment(assignment["body"])
        original = sign_unpersisted_for_test(self.worker.sessions,
            session_id=self.session_id,
            kind="event",
            body=accepted["receipt_event"],
        )
        self.assertTrue(self.authority.accept_worker_event(original)["accepted"])
        conflicting_body = dict(accepted["receipt_event"])
        conflicting_body["payload"] = dict(conflicting_body["payload"])
        conflicting_body["payload"]["receipt_at"] += 1
        conflicting_body["checksum_sha256"] = event_checksum(conflicting_body)
        conflicting = sign_unpersisted_for_test(self.worker.sessions,
            session_id=self.session_id,
            kind="event",
            body=conflicting_body,
        )
        with self.assertRaisesRegex(
            AuthorityError,
            "event_id_reused_with_different_event",
        ):
            self.authority.accept_worker_event(conflicting)

    def test_acknowledgement_must_bind_the_exact_worker_result(self) -> None:
        job_id = self._schedule("distributed:ack-binding")
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
        )
        self.worker.accept_assignment(assignment, self._executor([]))
        receipt = self._next_worker_event("assignment.received")
        self.assertTrue(self.authority.accept_worker_event(receipt)["accepted"])
        self.worker.confirm_event_published(
            self.session_id,
            str(receipt["body"]["event_id"]),
        )
        completion = self._next_worker_event("assignment.completed")
        self.assertTrue(self.authority.accept_worker_event(completion)["accepted"])
        with self.authority_factory() as session:
            acknowledgement_event = session.scalar(
                select(DomainEvent).where(
                    DomainEvent.event_type == "assignment.acknowledged",
                    DomainEvent.aggregate_id
                    == assignment["body"]["payload"]["assignment_id"],
                )
            )
            self.assertIsNotNone(acknowledgement_event)
            acknowledgement_body = {
                "event_id": acknowledgement_event.event_id,
                "origin_device_id": acknowledgement_event.origin_device_id,
                "origin_sequence": acknowledgement_event.origin_sequence,
                "event_type": acknowledgement_event.event_type,
                "aggregate_id": acknowledgement_event.aggregate_id,
                "aggregate_version": acknowledgement_event.aggregate_version,
                "payload": json.loads(acknowledgement_event.payload_json),
                "created_at": int(
                    acknowledgement_event.created_at.replace(
                        tzinfo=UTC
                    ).timestamp()
                ),
                "checksum_sha256": acknowledgement_event.checksum_sha256,
            }
        acknowledgement_body["payload"] = dict(acknowledgement_body["payload"])
        acknowledgement_body["payload"]["result_sha256"] = "0" * 64
        acknowledgement_body["checksum_sha256"] = event_checksum(acknowledgement_body)
        invalid = sign_unpersisted_for_test(self.authority.sessions,
            session_id=self.session_id,
            kind="event",
            body=acknowledgement_body,
        )
        with self.assertRaisesRegex(
            WorkerStoreError,
            "acknowledgement_result_mismatch",
        ):
            self.worker.apply_authority_event(invalid)

    def test_capability_freshness_schema_and_checksum_fail_closed(self) -> None:
        for worker_id in (
            "stale-capability-worker",
            "unsupported-capability-worker",
        ):
            self.authority.sessions.register_device(
                worker_id, worker_id, "worker"
            )
            self.authority.sessions.trust_peer(
                local_device_id=self.authority_id,
                peer_device_id=worker_id,
                role="worker",
                allowed_handlers=("self_test.v1",),
            )
        old_now = datetime.now(UTC)
        stale = self._capability_snapshot("stale-capability-worker")
        stale["observed_at"] = (old_now - timedelta(hours=1)).isoformat().replace(
            "+00:00", "Z"
        )
        stale["expires_at"] = (old_now + timedelta(minutes=10)).isoformat().replace(
            "+00:00", "Z"
        )
        with self.assertRaisesRegex(Exception, "stale_capability_observation"):
            self.authority.store.register_capability(stale)

        unsupported = self._capability_snapshot("unsupported-capability-worker")
        unsupported["schema_version"] = "999"
        with self.assertRaisesRegex(Exception, "unsupported_capability_schema_version"):
            self.authority.store.register_capability(unsupported)

        worker_id = "tampered-capability-worker"
        self.authority.sessions.register_device(worker_id, "Tampered Worker", "worker")
        self.authority.sessions.trust_peer(
            local_device_id=self.authority_id,
            peer_device_id=worker_id,
            role="worker",
            allowed_handlers=("self_test.v1",),
        )
        self.authority.store.register_capability(self._capability_snapshot(worker_id))
        older_snapshot = self._capability_snapshot(worker_id)
        observed = datetime.now(UTC) - timedelta(minutes=1)
        older_snapshot["observed_at"] = observed.isoformat().replace("+00:00", "Z")
        older_snapshot["expires_at"] = (observed + timedelta(minutes=10)).isoformat().replace(
            "+00:00", "Z"
        )
        with self.assertRaisesRegex(Exception, "stale_capability_observation"):
            self.authority.store.register_capability(older_snapshot)
        with self.authority_factory.begin() as session:
            capability = session.get(WorkerCapability, worker_id)
            snapshot = json.loads(capability.snapshot_json)
            snapshot["cpu"]["logical_cores"]["value"] = 999
            capability.snapshot_json = json.dumps(
                snapshot,
                sort_keys=True,
                separators=(",", ":"),
            )
        scheduler = Scheduler(
            self.authority_factory,
            authority_device_id=self.authority_id,
        )
        self.assertIsNone(
            scheduler.select_worker(
                handler_id="self_test.v1",
                handler_version="1",
                payload_schema_version="1",
                worker_id=worker_id,
            )
        )

    def test_scheduler_skips_an_unauthorized_best_worker(self) -> None:
        worker_id = "unauthorized-high-memory-worker"
        self.authority.sessions.register_device(worker_id, "Unauthorized Worker", "worker")
        self.authority.sessions.trust_peer(
            local_device_id=self.authority_id,
            peer_device_id=worker_id,
            role="worker",
            allowed_handlers=(),
        )
        snapshot = self._capability_snapshot(worker_id)
        snapshot["ram"]["available_bytes"]["value"] = 64 * 1024 * 1024 * 1024
        self.authority.store.register_capability(snapshot)
        scheduler = Scheduler(
            self.authority_factory,
            authority_device_id=self.authority_id,
        )
        selected = scheduler.select_worker(
            handler_id="self_test.v1",
            handler_version="1",
            payload_schema_version="1",
        )
        self.assertIsNotNone(selected)
        self.assertEqual(selected.worker_id, self.worker_id)

    def test_directional_session_keys_cannot_cross_streams(self) -> None:
        with self.authority_factory() as session:
            authority_session = session.get(DistributedSession, self.session_id)
            authority_send_key = bytes(authority_session.send_key)
            authority_receive_key = bytes(authority_session.receive_key)
        with self.worker_factory() as session:
            worker_session = session.get(DistributedSession, self.session_id)
            worker_send_key = bytes(worker_session.send_key)
            worker_receive_key = bytes(worker_session.receive_key)
        self.assertNotEqual(authority_send_key, authority_receive_key)
        self.assertEqual(authority_send_key, worker_receive_key)
        self.assertEqual(authority_receive_key, worker_send_key)
        forged_authority_event = sign_envelope(
            kind="event",
            sender_device_id=self.authority_id,
            session_id=self.session_id,
            sequence=1,
            sent_at=int(datetime.now(UTC).timestamp()),
            body={"event_id": "forged"},
            key=worker_send_key,
        )
        with self.assertRaisesRegex(ProtocolError, "invalid_signature"):
            verify_in_session_for_test(self.worker.sessions, forged_authority_event)

    def test_tampering_gap_and_revocation_are_rejected(self) -> None:
        job_id = self._schedule("distributed:security")
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
        )
        tampered = dict(assignment)
        tampered["body"] = dict(assignment["body"])
        tampered["body"]["payload"] = dict(assignment["body"]["payload"])
        tampered["body"]["payload"]["worker_id"] = "other-worker"
        with self.assertRaises(ProtocolError):
            verify_in_session_for_test(self.worker.sessions, tampered)

        duplicate_json = (
            b'{"v":1,"v":1,"kind":"assignment","sender_device_id":"phone",'
            b'"session_id":"session","sequence":1,"sent_at":1,"body":{},'
            b'"body_sha256":"' + b"0" * 64 + b'","signature":"00"}'
        )
        with self.assertRaisesRegex(ProtocolError, "duplicate_json_key"):
            decode_envelope(duplicate_json)

        self.authority.sessions.revoke_peer(self.worker_id)
        with self.assertRaises(SessionError):
            verify_in_session_for_test(self.authority.sessions, assignment)

    def test_stage_one_restart_does_not_resurrect_distributed_pending_work(self) -> None:
        job_id = self._schedule("distributed:restart-reconciliation")
        self.assertEqual(reconcile_interrupted_jobs(self.authority_factory), 0)
        state = self.authority.store.job_state(job_id)
        self.assertEqual(state["status"], "pending")
        self.assertEqual(state["stage1_status"], "pending")

        with self.authority_factory.begin() as session:
            job = session.get(Job, job_id)
            self.assertIsNotNone(job)
            job.status = "needs_reconciliation"
            job.updated_at = datetime.now(UTC).replace(tzinfo=None)
        scheduler = Scheduler(
            self.authority_factory,
            authority_device_id=self.authority_id,
        )
        self.assertEqual(scheduler.pending_jobs(), [])
        with self.assertRaisesRegex(AuthorityError, "job_requires_reconciliation"):
            self.authority.issue_assignment(
                session_id=self.session_id,
                job_id=job_id,
                worker_id=self.worker_id,
            )

    def test_assignment_event_and_session_envelope_are_atomic(self) -> None:
        job_id = self._schedule("distributed:atomic-assignment")
        with mock.patch.object(
            self.authority.store.sessions,
            "sign_persisted_in_session",
            side_effect=RuntimeError("injected_envelope_failure"),
        ):
            with self.assertRaisesRegex(RuntimeError, "injected_envelope_failure"):
                self.authority.issue_assignment(
                    session_id=self.session_id,
                    job_id=job_id,
                    worker_id=self.worker_id,
                )
        with self.authority_factory() as session:
            self.assertEqual(session.query(JobAssignment).count(), 0)
            self.assertEqual(
                session.query(DomainEvent)
                .filter(DomainEvent.event_type == "assignment.issued")
                .count(),
                0,
            )
            self.assertEqual(session.query(SessionOutbox).count(), 0)
        self.assertEqual(self.authority.store.job_state(job_id)["status"], "pending")

        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
        )
        body = assignment["body"]
        assignment_id = str(body["payload"]["assignment_id"])
        self.assertEqual(body["aggregate_id"], assignment_id)
        self.assertEqual(
            body["aggregate_version"],
            body["payload"]["lease_epoch"],
        )
        self.assertEqual(assignment["kind"], "assignment")
        self.assertEqual(
            self.authority.pending_assignment_envelopes(
                session_id=self.session_id
            ),
            [assignment],
        )

    def test_heartbeat_extends_the_worker_local_lease(self) -> None:
        job_id = self._schedule("distributed:local-heartbeat")
        issued = datetime.now(UTC)
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=5,
            now=issued,
        )
        self.worker.store.accept_assignment(assignment["body"])
        heartbeat = self.worker.store.heartbeat(
            str(assignment["body"]["payload"]["assignment_id"]),
            lease_seconds=60,
            now=issued + timedelta(seconds=1),
        )
        envelope = sign_unpersisted_for_test(self.worker.sessions,
            session_id=self.session_id,
            kind="event",
            body=heartbeat,
        )
        self.assertTrue(self.authority.accept_worker_event(envelope)["accepted"])
        checkpoint = self.worker.store.persist_checkpoint(
            str(assignment["body"]["payload"]["assignment_id"]),
            sequence=1,
            state={"progress": 10},
            now=issued + timedelta(seconds=10),
        )
        self.assertEqual(checkpoint["sequence"], 1)

    def test_worker_applies_authority_expiry_and_quarantines_attempt(self) -> None:
        job_id = self._schedule("distributed:apply-expiry")
        issued = datetime.now(UTC)
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=1,
            now=issued,
        )
        verify_in_session_for_test(self.worker.sessions, assignment)
        verify_in_session_for_test(self.worker.sessions, assignment)
        self.worker.store.accept_assignment(assignment["body"])
        self.authority.confirm_event_published(
            self.session_id,
            str(assignment["body"]["event_id"]),
        )
        self.assertTrue(
            self.authority.store.expire_lease(
                job_id,
                now=issued + timedelta(seconds=5),
            )
        )
        expiry = self.authority.pending_event_envelopes(
            session_id=self.session_id,
            event_types=("assignment.expired",),
        )[0]
        self.assertTrue(self.worker.apply_authority_event(expiry)["accepted"])
        assignment_id = str(assignment["body"]["payload"]["assignment_id"])
        self.assertEqual(
            self.worker.store.attempt_state(assignment_id)["status"],
            "needs_reconciliation",
        )
        with self.assertRaisesRegex(WorkerStoreError, "requires_reconciliation"):
            self.worker.store.execute_assignment(
                assignment_id,
                self._executor([]),
            )

    def test_worker_applies_reconciliation_before_replacement_assignment(self) -> None:
        job_id = self._schedule("distributed:apply-reconciliation")
        issued = datetime.now(UTC)
        first = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=1,
            now=issued,
        )
        verify_in_session_for_test(self.worker.sessions, first)
        self.worker.store.accept_assignment(first["body"])
        self.authority.confirm_event_published(
            self.session_id,
            str(first["body"]["event_id"]),
        )
        self.assertTrue(
            self.authority.store.expire_lease(
                job_id,
                now=issued + timedelta(seconds=5),
            )
        )
        stream_head = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=60,
            allow_reconciliation=True,
            now=issued + timedelta(seconds=5),
        )
        self.assertEqual(stream_head["body"]["event_type"], "assignment.expired")
        authority_events = self.authority.pending_event_envelopes(
            session_id=self.session_id,
            limit=1,
        )
        self.assertEqual(len(authority_events), 1)
        expiry = authority_events[0]
        self.assertEqual(expiry["body"]["event_type"], "assignment.expired")
        self.assertTrue(self.worker.apply_authority_event(expiry)["accepted"])
        self.authority.confirm_event_published(
            self.session_id,
            str(expiry["body"]["event_id"]),
        )

        authority_events = self.authority.pending_event_envelopes(
            session_id=self.session_id,
            limit=1,
        )
        self.assertEqual(len(authority_events), 1)
        reconciliation = authority_events[0]
        self.assertEqual(
            reconciliation["body"]["event_type"], "assignment.reconciled"
        )
        self.assertTrue(
            self.worker.apply_authority_event(reconciliation)["accepted"]
        )
        first_assignment_id = str(first["body"]["payload"]["assignment_id"])
        self.assertEqual(
            self.worker.store.attempt_state(first_assignment_id)["status"],
            "needs_reconciliation",
        )
        self.authority.confirm_event_published(
            self.session_id,
            str(reconciliation["body"]["event_id"]),
        )
        pending_assignments = self.authority.pending_assignment_envelopes(
            session_id=self.session_id
        )
        self.assertEqual(len(pending_assignments), 1)
        replacement = pending_assignments[0]
        self.assertEqual(replacement["body"]["payload"]["lease_epoch"], 2)

    def test_reconciliation_persists_highest_observed_lease_watermark(
        self,
    ) -> None:
        job_id = self._schedule("distributed:lease-watermark")
        issued = datetime.now(UTC)
        first = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=60,
            now=issued,
        )
        verify_in_session_for_test(self.worker.sessions, first)
        self.worker.store.accept_assignment(first["body"])
        self.authority.confirm_event_published(
            self.session_id,
            str(first["body"]["event_id"]),
        )
        self.assertTrue(
            self.authority.store.expire_lease(
                job_id,
                now=issued + timedelta(seconds=120),
            )
        )
        stream_head = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=60,
            allow_reconciliation=True,
            now=issued + timedelta(seconds=120),
        )
        self.assertEqual(stream_head["body"]["event_type"], "assignment.expired")
        expiry = self.authority.pending_event_envelopes(
            session_id=self.session_id,
            limit=1,
        )[0]
        self.assertTrue(self.worker.apply_authority_event(expiry)["accepted"])
        self.authority.confirm_event_published(
            self.session_id,
            str(expiry["body"]["event_id"]),
        )
        reconciliation = self.authority.pending_event_envelopes(
            session_id=self.session_id,
            limit=1,
        )[0]
        self.assertTrue(
            self.worker.apply_authority_event(reconciliation)["accepted"]
        )
        self.authority.confirm_event_published(
            self.session_id,
            str(reconciliation["body"]["event_id"]),
        )
        replacement = self._next_authority_assignment()

        with self.worker_factory() as session:
            watermark = session.get(
                WorkerLeaseEpochWatermark,
                (job_id, self.worker_id),
            )
            self.assertIsNotNone(watermark)
            self.assertEqual(watermark.highest_lease_epoch, 2)
            self.assertEqual(
                watermark.assignment_id,
                replacement["body"]["payload"]["assignment_id"],
            )
            self.assertEqual(
                watermark.lease_id,
                replacement["body"]["payload"]["lease_id"],
            )

        calls: list[str] = []
        accepted = self.worker.accept_assignment(
            replacement,
            self._executor(calls),
        )
        self.assertTrue(accepted["accepted"])
        self.assertEqual(len(calls), 1)

    def test_lease_watermark_rejects_a_conflicting_epoch_context(self) -> None:
        job_id = self._schedule("distributed:lease-watermark-conflict")
        issued = datetime.now(UTC)
        first = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=60,
            now=issued,
        )
        verify_in_session_for_test(self.worker.sessions, first)
        self.worker.store.accept_assignment(first["body"])
        self.authority.confirm_event_published(
            self.session_id,
            str(first["body"]["event_id"]),
        )
        self.assertTrue(
            self.authority.store.expire_lease(
                job_id,
                now=issued + timedelta(seconds=120),
            )
        )
        stream_head = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=60,
            allow_reconciliation=True,
            now=issued + timedelta(seconds=120),
        )
        self.assertEqual(stream_head["body"]["event_type"], "assignment.expired")
        expiry = self.authority.pending_event_envelopes(
            session_id=self.session_id,
            limit=1,
        )[0]
        self.assertTrue(self.worker.apply_authority_event(expiry)["accepted"])
        self.authority.confirm_event_published(
            self.session_id,
            str(expiry["body"]["event_id"]),
        )
        reconciliation = self.authority.pending_event_envelopes(
            session_id=self.session_id,
            limit=1,
        )[0]
        self.assertTrue(
            self.worker.apply_authority_event(reconciliation)["accepted"]
        )
        self.authority.confirm_event_published(
            self.session_id,
            str(reconciliation["body"]["event_id"]),
        )
        replacement = self._next_authority_assignment()

        forged_body = dict(replacement["body"])
        forged_payload = dict(forged_body["payload"])
        forged_assignment_id = str(uuid.uuid4())
        forged_lease_id = str(uuid.uuid4())
        forged_payload["assignment_id"] = forged_assignment_id
        forged_payload["lease_id"] = forged_lease_id
        forged_body["event_id"] = str(uuid.uuid4())
        forged_body["aggregate_id"] = forged_assignment_id
        forged_body["payload"] = forged_payload
        forged_body["checksum_sha256"] = event_checksum(forged_body)
        with self.authority_factory() as session:
            authority_session = session.get(DistributedSession, self.session_id)
            self.assertIsNotNone(authority_session)
            authority_send_key = bytes(authority_session.send_key)
        forged = sign_envelope(
            kind="assignment",
            sender_device_id=self.authority_id,
            session_id=self.session_id,
            sequence=int(replacement["sequence"]),
            sent_at=int(replacement["sent_at"]),
            body=forged_body,
            key=authority_send_key,
        )
        calls: list[str] = []
        with self.assertRaisesRegex(
            WorkerStoreError,
            "assignment_epoch_conflict",
        ):
            self.worker.accept_assignment(forged, self._executor(calls))
        self.assertEqual(calls, [])

        # The failed assignment transaction did not consume the session head.
        accepted = self.worker.accept_assignment(
            replacement,
            self._executor(calls),
        )
        self.assertTrue(accepted["accepted"])
        self.assertEqual(len(calls), 1)

    def test_reconciliation_must_bind_the_actual_prior_attempt(self) -> None:
        job_id = self._schedule("distributed:prior-attempt-binding")
        issued = datetime.now(UTC)
        first = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=60,
            now=issued,
        )
        verify_in_session_for_test(self.worker.sessions, first)
        self.worker.store.accept_assignment(first["body"])
        self.authority.confirm_event_published(
            self.session_id,
            str(first["body"]["event_id"]),
        )
        self.assertTrue(
            self.authority.store.expire_lease(
                job_id,
                now=issued + timedelta(seconds=120),
            )
        )
        self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=60,
            allow_reconciliation=True,
            now=issued + timedelta(seconds=120),
        )
        expiry = self.authority.pending_event_envelopes(
            session_id=self.session_id,
            limit=1,
        )[0]
        self.assertTrue(self.worker.apply_authority_event(expiry)["accepted"])
        self.authority.confirm_event_published(
            self.session_id,
            str(expiry["body"]["event_id"]),
        )
        reconciliation = self.authority.pending_event_envelopes(
            session_id=self.session_id,
            limit=1,
        )[0]

        forged_body = dict(reconciliation["body"])
        forged_payload = dict(forged_body["payload"])
        forged_payload["previous_lease_id"] = str(uuid.uuid4())
        forged_body["payload"] = forged_payload
        forged_body["checksum_sha256"] = event_checksum(forged_body)
        with self.authority_factory() as session:
            authority_session = session.get(DistributedSession, self.session_id)
            self.assertIsNotNone(authority_session)
            authority_send_key = bytes(authority_session.send_key)
        forged = sign_envelope(
            kind="event",
            sender_device_id=self.authority_id,
            session_id=self.session_id,
            sequence=int(reconciliation["sequence"]),
            sent_at=int(reconciliation["sent_at"]),
            body=forged_body,
            key=authority_send_key,
        )
        with self.assertRaisesRegex(
            WorkerStoreError,
            "reconciliation_previous_attempt_mismatch",
        ):
            self.worker.apply_authority_event(forged)

        # The rejected reconciliation remains the stream head and can be
        # retried with the exact authority-signed decision.
        self.assertTrue(
            self.worker.apply_authority_event(reconciliation)["accepted"]
        )

    def test_failover_reconciliation_binds_the_authority_prior_worker(
        self,
    ) -> None:
        second_factory = self._factory("second-watermark-worker")
        second_worker_id = "second-watermark-worker"
        second_session = establish_session_pair(
            self.authority_factory,
            second_factory,
            authority_device_id=self.authority_id,
            authority_name="Test Phone",
            worker_device_id=second_worker_id,
            worker_name="Second Test Laptop",
            authority_handlers=("self_test.v1",),
            worker_handlers=("self_test.v1",),
        )
        self.authority.store.register_capability(
            self._capability_snapshot(second_worker_id)
        )
        second_worker = WorkerNode(
            second_factory,
            worker_device_id=second_worker_id,
        )
        job_id = self._schedule("distributed:failover-watermark")
        issued = datetime.now(UTC)
        first = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=60,
            now=issued,
        )
        self.worker.store.accept_assignment(first["body"])
        self.assertTrue(
            self.authority.store.expire_lease(
                job_id,
                now=issued + timedelta(seconds=120),
            )
        )
        stream_head = self.authority.issue_assignment(
            session_id=second_session,
            job_id=job_id,
            worker_id=second_worker_id,
            lease_seconds=60,
            allow_reconciliation=True,
            now=issued + timedelta(seconds=120),
        )
        self.assertEqual(stream_head["body"]["event_type"], "assignment.reconciled")
        reconciliation = self.authority.pending_event_envelopes(
            session_id=second_session,
            limit=1,
        )[0]
        self.assertEqual(
            reconciliation["body"]["payload"]["reason"],
            "failover",
        )
        self.assertTrue(
            second_worker.apply_authority_event(reconciliation)["accepted"]
        )
        self.authority.confirm_event_published(
            second_session,
            str(reconciliation["body"]["event_id"]),
        )
        replacement = self._next_authority_assignment(session_id=second_session)
        with second_factory() as session:
            watermark = session.get(
                WorkerLeaseEpochWatermark,
                (job_id, second_worker_id),
            )
            self.assertIsNotNone(watermark)
            self.assertEqual(watermark.highest_lease_epoch, 2)
            self.assertEqual(
                watermark.assignment_id,
                replacement["body"]["payload"]["assignment_id"],
            )
        calls: list[str] = []
        accepted = second_worker.accept_assignment(
            replacement,
            self._executor(calls),
        )
        self.assertTrue(accepted["accepted"])
        self.assertEqual(len(calls), 1)

    def test_expired_deadline_cannot_be_assigned(self) -> None:
        now = datetime.now(UTC)
        job_id, created = self.authority.store.schedule_job(
            handler_id="self_test.v1",
            handler_version="1",
            payload_schema_version="1",
            idempotency_key="distributed:expired-deadline",
            payload={"message": "too late"},
            deadline_at=now - timedelta(seconds=1),
        )
        self.assertTrue(created)
        scheduler = Scheduler(
            self.authority_factory,
            authority_device_id=self.authority_id,
        )
        self.assertEqual(scheduler.pending_jobs(now=now), [])
        with self.assertRaisesRegex(AuthorityError, "job_deadline_expired"):
            self.authority.issue_assignment(
                session_id=self.session_id,
                job_id=job_id,
                worker_id=self.worker_id,
            )

    def test_checkpoint_sequence_gap_is_rejected_on_both_devices(self) -> None:
        job_id = self._schedule("distributed:checkpoint-gap")
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
        )
        assignment_id = str(assignment["body"]["payload"]["assignment_id"])
        self.worker.store.accept_assignment(assignment["body"])
        with self.assertRaisesRegex(WorkerStoreError, "checkpoint_sequence_gap"):
            self.worker.store.persist_checkpoint(
                assignment_id,
                sequence=2,
                state={"progress": 20},
            )
        checkpoint = self.worker.store.persist_checkpoint(
            assignment_id,
            sequence=1,
            state={"progress": 10},
        )
        gap_body = dict(checkpoint["event"])
        gap_body["event_id"] = str(uuid.uuid4())
        gap_body["origin_sequence"] = int(gap_body["origin_sequence"]) + 1
        gap_body["payload"] = dict(gap_body["payload"])
        gap_body["payload"]["sequence"] = 2
        gap_body["payload"]["state"] = {"progress": 20}
        gap_body["payload"]["state_sha256"] = hashlib.sha256(
            json.dumps(
                {"progress": 20},
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        gap_body["checksum_sha256"] = event_checksum(gap_body)
        envelope = sign_unpersisted_for_test(self.worker.sessions,
            session_id=self.session_id,
            kind="event",
            body=gap_body,
        )
        with self.assertRaisesRegex(AuthorityError, "checkpoint_sequence_gap"):
            self.authority.accept_worker_event(envelope)

    def test_worker_event_aggregate_metadata_must_match_its_lease(self) -> None:
        job_id = self._schedule("distributed:aggregate-binding")
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
        )
        self.worker.store.accept_assignment(assignment["body"])
        execution = self.worker.store.execute_assignment(
            str(assignment["body"]["payload"]["assignment_id"]),
            self._executor([]),
        )
        invalid = dict(execution["event"])
        invalid["aggregate_id"] = "unrelated-aggregate"
        invalid["aggregate_version"] = 999
        invalid["checksum_sha256"] = event_checksum(invalid)
        envelope = sign_unpersisted_for_test(self.worker.sessions,
            session_id=self.session_id,
            kind="event",
            body=invalid,
        )
        with self.assertRaisesRegex(AuthorityError, "event_aggregate_mismatch"):
            self.authority.accept_worker_event(envelope)
        self.assertEqual(self.authority.store.job_state(job_id)["status"], "assigned")

    def test_remote_origin_sequence_cannot_move_backwards(self) -> None:
        job_id = self._schedule("distributed:origin-monotonic")
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
        )
        accepted = self.worker.store.accept_assignment(assignment["body"])
        execution = self.worker.store.execute_assignment(
            str(assignment["body"]["payload"]["assignment_id"]),
            self._executor([]),
        )
        receipt = dict(accepted["receipt_event"])
        receipt["origin_sequence"] = 10
        receipt["checksum_sha256"] = event_checksum(receipt)
        receipt_envelope = sign_unpersisted_for_test(self.worker.sessions,
            session_id=self.session_id,
            kind="event",
            body=receipt,
        )
        self.assertTrue(self.authority.accept_worker_event(receipt_envelope)["accepted"])

        completion = dict(execution["event"])
        completion["origin_sequence"] = 5
        completion["checksum_sha256"] = event_checksum(completion)
        completion_envelope = sign_unpersisted_for_test(self.worker.sessions,
            session_id=self.session_id,
            kind="event",
            body=completion,
        )
        with self.assertRaisesRegex(
            AuthorityError,
            "origin_sequence_not_monotonic",
        ):
            self.authority.accept_worker_event(completion_envelope)
        self.assertNotEqual(
            self.authority.store.job_state(job_id)["status"],
            "completed",
        )

    def test_failure_mirrors_the_terminal_attempt_state(self) -> None:
        job_id = self._schedule("distributed:failed-attempt")
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
        )
        self.worker.store.accept_assignment(assignment["body"])

        def failing_executor(
            handler_id: str,
            payload: dict[str, object],
            lease_id: str,
            lease_epoch: str,
        ) -> dict[str, object]:
            raise RuntimeError("handler failed")

        execution = self.worker.store.execute_assignment(
            str(assignment["body"]["payload"]["assignment_id"]),
            failing_executor,
        )
        envelope = sign_unpersisted_for_test(self.worker.sessions,
            session_id=self.session_id,
            kind="event",
            body=execution["event"],
        )
        self.assertTrue(self.authority.accept_worker_event(envelope)["accepted"])
        with self.authority_factory() as session:
            attempt = session.scalar(
                select(WorkerAttempt).where(
                    WorkerAttempt.lease_id
                    == assignment["body"]["payload"]["lease_id"]
                )
            )
            self.assertIsNotNone(attempt)
            self.assertEqual(attempt.status, "failed")
        self.assertEqual(
            self.authority.store.job_state(job_id)["status"],
            "needs_reconciliation",
        )

    def test_quarantined_attempt_cannot_be_overwritten_by_a_stale_executor(self) -> None:
        job_id = self._schedule("distributed:stale-executor")
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
        )
        self.worker.store.accept_assignment(assignment["body"])
        assignment_id = str(assignment["body"]["payload"]["assignment_id"])
        started = threading.Event()
        release = threading.Event()

        def blocking_executor(
            handler_id: str,
            payload: dict[str, object],
            lease_id: str,
            lease_epoch: str,
        ) -> dict[str, object]:
            started.set()
            release.wait(timeout=5)
            return {"handler": handler_id}

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(
                self.worker.store.execute_assignment,
                assignment_id,
                blocking_executor,
            )
            self.assertTrue(started.wait(timeout=2))
            self.assertEqual(
                self.worker.store.reconcile_interrupted_attempts(),
                1,
            )
            release.set()
            with self.assertRaisesRegex(
                WorkerStoreError,
                "requires_reconciliation",
            ):
                future.result(timeout=5)
        self.assertEqual(
            self.worker.store.attempt_state(assignment_id)["status"],
            "needs_reconciliation",
        )

    def test_session_sequence_reuse_with_a_different_kind_is_rejected(self) -> None:
        job_id = self._schedule("distributed:envelope-kind-reuse")
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
        )
        self.assertFalse(verify_in_session_for_test(self.worker.sessions, assignment).duplicate)
        with self.authority_factory() as session:
            authority_session = session.get(DistributedSession, self.session_id)
            authority_send_key = bytes(authority_session.send_key)
        conflicting = sign_envelope(
            kind="event",
            sender_device_id=self.authority_id,
            session_id=self.session_id,
            sequence=int(assignment["sequence"]),
            sent_at=int(assignment["sent_at"]),
            body=assignment["body"],
            key=authority_send_key,
        )
        with self.assertRaisesRegex(
            SessionError,
            "sequence_reused_with_different_envelope",
        ):
            verify_in_session_for_test(self.worker.sessions, conflicting)

    def test_read_only_session_does_not_block_an_explicit_writer(self) -> None:
        with self.authority_factory() as read_session:
            read_session.execute(text("SELECT 1"))
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(
                    self.authority.store.schedule_job,
                    handler_id="self_test.v1",
                    handler_version="1",
                    payload_schema_version="1",
                    idempotency_key="distributed:read-write",
                    payload={"message": "writer proceeds"},
                )
                job_id, created = future.result(timeout=2)
        self.assertTrue(created)
        self.assertEqual(self.authority.store.job_state(job_id)["status"], "pending")

    def test_failed_event_application_does_not_advance_session_sequence(
        self,
    ) -> None:
        job_id = self._schedule("distributed:atomic-inbound-receipt")
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
        )
        accepted = self.worker.store.accept_assignment(assignment["body"])
        execution = self.worker.store.execute_assignment(
            str(assignment["body"]["payload"]["assignment_id"]),
            self._executor([]),
        )
        receipt = sign_unpersisted_for_test(self.worker.sessions,
            session_id=self.session_id,
            kind="event",
            body=accepted["receipt_event"],
        )
        completion = sign_unpersisted_for_test(self.worker.sessions,
            session_id=self.session_id,
            kind="event",
            body=execution["event"],
        )

        with mock.patch(
            "pocketcloud.distributed.authority.AuthorityStore._apply_receipt_event",
            side_effect=RuntimeError("injected_receipt_failure"),
        ):
            with self.assertRaisesRegex(RuntimeError, "injected_receipt_failure"):
                self.authority.accept_worker_event(receipt)

        # The failed receipt must remain the session-stream head. A later
        # completion cannot overtake it merely because authentication was
        # recorded in an earlier transaction.
        with self.assertRaisesRegex(SessionError, "session_sequence_gap"):
            self.authority.accept_worker_event(completion)
        self.assertNotEqual(
            self.authority.store.job_state(job_id)["status"],
            "completed",
        )

        self.assertTrue(self.authority.accept_worker_event(receipt)["accepted"])
        self.assertTrue(self.authority.accept_worker_event(completion)["accepted"])
        self.assertEqual(
            self.authority.store.job_state(job_id)["status"],
            "completed",
        )

    def test_failed_assignment_application_rolls_back_its_session_receipt(
        self,
    ) -> None:
        first_job_id = self._schedule("distributed:atomic-assignment-first")
        first = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=first_job_id,
            worker_id=self.worker_id,
        )
        with mock.patch(
            "pocketcloud.distributed.worker_store.WorkerStore.accept_assignment_in_session",
            side_effect=RuntimeError("injected_assignment_failure"),
        ):
            with self.assertRaisesRegex(
                RuntimeError,
                "injected_assignment_failure",
            ):
                self.worker.accept_assignment(first, self._executor([]))

        second_job_id = self._schedule("distributed:atomic-assignment-second")
        second_head = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=second_job_id,
            worker_id=self.worker_id,
        )
        self.assertEqual(second_head, first)
        self.authority.confirm_event_published(
            self.session_id,
            str(first["body"]["event_id"]),
        )
        second = self._next_authority_assignment()
        with self.assertRaisesRegex(SessionError, "session_sequence_gap"):
            self.worker.accept_assignment(second, self._executor([]))

        accepted = self.worker.accept_assignment(first, self._executor([]))
        self.assertTrue(accepted["accepted"])
        self.assertEqual(
            self.worker.store.attempt_state(
                str(first["body"]["payload"]["assignment_id"])
            )["status"],
            "completed",
        )

    def test_failed_worker_event_application_rolls_back_its_session_receipt(
        self,
    ) -> None:
        job_id = self._schedule("distributed:atomic-worker-expiry")
        issued = datetime.now(UTC)
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=1,
            now=issued,
        )
        self.worker.accept_assignment(assignment, self._executor([]))
        self.authority.confirm_event_published(
            self.session_id,
            str(assignment["body"]["event_id"]),
        )
        self.assertTrue(
            self.authority.store.expire_lease(
                job_id,
                now=issued + timedelta(seconds=5),
            )
        )
        self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=60,
            allow_reconciliation=True,
            now=issued + timedelta(seconds=5),
        )
        expiry = self.authority.pending_event_envelopes(
            session_id=self.session_id,
            limit=1,
        )[0]
        self.authority.confirm_event_published(
            self.session_id,
            str(expiry["body"]["event_id"]),
        )
        reconciliation = self.authority.pending_event_envelopes(
            session_id=self.session_id,
            limit=1,
        )[0]

        with mock.patch(
            "pocketcloud.distributed.worker_store.WorkerStore._store_remote_event",
            side_effect=RuntimeError("injected_worker_expiry_failure"),
        ):
            with self.assertRaisesRegex(
                RuntimeError,
                "injected_worker_expiry_failure",
            ):
                self.worker.apply_authority_event(expiry)
        with self.assertRaisesRegex(SessionError, "session_sequence_gap"):
            self.worker.apply_authority_event(reconciliation)

        self.assertTrue(self.worker.apply_authority_event(expiry)["accepted"])
        self.assertTrue(
            self.worker.apply_authority_event(reconciliation)["accepted"]
        )

    def test_assignment_response_keeps_session_duplicate_independent(self) -> None:
        job_id = self._schedule("distributed:session-duplicate-dimensions")
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
        )
        verification = verify_in_session_for_test(
            self.worker.sessions,
            assignment,
        )
        self.assertFalse(verification.duplicate)

        calls: list[str] = []
        repaired = self.worker.accept_assignment(
            assignment,
            self._executor(calls),
        )
        self.assertTrue(repaired["accepted"])
        self.assertFalse(repaired["duplicate"])
        self.assertTrue(repaired["session_duplicate"])
        self.assertTrue(repaired["executed"])
        self.assertEqual(len(calls), 1)

        replay = self.worker.accept_assignment(
            assignment,
            self._executor(calls),
        )
        self.assertTrue(replay["accepted"])
        self.assertTrue(replay["duplicate"])
        self.assertTrue(replay["session_duplicate"])
        self.assertFalse(replay["executed"])
        self.assertEqual(len(calls), 1)

    def test_wrong_envelope_kind_does_not_consume_the_session_head(self) -> None:
        job_id = self._schedule("distributed:wrong-kind-rollback")
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
        )
        accepted = self.worker.store.accept_assignment(assignment["body"])
        receipt_event = accepted["receipt_event"]
        self.assertIsNotNone(receipt_event)
        legitimate = sign_unpersisted_for_test(
            self.worker.sessions,
            session_id=self.session_id,
            kind="event",
            body=receipt_event,
        )
        with self.worker_factory() as session:
            worker_session = session.get(DistributedSession, self.session_id)
            self.assertIsNotNone(worker_session)
            worker_send_key = bytes(worker_session.send_key)
        conflicting = sign_envelope(
            kind="assignment",
            sender_device_id=self.worker_id,
            session_id=self.session_id,
            sequence=int(legitimate["sequence"]),
            sent_at=int(legitimate["sent_at"]),
            body=receipt_event,
            key=worker_send_key,
        )
        with self.assertRaisesRegex(SessionError, "unexpected_envelope_kind"):
            self.authority.accept_worker_event(conflicting)

        applied = self.authority.accept_worker_event(legitimate)
        self.assertTrue(applied["accepted"])
        self.assertFalse(applied["session_duplicate"])

    def test_wrong_event_origin_does_not_consume_the_session_head(self) -> None:
        job_id = self._schedule("distributed:wrong-origin-rollback")
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
        )
        accepted = self.worker.store.accept_assignment(assignment["body"])
        receipt_event = accepted["receipt_event"]
        self.assertIsNotNone(receipt_event)
        legitimate = sign_unpersisted_for_test(
            self.worker.sessions,
            session_id=self.session_id,
            kind="event",
            body=receipt_event,
        )
        spoofed_body = dict(receipt_event)
        spoofed_body["origin_device_id"] = "spoofed-worker"
        spoofed_body["checksum_sha256"] = event_checksum(spoofed_body)
        with self.worker_factory() as session:
            worker_session = session.get(DistributedSession, self.session_id)
            self.assertIsNotNone(worker_session)
            worker_send_key = bytes(worker_session.send_key)
        spoofed = sign_envelope(
            kind="event",
            sender_device_id=self.worker_id,
            session_id=self.session_id,
            sequence=int(legitimate["sequence"]),
            sent_at=int(legitimate["sent_at"]),
            body=spoofed_body,
            key=worker_send_key,
        )
        with self.assertRaisesRegex(SessionError, "event_origin_mismatch"):
            self.authority.accept_worker_event(spoofed)

        applied = self.authority.accept_worker_event(legitimate)
        self.assertTrue(applied["accepted"])
        self.assertFalse(applied["session_duplicate"])

    def test_unsupported_authority_event_does_not_consume_the_session_head(
        self,
    ) -> None:
        job_id = self._schedule("distributed:unsupported-event-rollback")
        issued = datetime.now(UTC)
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=1,
            now=issued,
        )
        verify_in_session_for_test(self.worker.sessions, assignment)
        self.worker.store.accept_assignment(assignment["body"])
        self.authority.confirm_event_published(
            self.session_id,
            str(assignment["body"]["event_id"]),
        )
        self.assertTrue(
            self.authority.store.expire_lease(
                job_id,
                now=issued + timedelta(seconds=5),
            )
        )
        expiry = self.authority.pending_event_envelopes(
            session_id=self.session_id,
            limit=1,
        )[0]
        unsupported_body = dict(expiry["body"])
        unsupported_body["event_type"] = "unsupported.authority.event"
        unsupported_body["checksum_sha256"] = event_checksum(unsupported_body)
        with self.authority_factory() as session:
            authority_session = session.get(DistributedSession, self.session_id)
            self.assertIsNotNone(authority_session)
            authority_send_key = bytes(authority_session.send_key)
        unsupported = sign_envelope(
            kind="event",
            sender_device_id=self.authority_id,
            session_id=self.session_id,
            sequence=int(expiry["sequence"]),
            sent_at=int(expiry["sent_at"]),
            body=unsupported_body,
            key=authority_send_key,
        )
        with self.assertRaisesRegex(SessionError, "unsupported_authority_event"):
            self.worker.apply_authority_event(unsupported)

        applied = self.worker.apply_authority_event(expiry)
        self.assertTrue(applied["accepted"])
        self.assertFalse(applied["session_duplicate"])

    def test_failed_assignment_application_rolls_back_its_watermark(self) -> None:
        job_id = self._schedule("distributed:atomic-watermark-rollback")
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
        )
        with mock.patch(
            "pocketcloud.distributed.worker_store.validate_remote_origin_sequence",
            side_effect=RuntimeError("injected_watermark_rollback"),
        ):
            with self.assertRaisesRegex(
                RuntimeError,
                "injected_watermark_rollback",
            ):
                self.worker.accept_assignment(assignment, self._executor([]))

        with self.worker_factory() as session:
            self.assertIsNone(
                session.get(
                    WorkerLeaseEpochWatermark,
                    (job_id, self.worker_id),
                )
            )
            self.assertEqual(
                session.query(JobAssignment)
                .filter(JobAssignment.job_id == job_id)
                .count(),
                0,
            )
            self.assertEqual(
                session.query(WorkerAttempt)
                .filter(WorkerAttempt.job_id == job_id)
                .count(),
                0,
            )

        calls: list[str] = []
        accepted = self.worker.accept_assignment(
            assignment,
            self._executor(calls),
        )
        self.assertTrue(accepted["accepted"])
        self.assertEqual(len(calls), 1)

    def test_execution_requires_the_current_lease_watermark(self) -> None:
        job_id = self._schedule("distributed:execution-watermark")
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
        )
        self.worker.store.accept_assignment(assignment["body"])
        with self.worker_factory.begin() as session:
            watermark = session.get(
                WorkerLeaseEpochWatermark,
                (job_id, self.worker_id),
            )
            self.assertIsNotNone(watermark)
            watermark.highest_lease_epoch = 2
            watermark.assignment_id = str(uuid.uuid4())
            watermark.lease_id = str(uuid.uuid4())

        calls: list[str] = []
        with self.assertRaisesRegex(
            WorkerStoreError,
            "assignment_epoch_not_current",
        ):
            self.worker.store.execute_assignment(
                str(assignment["body"]["payload"]["assignment_id"]),
                self._executor(calls),
            )
        self.assertEqual(calls, [])
        self.assertEqual(
            self.worker.store.attempt_state(
                str(assignment["body"]["payload"]["assignment_id"])
            )["status"],
            "received",
        )

    def test_execution_requires_an_applied_reconciliation_marker(self) -> None:
        job_id = self._schedule("distributed:execution-reconciliation-marker")
        issued = datetime.now(UTC)
        first = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=1,
            now=issued,
        )
        verify_in_session_for_test(self.worker.sessions, first)
        self.worker.store.accept_assignment(first["body"])
        self.authority.confirm_event_published(
            self.session_id,
            str(first["body"]["event_id"]),
        )
        self.assertTrue(
            self.authority.store.expire_lease(
                job_id,
                now=issued + timedelta(seconds=5),
            )
        )
        stream_head = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=60,
            allow_reconciliation=True,
            now=issued + timedelta(seconds=5),
        )
        self.assertEqual(stream_head["body"]["event_type"], "assignment.expired")
        expiry = self.authority.pending_event_envelopes(
            session_id=self.session_id,
            limit=1,
        )[0]
        self.assertTrue(self.worker.apply_authority_event(expiry)["accepted"])
        self.authority.confirm_event_published(
            self.session_id,
            str(expiry["body"]["event_id"]),
        )
        reconciliation = self.authority.pending_event_envelopes(
            session_id=self.session_id,
            limit=1,
        )[0]
        self.assertTrue(
            self.worker.apply_authority_event(reconciliation)["accepted"]
        )
        self.authority.confirm_event_published(
            self.session_id,
            str(reconciliation["body"]["event_id"]),
        )
        replacement = self._next_authority_assignment()
        self.worker.store.accept_assignment(replacement["body"])

        with self.worker_factory.begin() as session:
            reconciliation_inbox = session.get(
                EventInbox,
                str(reconciliation["body"]["event_id"]),
            )
            self.assertIsNotNone(reconciliation_inbox)
            session.delete(reconciliation_inbox)

        calls: list[str] = []
        with self.assertRaisesRegex(
            WorkerStoreError,
            "reconciliation_not_applied",
        ):
            self.worker.store.execute_assignment(
                str(replacement["body"]["payload"]["assignment_id"]),
                self._executor(calls),
            )
        self.assertEqual(calls, [])

    def test_non_durable_session_state_helpers_are_forbidden(self) -> None:
        with self.worker_factory() as session:
            worker_session = session.get(DistributedSession, self.session_id)
            self.assertIsNotNone(worker_session)
            initial_send_sequence = int(worker_session.send_sequence)
            initial_receive_sequence = int(worker_session.receive_sequence)
        with self.assertRaisesRegex(
            SessionError,
            "non_durable_session_signing_forbidden",
        ):
            self.worker.sessions.sign(
                session_id=self.session_id,
                kind="event",
                body={
                    "event_id": str(uuid.uuid4()),
                    "event_type": "worker.heartbeat",
                },
            )
        with self.worker_factory() as session:
            worker_session = session.get(DistributedSession, self.session_id)
            self.assertIsNotNone(worker_session)
            self.assertEqual(worker_session.send_sequence, initial_send_sequence)

        job_id = self._schedule("distributed:restricted-session-helpers")
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
        )
        with self.assertRaisesRegex(
            SessionError,
            "detached_session_verification_forbidden",
        ):
            self.worker.sessions.verify(assignment)
        with self.worker_factory() as session:
            worker_session = session.get(DistributedSession, self.session_id)
            self.assertIsNotNone(worker_session)
            self.assertEqual(
                worker_session.receive_sequence,
                initial_receive_sequence,
            )
        accepted = self.worker.accept_assignment(
            assignment,
            self._executor([]),
        )
        self.assertTrue(accepted["accepted"])

    def test_persisted_envelope_kind_is_derived_from_event_type(self) -> None:
        job_id = self._schedule("distributed:derived-envelope-kind")
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
        )
        with self.authority_factory.begin() as session:
            with self.assertRaisesRegex(
                SessionError,
                "envelope_kind_mismatch",
            ):
                self.authority.sessions.sign_persisted_in_session(
                    session,
                    session_id=self.session_id,
                    kind="event",
                    body=assignment["body"],
                    event_id=str(assignment["body"]["event_id"]),
                    recipient_device_id=self.worker_id,
                )

        accepted = self.worker.store.accept_assignment(assignment["body"])
        receipt_event = accepted["receipt_event"]
        self.assertIsNotNone(receipt_event)
        with self.worker_factory.begin() as session:
            with self.assertRaisesRegex(
                SessionError,
                "envelope_kind_mismatch",
            ):
                self.worker.sessions.sign_persisted_in_session(
                    session,
                    session_id=self.session_id,
                    kind="assignment",
                    body=receipt_event,
                    event_id=str(receipt_event["event_id"]),
                    recipient_device_id=self.authority_id,
                )
            with self.assertRaisesRegex(
                SessionError,
                "event_id_mismatch",
            ):
                self.worker.sessions.sign_persisted_in_session(
                    session,
                    session_id=self.session_id,
                    kind="event",
                    body=receipt_event,
                    event_id=str(uuid.uuid4()),
                    recipient_device_id=self.authority_id,
                )
            envelope = self.worker.sessions.sign_persisted_in_session(
                session,
                session_id=self.session_id,
                kind="event",
                body=receipt_event,
                event_id=str(receipt_event["event_id"]),
                recipient_device_id=self.authority_id,
            )
            self.assertEqual(envelope["kind"], "event")

    def test_pending_session_envelope_rejects_kind_body_mismatch(self) -> None:
        job_id = self._schedule("distributed:corrupt-envelope-kind")
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
        )
        with self.authority_factory.begin() as session:
            route = session.scalar(
                select(SessionOutbox).where(
                    SessionOutbox.session_id == self.session_id,
                    SessionOutbox.event_id
                    == assignment["body"]["event_id"],
                )
            )
            self.assertIsNotNone(route)
            envelope = json.loads(route.envelope_json)
            envelope["kind"] = "event"
            route.envelope_json = json.dumps(
                envelope,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        with self.assertRaisesRegex(
            ValueError,
            "invalid_session_outbox_envelope",
        ):
            self.authority.pending_event_envelopes(
                session_id=self.session_id,
                kind="event",
            )

    def test_event_pull_rejects_an_inconsistent_envelope_kind(self) -> None:
        job_id = self._schedule("distributed:event-pull-kind")
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
        )
        self.worker.store.accept_assignment(assignment["body"])
        with self.assertRaisesRegex(ValueError, "envelope_kind_mismatch"):
            self.worker.pending_event_envelopes(
                session_id=self.session_id,
                kind="assignment",
                event_types=("assignment.received",),
            )
        with self.assertRaisesRegex(
            ValueError,
            "event_types_must_share_envelope_kind",
        ):
            self.worker.pending_event_envelopes(
                session_id=self.session_id,
                event_types=(
                    "assignment.issued",
                    "assignment.received",
                ),
            )

    def test_filtered_cold_outbox_cannot_skip_an_earlier_routable_event(
        self,
    ) -> None:
        job_id = self._schedule("distributed:filtered-outbox")
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
        )
        self.worker.accept_assignment(assignment, self._executor([]))

        # The completion is newer than the receipt, but both are routable on
        # the same ordered session stream. A filtered request must not sign
        # and expose the completion ahead of the receipt.
        self.assertEqual(
            self.worker.pending_event_envelopes(
                session_id=self.session_id,
                event_types=("assignment.completed",),
            ),
            [],
        )
        receipt = self._next_worker_event("assignment.received")
        self.assertTrue(self.authority.accept_worker_event(receipt)["accepted"])
        self.worker.confirm_event_published(
            self.session_id,
            str(receipt["body"]["event_id"]),
        )
        completions = self.worker.pending_event_envelopes(
            session_id=self.session_id,
            event_types=("assignment.completed",),
        )
        self.assertEqual(len(completions), 1)
        self.assertEqual(
            completions[0]["body"]["event_type"], "assignment.completed"
        )

    def test_non_wal_cold_outbox_preserves_contiguity_without_deadlock(
        self,
    ) -> None:
        for factory in (self.authority_factory, self.worker_factory):
            engine = factory.kw["bind"]
            with engine.raw_connection() as raw_connection:
                cursor = raw_connection.cursor()
                try:
                    cursor.execute("PRAGMA journal_mode=DELETE")
                    journal_mode = str(cursor.fetchone()[0]).lower()
                finally:
                    cursor.close()
            self.assertEqual(journal_mode, "delete")

        job_id = self._schedule("distributed:rollback-journal-outbox")
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
        )
        self.worker.store.accept_assignment(assignment["body"])
        self.worker.store.execute_assignment(
            str(assignment["body"]["payload"]["assignment_id"]),
            self._executor([]),
        )
        self.assertEqual(
            self.worker.pending_event_envelopes(
                session_id=self.session_id,
                event_types=("assignment.completed",),
            ),
            [],
        )
        receipt = self._next_worker_event("assignment.received")
        self.assertEqual(
            receipt["body"]["event_type"], "assignment.received"
        )

    def test_failover_events_and_replacement_keep_origin_and_session_order(
        self,
    ) -> None:
        job_id = self._schedule("distributed:failover-order")
        issued = datetime.now(UTC)
        first = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=1,
            now=issued,
        )
        verify_in_session_for_test(self.worker.sessions, first)
        self.worker.store.accept_assignment(first["body"])
        self.authority.confirm_event_published(
            self.session_id,
            str(first["body"]["event_id"]),
        )
        self.assertTrue(
            self.authority.store.expire_lease(
                job_id,
                now=issued + timedelta(seconds=5),
            )
        )
        stream_head = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=60,
            allow_reconciliation=True,
            now=issued + timedelta(seconds=5),
        )
        self.assertEqual(stream_head["body"]["event_type"], "assignment.expired")

        expiry = self.authority.pending_event_envelopes(
            session_id=self.session_id,
            limit=1,
        )[0]
        self.assertEqual(expiry["body"]["event_type"], "assignment.expired")
        self.authority.confirm_event_published(
            self.session_id,
            str(expiry["body"]["event_id"]),
        )
        reconciliation = self.authority.pending_event_envelopes(
            session_id=self.session_id,
            limit=1,
        )[0]
        self.assertEqual(
            reconciliation["body"]["event_type"], "assignment.reconciled"
        )
        self.authority.confirm_event_published(
            self.session_id,
            str(reconciliation["body"]["event_id"]),
        )
        pending_replacement = self.authority.pending_assignment_envelopes(
            session_id=self.session_id
        )
        self.assertEqual(len(pending_replacement), 1)
        replacement = pending_replacement[0]

        envelopes = [first, expiry, reconciliation, replacement]
        self.assertEqual(
            [int(envelope["sequence"]) for envelope in envelopes],
            sorted(int(envelope["sequence"]) for envelope in envelopes),
        )
        self.assertEqual(
            [int(envelope["body"]["origin_sequence"]) for envelope in envelopes],
            sorted(
                int(envelope["body"]["origin_sequence"]) for envelope in envelopes
            ),
        )
        self.assertEqual(
            [envelope["body"]["event_type"] for envelope in envelopes],
            [
                "assignment.issued",
                "assignment.expired",
                "assignment.reconciled",
                "assignment.issued",
            ],
        )

        self.assertTrue(self.worker.apply_authority_event(expiry)["accepted"])
        self.assertTrue(
            self.worker.apply_authority_event(reconciliation)["accepted"]
        )
        calls: list[str] = []
        accepted = self.worker.accept_assignment(
            replacement,
            self._executor(calls),
        )
        self.assertTrue(accepted["accepted"])
        self.assertEqual(len(calls), 1)

    def test_rotated_session_replays_applied_original_before_expiry(self) -> None:
        rotated_session_id = establish_session_pair(
            self.authority_factory,
            self.worker_factory,
            authority_device_id=self.authority_id,
            authority_name="Test Phone",
            worker_device_id=self.worker_id,
            worker_name="Test Laptop",
            authority_handlers=("self_test.v1",),
            worker_handlers=("self_test.v1",),
        )
        self.assertNotEqual(rotated_session_id, self.session_id)
        job_id = self._schedule("distributed:rotated-session")
        issued = datetime.now(UTC)
        first = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=1,
            now=issued,
        )
        self.worker.store.accept_assignment(first["body"])
        self.authority.confirm_event_published(
            self.session_id,
            str(first["body"]["event_id"]),
        )
        with self.authority_factory() as session:
            self.assertTrue(
            self.authority.store.expire_lease(
                job_id,
                now=issued + timedelta(seconds=5),
            )
        )
        stream_head = self.authority.issue_assignment(
            session_id=rotated_session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=60,
            allow_reconciliation=True,
            now=issued + timedelta(seconds=5),
        )
        self.assertEqual(
            stream_head["body"]["event_type"], "assignment.issued"
        )
        self.assertEqual(stream_head["body"], first["body"])

        replayed_original = self._next_authority_assignment(
            session_id=rotated_session_id
        )
        self.authority.confirm_event_published(
            rotated_session_id,
            str(replayed_original["body"]["event_id"]),
        )
        expiry = self.authority.pending_event_envelopes(
            session_id=rotated_session_id,
            limit=1,
        )[0]
        self.assertEqual(expiry["body"]["event_type"], "assignment.expired")
        self.authority.confirm_event_published(
            rotated_session_id,
            str(expiry["body"]["event_id"]),
        )
        reconciliation = self.authority.pending_event_envelopes(
            session_id=rotated_session_id,
            limit=1,
        )[0]
        self.assertEqual(
            reconciliation["body"]["event_type"], "assignment.reconciled"
        )
        self.authority.confirm_event_published(
            rotated_session_id,
            str(reconciliation["body"]["event_id"]),
        )
        pending_replacement = self.authority.pending_assignment_envelopes(
            session_id=rotated_session_id
        )
        self.assertEqual(len(pending_replacement), 1)
        replacement = pending_replacement[0]
        with self.authority_factory() as session:
            self.assertEqual(
                session.query(DomainEvent)
                .filter(DomainEvent.event_id == str(first["body"]["event_id"]))
                .count(),
                1,
            )

        ordered = [replayed_original, expiry, reconciliation, replacement]
        self.assertEqual(
            [int(envelope["sequence"]) for envelope in ordered],
            [1, 2, 3, 4],
        )
        self.assertEqual(
            [int(envelope["body"]["origin_sequence"]) for envelope in ordered],
            sorted(
                int(envelope["body"]["origin_sequence"])
                for envelope in ordered
            ),
        )
        replayed = self.worker.accept_assignment(
            replayed_original,
            self._executor([]),
        )
        self.assertTrue(replayed["accepted"])
        self.assertTrue(replayed["duplicate"])
        self.assertFalse(replayed["executed"])
        self.assertTrue(self.worker.apply_authority_event(expiry)["accepted"])
        self.assertTrue(
            self.worker.apply_authority_event(reconciliation)["accepted"]
        )
        calls: list[str] = []
        accepted = self.worker.accept_assignment(
            replacement,
            self._executor(calls),
        )
        self.assertTrue(accepted["accepted"])
        self.assertEqual(len(calls), 1)

    def test_rotated_session_carries_undelivered_original_before_expiry(
        self,
    ) -> None:
        rotated_session_id = establish_session_pair(
            self.authority_factory,
            self.worker_factory,
            authority_device_id=self.authority_id,
            authority_name="Test Phone",
            worker_device_id=self.worker_id,
            worker_name="Test Laptop",
            authority_handlers=("self_test.v1",),
            worker_handlers=("self_test.v1",),
        )
        job_id = self._schedule("distributed:rotated-undelivered")
        issued = datetime.now(UTC)
        first = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=1,
            now=issued,
        )
        with self.authority_factory() as session:
            original_routes = session.query(SessionOutbox).filter(
                SessionOutbox.event_id
                == str(first["body"]["event_id"])
            ).count()
            self.assertEqual(original_routes, 1)
        self.assertTrue(
            self.authority.store.expire_lease(
                job_id,
                now=issued + timedelta(seconds=5),
            )
        )
        stream_head = self.authority.issue_assignment(
            session_id=rotated_session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=60,
            allow_reconciliation=True,
            now=issued + timedelta(seconds=5),
        )
        self.assertEqual(stream_head["body"], first["body"])
        self.assertEqual(int(stream_head["sequence"]), 1)

        replayed_original = self._next_authority_assignment(
            session_id=rotated_session_id
        )
        self.authority.confirm_event_published(
            rotated_session_id,
            str(replayed_original["body"]["event_id"]),
        )
        expiry = self._next_authority_event(rotated_session_id)
        self.assertEqual(expiry["body"]["event_type"], "assignment.expired")
        self.authority.confirm_event_published(
            rotated_session_id,
            str(expiry["body"]["event_id"]),
        )
        reconciliation = self._next_authority_event(rotated_session_id)
        self.assertEqual(
            reconciliation["body"]["event_type"], "assignment.reconciled"
        )
        self.authority.confirm_event_published(
            rotated_session_id,
            str(reconciliation["body"]["event_id"]),
        )
        replacement = self._next_authority_assignment(
            session_id=rotated_session_id
        )
        with self.authority_factory() as session:
            self.assertEqual(
                session.query(DomainEvent).filter(
                    DomainEvent.event_id
                    == str(first["body"]["event_id"])
                ).count(),
                1,
            )
            self.assertEqual(
                session.query(SessionOutbox).filter(
                    SessionOutbox.event_id
                    == str(first["body"]["event_id"])
                ).count(),
                2,
            )
        self.assertEqual(
            [
                int(replayed_original["sequence"]),
                int(expiry["sequence"]),
                int(reconciliation["sequence"]),
                int(replacement["sequence"]),
            ],
            [1, 2, 3, 4],
        )
        self.assertEqual(
            [
                int(replayed_original["body"]["origin_sequence"]),
                int(expiry["body"]["origin_sequence"]),
                int(reconciliation["body"]["origin_sequence"]),
                int(replacement["body"]["origin_sequence"]),
            ],
            sorted(
                int(envelope["body"]["origin_sequence"])
                for envelope in (
                    replayed_original,
                    expiry,
                    reconciliation,
                    replacement,
                )
            ),
        )

        calls: list[str] = []
        replayed = self.worker.accept_assignment(
            replayed_original,
            self._executor(calls),
        )
        self.assertTrue(replayed["accepted"])
        self.assertFalse(replayed["duplicate"])
        self.assertTrue(replayed["executed"])
        self.assertEqual(len(calls), 1)
        first_assignment_id = str(first["body"]["payload"]["assignment_id"])
        with self.worker_factory() as session:
            watermark = session.get(
                WorkerLeaseEpochWatermark,
                (job_id, self.worker_id),
            )
            self.assertIsNotNone(watermark)
            self.assertEqual(watermark.highest_lease_epoch, 1)
            self.assertEqual(watermark.assignment_id, first_assignment_id)
        self.assertEqual(
            self.worker.store.attempt_state(first_assignment_id)["status"],
            "completed",
        )

        self.assertTrue(self.worker.apply_authority_event(expiry)["accepted"])
        self.assertEqual(
            self.worker.store.attempt_state(first_assignment_id)["status"],
            "needs_reconciliation",
        )
        self.assertTrue(
            self.worker.apply_authority_event(reconciliation)["accepted"]
        )
        accepted = self.worker.accept_assignment(
            replacement,
            self._executor(calls),
        )
        self.assertTrue(accepted["accepted"])
        self.assertEqual(len(calls), 2)

    def test_rotated_session_rejects_historical_carry_behind_later_origin(
        self,
    ) -> None:
        rotated_session_id = establish_session_pair(
            self.authority_factory,
            self.worker_factory,
            authority_device_id=self.authority_id,
            authority_name="Test Phone",
            worker_device_id=self.worker_id,
            worker_name="Test Laptop",
            authority_handlers=("self_test.v1",),
            worker_handlers=("self_test.v1",),
        )
        first_job_id = self._schedule("distributed:history-first")
        second_job_id = self._schedule("distributed:history-second")
        issued = datetime.now(UTC)
        first = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=first_job_id,
            worker_id=self.worker_id,
            lease_seconds=1,
            now=issued,
        )
        later = self.authority.issue_assignment(
            session_id=rotated_session_id,
            job_id=second_job_id,
            worker_id=self.worker_id,
            lease_seconds=60,
            now=issued,
        )
        self.assertTrue(
            self.authority.store.expire_lease(
                first_job_id,
                now=issued + timedelta(seconds=5),
            )
        )
        with self.authority_factory() as session:
            before_routes = session.query(SessionOutbox).count()
            distributed_session = session.get(
                DistributedSession, rotated_session_id
            )
            self.assertIsNotNone(distributed_session)
            before_send_sequence = int(distributed_session.send_sequence)
        with self.assertRaisesRegex(
            AuthorityError,
            "reconciliation_history_unreplayable",
        ):
            self.authority.issue_assignment(
                session_id=rotated_session_id,
                job_id=first_job_id,
                worker_id=self.worker_id,
                lease_seconds=60,
                allow_reconciliation=True,
                now=issued + timedelta(seconds=5),
            )
        with self.authority_factory() as session:
            self.assertEqual(
                session.query(SessionOutbox).count(), before_routes
            )
            distributed_session = session.get(
                DistributedSession, rotated_session_id
            )
            self.assertIsNotNone(distributed_session)
            self.assertEqual(
                int(distributed_session.send_sequence),
                before_send_sequence,
            )
        self.assertEqual(
            self.authority.store.job_state(first_job_id)["status"],
            "needs_reconciliation",
        )
        self.assertEqual(
            self.authority.store.job_state(first_job_id)["lease_epoch"],
            1,
        )
        self.assertEqual(later["body"]["event_type"], "assignment.issued")

    def test_authenticated_reconciliation_must_be_applied_before_replacement(
        self,
    ) -> None:
        job_id = self._schedule("distributed:replacement-gate")
        issued = datetime.now(UTC)
        first = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=1,
            now=issued,
        )
        verify_in_session_for_test(self.worker.sessions, first)
        self.worker.store.accept_assignment(first["body"])
        self.authority.confirm_event_published(
            self.session_id,
            str(first["body"]["event_id"]),
        )
        self.assertTrue(
            self.authority.store.expire_lease(
                job_id,
                now=issued + timedelta(seconds=5),
            )
        )
        stream_head = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=60,
            allow_reconciliation=True,
            now=issued + timedelta(seconds=5),
        )
        self.assertEqual(stream_head["body"]["event_type"], "assignment.expired")
        expiry = self.authority.pending_event_envelopes(
            session_id=self.session_id,
            limit=1,
        )[0]
        self.authority.confirm_event_published(
            self.session_id,
            str(expiry["body"]["event_id"]),
        )
        reconciliation = self.authority.pending_event_envelopes(
            session_id=self.session_id,
            limit=1,
        )[0]

        # Authenticate both safety events, but deliberately do not apply them.
        # The replacement is then authenticated as well; the store gate must
        # still prevent overlapping old and new executors.
        self.authority.confirm_event_published(
            self.session_id,
            str(reconciliation["body"]["event_id"]),
        )
        replacement = self._next_authority_assignment()
        verify_in_session_for_test(self.worker.sessions, expiry)
        verify_in_session_for_test(self.worker.sessions, reconciliation)
        calls: list[str] = []
        with self.assertRaisesRegex(
            WorkerStoreError,
            "replacement_requires_reconciliation",
        ):
            self.worker.accept_assignment(replacement, self._executor(calls))
        self.assertEqual(calls, [])
        first_assignment_id = str(first["body"]["payload"]["assignment_id"])
        self.assertEqual(
            self.worker.store.attempt_state(first_assignment_id)["status"],
            "received",
        )

        self.assertTrue(self.worker.apply_authority_event(expiry)["accepted"])
        self.assertTrue(
            self.worker.apply_authority_event(reconciliation)["accepted"]
        )
        accepted = self.worker.accept_assignment(
            replacement,
            self._executor(calls),
        )
        self.assertTrue(accepted["accepted"])
        self.assertEqual(len(calls), 1)

    def test_deadline_is_sampled_after_the_writer_reservation(self) -> None:
        deadline = datetime.now(UTC) + timedelta(milliseconds=500)
        job_id, created = self.authority.store.schedule_job(
            handler_id="self_test.v1",
            handler_version="1",
            payload_schema_version="1",
            idempotency_key="distributed:locked-deadline",
            payload={"message": "deadline under lock"},
            deadline_at=deadline,
        )
        self.assertTrue(created)
        engine = self.authority_factory.kw["bind"]
        blocker = engine.raw_connection()
        cursor = blocker.cursor()
        started = threading.Event()
        errors: list[Exception] = []
        try:
            cursor.execute("BEGIN IMMEDIATE")

            def issue_while_locked() -> None:
                started.set()
                try:
                    self.authority.issue_assignment(
                        session_id=self.session_id,
                        job_id=job_id,
                        worker_id=self.worker_id,
                    )
                except Exception as exc:  # captured for the assertion below
                    errors.append(exc)

            worker_thread = threading.Thread(target=issue_while_locked)
            worker_thread.start()
            self.assertTrue(started.wait(timeout=2))
            time.sleep(0.15)
            remaining = (deadline - datetime.now(UTC)).total_seconds()
            if remaining > 0:
                time.sleep(remaining + 0.1)
        finally:
            blocker.rollback()
            cursor.close()
            blocker.close()
        worker_thread.join(timeout=5)
        self.assertFalse(worker_thread.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], AuthorityError)
        self.assertIn("job_deadline_expired", str(errors[0]))
        self.assertEqual(self.authority.store.job_state(job_id)["status"], "pending")

    def test_lease_expiry_is_sampled_after_the_writer_reservation(self) -> None:
        job_id = self._schedule("distributed:locked-expiry")
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=1,
        )
        engine = self.authority_factory.kw["bind"]
        blocker = engine.raw_connection()
        cursor = blocker.cursor()
        started = threading.Event()
        results: list[bool] = []
        errors: list[Exception] = []
        try:
            cursor.execute("BEGIN IMMEDIATE")

            def expire_while_locked() -> None:
                started.set()
                try:
                    results.append(
                        self.authority.store.expire_lease(job_id)
                    )
                except Exception as exc:  # captured for the assertion below
                    errors.append(exc)

            worker_thread = threading.Thread(target=expire_while_locked)
            worker_thread.start()
            self.assertTrue(started.wait(timeout=2))
            time.sleep(1.2)
        finally:
            blocker.rollback()
            cursor.close()
            blocker.close()
        worker_thread.join(timeout=5)
        self.assertFalse(worker_thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(results, [True])
        self.assertEqual(
            self.authority.store.job_state(job_id)["status"],
            "needs_reconciliation",
        )
        self.assertEqual(
            assignment["body"]["payload"]["lease_epoch"],
            1,
        )

    def test_authority_mirrors_the_attempt_into_expiry_quarantine(self) -> None:
        job_id = self._schedule("distributed:mirrored-expiry")
        issued = datetime.now(UTC)
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=1,
            now=issued,
        )
        accepted = self.worker.store.accept_assignment(assignment["body"])
        receipt = sign_unpersisted_for_test(self.worker.sessions,
            session_id=self.session_id,
            kind="event",
            body=accepted["receipt_event"],
        )
        self.assertTrue(self.authority.accept_worker_event(receipt)["accepted"])
        self.assertTrue(
            self.authority.store.expire_lease(
                job_id,
                now=issued + timedelta(seconds=5),
            )
        )
        with self.authority_factory() as session:
            mirrored = session.scalar(
                select(WorkerAttempt).where(
                    WorkerAttempt.lease_id
                    == assignment["body"]["payload"]["lease_id"]
                )
            )
            self.assertIsNotNone(mirrored)
            self.assertEqual(mirrored.status, "needs_reconciliation")
            self.assertEqual(mirrored.error_code, "lease_expired")
            expiry = session.scalar(
                select(DomainEvent).where(
                    DomainEvent.event_type == "assignment.expired",
                    DomainEvent.aggregate_id
                    == assignment["body"]["payload"]["assignment_id"],
                )
            )
            self.assertIsNotNone(expiry)
        self.assertEqual(
            self.authority.store.job_state(job_id)["status"],
            "needs_reconciliation",
        )

    def test_same_sequence_with_a_different_sent_at_is_not_an_exact_replay(
        self,
    ) -> None:
        body = {"event_id": "sent-at-replay", "value": 1}
        first = sign_unpersisted_for_test(self.worker.sessions,
            session_id=self.session_id,
            kind="event",
            body=body,
        )
        self.assertFalse(verify_in_session_for_test(self.authority.sessions, first).duplicate)
        with self.worker_factory() as session:
            worker_session = session.get(DistributedSession, self.session_id)
            self.assertIsNotNone(worker_session)
            worker_send_key = bytes(worker_session.send_key)
        conflicting = sign_envelope(
            kind="event",
            sender_device_id=self.worker_id,
            session_id=self.session_id,
            sequence=int(first["sequence"]),
            sent_at=int(first["sent_at"]) + 1,
            body=body,
            key=worker_send_key,
        )
        with self.assertRaisesRegex(
            SessionError,
            "sequence_reused_with_different_envelope",
        ):
            verify_in_session_for_test(self.authority.sessions, conflicting)

    def test_reconciliation_transaction_rolls_back_all_replacement_state(
        self,
    ) -> None:
        job_id = self._schedule("distributed:reconciliation-rollback")
        issued = datetime.now(UTC)
        first = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=1,
            now=issued,
        )
        self.worker.store.accept_assignment(first["body"])
        self.authority.confirm_event_published(
            self.session_id,
            str(first["body"]["event_id"]),
        )
        self.assertTrue(
            self.authority.store.expire_lease(
                job_id,
                now=issued + timedelta(seconds=5),
            )
        )
        with self.authority_factory() as session:
            before_events = session.query(DomainEvent).count()
            before_routes = session.query(SessionOutbox).count()
            before_assignments = session.query(JobAssignment).count()
            distributed_session = session.get(DistributedSession, self.session_id)
            self.assertIsNotNone(distributed_session)
            before_send_sequence = distributed_session.send_sequence

        original = SessionManager.sign_persisted_in_session
        calls = 0

        def fail_on_replacement_envelope(
            manager: SessionManager,
            session: Session,
            **kwargs: object,
        ) -> dict[str, object]:
            nonlocal calls
            calls += 1
            body = kwargs["body"]
            self.assertIsInstance(body, dict)
            if (
                body["event_type"] == "assignment.issued"
                and body["aggregate_version"] == 2
            ):
                raise RuntimeError("injected_replacement_envelope_failure")
            return original(manager, session, **kwargs)

        with mock.patch.object(
            SessionManager,
            "sign_persisted_in_session",
            autospec=True,
            side_effect=fail_on_replacement_envelope,
        ):
            with self.assertRaisesRegex(
                RuntimeError,
                "injected_replacement_envelope_failure",
            ):
                self.authority.issue_assignment(
                    session_id=self.session_id,
                    job_id=job_id,
                    worker_id=self.worker_id,
                    lease_seconds=60,
                    allow_reconciliation=True,
                    now=issued + timedelta(seconds=5),
                )

        with self.authority_factory() as session:
            self.assertEqual(session.query(DomainEvent).count(), before_events)
            self.assertEqual(session.query(SessionOutbox).count(), before_routes)
            self.assertEqual(
                session.query(JobAssignment).count(), before_assignments
            )
            self.assertEqual(
                session.query(DomainEvent)
                .filter(DomainEvent.event_type == "assignment.reconciled")
                .count(),
                0,
            )
            distributed_session = session.get(DistributedSession, self.session_id)
            self.assertIsNotNone(distributed_session)
            self.assertEqual(
                distributed_session.send_sequence, before_send_sequence
            )
        state = self.authority.store.job_state(job_id)
        self.assertEqual(state["status"], "needs_reconciliation")
        self.assertEqual(state["lease_epoch"], 1)
        self.assertEqual(
            state["assignment_id"], first["body"]["payload"]["assignment_id"]
        )

        stream_head = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=job_id,
            worker_id=self.worker_id,
            lease_seconds=60,
            allow_reconciliation=True,
            now=issued + timedelta(seconds=5),
        )
        self.assertEqual(stream_head["body"]["event_type"], "assignment.expired")
        with self.authority_factory() as session:
            expiry = session.scalar(
                select(DomainEvent).where(
                    DomainEvent.event_type == "assignment.expired"
                )
            )
            self.assertIsNotNone(expiry)
        self.authority.confirm_event_published(
            self.session_id,
            str(expiry.event_id),
        )
        reconciliation = self.authority.pending_event_envelopes(
            session_id=self.session_id,
            limit=1,
        )[0]
        self.assertEqual(
            reconciliation["body"]["event_type"], "assignment.reconciled"
        )
        self.assertEqual(
            int(reconciliation["sequence"]), before_send_sequence + 1
        )
        self.authority.confirm_event_published(
            self.session_id,
            str(reconciliation["body"]["event_id"]),
        )
        pending_assignment = self.authority.pending_assignment_envelopes(
            session_id=self.session_id
        )
        self.assertEqual(len(pending_assignment), 1)
        replacement = pending_assignment[0]
        self.assertEqual(replacement["body"]["payload"]["lease_epoch"], 2)
        self.assertEqual(
            int(replacement["sequence"]), before_send_sequence + 2
        )

    def test_stage_one_restart_reconciles_only_non_distributed_jobs(
        self,
    ) -> None:
        distributed_job_id = self._schedule("distributed:mixed-restart")
        assignment = self.authority.issue_assignment(
            session_id=self.session_id,
            job_id=distributed_job_id,
            worker_id=self.worker_id,
        )
        accepted = self.worker.store.accept_assignment(assignment["body"])
        receipt = sign_unpersisted_for_test(self.worker.sessions,
            session_id=self.session_id,
            kind="event",
            body=accepted["receipt_event"],
        )
        self.assertTrue(self.authority.accept_worker_event(receipt)["accepted"])

        stage_one_job_id, created = create_job(
            self.authority_factory,
            handler_id="self_test.v1",
            idempotency_key="stage-one:mixed-restart",
            payload={"message": "stage one"},
            database_path=self.root / "authority" / "state.sqlite3",
            max_database_bytes=1024 * 1024 * 1024,
            min_free_bytes=0,
        )
        self.assertTrue(created)
        with self.authority_factory.begin() as session:
            stage_one_job = session.get(Job, stage_one_job_id)
            self.assertIsNotNone(stage_one_job)
            stage_one_job.status = "running"
            stage_one_job.updated_at = datetime.now(UTC).replace(tzinfo=None)

        self.assertEqual(reconcile_interrupted_jobs(self.authority_factory), 1)
        with self.authority_factory() as session:
            stage_one_job = session.get(Job, stage_one_job_id)
            distributed_job = session.get(Job, distributed_job_id)
            self.assertIsNotNone(stage_one_job)
            self.assertIsNotNone(distributed_job)
            self.assertEqual(stage_one_job.status, "needs_reconciliation")
            self.assertEqual(distributed_job.status, "running")
        self.assertEqual(
            self.authority.store.job_state(distributed_job_id)["status"],
            "running",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
