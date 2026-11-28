"""Deterministic capability-aware scheduling for phone-owned jobs.

The scheduler fails closed when a required observation is unknown or
unavailable. It never interprets missing thermal, power, GPU, or load data as
zero or as a healthy value.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Mapping

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pocketcloud.distributed.models import (
    DistributedJob,
    TrustedDevice,
    TrustRecord,
    WorkerCapability,
)
from pocketcloud.distributed.protocol import canonical_json_text
from pocketcloud.distributed.session import db_utcnow
from pocketcloud.models import Job


MAX_CAPABILITY_OBSERVATION_AGE_SECONDS = 15 * 60


class SchedulerError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class WorkerMatch:
    worker_id: str
    score: tuple[float, ...]
    snapshot: Mapping[str, Any]


def _available(record: Any) -> tuple[bool, Any]:
    if not isinstance(record, Mapping):
        return False, None
    if record.get("availability") != "available":
        return False, None
    return True, record.get("value")


def capability_handles(
    snapshot: Mapping[str, Any],
    handler_id: str,
    handler_version: str,
    payload_schema_version: str,
) -> bool:
    handlers = snapshot.get("handlers")
    if not isinstance(handlers, list):
        return False
    for descriptor in handlers:
        if not isinstance(descriptor, Mapping):
            continue
        descriptor_id = descriptor.get("handler_id", descriptor.get("id"))
        descriptor_version = descriptor.get(
            "handler_version", descriptor.get("version")
        )
        descriptor_payload_version = descriptor.get("payload_schema_version")
        if (
            descriptor_id == handler_id
            and descriptor_version == handler_version
            and descriptor_payload_version == payload_schema_version
        ):
            return True
    return False


ALLOWED_REQUIREMENT_KEYS = frozenset(
    {
        "min_logical_cores",
        "min_available_memory_bytes",
        "min_vram_bytes",
        "requires_gpu",
        "max_cpu_load_percent",
    }
)


def validate_capability_requirements(
    requirements: Mapping[str, Any],
) -> dict[str, Any]:
    """Validate the closed, typed scheduling-requirement schema."""
    if not isinstance(requirements, Mapping):
        raise ValueError("requirements_must_be_object")
    unknown = set(requirements) - ALLOWED_REQUIREMENT_KEYS
    if unknown:
        raise ValueError("unknown_requirement")
    normalized = dict(requirements)
    for key in (
        "min_logical_cores",
        "min_available_memory_bytes",
        "min_vram_bytes",
    ):
        value = normalized.get(key, 0)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("invalid_requirement")
    requires_gpu = normalized.get("requires_gpu", False)
    if not isinstance(requires_gpu, bool):
        raise ValueError("invalid_requirement")
    maximum_load = normalized.get("max_cpu_load_percent")
    if maximum_load is not None and (
        isinstance(maximum_load, bool)
        or not isinstance(maximum_load, (int, float))
        or not 0 <= maximum_load <= 100
    ):
        raise ValueError("invalid_requirement")
    return normalized


def capability_fits_requirements(
    snapshot: Mapping[str, Any], requirements: Mapping[str, Any]
) -> bool:
    """Return true only when every required observation is available and fits."""
    try:
        requirement_map = validate_capability_requirements(requirements)
    except ValueError:
        return False
    cpu = snapshot.get("cpu")
    ram = snapshot.get("ram")
    gpu = snapshot.get("gpu")
    load = snapshot.get("load")
    if not all(isinstance(section, Mapping) for section in (cpu, ram, gpu, load)):
        return False

    minimum_cores = requirement_map.get("min_logical_cores", 0)
    if isinstance(minimum_cores, bool) or not isinstance(minimum_cores, int):
        return False
    if minimum_cores > 0:
        available, value = _available(cpu.get("logical_cores"))
        if not available or not isinstance(value, int) or value < minimum_cores:
            return False

    minimum_memory = requirement_map.get("min_available_memory_bytes", 0)
    if isinstance(minimum_memory, bool) or not isinstance(minimum_memory, int):
        return False
    if minimum_memory > 0:
        available, value = _available(ram.get("available_bytes"))
        if not available or not isinstance(value, int) or value < minimum_memory:
            return False

    minimum_vram = requirement_map.get("min_vram_bytes", 0)
    if isinstance(minimum_vram, bool) or not isinstance(minimum_vram, int):
        return False
    if minimum_vram > 0:
        available, value = _available(gpu.get("vram_total_bytes"))
        if not available or not isinstance(value, int) or value < minimum_vram:
            return False

    requires_gpu = requirement_map.get("requires_gpu", False)
    if not isinstance(requires_gpu, bool):
        return False
    if requires_gpu:
        count_available, count = _available(gpu.get("device_count"))
        vram_available, vram = _available(gpu.get("vram_total_bytes"))
        if not count_available or not isinstance(count, int) or count < 1:
            return False
        if not vram_available or not isinstance(vram, int):
            return False

    maximum_load = requirement_map.get("max_cpu_load_percent")
    if maximum_load is not None:
        if isinstance(maximum_load, bool) or not isinstance(maximum_load, (int, float)):
            return False
        available, value = _available(load.get("cpu_percent"))
        if not available or not isinstance(value, (int, float)):
            return False
        if value > maximum_load:
            return False
    return True


class Scheduler:
    """Select a fresh, trusted worker using explicit capability observations."""

    def __init__(
        self,
        factory: sessionmaker[Session],
        *,
        authority_device_id: str,
    ) -> None:
        self.factory = factory
        self.authority_device_id = authority_device_id

    def select_worker(
        self,
        *,
        handler_id: str,
        handler_version: str,
        payload_schema_version: str,
        requirements: Mapping[str, Any] | None = None,
        worker_id: str | None = None,
        now: datetime | None = None,
    ) -> WorkerMatch | None:
        timestamp = db_utcnow(now)
        requirement_map = dict(requirements or {})
        matches: list[WorkerMatch] = []
        with self.factory() as session:
            rows = session.execute(
                select(WorkerCapability, TrustedDevice, TrustRecord)
                .join(TrustedDevice, TrustedDevice.id == WorkerCapability.worker_id)
                .join(
                    TrustRecord,
                    (TrustRecord.local_device_id == self.authority_device_id)
                    & (TrustRecord.peer_device_id == TrustedDevice.id),
                )
                .where(
                    WorkerCapability.expires_at > timestamp,
                    WorkerCapability.observed_at
                    >= timestamp - timedelta(
                        seconds=MAX_CAPABILITY_OBSERVATION_AGE_SECONDS
                    ),
                    TrustedDevice.status == "active",
                    TrustedDevice.revoked_at.is_(None),
                    TrustRecord.role == "worker",
                    TrustRecord.revoked_at.is_(None),
                )
            ).all()
            if worker_id is not None:
                rows = [row for row in rows if row[1].id == worker_id]
            for capability, device, trust in rows:
                try:
                    snapshot = json.loads(capability.snapshot_json)
                    allowed_handler_values = json.loads(trust.allowed_handlers_json)
                except (TypeError, json.JSONDecodeError):
                    continue
                if not isinstance(snapshot, Mapping):
                    continue
                if not isinstance(allowed_handler_values, list) or not all(
                    isinstance(value, str) for value in allowed_handler_values
                ):
                    continue
                allowed_handlers = set(allowed_handler_values)
                snapshot_hash = hashlib.sha256(
                    canonical_json_text(snapshot).encode("utf-8")
                ).hexdigest()
                if snapshot_hash != capability.snapshot_sha256:
                    continue
                if handler_id not in allowed_handlers:
                    continue
                if not capability_handles(
                    snapshot,
                    handler_id,
                    handler_version,
                    payload_schema_version,
                ):
                    continue
                if not capability_fits_requirements(snapshot, requirement_map):
                    continue
                cpu = snapshot.get("cpu", {})
                ram = snapshot.get("ram", {})
                load = snapshot.get("load", {})
                logical_available, logical = _available(cpu.get("logical_cores"))
                memory_available, memory = _available(ram.get("available_bytes"))
                load_available, cpu_load = _available(load.get("cpu_percent"))
                # Prefer more available memory, then lower observed load, then a
                # stable worker ID. Missing optional observations never improve
                # a worker's score.
                score = (
                    float(memory if memory_available and isinstance(memory, int) else -1),
                    -float(cpu_load if load_available and isinstance(cpu_load, (int, float)) else 101),
                    float(logical if logical_available and isinstance(logical, int) else -1),
                )
                matches.append(
                    WorkerMatch(
                        worker_id=device.id,
                        score=score,
                        snapshot=snapshot,
                    )
                )
        if not matches:
            return None
        matches.sort(key=lambda match: (-match.score[0], match.score[1], -match.score[2], match.worker_id))
        return matches[0]

    def pending_jobs(
        self, *, now: datetime | None = None
    ) -> list[DistributedJob]:
        timestamp = db_utcnow(now)
        with self.factory() as session:
            jobs = list(
                session.scalars(
                    select(DistributedJob)
                    .join(Job, Job.id == DistributedJob.job_id)
                    .where(
                        DistributedJob.status == "pending",
                        Job.status == "pending",
                    )
                    .order_by(
                        DistributedJob.priority.desc(),
                        DistributedJob.deadline_at.is_(None),
                        DistributedJob.deadline_at.asc(),
                        DistributedJob.created_at.asc(),
                    )
                )
            )
            # SQLAlchemy expires detached attributes when the session closes.
            return [
                DistributedJob(
                    job_id=job.job_id,
                    handler_id=job.handler_id,
                    handler_version=job.handler_version,
                    payload_schema_version=job.payload_schema_version,
                    priority=job.priority,
                    deadline_at=job.deadline_at,
                    requirements_json=job.requirements_json,
                    status=job.status,
                    assigned_worker_id=job.assigned_worker_id,
                    assignment_id=job.assignment_id,
                    lease_id=job.lease_id,
                    lease_epoch=job.lease_epoch,
                    lease_expires_at=job.lease_expires_at,
                    result_sha256=job.result_sha256,
                    acknowledged_at=job.acknowledged_at,
                    created_at=job.created_at,
                    updated_at=job.updated_at,
                )
                for job in jobs
                if job.deadline_at is None or job.deadline_at >= timestamp
            ]
