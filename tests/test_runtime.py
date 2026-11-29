from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
SOURCE_RUNTIME_PATH = str(REPOSITORY_ROOT / "runtime")
try:
    import pocketcloud
except ModuleNotFoundError:
    if SOURCE_RUNTIME_PATH not in sys.path:
        sys.path.insert(0, SOURCE_RUNTIME_PATH)
    import pocketcloud

RUNTIME_PATH = str(Path(pocketcloud.__file__).resolve().parent.parent)

from pocketcloud.db import create_sqlite_engine
from pocketcloud.config import load_settings, prepare_data_dir, require_unprivileged
from pocketcloud.db import initialize_sqlite_file, verify_sqlite_integrity
from pocketcloud.migrations import apply_migrations
from pocketcloud.storage import database_bytes


class RuntimeIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="pocketcloud-test-", dir=Path.home())
        self.data_dir = Path(self.temporary.name) / "private-data"
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.process: subprocess.Popen[bytes] | None = None
        self.log_path = Path(self.temporary.name) / "server.log"
        self.startup_overrides: dict[str, str] = {}
        # unittest does not call tearDown when setUp fails. Register cleanup
        # before startup so a failed launch cannot leave the Windows log handle
        # (or a partially started server) holding the temporary directory open.
        self.addCleanup(self.temporary.cleanup)
        self.addCleanup(self._stop_server)
        self._start_server()

    def _start_server(self) -> None:
        env = os.environ.copy()
        env["PYTHONPATH"] = RUNTIME_PATH + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        env["POCKETCLOUD_DATA_DIR"] = str(self.data_dir)
        env["POCKETCLOUD_PORT"] = str(self.port)
        env["PYTHON_BIN"] = sys.executable
        env.update(self.startup_overrides)
        log_file = self.log_path.open("ab")
        self.process = subprocess.Popen(
            ["bash", "scripts/termux/run.sh"],
            cwd=REPOSITORY_ROOT,
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
        self._server_log_handle = log_file
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                self.fail(f"PocketCloud exited during startup; log: {self.log_path.read_text(errors='replace')}")
            try:
                self._get("/readyz")
                return
            except (URLError, TimeoutError):
                time.sleep(0.1)
        self.fail(f"PocketCloud did not become ready; log: {self.log_path.read_text(errors='replace')}")

    def _stop_server(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        if hasattr(self, "_server_log_handle"):
            self._server_log_handle.close()
        self.process = None

    def _get(self, path: str) -> dict[str, object]:
        with urlopen(self.base_url + path, timeout=3) as response:
            return json.loads(response.read().decode("utf-8"))

    def _post(self, path: str, payload: dict[str, object]) -> tuple[int, dict[str, object]]:
        request = Request(
            self.base_url + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except HTTPError as response:
            return response.code, json.loads(response.read().decode("utf-8"))

    def test_health_separates_liveness_and_database_readiness(self) -> None:
        self.assertEqual(self._get("/livez")["status"], "ok")
        self.assertEqual(self._get("/readyz")["status"], "ok")

    def test_root_execution_is_rejected(self) -> None:
        with patch("pocketcloud.config.os.geteuid", return_value=0):
            with self.assertRaisesRegex(RuntimeError, "must not run as root"):
                require_unprivileged()

    def test_external_state_directory_is_rejected(self) -> None:
        with patch.dict(os.environ, {"POCKETCLOUD_DATA_DIR": "/tmp/pocketcloud-external-state"}):
            with self.assertRaisesRegex(PermissionError, "under the current user's home directory"):
                load_settings()

    def test_home_directory_cannot_be_used_as_runtime_state(self) -> None:
        mock_home = Path(self.temporary.name) / "mock-home"
        mock_home.mkdir(mode=0o755)
        mock_home.chmod(0o755)
        original_mode = mock_home.stat().st_mode & 0o777
        with patch("pocketcloud.config.Path.home", return_value=mock_home):
            with patch.dict(os.environ, {"POCKETCLOUD_DATA_DIR": str(mock_home)}):
                with self.assertRaisesRegex(PermissionError, "dedicated child directory"):
                    load_settings()
                with self.assertRaisesRegex(PermissionError, "dedicated child directory"):
                    prepare_data_dir(mock_home)
        self.assertEqual(mock_home.stat().st_mode & 0o777, original_mode)

    def test_storage_reserve_rejects_new_jobs_without_dropping_state(self) -> None:
        self._stop_server()
        self.startup_overrides["POCKETCLOUD_MIN_FREE_BYTES"] = str(10**18)
        self._start_server()
        status, body = self._post(
            "/v1/jobs",
            {"handler_id": "self_test.v1", "idempotency_key": "storage:rejected", "payload": {"message": "x"}},
        )
        self.assertEqual(status, 507)
        self.assertEqual(body["detail"], "recovery_space_reserved")
        with sqlite3.connect(self.data_dir / "pocketcloud.sqlite3") as connection:
            count = connection.execute(
                "SELECT count(*) FROM jobs WHERE idempotency_key='storage:rejected'"
            ).fetchone()[0]
        self.assertEqual(count, 0)

        self._stop_server()
        self.startup_overrides.clear()
        self.startup_overrides["POCKETCLOUD_MAX_DATABASE_BYTES"] = "1"
        self._start_server()
        status, body = self._post(
            "/v1/jobs",
            {"handler_id": "self_test.v1", "idempotency_key": "storage:db-cap", "payload": {"message": "x"}},
        )
        self.assertEqual(status, 507)
        self.assertEqual(body["detail"], "database_quota_reached")
        with sqlite3.connect(self.data_dir / "pocketcloud.sqlite3") as connection:
            count = connection.execute(
                "SELECT count(*) FROM jobs WHERE idempotency_key='storage:db-cap'"
            ).fetchone()[0]
        self.assertEqual(count, 0)

    def test_concurrent_submissions_are_admitted_against_updated_database_usage(self) -> None:
        self._stop_server()
        current_bytes = database_bytes(self.data_dir / "pocketcloud.sqlite3")
        self.startup_overrides.clear()
        self.startup_overrides["POCKETCLOUD_MAX_DATABASE_BYTES"] = str(current_bytes + 20_000)
        self.startup_overrides["POCKETCLOUD_MIN_FREE_BYTES"] = "0"
        self._start_server()

        def submit(index: int) -> tuple[int, dict[str, object]]:
            return self._post(
                "/v1/jobs",
                {
                    "handler_id": "self_test.v1",
                    "idempotency_key": f"parallel:{index}",
                    "payload": {"message": "x"},
                },
            )

        with ThreadPoolExecutor(max_workers=12) as executor:
            results = list(executor.map(submit, range(12)))
        statuses = [status for status, _ in results]
        self.assertIn(201, statuses)
        self.assertIn(507, statuses)
        self.assertTrue(all(status in (201, 507) for status in statuses))
        created = sum(status == 201 for status in statuses)
        with sqlite3.connect(self.data_dir / "pocketcloud.sqlite3") as connection:
            persisted = connection.execute(
                "SELECT count(*) FROM jobs WHERE idempotency_key LIKE 'parallel:%'"
            ).fetchone()[0]
        self.assertEqual(persisted, created)

    def test_parallel_duplicate_submissions_commit_exactly_one_job(self) -> None:
        payload = {
            "handler_id": "self_test.v1",
            "idempotency_key": "parallel:single-effect",
            "payload": {"message": "same"},
        }
        with ThreadPoolExecutor(max_workers=24) as executor:
            results = list(executor.map(lambda _index: self._post("/v1/jobs", payload), range(24)))
        statuses = [status for status, _ in results]
        self.assertEqual(statuses.count(201), 1)
        self.assertEqual(statuses.count(200), 23)
        self.assertEqual(len({body["id"] for _, body in results}), 1)
        with sqlite3.connect(self.data_dir / "pocketcloud.sqlite3") as connection:
            count = connection.execute(
                "SELECT count(*) FROM jobs WHERE idempotency_key='parallel:single-effect'"
            ).fetchone()[0]
        self.assertEqual(count, 1)

    def test_malformed_and_non_strict_submissions_are_rejected_without_persistence(self) -> None:
        invalid = [
            {"handler_id": "self_test.v1", "idempotency_key": "bad key", "payload": {"message": "x"}},
            {"handler_id": "self_test.v1", "idempotency_key": "extra", "payload": {"message": "x", "extra": 1}},
            {"handler_id": "self_test.v1", "idempotency_key": "typed", "payload": {"message": 42}},
            {"handler_id": "self_test.v1", "idempotency_key": "empty", "payload": {"message": "   "}},
            {"handler_id": "self_test.v1", "idempotency_key": "root-extra", "payload": {"message": "x"}, "extra": True},
        ]
        for submission in invalid:
            with self.subTest(submission=submission):
                status, _ = self._post("/v1/jobs", submission)
                self.assertEqual(status, 422)
        with sqlite3.connect(self.data_dir / "pocketcloud.sqlite3") as connection:
            count = connection.execute("SELECT count(*) FROM jobs").fetchone()[0]
        self.assertEqual(count, 0)

    def test_duplicate_json_keys_are_rejected_without_persistence(self) -> None:
        documents = (
            '{"handler_id":"unknown","handler_id":"self_test.v1",'
            '"idempotency_key":"duplicate:top-level","payload":{"message":"x"}}',
            '{"handler_id":"self_test.v1","idempotency_key":"duplicate:nested",'
            '"payload":{"message":"first","message":"second"}}',
        )
        for document in documents:
            with self.subTest(document=document):
                request = Request(
                    self.base_url + "/v1/jobs",
                    data=document.encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                try:
                    with urlopen(request, timeout=5) as response:
                        status = response.status
                except HTTPError as response:
                    status = response.code
                self.assertEqual(status, 422)
        with sqlite3.connect(self.data_dir / "pocketcloud.sqlite3") as connection:
            count = connection.execute("SELECT count(*) FROM jobs").fetchone()[0]
        self.assertEqual(count, 0)

    def test_applied_migration_is_immutable_and_idempotent(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pocketcloud-migration-test-", dir=Path.home()) as raw_dir:
            root = Path(raw_dir)
            data_dir = root / "data"
            data_dir.mkdir(mode=0o700)
            migration_dir = root / "migrations"
            migration_dir.mkdir(mode=0o700)
            migration = migration_dir / "0001_initial_jobs.sql"
            shutil.copyfile(REPOSITORY_ROOT / "runtime/pocketcloud/migrations/0001_initial_jobs.sql", migration)
            database_path = data_dir / "state.sqlite3"
            engine = create_sqlite_engine(f"sqlite:///{database_path}", max_database_bytes=1024 * 1024)
            try:
                initialize_sqlite_file(engine, database_path)
                verify_sqlite_integrity(engine)
                self.assertEqual(apply_migrations(engine, migration_dir), 1)
                self.assertEqual(apply_migrations(engine, migration_dir), 0)
                migration.write_text(migration.read_text(encoding="utf-8") + "\n-- altered after apply\n", encoding="utf-8")
                with self.assertRaisesRegex(RuntimeError, "applied migration file changed"):
                    apply_migrations(engine, migration_dir)
            finally:
                engine.dispose()

    def test_quick_check_detects_injected_sqlite_page_corruption(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pocketcloud-corruption-test-", dir=Path.home()) as raw_dir:
            database_path = Path(raw_dir) / "corrupt.sqlite3"
            with sqlite3.connect(database_path) as connection:
                connection.execute("PRAGMA page_size=4096")
                connection.execute("CREATE TABLE corruption_probe (payload BLOB NOT NULL)")
                connection.executemany(
                    "INSERT INTO corruption_probe(payload) VALUES (?)",
                    [(bytes([index % 256]) * 3000,) for index in range(512)],
                )
            with database_path.open("r+b") as database_file:
                page_size = int.from_bytes(database_file.read(18)[16:18], "big")
                self.assertGreater(database_path.stat().st_size, page_size * 2)
                database_file.seek(page_size)
                database_file.write(b"\xff")
            engine = create_sqlite_engine(f"sqlite:///{database_path}")
            try:
                with self.assertRaisesRegex(RuntimeError, "integrity check failed"):
                    verify_sqlite_integrity(engine)
            finally:
                engine.dispose()

    def test_termux_supervisor_controls_only_the_local_runtime(self) -> None:
        self._stop_server()
        env = os.environ.copy()
        env["PYTHONPATH"] = RUNTIME_PATH + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        env["PYTHON_BIN"] = sys.executable
        env["POCKETCLOUD_DATA_DIR"] = str(self.data_dir)
        env["POCKETCLOUD_PORT"] = str(self.port)

        start = subprocess.run(
            ["bash", "scripts/termux/supervisor.sh", "start"],
            cwd=REPOSITORY_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(start.returncode, 0, start.stderr + start.stdout)
        self.assertIn("runtime ready", start.stdout)

        status = subprocess.run(
            ["bash", "scripts/termux/supervisor.sh", "status"],
            cwd=REPOSITORY_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(status.returncode, 0, status.stderr + status.stdout)
        self.assertIn("runtime ready", status.stdout)

        forbidden = subprocess.run(
            ["bash", "scripts/termux/supervisor.sh", "arbitrary-shell"],
            cwd=REPOSITORY_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertNotEqual(forbidden.returncode, 0)
        self.assertIn("allowed verbs", forbidden.stderr)

        stop = subprocess.run(
            ["bash", "scripts/termux/supervisor.sh", "stop"],
            cwd=REPOSITORY_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(stop.returncode, 0, stop.stderr + stop.stdout)
        self.assertIn("runtime stopped", stop.stdout)

    def test_termux_stop_does_not_report_success_for_unowned_live_pid(self) -> None:
        self._stop_server()
        state_dir = Path(self.temporary.name) / "unowned-live-pid-state"
        state_dir.mkdir(mode=0o700)
        unrelated = subprocess.Popen(["sleep", "30"])
        pid_file = state_dir / "runtime.pid"
        pid_file.write_text(f"{unrelated.pid}\n", encoding="ascii")
        pid_file.chmod(0o600)
        env = os.environ.copy()
        env["PYTHON_BIN"] = sys.executable
        env["POCKETCLOUD_DATA_DIR"] = str(state_dir)
        try:
            result = subprocess.run(
                ["bash", "scripts/termux/supervisor.sh", "stop"],
                cwd=REPOSITORY_ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn("not confirmed as PocketCloud", result.stderr)
            self.assertIsNone(unrelated.poll(), "the unrelated live process must not be signalled")
            self.assertEqual(pid_file.read_text(encoding="ascii"), f"{unrelated.pid}\n")
        finally:
            if unrelated.poll() is None:
                unrelated.terminate()
                unrelated.wait(timeout=5)

    def test_termux_supervisor_rejects_symlink_and_traversal_before_mutation(self) -> None:
        self._stop_server()
        victim = Path(self.temporary.name) / "symlink-victim"
        victim.mkdir()
        victim.chmod(0o755)
        final_link = Path(self.temporary.name) / "final-link"
        final_link.symlink_to(victim, target_is_directory=True)
        parent_link = Path(self.temporary.name) / "parent-link"
        parent_link.symlink_to(victim, target_is_directory=True)

        def run_with_data_dir(value: str) -> subprocess.CompletedProcess[str]:
            env = os.environ.copy()
            env["PYTHON_BIN"] = sys.executable
            env["POCKETCLOUD_DATA_DIR"] = value
            return subprocess.run(
                ["bash", "scripts/termux/supervisor.sh", "status"],
                cwd=REPOSITORY_ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )

        for invalid_path in (str(final_link), str(parent_link / "new-state"), str(Path.home() / ".." / "outside")):
            with self.subTest(path=invalid_path):
                result = run_with_data_dir(invalid_path)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("no traversal or symlinked components", result.stderr)
        self.assertEqual(victim.stat().st_mode & 0o777, 0o755)
        self.assertFalse((victim / "new-state").exists())

        for filename in ("runtime.pid", "runtime.pid.tmp", "runtime.log"):
            with self.subTest(state_file=filename):
                label = filename.replace(".", "-")
                state_dir = Path(self.temporary.name) / f"state-{label}"
                state_dir.mkdir(mode=0o755)
                target = victim / f"target-{label}"
                target.write_text("unchanged", encoding="utf-8")
                (state_dir / filename).symlink_to(target)
                result = run_with_data_dir(str(state_dir))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("refusing symlinked runtime state files", result.stderr)
                self.assertEqual(target.read_text(encoding="utf-8"), "unchanged")

    def test_corrupt_database_header_is_preserved_and_start_fails_closed(self) -> None:
        self._stop_server()
        database_path = self.data_dir / "pocketcloud.sqlite3"
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(database_path) + suffix)
            if sidecar.exists():
                sidecar.unlink()
        damaged = b"not a valid sqlite database\n"
        database_path.write_bytes(damaged)
        env = os.environ.copy()
        env["PYTHONPATH"] = RUNTIME_PATH + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        env["PYTHON_BIN"] = sys.executable
        env["POCKETCLOUD_DATA_DIR"] = str(self.data_dir)
        env["POCKETCLOUD_PORT"] = str(self.port)
        result = subprocess.run(
            ["bash", "scripts/termux/run.sh"],
            cwd=REPOSITORY_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SQLite database header is invalid", result.stderr)
        self.assertEqual(database_path.read_bytes(), damaged)

    def test_second_runtime_cannot_quarantine_jobs_while_owner_is_alive(self) -> None:
        status, job = self._post(
            "/v1/jobs",
            {"handler_id": "self_test.v1", "idempotency_key": "lock:probe", "payload": {"message": "x"}},
        )
        self.assertEqual(status, 201)
        with sqlite3.connect(self.data_dir / "pocketcloud.sqlite3") as connection:
            connection.execute("UPDATE jobs SET status='running' WHERE id=?", (job["id"],))

        env = os.environ.copy()
        env["PYTHONPATH"] = RUNTIME_PATH + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        env["PYTHON_BIN"] = sys.executable
        env["POCKETCLOUD_DATA_DIR"] = str(self.data_dir)
        env["POCKETCLOUD_PORT"] = str(self.port + 1)
        result = subprocess.run(
            ["bash", "scripts/termux/run.sh"],
            cwd=REPOSITORY_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("another PocketCloud runtime already owns this data directory", result.stderr)
        self.assertEqual(self._get(f"/v1/jobs/{job['id']}")["status"], "running")

    def test_sqlite_uses_wal_foreign_keys_busy_timeout_and_private_data_directory(self) -> None:
        database_path = self.data_dir / "pocketcloud.sqlite3"
        with sqlite3.connect(database_path) as connection:
            self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
        database_limit = 64 * 1024 * 1024
        engine = create_sqlite_engine(f"sqlite:///{database_path}", max_database_bytes=database_limit)
        with engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one(), 1)
            self.assertEqual(connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one(), 10000)
            self.assertEqual(connection.exec_driver_sql("PRAGMA synchronous").scalar_one(), 2)
            page_size = connection.exec_driver_sql("PRAGMA page_size").scalar_one()
            self.assertEqual(
                connection.exec_driver_sql("PRAGMA max_page_count").scalar_one(), database_limit // page_size
            )
        engine.dispose()
        self.assertEqual(self.data_dir.stat().st_mode & 0o777, 0o700)
        self.assertEqual(database_path.stat().st_mode & 0o777, 0o600)

    def test_request_body_limit_is_enforced_before_schema_parsing(self) -> None:
        status, body = self._post(
            "/v1/jobs",
            {"handler_id": "self_test.v1", "idempotency_key": "large", "payload": {"message": "x" * 9000}},
        )
        self.assertEqual(status, 413)
        self.assertEqual(body["detail"], "request_too_large")

    def test_job_is_committed_idempotent_and_survives_process_restart(self) -> None:
        submission = {
            "handler_id": "self_test.v1",
            "idempotency_key": "test:durable-1",
            "payload": {"message": "durable hello"},
        }
        status, created = self._post("/v1/jobs", submission)
        self.assertEqual(status, 201)
        self.assertEqual(created["status"], "completed")
        self.assertEqual(created["result"], {"handler": "self_test.v1", "echo": "durable hello"})

        duplicate_status, duplicate = self._post("/v1/jobs", submission)
        self.assertEqual(duplicate_status, 200)
        self.assertEqual(duplicate["id"], created["id"])

        conflict = dict(submission)
        conflict["payload"] = {"message": "changed input"}
        conflict_status, conflict_body = self._post("/v1/jobs", conflict)
        self.assertEqual(conflict_status, 409)
        self.assertEqual(conflict_body["detail"], "idempotency_key_reused_with_different_payload")

        self._stop_server()
        self._start_server()
        restored = self._get(f"/v1/jobs/{created['id']}")
        self.assertEqual(restored["status"], "completed")
        self.assertEqual(restored["result"], created["result"])

    def test_invalid_handler_is_rejected_and_interrupted_work_is_quarantined(self) -> None:
        invalid_status, _ = self._post(
            "/v1/jobs",
            {"handler_id": "shell", "idempotency_key": "test:no-shell", "payload": {"message": "x"}},
        )
        self.assertEqual(invalid_status, 422)

        status, created = self._post(
            "/v1/jobs",
            {"handler_id": "self_test.v1", "idempotency_key": "test:interrupted", "payload": {"message": "safe"}},
        )
        self.assertEqual(status, 201)
        db_path = self.data_dir / "pocketcloud.sqlite3"
        with sqlite3.connect(db_path) as connection:
            connection.execute("UPDATE jobs SET status='running' WHERE id=?", (created["id"],))

        self._stop_server()
        self._start_server()
        restored = self._get(f"/v1/jobs/{created['id']}")
        self.assertEqual(restored["status"], "needs_reconciliation")
        self.assertEqual(restored["error_code"], "process_interrupted")
        self.assertEqual(restored["events"][-1]["diagnostic_code"], "process_interrupted")


if __name__ == "__main__":
    unittest.main(verbosity=2)
