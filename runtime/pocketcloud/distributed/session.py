"""Durable authenticated sessions for phone/worker protocol exchanges.

Sessions use directional HMAC-SHA256 keys, monotonic per-direction sequence
numbers, and a durable replay ledger. Exact duplicate envelopes are reported
as duplicates so an at-least-once transport can retry safely. Conflicting
re-use of a sequence is rejected.
"""

from __future__ import annotations

import hmac
import json
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Mapping

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pocketcloud.distributed.models import (
    DistributedSession,
    PeerCursor,
    SessionOutbox,
    SessionReceipt,
    TrustedDevice,
    TrustRecord,
)
from pocketcloud.distributed.protocol import (
    ProtocolError,
    SignedEnvelope,
    canonical_json_text,
    sha256_hex,
    sign_envelope,
    validate_envelope,
    verify_envelope,
)


MAX_FUTURE_CLOCK_SKEW_SECONDS = 5 * 60


class SessionError(ProtocolError):
    """Raised when a session is missing, expired, revoked, or out of order."""


def db_utcnow(value: datetime | None = None) -> datetime:
    """Return naive UTC for SQLite's portable DateTime representation."""
    if value is None:
        return datetime.now(UTC).replace(tzinfo=None)
    if value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


def _epoch(value: datetime) -> int:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return int(value.timestamp())


@dataclass(frozen=True, slots=True)
class SessionKeyPair:
    session_id: str
    local_device_id: str
    peer_device_id: str
    send_key: bytes
    receive_key: bytes


@dataclass(frozen=True, slots=True)
class SessionVerification:
    envelope: SignedEnvelope
    duplicate: bool


def create_session_pair(
    local_device_id: str,
    peer_device_id: str,
    *,
    session_id: str | None = None,
) -> tuple[SessionKeyPair, SessionKeyPair]:
    """Create mirrored directional credentials for two local session stores."""
    resolved_session_id = session_id or str(uuid.uuid4())
    local_to_peer = secrets.token_bytes(32)
    peer_to_local = secrets.token_bytes(32)
    local = SessionKeyPair(
        session_id=resolved_session_id,
        local_device_id=local_device_id,
        peer_device_id=peer_device_id,
        send_key=local_to_peer,
        receive_key=peer_to_local,
    )
    peer = SessionKeyPair(
        session_id=resolved_session_id,
        local_device_id=peer_device_id,
        peer_device_id=local_device_id,
        send_key=peer_to_local,
        receive_key=local_to_peer,
    )
    return local, peer


