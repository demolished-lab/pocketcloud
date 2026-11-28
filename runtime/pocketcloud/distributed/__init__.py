"""Platform-neutral PocketCloud distributed-runtime primitives.

This package contains no Android- or Windows-specific APIs. Device adapters
build on these durable protocol primitives without becoming a second source
of authority.
"""

from .protocol import (
    PROTOCOL_VERSION,
    ProtocolError,
    SignedEnvelope,
    canonical_json_bytes,
    canonical_json_text,
    decode_envelope,
    sha256_hex,
    sign_envelope,
    validate_envelope,
    verify_envelope,
)

__all__ = [
    "PROTOCOL_VERSION",
    "ProtocolError",
    "SignedEnvelope",
    "canonical_json_bytes",
    "canonical_json_text",
    "decode_envelope",
    "sha256_hex",
    "sign_envelope",
    "validate_envelope",
    "verify_envelope",
]
