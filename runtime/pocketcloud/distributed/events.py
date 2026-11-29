"""Transactional domain-event outbox used by phone and worker stores."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any, Mapping

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, sessionmaker

from pocketcloud.distributed.models import (
    DomainEvent,
    EventCursor,
    EventOutbox,
    SessionOutbox,
)
from pocketcloud.distributed.protocol import (
    canonical_json_text,
    envelope_kind_for_event_body,
    sha256_hex,
)
from pocketcloud.distributed.session import db_utcnow


def _payload_json(payload: Mapping[str, Any]) -> str:
    return canonical_json_text(dict(payload))


def _epoch(value: datetime) -> int:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return int(value.timestamp())


EVENT_BODY_FIELDS = frozenset(
    {
        "event_id",
        "origin_device_id",
        "origin_sequence",
        "event_type",
        "aggregate_id",
        "aggregate_version",
        "payload",
        "created_at",
        "checksum_sha256",
    }
)


def event_body(event: Mapping[str, Any]) -> dict[str, Any]:
    """Serialize a durable event into its versioned wire body."""
    created_at = event["created_at"]
    if isinstance(created_at, datetime):
        created_at_value = _epoch(created_at)
    elif isinstance(created_at, int) and not isinstance(created_at, bool):
        created_at_value = created_at
    else:
        raise ValueError("invalid_event_created_at")
    return {
        "event_id": str(event["event_id"]),
        "origin_device_id": str(event["origin_device_id"]),
        "origin_sequence": int(event["origin_sequence"]),
        "event_type": str(event["event_type"]),
        "aggregate_id": str(event["aggregate_id"]),
        "aggregate_version": int(event["aggregate_version"]),
        "payload": dict(event["payload"]),
        "created_at": created_at_value,
        "checksum_sha256": str(event["checksum_sha256"]),
    }


def event_checksum(event: Mapping[str, Any]) -> str:
    """Return the canonical digest for one complete event identity."""
    created_at = event["created_at"]
    if isinstance(created_at, datetime):
        created_at = _epoch(created_at)
    if isinstance(created_at, bool) or not isinstance(created_at, int):
        raise ValueError("invalid_event_created_at")
    return sha256_hex(
        canonical_json_text(
            {
                "event_id": str(event["event_id"]),
                "origin_device_id": str(event["origin_device_id"]),
                "origin_sequence": int(event["origin_sequence"]),
                "event_type": str(event["event_type"]),
                "aggregate_id": str(event["aggregate_id"]),
                "aggregate_version": int(event["aggregate_version"]),
                "payload": dict(event["payload"]),
                "created_at": created_at,
            }
        ).encode("utf-8")
    )


def validate_event_body(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != EVENT_BODY_FIELDS:
        raise ValueError("invalid_event_body")
    if not isinstance(value["event_id"], str) or not value["event_id"]:
        raise ValueError("invalid_event_id")
    if not isinstance(value["origin_device_id"], str) or not value["origin_device_id"]:
        raise ValueError("invalid_event_origin")
    if (
        isinstance(value["origin_sequence"], bool)
        or not isinstance(value["origin_sequence"], int)
        or value["origin_sequence"] < 1
    ):
        raise ValueError("invalid_event_sequence")
    if not isinstance(value["event_type"], str) or not 1 <= len(value["event_type"]) <= 80:
        raise ValueError("invalid_event_type")
    if not isinstance(value["aggregate_id"], str) or not value["aggregate_id"]:
        raise ValueError("invalid_event_aggregate")
    if (
        isinstance(value["aggregate_version"], bool)
        or not isinstance(value["aggregate_version"], int)
        or value["aggregate_version"] < 1
    ):
        raise ValueError("invalid_event_aggregate_version")
    if not isinstance(value["payload"], dict):
        raise ValueError("invalid_event_payload")
    if (
        isinstance(value["created_at"], bool)
        or not isinstance(value["created_at"], int)
        or value["created_at"] < 0
    ):
        raise ValueError("invalid_event_created_at")
    checksum = value["checksum_sha256"]
    if (
        not isinstance(checksum, str)
        or len(checksum) != 64
        or any(character not in "0123456789abcdef" for character in checksum)
    ):
        raise ValueError("invalid_event_checksum")
    if event_checksum(value) != checksum:
        raise ValueError("event_checksum_mismatch")
    return dict(value)


def event_matches_stored(
    stored: DomainEvent,
    event: Mapping[str, Any],
) -> bool:
    """Return true only when a replay carries the exact stored event identity."""
    validated = validate_event_body(event)
    stored_created_at = stored.created_at
    if isinstance(stored_created_at, datetime):
        stored_created_at = _epoch(stored_created_at)
    return (
        stored.event_id == validated["event_id"]
        and stored.origin_device_id == validated["origin_device_id"]
        and stored.origin_sequence == validated["origin_sequence"]
        and stored.event_type == validated["event_type"]
        and stored.aggregate_id == validated["aggregate_id"]
        and stored.aggregate_version == validated["aggregate_version"]
        and stored.payload_json == canonical_json_text(validated["payload"])
        and stored_created_at == validated["created_at"]
        and stored.checksum_sha256 == validated["checksum_sha256"]
    )


def validate_remote_origin_sequence(
    session: Session,
    event: Mapping[str, Any],
) -> None:
    """Require a remote origin sequence to increase beyond every stored event."""
    last_sequence = session.scalar(
        select(func.max(DomainEvent.origin_sequence)).where(
            DomainEvent.origin_device_id == event["origin_device_id"]
        )
    )
    if last_sequence is not None and int(event["origin_sequence"]) <= int(last_sequence):
        raise ValueError("origin_sequence_not_monotonic")


def append_event(
    session: Session,
    *,
    origin_device_id: str,
    event_type: str,
    aggregate_id: str,
    aggregate_version: int,
    payload: Mapping[str, Any],
    now: datetime | None = None,
) -> dict[str, Any]:
    """Append one event and its outbox row in an open caller transaction."""
    if aggregate_version < 1:
        raise ValueError("aggregate_version_must_be_positive")
    timestamp = db_utcnow(now)
    # Atomically allocate this device's next origin sequence. The UPSERT is
    # serialized by SQLite and rolls back with the surrounding state change.
    session.flush()
    origin_sequence = int(
        session.execute(
            sqlite_insert(EventCursor)
            .values(origin_device_id=origin_device_id, last_sequence=1)
            .on_conflict_do_update(
                index_elements=[EventCursor.origin_device_id],
                set_={"last_sequence": EventCursor.last_sequence + 1},
            )
            .returning(EventCursor.last_sequence)
        ).scalar_one()
    )
    payload_text = _payload_json(payload)
    event_id = str(uuid.uuid4())
    event_identity = {
        "event_id": event_id,
        "origin_device_id": origin_device_id,
        "origin_sequence": origin_sequence,
        "event_type": event_type,
        "aggregate_id": aggregate_id,
        "aggregate_version": aggregate_version,
        "payload": dict(payload),
        "created_at": _epoch(timestamp),
    }
    checksum = event_checksum(event_identity)
    session.add(
        DomainEvent(
            event_id=event_id,
            origin_device_id=origin_device_id,
            origin_sequence=origin_sequence,
            event_type=event_type,
            aggregate_id=aggregate_id,
            aggregate_version=aggregate_version,
            payload_json=payload_text,
            checksum_sha256=checksum,
            created_at=timestamp,
        )
    )
    session.add(
        EventOutbox(
            event_id=event_id,
            available_at=timestamp,
            published_at=None,
            publish_attempts=0,
        )
    )
    return {
        "event_id": event_id,
        "origin_device_id": origin_device_id,
        "origin_sequence": origin_sequence,
        "event_type": event_type,
        "aggregate_id": aggregate_id,
        "aggregate_version": aggregate_version,
        "payload": dict(payload),
        "payload_json": payload_text,
        "checksum_sha256": checksum,
        "created_at": timestamp,
    }


def pending_events(
    factory: sessionmaker[Session],
    *,
    limit: int = 100,
    event_types: tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    if limit < 1 or limit > 1000:
        raise ValueError("limit_must_be_between_1_and_1000")
    with factory() as session:
        conditions = [EventOutbox.published_at.is_(None)]
        if event_types is not None:
            if not event_types:
                return []
            conditions.append(DomainEvent.event_type.in_(event_types))
        rows = session.execute(
            select(DomainEvent, EventOutbox)
            .join(EventOutbox, EventOutbox.event_id == DomainEvent.event_id)
            .where(*conditions)
            .order_by(DomainEvent.origin_device_id, DomainEvent.origin_sequence)
            .limit(limit)
        ).all()
        return [
            {
                "event_id": event.event_id,
                "origin_device_id": event.origin_device_id,
                "origin_sequence": event.origin_sequence,
                "event_type": event.event_type,
                "aggregate_id": event.aggregate_id,
                "aggregate_version": event.aggregate_version,
                "payload": json.loads(event.payload_json),
                "checksum_sha256": event.checksum_sha256,
                "created_at": event.created_at,
            }
            for event, _outbox in rows
        ]


def pending_session_envelopes(
    factory: sessionmaker[Session],
    session_id: str,
    *,
    kind: str | None,
    event_types: tuple[str, ...] | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Return the next contiguous exact envelopes for one session stream.

    Session sequence numbers are strict, so a caller must not skip an earlier
    pending envelope. The returned envelopes are byte-for-byte the persisted
    signed values and can therefore be retransmitted safely.
    """
    if limit < 1 or limit > 1000:
        raise ValueError("limit_must_be_between_1_and_1000")
    with factory.begin() as session:
        rows = list(
            session.scalars(
                select(SessionOutbox)
                .where(
                    SessionOutbox.session_id == session_id,
                    SessionOutbox.delivered_at.is_(None),
                )
                .order_by(SessionOutbox.id)
                .limit(1000)
            )
        )
        envelopes: list[dict[str, Any]] = []
        for row in rows:
            try:
                envelope = json.loads(row.envelope_json)
            except (TypeError, json.JSONDecodeError) as exc:
                raise ValueError("invalid_session_outbox_envelope") from exc
            if not isinstance(envelope, dict):
                raise ValueError("invalid_session_outbox_envelope")
            envelope_kind = envelope.get("kind")
            body = envelope.get("body")
            if not isinstance(body, dict):
                raise ValueError("invalid_session_outbox_envelope")
            validated_event = validate_event_body(body)
            if envelope_kind != envelope_kind_for_event_body(validated_event):
                raise ValueError("invalid_session_outbox_envelope")
            if kind is not None and envelope_kind != kind:
                break
            if (
                event_types is not None
                and validated_event["event_type"] not in event_types
            ):
                break
            row.delivery_attempts += 1
            envelopes.append(envelope)
            if len(envelopes) >= limit:
                break
        return envelopes


