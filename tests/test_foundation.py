from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import sys
import tempfile
import tomllib
import unittest
import zipfile
from contextlib import closing
from pathlib import Path

from sqlalchemy import event, inspect
from sqlalchemy.exc import OperationalError
from sqlalchemy.engine import URL


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
RUNTIME_PATH = str(REPOSITORY_ROOT / "runtime")
try:
    from pocketcloud.config import Settings
    from pocketcloud.db import create_sqlite_engine
    from pocketcloud.distributed.models import DistributedBase
    from pocketcloud.migrations import apply_migrations
except ModuleNotFoundError:
    if RUNTIME_PATH not in sys.path:
        sys.path.insert(0, RUNTIME_PATH)
    from pocketcloud.config import Settings
    from pocketcloud.db import create_sqlite_engine
    from pocketcloud.distributed.models import DistributedBase
    from pocketcloud.migrations import apply_migrations


class FoundationTests(unittest.TestCase):
    def test_failed_migration_rolls_back_ddl_and_version_row(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pocketcloud-foundation-") as raw_directory:
            root = Path(raw_directory)
            migration_directory = root / "migrations"
            migration_directory.mkdir()
            (migration_directory / "0001_committed.sql").write_text(
                "CREATE TABLE committed_probe (id INTEGER PRIMARY KEY);\n",
                encoding="utf-8",
            )
            (migration_directory / "0002_broken.sql").write_text(
                "CREATE TABLE rollback_probe (id INTEGER PRIMARY KEY);\n"
                "CREATE TABLE invalid_migration (id INTEGER PRIMARY KEY, );\n",
                encoding="utf-8",
            )
            database_path = root / "state.sqlite3"
            engine = create_sqlite_engine(URL.create("sqlite", database=str(database_path)))
            statements: list[str] = []

            @event.listens_for(engine, "before_cursor_execute")
            def _record_statement(_connection: object, _cursor: object, statement: str, _parameters: object, _context: object, _many: bool) -> None:
                statements.append(statement)

            try:
                with self.assertRaises(OperationalError):
                    apply_migrations(engine, migration_directory)
            finally:
                engine.dispose()

            self.assertIn("BEGIN", statements)
            with closing(sqlite3.connect(database_path)) as connection:
                tables = {
                    str(row[0])
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
                    ).fetchall()
                }
                versions = [
                    int(row[0])
                    for row in connection.execute(
                        "SELECT version FROM schema_migrations ORDER BY version"
                    ).fetchall()
                ]

            self.assertIn("schema_migrations", tables)
            self.assertIn("committed_probe", tables)
            self.assertNotIn("rollback_probe", tables)
            self.assertNotIn("invalid_migration", tables)
            self.assertEqual(versions, [1])

    def test_migration_history_gap_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pocketcloud-foundation-") as raw_directory:
            root = Path(raw_directory)
            migration_directory = root / "migrations"
            migration_directory.mkdir()
            for version in range(1, 4):
                (migration_directory / f"{version:04d}_valid.sql").write_text(
                    f"CREATE TABLE migration_{version} (id INTEGER PRIMARY KEY);\n",
                    encoding="utf-8",
                )
            database_path = root / "state.sqlite3"
            engine = create_sqlite_engine(URL.create("sqlite", database=str(database_path)))
            checksum = hashlib.sha256(
                (migration_directory / "0001_valid.sql").read_bytes()
            ).hexdigest()
            try:
                with engine.begin() as connection:
                    connection.exec_driver_sql(
                        "CREATE TABLE schema_migrations ("
                        "version INTEGER PRIMARY KEY, checksum_sha256 TEXT NOT NULL, applied_at TEXT NOT NULL)"
                    )
                    connection.exec_driver_sql(
                        "INSERT INTO schema_migrations(version, checksum_sha256, applied_at) "
                        "VALUES (1, ?, '2026-01-01T00:00:00Z')",
                        (checksum,),
                    )
                    connection.exec_driver_sql(
                        "INSERT INTO schema_migrations(version, checksum_sha256, applied_at) "
                        "VALUES (3, 'unused', '2026-01-01T00:00:00Z')"
                    )
                with self.assertRaisesRegex(RuntimeError, "history has a gap"):
                    apply_migrations(engine, migration_directory)
            finally:
                engine.dispose()

    def test_newer_database_schema_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pocketcloud-foundation-") as raw_directory:
            root = Path(raw_directory)
            migration_directory = root / "migrations"
            migration_directory.mkdir()
            (migration_directory / "0001_valid.sql").write_text(
                "CREATE TABLE migration_1 (id INTEGER PRIMARY KEY);\n",
                encoding="utf-8",
            )
            database_path = root / "state.sqlite3"
            engine = create_sqlite_engine(URL.create("sqlite", database=str(database_path)))
            try:
                with engine.begin() as connection:
                    connection.exec_driver_sql(
                        "CREATE TABLE schema_migrations ("
                        "version INTEGER PRIMARY KEY, checksum_sha256 TEXT NOT NULL, applied_at TEXT NOT NULL)"
                    )
                    connection.exec_driver_sql(
                        "INSERT INTO schema_migrations(version, checksum_sha256, applied_at) "
                        "VALUES (2, 'unused', '2026-01-01T00:00:00Z')"
                    )
                with self.assertRaisesRegex(RuntimeError, "schema is newer"):
                    apply_migrations(engine, migration_directory)
            finally:
                engine.dispose()

    def test_special_characters_in_database_path_do_not_change_the_file(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pocketcloud-foundation-") as raw_directory:
            directory_name = "runtime state & symbols %" if os.name == "nt" else "runtime?#state"
            data_directory = Path(raw_directory) / directory_name
            data_directory.mkdir()
            settings = Settings(data_dir=data_directory)
            database_path = settings.database_path
            url = settings.database_url

            self.assertIsInstance(url, URL)
            self.assertEqual(url.database, str(database_path))
            reserved_path = Path(raw_directory) / "runtime?#state" / "state.sqlite3"
            reserved_url = URL.create("sqlite", database=str(reserved_path))
            self.assertEqual(reserved_url.database, str(reserved_path))
            self.assertFalse(reserved_url.query)
            engine = create_sqlite_engine(url)
            try:
                with engine.begin() as connection:
                    connection.exec_driver_sql("CREATE TABLE path_probe (id INTEGER PRIMARY KEY)")
            finally:
                engine.dispose()

            self.assertTrue(database_path.is_file())
            with closing(sqlite3.connect(database_path)) as connection:
                table = connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='path_probe'"
                ).fetchone()
            self.assertEqual(table, ("path_probe",))

            string_engine = create_sqlite_engine(str(url))
            try:
                self.assertEqual(string_engine.url.database, str(database_path))
            finally:
                string_engine.dispose()

    def test_distributed_migration_matches_model_columns_and_foreign_keys(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pocketcloud-schema-") as raw_directory:
            database_path = Path(raw_directory) / "state.sqlite3"
            engine = create_sqlite_engine(
                URL.create("sqlite", database=str(database_path))
            )
            try:
                apply_migrations(
                    engine,
                    REPOSITORY_ROOT / "runtime" / "pocketcloud" / "migrations",
                )
                inspector = inspect(engine)
                for table_name, table in DistributedBase.metadata.tables.items():
                    with self.subTest(table=table_name):
                        actual_columns = {
                            column["name"]
                            for column in inspector.get_columns(table_name)
                        }
                        expected_columns = {column.name for column in table.columns}
                        self.assertEqual(actual_columns, expected_columns)

                        actual_foreign_keys = {
                            (
                                tuple(foreign_key["constrained_columns"]),
                                foreign_key["referred_table"],
                                tuple(foreign_key["referred_columns"]),
                                foreign_key.get("options", {}).get("ondelete"),
                            )
                            for foreign_key in inspector.get_foreign_keys(table_name)
                        }
                        expected_foreign_keys = {
                            (
                                tuple(element.parent.name for element in constraint.elements),
                                constraint.elements[0].target_fullname.rsplit(".", 1)[0],
                                tuple(
                                    element.target_fullname.rsplit(".", 1)[1]
                                    for element in constraint.elements
                                ),
                                constraint.ondelete,
                            )
                            for constraint in table.foreign_key_constraints
                        }
                        if table_name == "distributed_jobs":
                            # The canonical Stage 1 jobs table lives in a
                            # separate SQLAlchemy metadata registry. The SQL
                            # migration still enforces this cross-registry
                            # referential-integrity boundary explicitly.
                            expected_foreign_keys.add(
                                (("job_id",), "jobs", ("id",), "CASCADE")
                            )
                        self.assertEqual(actual_foreign_keys, expected_foreign_keys)
                        if table_name == "peer_cursors":
                            unique_constraints = {
                                tuple(item["column_names"])
                                for item in inspector.get_unique_constraints(
                                    table_name
                                )
                            }
                            self.assertIn(
                                ("local_device_id", "peer_device_id", "session_id"),
                                unique_constraints,
                            )
            finally:
                engine.dispose()

    def test_watermark_migration_backfills_existing_worker_attempts(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pocketcloud-upgrade-") as raw_directory:
            root = Path(raw_directory)
            migration_directory = root / "migrations"
            migration_directory.mkdir()
            source_directory = (
                REPOSITORY_ROOT / "runtime" / "pocketcloud" / "migrations"
            )
            for version in (1, 2, 3):
                source = next(source_directory.glob(f"{version:04d}_*.sql"))
                shutil.copyfile(source, migration_directory / source.name)

            database_path = root / "state.sqlite3"
            engine = create_sqlite_engine(
                URL.create("sqlite", database=str(database_path))
            )
            try:
                self.assertEqual(
                    apply_migrations(engine, migration_directory),
                    3,
                )
                with engine.begin() as connection:
                    connection.exec_driver_sql(
                        "INSERT INTO job_assignments ("
                        "id, job_id, worker_id, lease_id, lease_epoch, status, "
                        "issued_at, expires_at, completed_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                        (
                            "attempt-upgrade-assignment",
                            "attempt-upgrade-job",
                            "attempt-upgrade-worker",
                            "attempt-upgrade-lease",
                            2,
                            "received",
                            "2026-11-28 00:00:00",
                            "2026-11-28 00:01:00",
                        ),
                    )
                    connection.exec_driver_sql(
                        "INSERT INTO worker_attempts ("
                        "id, assignment_id, job_id, worker_id, lease_id, "
                        "lease_epoch, status, receipt_at, result_json, "
                        "result_sha256, error_code, acknowledged_at, created_at, "
                        "updated_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, "
                        "NULL, ?, ?)",
                        (
                            "attempt-upgrade-id",
                            "attempt-upgrade-assignment",
                            "attempt-upgrade-job",
                            "attempt-upgrade-worker",
                            "attempt-upgrade-lease",
                            2,
                            "received",
                            "2026-11-28 00:00:00",
                            "2026-11-28 00:00:00",
                            "2026-11-28 00:00:00",
                        ),
                    )

                shutil.copyfile(
                    source_directory / "0004_backfill_worker_lease_epoch_watermarks.sql",
                    migration_directory
                    / "0004_backfill_worker_lease_epoch_watermarks.sql",
                )
                self.assertEqual(
                    apply_migrations(engine, migration_directory),
                    1,
                )
                with engine.connect() as connection:
                    row = connection.exec_driver_sql(
                        "SELECT job_id, worker_id, highest_lease_epoch, "
                        "assignment_id, lease_id FROM "
                        "worker_lease_epoch_watermarks"
                    ).one()
                    versions = [
                        int(version[0])
                        for version in connection.exec_driver_sql(
                            "SELECT version FROM schema_migrations ORDER BY version"
                        ).all()
                    ]
                self.assertEqual(
                    row,
                    (
                        "attempt-upgrade-job",
                        "attempt-upgrade-worker",
                        2,
                        "attempt-upgrade-assignment",
                        "attempt-upgrade-lease",
                    ),
                )
                self.assertEqual(versions, [1, 2, 3, 4])
            finally:
                engine.dispose()

    def test_session_scoped_peer_cursor_migration_backfills_per_session_state(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="pocketcloud-peer-cursor-") as raw_directory:
            root = Path(raw_directory)
            migration_directory = root / "migrations"
            migration_directory.mkdir()
            source_directory = (
                REPOSITORY_ROOT / "runtime" / "pocketcloud" / "migrations"
            )
            for version in (1, 2, 3, 4):
                source = next(source_directory.glob(f"{version:04d}_*.sql"))
                shutil.copyfile(source, migration_directory / source.name)

            database_path = root / "state.sqlite3"
            engine = create_sqlite_engine(
                URL.create("sqlite", database=str(database_path))
            )
            try:
                self.assertEqual(apply_migrations(engine, migration_directory), 4)
                with engine.begin() as connection:
                    connection.exec_driver_sql(
                        "INSERT INTO distributed_devices ("
                        "id, name, role, status, created_at, updated_at"
                        ") VALUES ('legacy-phone', 'Legacy Phone', 'authority', "
                        "'active', '2026-11-29 00:00:00', '2026-11-29 00:00:00')"
                    )
                    connection.exec_driver_sql(
                        "INSERT INTO distributed_devices ("
                        "id, name, role, status, created_at, updated_at"
                        ") VALUES ('legacy-worker', 'Legacy Worker', 'worker', "
                        "'active', '2026-11-29 00:00:00', '2026-11-29 00:00:00')"
                    )
                    connection.exec_driver_sql(
                        "INSERT INTO distributed_sessions ("
                        "id, local_device_id, peer_device_id, send_key, receive_key, "
                        "send_sequence, receive_sequence, created_at, expires_at, "
                        "last_seen_at"
                        ") VALUES ('legacy-session', 'legacy-phone', 'legacy-worker', "
                        "x'00', x'00', 1, 2, '2026-11-29 00:00:00', "
                        "'2026-12-29 00:00:00', '2026-11-29 00:00:00')"
                    )
                    connection.exec_driver_sql(
                        "INSERT INTO distributed_sessions ("
                        "id, local_device_id, peer_device_id, send_key, receive_key, "
                        "send_sequence, receive_sequence, created_at, expires_at, "
                        "last_seen_at"
                        ") VALUES ('rotated-session', 'legacy-phone', 'legacy-worker', "
                        "x'00', x'00', 3, 1, '2026-11-29 00:00:00', "
                        "'2026-12-29 00:00:00', '2026-11-29 00:00:00')"
                    )
                    connection.exec_driver_sql(
                        "INSERT INTO peer_cursors ("
                        "local_device_id, peer_device_id, last_sequence, updated_at"
                        ") VALUES ('legacy-phone', 'legacy-worker', 99, "
                        "'2026-11-29 00:00:00')"
                    )
                source = source_directory / "0005_scope_peer_cursors_to_sessions.sql"
                shutil.copyfile(source, migration_directory / source.name)
                self.assertEqual(apply_migrations(engine, migration_directory), 1)
                with engine.connect() as connection:
                    rows = connection.exec_driver_sql(
                        "SELECT session_id, last_sequence FROM peer_cursors "
                        "ORDER BY session_id"
                    ).all()
                    versions = [
                        int(version[0])
                        for version in connection.exec_driver_sql(
                            "SELECT version FROM schema_migrations ORDER BY version"
                        ).all()
                    ]
                self.assertEqual(
                    [tuple(row) for row in rows],
                    [
                        ("legacy-session", 2),
                        ("rotated-session", 1),
                    ],
                )
                self.assertEqual(versions, [1, 2, 3, 4, 5])
                self.assertEqual(apply_migrations(engine, migration_directory), 0)
            finally:
                engine.dispose()

    def test_distribution_metadata_and_package_discovery_are_declared(self) -> None:
        metadata = tomllib.loads((REPOSITORY_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        build_system = metadata["build-system"]
        self.assertEqual(build_system["build-backend"], "setuptools.build_meta")
        self.assertTrue(build_system["requires"])
        self.assertTrue(all("==" in requirement for requirement in build_system["requires"]))

        project = metadata["project"]
        self.assertEqual(project["version"], "0.3.0")
        self.assertEqual(project["scripts"]["pocketcloud"], "pocketcloud.cli:main")
        self.assertEqual(
            project["scripts"]["pocketcloud-worker"],
            "pocketcloud_worker.cli:main",
        )
        self.assertIn("anyio==4.16.0", project["dependencies"])
        self.assertEqual(
            set(project["optional-dependencies"]["pairing"]),
            {
                "cffi==2.1.1",
                "cryptography==50.0.2",
                "pycparser==3.12",
                "qrcode==8.2",
            },
        )

        setuptools = metadata["tool"]["setuptools"]
        self.assertEqual(setuptools["package-dir"]["pocketcloud"], "runtime/pocketcloud")
        self.assertEqual(setuptools["package-dir"]["pairing_host"], "pairing_host")
        self.assertEqual(
            setuptools["package-dir"]["pocketcloud_worker"],
            "worker/pocketcloud_worker",
        )
        self.assertEqual(setuptools["package-data"]["pocketcloud"], ["migrations/*.sql"])

    def test_built_wheel_contains_discovered_packages_and_migrations(self) -> None:
        wheel_name = os.environ.get("POCKETCLOUD_WHEEL")
        if not wheel_name:
            self.skipTest("POCKETCLOUD_WHEEL is not set")
        wheel_path = Path(wheel_name)
        self.assertTrue(wheel_path.is_file())
        with zipfile.ZipFile(wheel_path) as wheel:
            names = set(wheel.namelist())
            entry_points_name = next(
                name for name in names if name.endswith(".dist-info/entry_points.txt")
            )
            entry_points = wheel.read(entry_points_name).decode("utf-8")
        self.assertIn("pocketcloud/cli.py", names)
        self.assertIn("pairing_host/__init__.py", names)
        self.assertIn("pocketcloud/migrations/0001_initial_jobs.sql", names)
        self.assertIn("pocketcloud/migrations/0002_distributed_runtime.sql", names)
        self.assertIn(
            "pocketcloud/migrations/0003_worker_lease_watermarks.sql",
            names,
        )
        self.assertIn(
            "pocketcloud/migrations/0004_backfill_worker_lease_epoch_watermarks.sql",
            names,
        )
        self.assertIn(
            "pocketcloud/migrations/0005_scope_peer_cursors_to_sessions.sql",
            names,
        )
        self.assertIn("pocketcloud = pocketcloud.cli:main", entry_points)
        self.assertIn("pocketcloud-worker = pocketcloud_worker.cli:main", entry_points)
        worker_package = REPOSITORY_ROOT / "worker" / "pocketcloud_worker"
        if worker_package.is_dir():
            for filename in ("__init__.py", "__main__.py", "cli.py", "runtime.py"):
                self.assertIn(f"pocketcloud_worker/{filename}", names)


if __name__ == "__main__":
    unittest.main(verbosity=2)
