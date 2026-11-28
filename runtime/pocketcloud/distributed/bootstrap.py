"""Host-side pairing bootstrap for durable distributed sessions.

The existing phone/laptop pairing protocol remains the user-visible bootstrap.
This module defines the post-approval trust/session material that both local
stores persist before any assignment is dispatched.
"""

from __future__ import annotations

from sqlalchemy.orm import Session, sessionmaker

from pocketcloud.distributed.session import SessionManager, create_session_pair


def establish_session_pair(
    authority_factory: sessionmaker[Session],
    worker_factory: sessionmaker[Session],
    *,
    authority_device_id: str,
    authority_name: str,
    worker_device_id: str,
    worker_name: str,
    authority_handlers: tuple[str, ...],
    worker_handlers: tuple[str, ...],
    session_id: str | None = None,
    ttl_seconds: int = 30 * 24 * 60 * 60,
) -> str:
    """Create mirrored persistent trust and session records on two devices."""
    authority_sessions = SessionManager(authority_factory)
    worker_sessions = SessionManager(worker_factory)
    authority_sessions.register_device(
        authority_device_id, authority_name, "authority"
    )
    authority_sessions.register_device(worker_device_id, worker_name, "worker")
    worker_sessions.register_device(worker_device_id, worker_name, "worker")
    worker_sessions.register_device(authority_device_id, authority_name, "authority")
    authority_sessions.trust_peer(
        local_device_id=authority_device_id,
        peer_device_id=worker_device_id,
        role="worker",
        allowed_handlers=worker_handlers,
    )
    worker_sessions.trust_peer(
        local_device_id=worker_device_id,
        peer_device_id=authority_device_id,
        role="authority",
        allowed_handlers=authority_handlers,
    )
    authority_keys, worker_keys = create_session_pair(
        authority_device_id,
        worker_device_id,
        session_id=session_id,
    )
    authority_sessions.create_session(authority_keys, ttl_seconds=ttl_seconds)
    worker_sessions.create_session(worker_keys, ttl_seconds=ttl_seconds)
    return authority_keys.session_id
