"""Versioned, authenticated envelopes for the PocketCloud distributed protocol.

The protocol provides canonical serialization and request authentication. A
production LAN transport must additionally protect confidentiality with TLS or
an equivalent local-only channel. No payload in this module grants execution
authority by itself: assignments remain restricted to registered handlers.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from typing import Any, Mapping

PROTOCOL_VERSION = 1
MAX_ENVELOPE_BODY_BYTES = 1024 * 1024
MAX_SIGNATURE_HEX_LENGTH = 64
ENVELOPE_KIND_EVENT = "event"
ENVELOPE_KIND_ASSIGNMENT = "assignment"
_DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ENVELOPE_FIELDS = frozenset(
    {
        "v",
        "kind",
        "sender_device_id",
        "session_id",
        "sequence",
        "sent_at",
        "body",
        "body_sha256",
        "signature",
    }
)


class ProtocolError(ValueError):
    """Raised when an envelope violates the versioned wire contract."""


def canonical_json_text(value: Any) -> str:
    """Serialize JSON deterministically and reject non-finite numbers."""
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def canonical_json_bytes(value: Any) -> bytes:
    return canonical_json_text(value).encode("utf-8")


def sha256_hex(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def body_digest(body: Mapping[str, Any]) -> str:
    return sha256_hex(canonical_json_bytes(dict(body)))


def envelope_kind_for_event_body(body: Mapping[str, Any]) -> str:
    """Derive the transport envelope kind from the signed event type."""
    if not isinstance(body, Mapping):
        raise ProtocolError("invalid_event_body")
    event_type = body.get("event_type")
    if not isinstance(event_type, str) or not 1 <= len(event_type) <= 80:
        raise ProtocolError("invalid_event_type")
    if event_type == "assignment.issued":
        return ENVELOPE_KIND_ASSIGNMENT
    return ENVELOPE_KIND_EVENT


def _signature_transcript(envelope: Mapping[str, Any]) -> bytes:
    values = (
        str(envelope["v"]),
        str(envelope["kind"]),
        str(envelope["sender_device_id"]),
        str(envelope["session_id"]),
        str(envelope["sequence"]),
        str(envelope["sent_at"]),
        str(envelope["body_sha256"]),
    )
    return ("\n".join(values) + "\n").encode("utf-8")


def _valid_device_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_DEVICE_ID_RE.fullmatch(value))


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ProtocolError("duplicate_json_key")
        value[key] = item
    return value


def decode_envelope(raw: bytes) -> dict[str, Any]:
    """Decode strict wire JSON, rejecting duplicate keys and malformed input."""
    if not isinstance(raw, bytes) or not raw or len(raw) > MAX_ENVELOPE_BODY_BYTES:
        raise ProtocolError("invalid_envelope_bytes")
    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_json_object,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ProtocolError("invalid_envelope_json") from exc
    return validate_envelope(value)


def validate_envelope(value: Any) -> dict[str, Any]:
    """Validate the strict outer envelope and return a detached copy."""
    if not isinstance(value, dict) or set(value) != _ENVELOPE_FIELDS:
        raise ProtocolError("invalid_envelope")
    if value["v"] != PROTOCOL_VERSION:
        raise ProtocolError("unsupported_protocol_version")
    if not isinstance(value["kind"], str) or not 1 <= len(value["kind"]) <= 80:
        raise ProtocolError("invalid_envelope_kind")
    if not _valid_device_id(value["sender_device_id"]):
        raise ProtocolError("invalid_sender_device_id")
    if not _valid_device_id(value["session_id"]):
        raise ProtocolError("invalid_session_id")
    if isinstance(value["sequence"], bool) or not isinstance(value["sequence"], int):
        raise ProtocolError("invalid_sequence")
    if value["sequence"] < 1:
        raise ProtocolError("invalid_sequence")
    if isinstance(value["sent_at"], bool) or not isinstance(value["sent_at"], int):
        raise ProtocolError("invalid_sent_at")
    if value["sent_at"] < 0:
        raise ProtocolError("invalid_sent_at")
    if not isinstance(value["body"], dict):
        raise ProtocolError("invalid_envelope_body")
    if len(canonical_json_bytes(value["body"])) > MAX_ENVELOPE_BODY_BYTES:
        raise ProtocolError("envelope_body_too_large")
    if not isinstance(value["body_sha256"], str) or not _SHA256_RE.fullmatch(
        value["body_sha256"]
    ):
        raise ProtocolError("invalid_body_sha256")
    if body_digest(value["body"]) != value["body_sha256"]:
        raise ProtocolError("body_digest_mismatch")
    signature = value["signature"]
    if (
        not isinstance(signature, str)
        or len(signature) > MAX_SIGNATURE_HEX_LENGTH
        or not signature
        or not re.fullmatch(r"[0-9a-f]+", signature)
    ):
        raise ProtocolError("invalid_signature")
    return dict(value)


def sign_envelope(
    *,
    kind: str,
    sender_device_id: str,
    session_id: str,
    sequence: int,
    sent_at: int,
    body: Mapping[str, Any],
    key: bytes,
) -> dict[str, Any]:
    """Create a signed protocol envelope using HMAC-SHA256."""
    if not isinstance(key, bytes) or len(key) < 32:
        raise ProtocolError("session_key_too_short")
    body_copy = dict(body)
    envelope: dict[str, Any] = {
        "v": PROTOCOL_VERSION,
        "kind": kind,
        "sender_device_id": sender_device_id,
        "session_id": session_id,
        "sequence": sequence,
        "sent_at": sent_at,
        "body": body_copy,
        "body_sha256": body_digest(body_copy),
        "signature": "",
    }
    signature = hmac.new(key, _signature_transcript(envelope), hashlib.sha256).hexdigest()
    envelope["signature"] = signature
    return validate_envelope(envelope)


def verify_envelope(envelope: Mapping[str, Any], *, key: bytes) -> dict[str, Any]:
    """Validate an envelope and authenticate its complete signed transcript."""
    validated = validate_envelope(envelope)
    if not isinstance(key, bytes) or len(key) < 32:
        raise ProtocolError("session_key_too_short")
    expected = hmac.new(
        key, _signature_transcript(validated), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected, validated["signature"]):
        raise ProtocolError("invalid_signature")
    return validated


@dataclass(frozen=True, slots=True)
class SignedEnvelope:
    """Convenience wrapper for a validated protocol envelope."""

    value: dict[str, Any]

    @property
    def kind(self) -> str:
        return str(self.value["kind"])

    @property
    def sender_device_id(self) -> str:
        return str(self.value["sender_device_id"])

    @property
    def session_id(self) -> str:
        return str(self.value["session_id"])

    @property
    def sequence(self) -> int:
        return int(self.value["sequence"])

    @property
    def body(self) -> dict[str, Any]:
        return dict(self.value["body"])

    @property
    def body_sha256(self) -> str:
        return str(self.value["body_sha256"])
