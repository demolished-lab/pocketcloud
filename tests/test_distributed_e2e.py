from __future__ import annotations

import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path

from sqlalchemy.orm import Session, sessionmaker

from pocketcloud.db import create_sqlite_engine, initialize_sqlite_file, make_session_factory
from pocketcloud.distributed.bootstrap import establish_session_pair
from pocketcloud.distributed.node import AuthorityNode, WorkerNode
from pocketcloud.migrations import apply_migrations
from pocketcloud_worker.runtime import WorkerRuntime

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS_DIR = REPOSITORY_ROOT / "runtime" / "pocketcloud" / "migrations"


class DistributedEndToEndTests(unittest.TestCase):
    def test_phone_and_portable_windows_worker_complete_one_leased_job(self) -> None:
        with tempfile.TemporaryDirectory(
            prefix="pocketcloud-e2e-", dir=Path.home()
        ) as raw_dir, ExitStack() as resources:
            root = Path(raw_dir)
            authority_dir = root / "phone"
            authority_dir.mkdir(mode=0o700)
            authority_path = authority_dir / "pocketcloud.sqlite3"
            authority_engine = create_sqlite_engine(
                f"sqlite:///{authority_path.as_posix()}"
            )
            resources.callback(authority_engine.dispose)
            if os.name == "nt":
                # Stage 1's initializer intentionally enforces POSIX/Termux
                # ownership. This test simulates the phone authority on a
                # Windows host and does not claim phone-storage validation.
                with authority_engine.raw_connection() as raw_connection:
                    cursor = raw_connection.cursor()
                    try:
                        cursor.execute("PRAGMA journal_mode=WAL")
                        cursor.execute("PRAGMA synchronous=FULL")
                    finally:
                        cursor.close()
            else:
                initialize_sqlite_file(authority_engine, authority_path)
            apply_migrations(authority_engine, MIGRATIONS_DIR)
            authority_factory: sessionmaker[Session] = make_session_factory(
                authority_engine
            )

            worker_runtime = WorkerRuntime(
                root / "windows-worker",
                worker_id="portable-windows-worker",
                worker_name="Host Windows Worker",
            )
            worker_runtime.initialize()
            resources.callback(worker_runtime.close)

            session_id = establish_session_pair(
                authority_factory,
                worker_runtime.factory,
                authority_device_id="phone-e2e",
                authority_name="E2E Phone",
                worker_device_id="portable-windows-worker",
                worker_name="Host Windows Worker",
                authority_handlers=("self_test.v1",),
                worker_handlers=("self_test.v1",),
            )
            authority = AuthorityNode(
                authority_factory, authority_device_id="phone-e2e"
            )
            worker = WorkerNode(
                worker_runtime.factory,
                worker_device_id="portable-windows-worker",
            )

            capability_event = worker_runtime.publish_capability(ttl_seconds=60)
            capability_envelopes = worker.pending_event_envelopes(
                session_id=session_id,
                event_types=("capability.registered",),
            )
            self.assertEqual(len(capability_envelopes), 1)
            self.assertTrue(
                authority.accept_worker_event(capability_envelopes[0])["accepted"]
            )
            worker.confirm_event_published(
                session_id,
                str(capability_event["event_id"]),
            )
            job_id, created = authority.store.schedule_job(
                handler_id="self_test.v1",
                handler_version="1",
                payload_schema_version="1",
                idempotency_key="e2e:portable-worker",
                payload={"message": "distributed hello"},
            )
            self.assertTrue(created)

            assignment = authority.dispatch_next(
                session_id=session_id,
                lease_seconds=60,
            )
            self.assertIsNotNone(assignment)
            self.assertEqual(
                assignment["body"]["payload"]["worker_id"],
                "portable-windows-worker",
            )
            accepted = worker.accept_assignment(assignment, worker_runtime.execute)
            self.assertTrue(accepted["accepted"])
            self.assertEqual(accepted["status"], "completed")
            receipt_envelopes = worker.pending_event_envelopes(
                session_id=session_id,
                event_types=("assignment.received",),
            )
            self.assertEqual(len(receipt_envelopes), 1)
            self.assertTrue(
                authority.accept_worker_event(receipt_envelopes[0])["accepted"]
            )
            worker.confirm_event_published(
                session_id,
                str(accepted["receipt_event"]["event_id"]),
            )
            self.assertEqual(
                authority.store.job_state(job_id)["status"], "running"
            )

            completion = worker.pending_event_envelopes(
                session_id=session_id,
                event_types=("assignment.completed",),
            )[0]
            self.assertTrue(authority.accept_worker_event(completion)["accepted"])
            state = authority.store.job_state(job_id)
            self.assertEqual(state["status"], "completed")
            self.assertEqual(state["lease_epoch"], 1)
            self.assertIsNotNone(state["result_sha256"])

            acknowledgement = authority.pending_event_envelopes(
                session_id=session_id,
                event_types=("assignment.acknowledged",),
            )[0]
            self.assertTrue(worker.apply_authority_event(acknowledgement)["accepted"])
            authority.confirm_event_published(
                session_id,
                str(acknowledgement["body"]["event_id"]),
            )
            attempt = worker.store.attempt_state(
                str(assignment["body"]["payload"]["assignment_id"])
            )
            self.assertEqual(attempt["status"], "completed")
            self.assertIsNotNone(attempt["acknowledged_at"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
