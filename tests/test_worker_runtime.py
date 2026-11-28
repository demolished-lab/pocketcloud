from __future__ import annotations

import io
import json
import tempfile
import unittest
import uuid
from datetime import UTC, datetime
from contextlib import redirect_stdout
from pathlib import Path

from pocketcloud.distributed.models import JobAssignment, WorkerAttempt
from pocketcloud_worker.cli import main as worker_cli
from pocketcloud_worker.runtime import WorkerRuntime, WorkerRuntimeError


class WorkerRuntimeTests(unittest.TestCase):
    def test_worker_owns_database_and_publishes_capability_event(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pocketcloud-worker-runtime-") as raw_dir:
            runtime = WorkerRuntime(
                Path(raw_dir),
                worker_id="worker-runtime-test",
                worker_name="Runtime Test Worker",
            )
            try:
                runtime.initialize()
                status = runtime.status()
                self.assertEqual(status["worker_id"], "worker-runtime-test")
                self.assertTrue(runtime.database_path.exists())

                event = runtime.publish_capability(ttl_seconds=60)
                self.assertEqual(event["event_type"], "capability.registered")
                self.assertEqual(event["origin_device_id"], "worker-runtime-test")
                snapshot = event["payload"]["snapshot"]
                self.assertEqual(snapshot["schema_version"], "1.0.0")
                self.assertIn("cpu", snapshot)
                self.assertIn("ram", snapshot)
                self.assertIn("gpu", snapshot)
                self.assertIn("thermal", snapshot)
            finally:
                runtime.close()

    def test_worker_executes_only_registered_handler(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pocketcloud-worker-runtime-") as raw_dir:
            runtime = WorkerRuntime(Path(raw_dir), worker_id="worker-handler-test")
            try:
                runtime.initialize()
                result = runtime.execute(
                    "self_test.v1",
                    {"message": "portable"},
                    "lease-id",
                    "1",
                )
                self.assertEqual(
                    result, {"handler": "self_test.v1", "echo": "portable"}
                )
                with self.assertRaisesRegex(WorkerRuntimeError, "handler_not_registered"):
                    runtime.execute("shell", {"command": "echo unsafe"}, "lease", "1")
            finally:
                runtime.close()

    def test_capability_cli_outputs_stable_json(self) -> None:
        output = io.StringIO()
        with redirect_stdout(output):
            result = worker_cli(["capabilities", "--worker-id", "cli-worker"])
        self.assertEqual(result, 0)
        document = json.loads(output.getvalue())
        self.assertEqual(document["worker_id"], "cli-worker")
        self.assertEqual(document["snapshot"]["schema_version"], "1.0.0")
        self.assertEqual(len(document["snapshot_sha256"]), 64)
    def test_worker_identity_is_persistent_and_cannot_be_reassigned(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pocketcloud-worker-identity-") as raw_dir:
            first = WorkerRuntime(Path(raw_dir), worker_name="Persistent Worker")
            try:
                first.initialize()
                worker_id = first.worker_id
                self.assertTrue(worker_id)
            finally:
                first.close()

            second = WorkerRuntime(Path(raw_dir))
            try:
                second.initialize()
                self.assertEqual(second.worker_id, worker_id)
                self.assertEqual(second.worker_name, "Persistent Worker")
            finally:
                second.close()

            conflict = WorkerRuntime(Path(raw_dir), worker_id="different-worker")
            try:
                with self.assertRaisesRegex(
                    WorkerRuntimeError, "worker_identity_conflict"
                ):
                    conflict.initialize()
            finally:
                conflict.close()

    def test_live_runtime_lock_prevents_another_process_quarantining_work(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pocketcloud-worker-lock-") as raw_dir:
            first = WorkerRuntime(Path(raw_dir), worker_id="locked-worker")
            second = WorkerRuntime(Path(raw_dir), worker_id="locked-worker")
            try:
                first.initialize()
                now = datetime.now(UTC).replace(tzinfo=None)
                assignment_id = str(uuid.uuid4())
                with first.factory.begin() as session:
                    session.add(
                        JobAssignment(
                            id=assignment_id,
                            job_id="live-job",
                            worker_id="locked-worker",
                            lease_id="live-lease",
                            lease_epoch=1,
                            status="received",
                            issued_at=now,
                            expires_at=now.replace(microsecond=0),
                            completed_at=None,
                        )
                    )
                    session.add(
                        WorkerAttempt(
                            id=str(uuid.uuid4()),
                            assignment_id=assignment_id,
                            job_id="live-job",
                            worker_id="locked-worker",
                            lease_id="live-lease",
                            lease_epoch=1,
                            status="running",
                            receipt_at=now,
                            result_json=None,
                            result_sha256=None,
                            error_code=None,
                            acknowledged_at=None,
                            created_at=now,
                            updated_at=now,
                        )
                    )

                with self.assertRaisesRegex(
                    WorkerRuntimeError, "worker_runtime_already_active"
                ):
                    second.initialize()

                with first.factory() as session:
                    attempt = session.query(WorkerAttempt).one()
                    self.assertEqual(attempt.status, "running")

                output = io.StringIO()
                with redirect_stdout(output):
                    result = worker_cli(["status", "--state-dir", str(Path(raw_dir))])
                self.assertEqual(result, 0)
                self.assertEqual(
                    json.loads(output.getvalue())["worker_id"], "locked-worker"
                )
                with first.factory() as session:
                    attempt = session.query(WorkerAttempt).one()
                    self.assertEqual(attempt.status, "running")
            finally:
                second.close()
                first.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
