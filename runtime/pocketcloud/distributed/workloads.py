"""Approved workload descriptors shared by authority and worker cores.

Handlers are explicit capabilities, not arbitrary code identifiers. A handler
must declare its implementation version and payload-schema version before it
can be scheduled.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping


class WorkloadNotRegisteredError(LookupError):
    pass


class WorkloadValidationError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class WorkloadDescriptor:
    workload_id: str
    version: str
    payload_schema_version: str
    deterministic: bool
    side_effect_free: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "handler_id": self.workload_id,
            "handler_version": self.version,
            "version": self.version,
            "payload_schema_version": self.payload_schema_version,
            "deterministic": self.deterministic,
            "side_effect_free": self.side_effect_free,
        }


SELF_TEST_V1 = WorkloadDescriptor(
    workload_id="self_test.v1",
    version="1",
    payload_schema_version="1",
    deterministic=True,
    side_effect_free=True,
)

APPROVED_WORKLOADS: dict[str, WorkloadDescriptor] = {
    SELF_TEST_V1.workload_id: SELF_TEST_V1,
}


def get_workload(workload_id: str) -> WorkloadDescriptor:
    try:
        return APPROVED_WORKLOADS[workload_id]
    except KeyError as exc:
        raise WorkloadNotRegisteredError("handler_not_registered") from exc


def validate_workload_payload(
    workload_id: str,
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    descriptor = get_workload(workload_id)
    if descriptor.workload_id != "self_test.v1":
        raise WorkloadNotRegisteredError("handler_not_registered")
    if not isinstance(payload, Mapping) or set(payload) != {"message"}:
        raise WorkloadValidationError("invalid_payload")
    message = payload.get("message")
    if not isinstance(message, str):
        raise WorkloadValidationError("invalid_payload")
    normalized = message.strip()
    if not 1 <= len(normalized) <= 256:
        raise WorkloadValidationError("invalid_payload")
    return {"message": normalized}


def workload_manifest() -> list[dict[str, Any]]:
    return [descriptor.to_dict() for descriptor in APPROVED_WORKLOADS.values()]
