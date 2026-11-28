"""Portable worker runtime state and approved-handler execution.

This module intentionally avoids the POSIX-only phone CLI, fcntl locks, and
Termux path policy. Each Windows (or other portable) worker owns its own
SQLite database and executes only handlers from its local registry.
"""

from __future__ import annotations

import hashlib
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO, Mapping

from sqlalchemy import select
from sqlalchemy.engine import URL, Engine
from sqlalchemy.orm import Session, sessionmaker

from pocketcloud.db import create_sqlite_engine, make_session_factory
from pocketcloud.distributed.events import append_event, event_body
from pocketcloud.distributed.models import WorkerAttempt, WorkerRuntimeIdentity
from pocketcloud.distributed.session import db_utcnow
from pocketcloud.distributed.worker_store import WorkerStore
from pocketcloud.migration_assets import MIGRATIONS_DIR
from pocketcloud.migrations import apply_migrations

from .capabilities import (
    CapabilitySnapshot,
    collect_capability_snapshot,
    snapshot_checksum,
)
from .handlers import execute_handler

_SQLITE_HEADER = b"SQLite format 3\x00"


class WorkerRuntimeError(RuntimeError):
    pass


class _RuntimeLock:
    """A crash-releasable, cross-platform exclusive process lock."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._file: BinaryIO | None = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_file = self.path.open("a+b")
        try:
            if os.name != "nt":
                os.chmod(self.path, 0o600)
            lock_file.seek(0, os.SEEK_END)
            if lock_file.tell() == 0:
                lock_file.write(b"\0")
                lock_file.flush()
            lock_file.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, BlockingIOError) as exc:
            lock_file.close()
            raise WorkerRuntimeError("worker_runtime_already_active") from exc
        self._file = lock_file

    def release(self) -> None:
        lock_file = self._file
        self._file = None
        if lock_file is None:
            return
        try:
            lock_file.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            lock_file.close()


class WorkerRuntime:
    """Own a worker's local database, capability snapshot, and handler registry."""

    def __init__(
        self,
        state_dir: str | os.PathLike[str],
        *,
        worker_id: str | None = None,
        worker_name: str | None = None,
    ) -> None:
        self.state_dir = Path(state_dir).expanduser().resolve()
        self._requested_worker_id = worker_id
        self._requested_worker_name = worker_name
        self.worker_id = worker_id or ""
        self.worker_name = worker_name or "PocketCloud Worker"
        self.database_path = self.state_dir / "pocketcloud-worker.sqlite3"
        self.lock_path = self.state_dir / "pocketcloud-worker.lock"
        self.engine: Engine | None = None
        self.factory: sessionmaker[Session] | None = None
        self.store: WorkerStore | None = None
        self._runtime_lock: _RuntimeLock | None = None

    def initialize(
        self,
        *,
        reconcile_interrupted: bool = True,
        exclusive: bool = True,
    ) -> None:
        """Create the private worker directory and apply local migrations.

        The default path holds an OS-backed exclusive lock for the lifetime of
        the runtime. A second process therefore cannot quarantine work that is
        still executing in the first process. Read-only status and capability
        publication can explicitly avoid both reconciliation and the lock.
        """
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.name != "nt":
            os.chmod(self.state_dir, 0o700)
        if exclusive:
            runtime_lock = _RuntimeLock(self.lock_path)
            runtime_lock.acquire()
            self._runtime_lock = runtime_lock
        if self.database_path.exists() and self.database_path.stat().st_size > 0:
            with self.database_path.open("rb") as database_file:
                header = database_file.read(len(_SQLITE_HEADER))
            if header != _SQLITE_HEADER:
                self._release_runtime_lock()
                raise WorkerRuntimeError(
                    "worker database header is invalid; file preserved for recovery"
                )
        url = URL.create("sqlite", database=str(self.database_path))
        engine = create_sqlite_engine(url)
        try:
            with engine.raw_connection() as raw_connection:
                cursor = raw_connection.cursor()
                try:
                    cursor.execute("PRAGMA journal_mode=WAL")
                    cursor.execute("PRAGMA synchronous=FULL")
                finally:
                    cursor.close()
            apply_migrations(engine, MIGRATIONS_DIR)
            if os.name != "nt" and self.database_path.exists():
                os.chmod(self.database_path, 0o600)
            self.engine = engine
            self.factory = make_session_factory(engine)
            self._resolve_identity()
            self.store = WorkerStore(self.factory, worker_device_id=self.worker_id)
            if reconcile_interrupted:
                self.store.reconcile_interrupted_attempts()
        except Exception:
            engine.dispose()
            self.engine = None
            self.factory = None
            self.store = None
            self._release_runtime_lock()
            raise

    def _resolve_identity(self) -> None:
        if self.factory is None:
            raise WorkerRuntimeError("worker runtime is not initialized")
        timestamp = db_utcnow()
        with self.factory.begin() as session:
            identity = session.get(WorkerRuntimeIdentity, 1)
            if identity is None:
                worker_id = self._requested_worker_id or str(uuid.uuid4())
                worker_name = self._requested_worker_name or "PocketCloud Worker"
                session.add(
                    WorkerRuntimeIdentity(
                        id=1,
                        worker_id=worker_id,
                        worker_name=worker_name,
                        created_at=timestamp,
                        updated_at=timestamp,
                    )
                )
            else:
                worker_id = identity.worker_id
                worker_name = identity.worker_name
                if (
                    self._requested_worker_id is not None
                    and self._requested_worker_id != worker_id
                ):
                    raise WorkerRuntimeError("worker_identity_conflict")
                if self._requested_worker_name is not None:
                    worker_name = self._requested_worker_name
                    identity.worker_name = worker_name
                    identity.updated_at = timestamp
            self.worker_id = worker_id
            self.worker_name = worker_name

    def _release_runtime_lock(self) -> None:
        runtime_lock = self._runtime_lock
        self._runtime_lock = None
        if runtime_lock is not None:
            runtime_lock.release()

    def close(self) -> None:
        if self.engine is not None:
            self.engine.dispose()
            self.engine = None
            self.factory = None
            self.store = None
        self._release_runtime_lock()

    def capability_snapshot(
        self, *, ttl_seconds: int = 60
    ) -> CapabilitySnapshot:
        return collect_capability_snapshot(
            ttl_seconds=ttl_seconds,
            disk_path=self.state_dir if self.state_dir.exists() else None,
        )

    def publish_capability(
        self,
        *,
        ttl_seconds: int = 60,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Persist a capability registration in the transactional worker outbox."""
        if self.factory is None:
            raise WorkerRuntimeError("worker runtime is not initialized")
        snapshot = dict(self.capability_snapshot(ttl_seconds=ttl_seconds))
        snapshot["worker_id"] = self.worker_id
        timestamp = db_utcnow(now)
        with self.factory.begin() as session:
            event = append_event(
                session,
                origin_device_id=self.worker_id,
                event_type="capability.registered",
                aggregate_id=self.worker_id,
                aggregate_version=1,
                payload={
                    "worker_id": self.worker_id,
                    "snapshot": snapshot,
                    "snapshot_sha256": snapshot_checksum(snapshot),
                },
                now=timestamp,
            )
        return event_body(event)

    def execute(
        self,
        handler_id: str,
        payload: Mapping[str, Any],
        lease_id: str,
        lease_epoch: str,
    ) -> dict[str, Any]:
        """Execute one locally registered handler; there is no shell fallback."""
        del lease_id, lease_epoch
        try:
            return execute_handler(handler_id, dict(payload))
        except LookupError as exc:
            raise WorkerRuntimeError("handler_not_registered") from exc

    def status(self) -> dict[str, Any]:
        if self.factory is None:
            raise WorkerRuntimeError("worker runtime is not initialized")
        with self.factory() as session:
            attempts = list(session.query(WorkerAttempt).all())
        counts: dict[str, int] = {}
        for attempt in attempts:
            counts[attempt.status] = counts.get(attempt.status, 0) + 1
        return {
            "worker_id": self.worker_id,
            "worker_name": self.worker_name,
            "database_path": str(self.database_path),
            "attempts": counts,
        }

    def database_digest(self) -> str:
        """Return a local database digest for diagnostics, never a trust claim."""
        if not self.database_path.exists():
            return hashlib.sha256(b"").hexdigest()
        digest = hashlib.sha256()
        with self.database_path.open("rb") as database_file:
            for chunk in iter(lambda: database_file.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