def has_pending_session_envelopes(
    factory: sessionmaker[Session],
    session_id: str,
) -> bool:
    """Return true when the next session sequence must be delivered first."""
    with factory() as session:
        return bool(
            session.scalar(
                select(SessionOutbox.id)
                .where(
                    SessionOutbox.session_id == session_id,
                    SessionOutbox.delivered_at.is_(None),
                )
                .limit(1)
            )
        )


def mark_session_delivered(
    factory: sessionmaker[Session],
    session_id: str,
    event_id: str,
    *,
    now: datetime | None = None,
) -> int:
    """Durably confirm one session delivery and close its global outbox row."""
    timestamp = db_utcnow(now)
    with factory.begin() as session:
        row = session.scalar(
            select(SessionOutbox).where(
                SessionOutbox.session_id == session_id,
                SessionOutbox.event_id == event_id,
            )
        )
        if row is None:
            raise ValueError("session_outbox_not_found")
        if row.delivered_at is not None:
            return 0
        row.delivered_at = timestamp
        session.flush()
        remaining = session.scalar(
            select(func.count(SessionOutbox.id)).where(
                SessionOutbox.event_id == event_id,
                SessionOutbox.delivered_at.is_(None),
            )
        )
        if int(remaining or 0) == 0:
            outbox = session.get(EventOutbox, event_id)
            if outbox is not None and outbox.published_at is None:
                outbox.published_at = timestamp
                outbox.publish_attempts += 1
        return 1


def mark_published(
    factory: sessionmaker[Session], event_ids: list[str], *, now: datetime | None = None
) -> int:
    if not event_ids:
        return 0
    timestamp = db_utcnow(now)
    with factory.begin() as session:
        rows = list(
            session.scalars(
                select(EventOutbox).where(
                    EventOutbox.event_id.in_(event_ids),
                    EventOutbox.published_at.is_(None),
                )
            )
        )
        for row in rows:
            row.published_at = timestamp
            row.publish_attempts += 1
        return len(rows)
