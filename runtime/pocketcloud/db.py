from __future__ import annotations

from collections.abc import Iterator
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import URL, make_url
from sqlalchemy.orm import Session, sessionmaker

from pocketcloud.config import secure_private_file

_SQLITE_HEADER = b"SQLite format 3\x00"

# SQLAlchemy's SQLite driver starts deferred transactions by default. A
# deferred transaction that reads before it writes cannot safely be upgraded
# when another connection is also writing: SQLite reports ``database is
# locked`` instead of waiting for busy_timeout. Keep an explicit write-intent
# flag around ORM transaction startup so write transactions can acquire the
# writer reservation first while read-only transactions remain concurrent.
_WRITE_INTENT: ContextVar[bool] = ContextVar("pocketcloud_write_intent", default=False)


class _PocketCloudSession(Session):
    """Session that distinguishes explicit writes from read-only access."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._pocketcloud_write_intent = False

    def begin(self, nested: bool = False) -> Any:
        if not nested:
            self._pocketcloud_write_intent = True
        try:
            return super().begin(nested=nested)
        except Exception:
            self._pocketcloud_write_intent = False
            raise

    def commit(self) -> None:
        try:
            super().commit()
        finally:
            self._pocketcloud_write_intent = False

    def rollback(self) -> None:
        try:
            super().rollback()
        finally:
            self._pocketcloud_write_intent = False

    def close(self) -> None:
        try:
            super().close()
        finally:
            self._pocketcloud_write_intent = False

    def _connection_for_bind(
        self,
        bind: Any,
        execution_options: Any = None,
        **kwargs: Any,
    ) -> Any:
        token = _WRITE_INTENT.set(self._pocketcloud_write_intent)
        try:
            return super()._connection_for_bind(
                bind,
                execution_options=execution_options,
                **kwargs,
            )
        finally:
            _WRITE_INTENT.reset(token)


def create_sqlite_engine(database_url: str | URL, max_database_bytes: int | None = None) -> Engine:
    url = make_url(database_url) if isinstance(database_url, str) else database_url
    if url.get_backend_name() != "sqlite":
        raise ValueError("PocketCloud Stage 1 supports only a local SQLite database")

    engine = create_engine(
        url,
        connect_args={"check_same_thread": False, "timeout": 10},
        pool_pre_ping=True,
    )

    @event.listens_for(engine, "connect")
    def _set_connection_pragmas(dbapi_connection: object, _connection_record: object) -> None:
        # The stdlib SQLite driver otherwise omits BEGIN for DDL, which makes a
        # failed migration leave partially-created schema behind.
        dbapi_connection.isolation_level = None  # type: ignore[attr-defined]
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=10000")
        cursor.execute("PRAGMA synchronous=FULL")
        if max_database_bytes is not None:
            page_size = cursor.execute("PRAGMA page_size").fetchone()[0]
            maximum_pages = max(1, max_database_bytes // page_size)
            cursor.execute(f"PRAGMA max_page_count={maximum_pages}")
        cursor.close()

    @event.listens_for(engine, "begin")
    def _begin_transaction(connection: object) -> None:
        # Explicit write transactions acquire SQLite's writer reservation before
        # their first read. This avoids the read-then-write upgrade deadlock
        # while keeping read-only sessions concurrent.
        mode = "BEGIN IMMEDIATE" if _WRITE_INTENT.get() else "BEGIN"
        connection.exec_driver_sql(mode)  # type: ignore[attr-defined]

    return engine


def initialize_sqlite_file(engine: Engine, database_path: Path) -> None:
    database_path.parent.mkdir(parents=True, exist_ok=True)
    secure_private_file(database_path)
    if database_path.stat().st_size > 0:
        with database_path.open("rb") as database_file:
            header = database_file.read(len(_SQLITE_HEADER))
        if header != _SQLITE_HEADER:
            raise RuntimeError("SQLite database header is invalid; file preserved for recovery")
    # Journal mode cannot be changed from inside a transaction. Use the raw
    # DBAPI connection so this setup remains outside SQLAlchemy's transaction.
    with engine.raw_connection() as raw_connection:
        cursor = raw_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=FULL")
        finally:
            cursor.close()


def verify_sqlite_integrity(engine: Engine) -> None:
    with engine.connect() as connection:
        rows = connection.exec_driver_sql("PRAGMA quick_check").all()
    if len(rows) != 1 or str(rows[0][0]).lower() != "ok":
        raise RuntimeError("SQLite integrity check failed; database files preserved for recovery")


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(
        bind=engine,
        class_=_PocketCloudSession,
        autoflush=False,
        expire_on_commit=False,
    )


def session_scope(factory: sessionmaker[Session]) -> Iterator[Session]:
    session = factory()
    try:
        yield session
    finally:
        session.close()
