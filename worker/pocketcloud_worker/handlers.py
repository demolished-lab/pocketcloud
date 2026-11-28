"""Approved worker handlers.

This module registers exactly one deterministic, side-effect-free handler.  It
does not provide arbitrary command or code execution.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

SELF_TEST_HANDLER_ID = "self_test.v1"
SELF_TEST_HANDLER_VERSION = "1"
SELF_TEST_PAYLOAD_SCHEMA_VERSION = "1"
MAX_SELF_TEST_MESSAGE_LENGTH = 256


class HandlerValidationError(ValueError):
    """Raised when a handler payload violates its strict schema."""


class HandlerNotRegisteredError(LookupError):
    """Raised when an unregistered handler identifier is requested."""


@dataclass(frozen=True, slots=True)
class HandlerDescriptor:
    """Immutable description of an approved worker handler."""

    handler_id: str
    version: str
    payload_schema_version: str
    deterministic: bool = True
    side_effect_free: bool = True

    @property
    def handler_version(self) -> str:
        """Compatibility name for the handler version field."""

        return self.version

    def to_dict(self) -> dict[str, Any]:
        return {
            "handler_id": self.handler_id,
            "handler_version": self.version,
            "version": self.version,
            "payload_schema_version": self.payload_schema_version,
            "deterministic": self.deterministic,
            "side_effect_free": self.side_effect_free,
        }


SELF_TEST_V1_DESCRIPTOR = HandlerDescriptor(
    handler_id=SELF_TEST_HANDLER_ID,
    version=SELF_TEST_HANDLER_VERSION,
    payload_schema_version=SELF_TEST_PAYLOAD_SCHEMA_VERSION,
)
SELF_TEST_DESCRIPTOR = SELF_TEST_V1_DESCRIPTOR
HANDLER_DESCRIPTORS: tuple[HandlerDescriptor, ...] = (SELF_TEST_V1_DESCRIPTOR,)


def validate_self_test_payload(payload: Any) -> dict[str, str]:
    """Validate and normalize the strict ``self_test.v1`` payload.

    The payload must be an object containing exactly one string field named
    ``message``.  The trimmed message must contain between 1 and 256
    characters.  No other fields or types are accepted.
    """

    if not isinstance(payload, dict):
        raise HandlerValidationError("invalid_payload")
    if set(payload.keys()) != {"message"}:
        raise HandlerValidationError("invalid_payload")
    message = payload["message"]
    if not isinstance(message, str):
        raise HandlerValidationError("invalid_payload")
    normalized = message.strip()
    if not 1 <= len(normalized) <= MAX_SELF_TEST_MESSAGE_LENGTH:
        raise HandlerValidationError("invalid_payload")
    return {"message": normalized}


def execute(payload: Any) -> dict[str, str]:
    """Execute the deterministic ``self_test.v1`` handler."""

    validated = validate_self_test_payload(payload)
    return {"handler": SELF_TEST_HANDLER_ID, "echo": validated["message"]}


def execute_handler(handler_id: str, payload: Any) -> dict[str, str]:
    """Execute an approved handler selected by its registered identifier."""

    if handler_id != SELF_TEST_HANDLER_ID:
        raise HandlerNotRegisteredError("handler_not_registered")
    return execute(payload)


def get_handler(handler_id: str) -> Callable[[Any], dict[str, str]]:
    """Return the sole approved handler for ``handler_id``."""

    if handler_id != SELF_TEST_HANDLER_ID:
        raise HandlerNotRegisteredError("handler_not_registered")
    return execute


def registered_handler_ids() -> tuple[str, ...]:
    """Return the identifiers of all approved handlers."""

    return (SELF_TEST_HANDLER_ID,)


def handler_manifest() -> list[dict[str, Any]]:
    """Return a JSON-compatible manifest of approved handlers."""

    return [descriptor.to_dict() for descriptor in HANDLER_DESCRIPTORS]


HANDLERS: dict[str, Callable[[Any], dict[str, str]]] = {
    SELF_TEST_HANDLER_ID: execute,
}