class SessionManager:
    """Create and use persistent authenticated protocol sessions."""

    def __init__(self, factory: sessionmaker[Session]) -> None:
        self.factory = factory

    def register_device(
        self,
        device_id: str,
        name: str,
        role: str,
        *,
        now: datetime | None = None,
    ) -> None:
        timestamp = db_utcnow(now)
        with self.factory.begin() as session:
            device = session.get(TrustedDevice, device_id)
            if device is None:
                session.add(
                    TrustedDevice(
                        id=device_id,
                        name=name,
                        role=role,
                        status="active",
                        created_at=timestamp,
                        updated_at=timestamp,
                    )
                )
            else:
                device.name = name
                device.role = role
                device.updated_at = timestamp

    def trust_peer(
        self,
        *,
        local_device_id: str,
        peer_device_id: str,
        role: str,
        allowed_handlers: tuple[str, ...],
        now: datetime | None = None,
    ) -> None:
        timestamp = db_utcnow(now)
        allowed = json.dumps(sorted(set(allowed_handlers)), separators=(",", ":"))
        with self.factory.begin() as session:
            record = session.scalar(
                select(TrustRecord).where(
                    TrustRecord.local_device_id == local_device_id,
                    TrustRecord.peer_device_id == peer_device_id,
                )
            )
            if record is None:
                session.add(
                    TrustRecord(
                        local_device_id=local_device_id,
                        peer_device_id=peer_device_id,
                        role=role,
                        allowed_handlers_json=allowed,
                        created_at=timestamp,
                    )
                )
            else:
                record.role = role
                record.allowed_handlers_json = allowed
                record.revoked_at = None

    def create_session(
        self,
        keys: SessionKeyPair,
        *,
        ttl_seconds: int = 30 * 24 * 60 * 60,
        now: datetime | None = None,
    ) -> None:
        if ttl_seconds < 1:
            raise ValueError("session_ttl_must_be_positive")
        timestamp = db_utcnow(now)
        with self.factory.begin() as session:
            existing = session.get(DistributedSession, keys.session_id)
            if existing is not None:
                raise SessionError("session_already_exists")
            session.add(
                DistributedSession(
                    id=keys.session_id,
                    local_device_id=keys.local_device_id,
                    peer_device_id=keys.peer_device_id,
                    send_key=keys.send_key,
                    receive_key=keys.receive_key,
                    send_sequence=0,
                    receive_sequence=0,
                    created_at=timestamp,
                    expires_at=timestamp + timedelta(seconds=ttl_seconds),
                )
            )

    def revoke_session(self, session_id: str, *, now: datetime | None = None) -> None:
        timestamp = db_utcnow(now)
        with self.factory.begin() as session:
            record = session.get(DistributedSession, session_id)
            if record is None:
                raise SessionError("session_not_found")
            record.revoked_at = timestamp

    def revoke_peer(self, peer_device_id: str, *, now: datetime | None = None) -> None:
        """Revoke a peer, its trust grant, and all sessions with that peer."""
        timestamp = db_utcnow(now)
        with self.factory.begin() as session:
            peer = session.get(TrustedDevice, peer_device_id)
            if peer is None:
                raise SessionError("peer_not_found")
            peer.status = "revoked"
            peer.revoked_at = timestamp
            peer.updated_at = timestamp
            trust_rows = list(
                session.scalars(
                    select(TrustRecord).where(
                        TrustRecord.peer_device_id == peer_device_id,
                        TrustRecord.revoked_at.is_(None),
                    )
                )
            )
            for trust in trust_rows:
                trust.revoked_at = timestamp
            sessions = list(
                session.scalars(
                    select(DistributedSession).where(
                        DistributedSession.peer_device_id == peer_device_id,
                        DistributedSession.revoked_at.is_(None),
                    )
                )
            )
            for session_record in sessions:
                session_record.revoked_at = timestamp

    def session_peer_device_id(
        self,
        session_id: str,
        *,
        expected_role: str | None = None,
        now_epoch: int | None = None,
    ) -> str:
        """Return the exact peer bound to an active, trusted session."""
        timestamp = now_epoch if now_epoch is not None else int(datetime.now(UTC).timestamp())
        with self.factory() as session:
            record = session.get(DistributedSession, session_id)
            if record is None:
                raise SessionError("session_not_found")
            if record.revoked_at is not None:
                raise SessionError("session_revoked")
            if _epoch(record.expires_at) <= timestamp:
                raise SessionError("session_expired")
            peer = session.get(TrustedDevice, record.peer_device_id)
            if peer is None or peer.status != "active" or peer.revoked_at is not None:
                raise SessionError("peer_not_trusted")
            trust = session.scalar(
                select(TrustRecord).where(
                    TrustRecord.local_device_id == record.local_device_id,
                    TrustRecord.peer_device_id == record.peer_device_id,
                    TrustRecord.revoked_at.is_(None),
                )
            )
            if trust is None or trust.role != peer.role:
                raise SessionError("peer_not_trusted")
            if expected_role is not None and trust.role != expected_role:
                raise SessionError("peer_role_mismatch")
            return record.peer_device_id

    def assert_session_peer(
        self,
        session_id: str,
        peer_device_id: str,
        *,
        expected_role: str | None = None,
        now_epoch: int | None = None,
    ) -> str:
        """Require an active, trusted session whose peer is exactly one device."""
        timestamp = now_epoch if now_epoch is not None else int(datetime.now(UTC).timestamp())
        with self.factory() as session:
            record = session.get(DistributedSession, session_id)
            if record is None:
                raise SessionError("session_not_found")
            if record.revoked_at is not None:
                raise SessionError("session_revoked")
            if _epoch(record.expires_at) <= timestamp:
                raise SessionError("session_expired")
            if record.peer_device_id != peer_device_id:
                raise SessionError("session_peer_mismatch")
            peer = session.get(TrustedDevice, record.peer_device_id)
            if peer is None or peer.status != "active" or peer.revoked_at is not None:
                raise SessionError("peer_not_trusted")
            trust = session.scalar(
                select(TrustRecord).where(
                    TrustRecord.local_device_id == record.local_device_id,
                    TrustRecord.peer_device_id == record.peer_device_id,
                    TrustRecord.revoked_at.is_(None),
                )
            )
            if trust is None or trust.role != peer.role:
                raise SessionError("peer_not_trusted")
            if expected_role is not None and trust.role != expected_role:
                raise SessionError("peer_role_mismatch")
            return record.peer_device_id

    def sign(
        self,
        *,
        session_id: str,
        kind: str,
        body: Mapping[str, Any],
        sent_at: int | None = None,
    ) -> dict[str, Any]:
        with self.factory.begin() as session:
            record = session.get(DistributedSession, session_id)
            if record is None:
                raise SessionError("session_not_found")
            # Sample the time after BEGIN IMMEDIATE has acquired the writer
            # reservation. A blocked signer must not consume a session that
            # expired while it waited for the database.
            timestamp = sent_at if sent_at is not None else int(datetime.now(UTC).timestamp())
            if record.revoked_at is not None:
                raise SessionError("session_revoked")
            if _epoch(record.expires_at) <= timestamp:
                raise SessionError("session_expired")
            peer = session.get(TrustedDevice, record.peer_device_id)
            if peer is None or peer.status != "active" or peer.revoked_at is not None:
                raise SessionError("peer_not_trusted")
            trust = session.scalar(
                select(TrustRecord).where(
                    TrustRecord.local_device_id == record.local_device_id,
                    TrustRecord.peer_device_id == record.peer_device_id,
                    TrustRecord.revoked_at.is_(None),
                )
            )
            if trust is None or trust.role != peer.role:
                raise SessionError("peer_not_trusted")
            record.send_sequence += 1
            sequence = record.send_sequence
            key = bytes(record.send_key)
            # Sign inside the transaction so a serialization failure rolls
            # back the sequence allocation instead of stranding the session
            # with an unusable gap.
            return sign_envelope(
                kind=kind,
                sender_device_id=record.local_device_id,
                session_id=session_id,
                sequence=sequence,
                sent_at=timestamp,
                body=body,
                key=key,
            )

    def sign_persisted(
        self,
        *,
        session_id: str,
        kind: str,
        body: Mapping[str, Any],
        event_id: str,
        recipient_device_id: str,
        sent_at: int | None = None,
    ) -> dict[str, Any]:
        """Allocate and durably persist one exact outbound session envelope."""
        with self.factory.begin() as session:
            return self.sign_persisted_in_session(
                session,
                session_id=session_id,
                kind=kind,
                body=body,
                event_id=event_id,
                recipient_device_id=recipient_device_id,
                sent_at=sent_at,
            )

    def sign_persisted_in_session(
        self,
        session: Session,
        *,
        session_id: str,
        kind: str,
        body: Mapping[str, Any],
        event_id: str,
        recipient_device_id: str,
        sent_at: int | None = None,
    ) -> dict[str, Any]:
        """Persist an exact envelope in a caller-owned atomic transaction."""
        record = session.get(DistributedSession, session_id)
        if record is None:
            raise SessionError("session_not_found")
        # The caller-owned transaction already holds the writer reservation.
        timestamp = sent_at if sent_at is not None else int(datetime.now(UTC).timestamp())
        if record.revoked_at is not None:
            raise SessionError("session_revoked")
        if _epoch(record.expires_at) <= timestamp:
            raise SessionError("session_expired")
        peer = session.get(TrustedDevice, record.peer_device_id)
        if peer is None or peer.status != "active" or peer.revoked_at is not None:
            raise SessionError("peer_not_trusted")
        trust = session.scalar(
            select(TrustRecord).where(
                TrustRecord.local_device_id == record.local_device_id,
                TrustRecord.peer_device_id == record.peer_device_id,
                TrustRecord.revoked_at.is_(None),
            )
        )
        if trust is None or trust.role != peer.role:
            raise SessionError("peer_not_trusted")
        if recipient_device_id != record.peer_device_id:
            raise SessionError("session_peer_mismatch")
        existing = session.scalar(
            select(SessionOutbox).where(
                SessionOutbox.session_id == session_id,
                SessionOutbox.event_id == event_id,
            )
        )
        if existing is not None:
            try:
                envelope = json.loads(existing.envelope_json)
            except (TypeError, json.JSONDecodeError) as exc:
                raise SessionError("session_outbox_invalid") from exc
            if not isinstance(envelope, dict):
                raise SessionError("session_outbox_invalid")
            if (
                existing.recipient_device_id != recipient_device_id
                or envelope.get("kind") != kind
                or envelope.get("body") != dict(body)
            ):
                raise SessionError("session_outbox_conflict")
            return envelope
        record.send_sequence += 1
        sequence = record.send_sequence
        key = bytes(record.send_key)
        envelope = sign_envelope(
            kind=kind,
            sender_device_id=record.local_device_id,
            session_id=session_id,
            sequence=sequence,
            sent_at=timestamp,
            body=body,
            key=key,
        )
        session.add(
            SessionOutbox(
                session_id=session_id,
                event_id=event_id,
                recipient_device_id=recipient_device_id,
                envelope_json=canonical_json_text(envelope),
                created_at=db_utcnow(),
                delivered_at=None,
                delivery_attempts=0,
            )
        )
        return envelope

    def verify_in_session(
        self,
        session: Session,
        envelope: Mapping[str, Any],
        *,
        expected_peer_role: str | None = None,
        now_epoch: int | None = None,
    ) -> SessionVerification:
        """Authenticate and record one envelope in a caller-owned transaction.

        The caller must hold an explicit write transaction. If event or
        assignment application later fails, the transaction rolls back the
        receipt ledger and receive sequence together, so a later envelope
        cannot overtake the unapplied stream head.
        """
        validated = validate_envelope(envelope)
        record = session.get(DistributedSession, str(validated["session_id"]))
        if record is None:
            raise SessionError("session_not_found")
        # Sample receipt time after BEGIN IMMEDIATE has acquired the writer
        # reservation.
        timestamp = (
            now_epoch
            if now_epoch is not None
            else int(datetime.now(UTC).timestamp())
        )
        if record.revoked_at is not None:
            raise SessionError("session_revoked")
        if _epoch(record.expires_at) <= timestamp:
            raise SessionError("session_expired")
        if validated["sender_device_id"] != record.peer_device_id:
            raise SessionError("unexpected_sender")
        if int(validated["sent_at"]) > timestamp + MAX_FUTURE_CLOCK_SKEW_SECONDS:
            raise SessionError("envelope_timestamp_in_future")
        peer = session.get(TrustedDevice, record.peer_device_id)
        if peer is None or peer.status != "active" or peer.revoked_at is not None:
            raise SessionError("peer_not_trusted")
        trust = session.scalar(
            select(TrustRecord).where(
                TrustRecord.local_device_id == record.local_device_id,
                TrustRecord.peer_device_id == record.peer_device_id,
                TrustRecord.revoked_at.is_(None),
            )
        )
        if trust is None:
            raise SessionError("peer_not_trusted")
        if trust.role != peer.role:
            raise SessionError("peer_role_mismatch")
        if expected_peer_role is not None and trust.role != expected_peer_role:
            raise SessionError("peer_role_mismatch")

        key = bytes(record.receive_key)
        authenticated = verify_envelope(validated, key=key)
        envelope_hash = sha256_hex(
            canonical_json_text(dict(authenticated)).encode("utf-8")
        )
        receipt = session.scalar(
            select(SessionReceipt).where(
                SessionReceipt.session_id == record.id,
                SessionReceipt.sequence == int(validated["sequence"]),
            )
        )
        if receipt is not None:
            if (
                not hmac.compare_digest(
                    receipt.body_sha256,
                    str(validated["body_sha256"]),
                )
                or not hmac.compare_digest(
                    receipt.envelope_sha256,
                    envelope_hash,
                )
            ):
                raise SessionError("sequence_reused_with_different_envelope")
            return SessionVerification(
                envelope=SignedEnvelope(authenticated), duplicate=True
            )

        sequence = int(validated["sequence"])
        if sequence != record.receive_sequence + 1:
            raise SessionError("session_sequence_gap")
        record.receive_sequence = sequence
        record.last_seen_at = db_utcnow()
        session.add(
            SessionReceipt(
                session_id=record.id,
                sequence=sequence,
                body_sha256=str(authenticated["body_sha256"]),
                envelope_sha256=envelope_hash,
                received_at=record.last_seen_at,
            )
        )
        cursor = session.scalar(
            select(PeerCursor).where(
                PeerCursor.local_device_id == record.local_device_id,
                PeerCursor.peer_device_id == record.peer_device_id,
            )
        )
        if cursor is None:
            session.add(
                PeerCursor(
                    local_device_id=record.local_device_id,
                    peer_device_id=record.peer_device_id,
                    last_sequence=sequence,
                    updated_at=record.last_seen_at,
                )
            )
        else:
            cursor.last_sequence = sequence
            cursor.updated_at = record.last_seen_at
        return SessionVerification(
            envelope=SignedEnvelope(authenticated), duplicate=False
        )

    def verify(
        self,
        envelope: Mapping[str, Any],
        *,
        expected_peer_role: str | None = None,
        now_epoch: int | None = None,
    ) -> SessionVerification:
        validated = validate_envelope(envelope)
        with self.factory.begin() as session:
            return self.verify_in_session(
                session,
                validated,
                expected_peer_role=expected_peer_role,
                now_epoch=now_epoch,
            )
