"""Portable, evidence-oriented worker capability discovery.

The collector is intentionally conservative.  A capability is reported as
available only when it was actually observed.  Unsupported, failed, or
not-probed capabilities remain explicitly unavailable or unknown and include a
reason and provenance.

Only local operating-system APIs and the fixed ``nvidia-smi`` query are used.
The collector performs no external network requests.
"""

from __future__ import annotations

import csv
import ctypes
import hashlib
import io
import json
import os
import platform
import shutil
import struct
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TypedDict

from .handlers import handler_manifest

CAPABILITY_SCHEMA_ID = "pocketcloud.worker.capabilities"
CAPABILITY_SCHEMA_VERSION = "1.0.0"
WORKER_SOFTWARE_VERSION = "0.3.0"
DEFAULT_CAPABILITY_TTL_SECONDS = 60
MAX_CAPABILITY_TTL_SECONDS = 24 * 60 * 60
DEFAULT_CPU_LOAD_SAMPLE_INTERVAL_SECONDS = 0.1
NVIDIA_SMI_TIMEOUT_SECONDS = 5
MAX_NVIDIA_SMI_OUTPUT_BYTES = 1024 * 1024


class ProbeUnavailable(RuntimeError):
    """Raised by a probe when the requested observation is unavailable."""


class CapabilitySnapshot(TypedDict):
    """Shape of the versioned capability snapshot."""

    schema_version: str
    observed_at: str
    expires_at: str
    worker_software_version: str
    cpu: dict[str, Any]
    ram: dict[str, Any]
    gpu: dict[str, Any]
    runtime: dict[str, Any]
    power: dict[str, Any]
    network: dict[str, Any]
    load: dict[str, Any]
    thermal: dict[str, Any]
    disk: dict[str, Any]
    handlers: list[dict[str, Any]]


@dataclass(frozen=True, slots=True)
class CapabilityProbes:
    """Injectable low-level probes used by the capability collector.

    ``None`` selects the built-in probe for that capability.  Injection is
    useful for deterministic tests and for platform adapters that already own
    a trustworthy source.  Probe failures are converted into explicit
    unavailable values; they are never replaced with healthy-looking defaults.
    """

    cpu_model: Callable[[], str] | None = None
    logical_cpu_count: Callable[[], int] | None = None
    physical_cpu_count: Callable[[], int] | None = None
    memory_status: Callable[[], Mapping[str, int | float]] | None = None
    power_status: Callable[[], Mapping[str, Any]] | None = None
    system_times: Callable[[], tuple[int, int, int]] | None = None
    disk_usage: Callable[[], tuple[int, int, int]] | None = None
    nvidia_gpus: Callable[[], Sequence[Mapping[str, Any]]] | None = None


def _provenance(source: str, method: str, detail: str | None = None) -> dict[str, str]:
    provenance = {"source": source, "method": method}
    if detail:
        provenance["detail"] = detail
    return provenance


def _available(
    value: Any,
    *,
    source: str,
    method: str,
    unit: str | None = None,
    detail: str | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "availability": "available",
        "value": value,
        "reason": None,
        "provenance": _provenance(source, method, detail),
    }
    if unit is not None:
        record["unit"] = unit
    return record


def _unavailable(
    reason: str,
    *,
    source: str,
    method: str,
    unit: str | None = None,
    detail: str | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "availability": "unavailable",
        "value": None,
        "reason": reason,
        "provenance": _provenance(source, method, detail),
    }
    if unit is not None:
        record["unit"] = unit
    return record


def _unknown(
    reason: str,
    *,
    source: str,
    method: str,
    unit: str | None = None,
    detail: str | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "availability": "unknown",
        "value": None,
        "reason": reason,
        "provenance": _provenance(source, method, detail),
    }
    if unit is not None:
        record["unit"] = unit
    return record


def _failure_reason(exc: BaseException) -> str:
    message = str(exc).strip()
    if not message:
        return type(exc).__name__
    return f"{type(exc).__name__}: {message}"[:500]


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
    """Return the UTF-8 bytes used for capability snapshot checksums."""

    return canonical_json_text(value).encode("utf-8")


def canonical_json(value: Any) -> str:
    """Alias for :func:`canonical_json_text`."""

    return canonical_json_text(value)


def snapshot_checksum(snapshot: Mapping[str, Any]) -> str:
    """Return the stable SHA-256 checksum of a canonical snapshot."""

    return hashlib.sha256(canonical_json_bytes(dict(snapshot))).hexdigest()


def canonical_checksum(snapshot: Mapping[str, Any]) -> str:
    """Alias for :func:`snapshot_checksum`."""

    return snapshot_checksum(snapshot)


def _is_windows() -> bool:
    return sys.platform == "win32"


def _probe_windows_cpu_model() -> str:
    if not _is_windows():
        raise ProbeUnavailable("CPU model discovery is only implemented on Windows")
    try:
        import winreg
    except ImportError as exc:  # pragma: no cover - only reachable on non-Windows
        raise ProbeUnavailable("the Windows registry module is unavailable") from exc

    key_path = r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
    try:
        access = winreg.KEY_READ | getattr(winreg, "KEY_WOW64_64KEY", 0)
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path, 0, access) as key:
            value, _value_type = winreg.QueryValueEx(key, "ProcessorNameString")
    except OSError as exc:
        raise ProbeUnavailable(f"Windows CPU model registry value is unavailable: {exc}") from exc
    model = str(value).strip()
    if not model:
        raise ProbeUnavailable("Windows CPU model registry value was empty")
    return model


def _default_cpu_model() -> str:
    return _probe_windows_cpu_model()


def _default_logical_cpu_count() -> int:
    count = os.cpu_count()
    if count is None:
        raise ProbeUnavailable("Python could not determine the logical CPU count")
    return count


class _LogicalProcessorInformationHeader(ctypes.Structure):
    _fields_ = [
        ("Relationship", ctypes.c_uint32),
        ("Size", ctypes.c_uint32),
    ]


def _probe_windows_physical_cpu_count() -> int:
    if not _is_windows():
        raise ProbeUnavailable("physical CPU core discovery is only implemented on Windows")
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        raise ProbeUnavailable("Windows kernel APIs are unavailable")
    try:
        function = windll.kernel32.GetLogicalProcessorInformationEx
    except AttributeError as exc:
        raise ProbeUnavailable("GetLogicalProcessorInformationEx is unavailable") from exc

    function.argtypes = [ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    function.restype = ctypes.c_int
    returned_length = ctypes.c_uint32(0)
    relation_processor_core = 0
    # The documented first call sizes the buffer and returns false.
    function(relation_processor_core, None, ctypes.byref(returned_length))
    header_size = ctypes.sizeof(_LogicalProcessorInformationHeader)
    if returned_length.value < header_size:
        raise ProbeUnavailable("Windows returned no logical processor relationship data")

    buffer = ctypes.create_string_buffer(returned_length.value)
    if not function(relation_processor_core, buffer, ctypes.byref(returned_length)):
        raise ProbeUnavailable("Windows logical processor relationship query failed")

    physical_cores = 0
    offset = 0
    length = returned_length.value
    while offset + header_size <= length:
        record = ctypes.cast(
            ctypes.byref(buffer, offset),
            ctypes.POINTER(_LogicalProcessorInformationHeader),
        ).contents
        if record.Size < ctypes.sizeof(ctypes.c_uint32) * 2:
            raise ProbeUnavailable("Windows returned an invalid logical processor record size")
        if record.Relationship == relation_processor_core:
            # Windows emits one processor-core relationship record per
            # physical core (the affinity mask in that record contains its
            # logical processors).
            physical_cores += 1
        offset += int(record.Size)
    if physical_cores <= 0:
        raise ProbeUnavailable("Windows did not report any physical CPU cores")
    return physical_cores


def _default_physical_cpu_count() -> int:
    return _probe_windows_physical_cpu_count()


class _MemoryStatusEx(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_uint32),
        ("dwMemoryLoad", ctypes.c_uint32),
        ("ullTotalPhys", ctypes.c_uint64),
        ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64),
        ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64),
        ("ullAvailVirtual", ctypes.c_uint64),
        ("ullAvailExtendedVirtual", ctypes.c_uint64),
    ]


def _probe_windows_memory_status() -> dict[str, int | float]:
    if not _is_windows():
        raise ProbeUnavailable("physical memory discovery is only implemented on Windows")
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        raise ProbeUnavailable("Windows kernel APIs are unavailable")
    try:
        function = windll.kernel32.GlobalMemoryStatusEx
    except AttributeError as exc:
        raise ProbeUnavailable("GlobalMemoryStatusEx is unavailable") from exc

    function.argtypes = [ctypes.POINTER(_MemoryStatusEx)]
    function.restype = ctypes.c_int
    status = _MemoryStatusEx()
    status.dwLength = ctypes.sizeof(status)
    if not function(ctypes.byref(status)):
        raise ProbeUnavailable("GlobalMemoryStatusEx failed")
    return {
        "total_bytes": int(status.ullTotalPhys),
        "available_bytes": int(status.ullAvailPhys),
        "load_percent": float(status.dwMemoryLoad),
    }


class _SystemPowerStatus(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", ctypes.c_ubyte),
        ("BatteryFlag", ctypes.c_ubyte),
        ("BatteryLifePercent", ctypes.c_ubyte),
        ("Reserved1", ctypes.c_ubyte),
        ("BatteryLifeTime", ctypes.c_int32),
        ("BatteryFullLifeTime", ctypes.c_int32),
    ]


def _probe_windows_power_status() -> dict[str, Any]:
    if not _is_windows():
        raise ProbeUnavailable("power-state discovery is only implemented on Windows")
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        raise ProbeUnavailable("Windows kernel APIs are unavailable")
    try:
        function = windll.kernel32.GetSystemPowerStatus
    except AttributeError as exc:
        raise ProbeUnavailable("GetSystemPowerStatus is unavailable") from exc

    function.argtypes = [ctypes.POINTER(_SystemPowerStatus)]
    function.restype = ctypes.c_int
    status = _SystemPowerStatus()
    if not function(ctypes.byref(status)):
        raise ProbeUnavailable("GetSystemPowerStatus failed")

    ac_status = {0: "offline", 1: "online", 2: "unknown"}.get(
        int(status.ACLineStatus), "unknown"
    )
    battery_flag = int(status.BatteryFlag)
    battery_present: bool | None
    battery_status: str | None
    if battery_flag == 255:
        battery_present = None
        battery_status = "unknown"
    elif battery_flag & 128 or battery_flag == 4:
        battery_present = False
        battery_status = "not_present"
    else:
        battery_present = True
        battery_status = {
            0: "high",
            1: "low",
            2: "critical",
            3: "charging",
            5: "fully_charged",
            6: "charge_pending",
            7: "unknown",
        }.get(battery_flag & 0x07, "unknown")

    battery_percent = int(status.BatteryLifePercent)
    if battery_percent in (101, 255) or not battery_present:
        battery_percent_value: int | None = None
    else:
        battery_percent_value = battery_percent
    battery_seconds = int(status.BatteryLifeTime)
    battery_seconds_value = battery_seconds if battery_seconds >= 0 and battery_present else None
    return {
        "ac_line_status": ac_status,
        "battery_present": battery_present,
        "battery_status": battery_status,
        "battery_life_percent": battery_percent_value,
        "battery_life_seconds": battery_seconds_value,
    }


class _FileTime(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", ctypes.c_uint32),
        ("dwHighDateTime", ctypes.c_uint32),
    ]


def _filetime_value(value: _FileTime) -> int:
    return (int(value.dwHighDateTime) << 32) | int(value.dwLowDateTime)


def _probe_windows_system_times() -> tuple[int, int, int]:
    if not _is_windows():
        raise ProbeUnavailable("CPU load discovery is only implemented on Windows")
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        raise ProbeUnavailable("Windows kernel APIs are unavailable")
    try:
        function = windll.kernel32.GetSystemTimes
    except AttributeError as exc:
        raise ProbeUnavailable("GetSystemTimes is unavailable") from exc

    function.argtypes = [
        ctypes.POINTER(_FileTime),
        ctypes.POINTER(_FileTime),
        ctypes.POINTER(_FileTime),
    ]
    function.restype = ctypes.c_int
    idle = _FileTime()
    kernel = _FileTime()
    user = _FileTime()
    if not function(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        raise ProbeUnavailable("GetSystemTimes failed")
    return _filetime_value(idle), _filetime_value(kernel), _filetime_value(user)


def _default_disk_usage(path: Path) -> tuple[int, int, int]:
    usage = shutil.disk_usage(path)
    return int(usage.total), int(usage.used), int(usage.free)


def _probe_nvidia_gpus() -> list[dict[str, Any]]:
    executable = shutil.which("nvidia-smi")
    if not executable:
        raise ProbeUnavailable("nvidia-smi is not present on PATH")
    command = [
        executable,
        "--query-gpu=name,driver_version,memory.total",
        "--format=csv,noheader,nounits",
    ]
    try:
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=NVIDIA_SMI_TIMEOUT_SECONDS,
            shell=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ProbeUnavailable("nvidia-smi timed out") from exc
    except OSError as exc:
        raise ProbeUnavailable(f"nvidia-smi could not be executed: {exc}") from exc
    if len(result.stdout.encode("utf-8", errors="replace")) > MAX_NVIDIA_SMI_OUTPUT_BYTES:
        raise ProbeUnavailable("nvidia-smi output exceeded the safety limit")
    if result.returncode != 0:
        raise ProbeUnavailable(f"nvidia-smi exited with status {result.returncode}")

    records: list[dict[str, Any]] = []
    for row in csv.reader(io.StringIO(result.stdout)):
        if not row or all(not item.strip() for item in row):
            continue
        if len(row) < 3:
            continue
        name = row[0].strip() or None
        driver = row[1].strip() or None
        memory_text = row[2].strip()
        try:
            memory_mebibytes: int | None = int(memory_text)
        except ValueError:
            memory_mebibytes = None
        records.append(
            {
                "name": name,
                "driver_version": driver,
                "vram_mebibytes": memory_mebibytes,
            }
        )
    if not records:
        raise ProbeUnavailable("nvidia-smi returned no parseable GPU records")
    return records


def _call_probe(probe: Callable[[], Any], fallback: Callable[[], Any]) -> Any:
    return (probe or fallback)()


def _cpu_section(probes: CapabilityProbes) -> dict[str, dict[str, Any]]:
    model_source = "windows.registry"
    try:
        model = _call_probe(probes.cpu_model, _default_cpu_model)
        if not isinstance(model, str) or not model.strip():
            raise ProbeUnavailable("CPU model probe returned an empty or non-string value")
        model_record = _available(
            model.strip(),
            source=model_source,
            method="winreg.ProcessorNameString",
            detail=r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
        )
    except Exception as exc:
        model_record = _unavailable(
            _failure_reason(exc),
            source=model_source,
            method="winreg.ProcessorNameString",
            detail=r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
        )

    try:
        logical = _call_probe(probes.logical_cpu_count, _default_logical_cpu_count)
        if isinstance(logical, bool) or not isinstance(logical, int) or logical <= 0:
            raise ProbeUnavailable("logical CPU count probe returned an invalid value")
        logical_record = _available(
            logical,
            source="python.os",
            method="os.cpu_count",
            unit="logical_cores",
        )
    except Exception as exc:
        logical_record = _unavailable(
            _failure_reason(exc),
            source="python.os",
            method="os.cpu_count",
            unit="logical_cores",
        )

    try:
        physical = _call_probe(probes.physical_cpu_count, _default_physical_cpu_count)
        if isinstance(physical, bool) or not isinstance(physical, int) or physical <= 0:
            raise ProbeUnavailable("physical CPU count probe returned an invalid value")
        physical_record = _available(
            physical,
            source="windows.kernel32",
            method="GetLogicalProcessorInformationEx",
            unit="physical_cores",
        )
    except Exception as exc:
        physical_record = _unavailable(
            _failure_reason(exc),
            source="windows.kernel32",
            method="GetLogicalProcessorInformationEx",
            unit="physical_cores",
        )

    return {
        "model": model_record,
        "logical_cores": logical_record,
        "physical_cores": physical_record,
    }


def _memory_number(
    raw: Mapping[str, Any],
    key: str,
    *,
    minimum: int,
    maximum: int | None,
) -> int | float:
    value = raw.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProbeUnavailable(f"memory probe returned an invalid {key}")
    if value < minimum or (maximum is not None and value > maximum):
        raise ProbeUnavailable(f"memory probe returned an out-of-range {key}")
    return value


def _ram_section(probes: CapabilityProbes) -> dict[str, dict[str, Any]]:
    source = "windows.kernel32"
    method = "GlobalMemoryStatusEx"
    try:
        raw = _call_probe(probes.memory_status, _probe_windows_memory_status)
        if not isinstance(raw, Mapping):
            raise ProbeUnavailable("memory probe did not return a mapping")
    except Exception as exc:
        reason = _failure_reason(exc)
        return {
            "total_bytes": _unavailable(reason, source=source, method=method, unit="bytes"),
            "available_bytes": _unavailable(
                reason, source=source, method=method, unit="bytes"
            ),
            "load_percent": _unavailable(
                reason, source=source, method=method, unit="percent"
            ),
        }

    records: dict[str, dict[str, Any]] = {}
    specifications = {
        "total_bytes": (1, None, "bytes"),
        "available_bytes": (0, None, "bytes"),
        "load_percent": (0, 100, "percent"),
    }
    for key, (minimum, maximum, unit) in specifications.items():
        try:
            value = _memory_number(raw, key, minimum=minimum, maximum=maximum)
        except Exception as exc:
            records[key] = _unavailable(
                _failure_reason(exc), source=source, method=method, unit=unit
            )
        else:
            records[key] = _available(value, source=source, method=method, unit=unit)
    return records


def _gpu_field(
    raw: Mapping[str, Any],
    key: str,
    *,
    source: str,
    method: str,
    unit: str | None = None,
) -> dict[str, Any]:
    value = raw.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        return _unavailable(
            f"nvidia-smi did not report {key}",
            source=source,
            method=method,
            unit=unit,
        )
    if key == "vram_mebibytes":
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return _unavailable(
                f"nvidia-smi returned an invalid {key}",
                source=source,
                method=method,
                unit=unit,
            )
    elif not isinstance(value, str):
        return _unavailable(
            f"nvidia-smi returned an invalid {key}",
            source=source,
            method=method,
            unit=unit,
        )
    return _available(value, source=source, method=method, unit=unit)


def _gpu_section(probes: CapabilityProbes) -> dict[str, dict[str, Any]]:
    source = "nvidia-smi"
    method = "query-gpu"
    detail = "name,driver_version,memory.total"
    try:
        raw_devices = _call_probe(probes.nvidia_gpus, _probe_nvidia_gpus)
        if not isinstance(raw_devices, Sequence) or isinstance(
            raw_devices, (str, bytes, bytearray)
        ):
            raise ProbeUnavailable("NVIDIA GPU probe did not return a sequence")
        devices = list(raw_devices)
        if not devices:
            raise ProbeUnavailable("no NVIDIA GPU records were observed")
    except Exception as exc:
        reason = _failure_reason(exc)
        return {
            "device_count": _unavailable(reason, source=source, method=method),
            "devices": _unavailable(
                reason, source=source, method=method, detail=detail
            ),
            "driver_version": _unavailable(reason, source=source, method=method),
            "vram_total_bytes": _unavailable(
                reason, source=source, method=method, unit="bytes"
            ),
        }

    device_values: list[dict[str, Any]] = []
    for index, raw_device in enumerate(devices):
        if not isinstance(raw_device, Mapping):
            device_values.append(
                {
                    "index": _available(
                        index,
                        source=source,
                        method=method,
                        unit="device_index",
                    ),
                    "name": _unavailable(
                        "nvidia-smi returned an invalid device record",
                        source=source,
                        method=method,
                    ),
                    "driver_version": _unavailable(
                        "nvidia-smi returned an invalid device record",
                        source=source,
                        method=method,
                    ),
                    "vram_total_bytes": _unavailable(
                        "nvidia-smi returned an invalid device record",
                        source=source,
                        method=method,
                        unit="bytes",
                    ),
                }
            )
            continue
        vram_mebibytes = raw_device.get("vram_mebibytes")
        if (
            isinstance(vram_mebibytes, bool)
            or not isinstance(vram_mebibytes, int)
            or vram_mebibytes < 0
        ):
            vram_bytes: int | None = None
        else:
            vram_bytes = vram_mebibytes * 1024 * 1024
        device_values.append(
            {
                "index": _available(
                    index,
                    source=source,
                    method=method,
                    unit="device_index",
                ),
                "name": _gpu_field(
                    raw_device, "name", source=source, method=method
                ),
                "driver_version": _gpu_field(
                    raw_device, "driver_version", source=source, method=method
                ),
                "vram_total_bytes": (
                    _available(
                        vram_bytes,
                        source=source,
                        method=method,
                        unit="bytes",
                    )
                    if vram_bytes is not None
                    else _unavailable(
                        "nvidia-smi did not report usable VRAM",
                        source=source,
                        method=method,
                        unit="bytes",
                    )
                ),
            }
        )

    driver_values = [
        device["driver_version"]["value"]
        for device in device_values
        if isinstance(device.get("driver_version"), Mapping)
        and device["driver_version"].get("availability") == "available"
    ]
    if not driver_values:
        driver_record = _unavailable(
            "driver version was unavailable for every observed NVIDIA device",
            source=source,
            method=method,
        )
    elif len(set(driver_values)) > 1:
        driver_record = _unknown(
            "observed NVIDIA devices report different driver versions",
            source=source,
            method=method,
        )
    else:
        driver_record = _available(
            driver_values[0], source=source, method=method
        )

    vram_values = [
        device.get("vram_total_bytes", {}).get("value")
        for device in device_values
        if isinstance(device.get("vram_total_bytes"), Mapping)
        and device["vram_total_bytes"].get("availability") == "available"
    ]
    if len(vram_values) != len(device_values):
        vram_record = _unavailable(
            "VRAM was unavailable for one or more observed NVIDIA devices",
            source=source,
            method=method,
            unit="bytes",
        )
    else:
        vram_record = _available(
            sum(int(value) for value in vram_values),
            source=source,
            method=method,
            unit="bytes",
            detail="sum of observed NVIDIA device VRAM",
        )

    return {
        "device_count": _available(
            len(device_values), source=source, method=method, unit="devices"
        ),
        "devices": _available(
            device_values,
            source=source,
            method=method,
            detail=detail,
        ),
        "driver_version": driver_record,
        "vram_total_bytes": vram_record,
    }


def _runtime_measurement(
    getter: Callable[[], Any],
    *,
    source: str,
    method: str,
    unit: str | None = None,
) -> dict[str, Any]:
    try:
        value = getter()
        if value is None or (isinstance(value, str) and not value.strip()):
            raise ProbeUnavailable(f"{method} returned an empty value")
        return _available(value, source=source, method=method, unit=unit)
    except Exception as exc:
        return _unavailable(
            _failure_reason(exc), source=source, method=method, unit=unit
        )


def _runtime_section() -> dict[str, dict[str, Any]]:
    def python_build() -> str:
        implementation, version = platform.python_build()
        return f"{implementation} {version}".strip()

    source = "python.platform"
    return {
        "python_version": _runtime_measurement(
            platform.python_version, source=source, method="python_version"
        ),
        "python_implementation": _runtime_measurement(
            platform.python_implementation,
            source=source,
            method="python_implementation",
        ),
        "python_build": _runtime_measurement(
            python_build, source=source, method="python_build"
        ),
        "os_name": _runtime_measurement(
            platform.system, source=source, method="system"
        ),
        "os_version": _runtime_measurement(
            platform.version, source=source, method="version"
        ),
        "os_release": _runtime_measurement(
            platform.release, source=source, method="release"
        ),
        "architecture": _runtime_measurement(
            platform.machine, source=source, method="machine"
        ),
        "architecture_bits": _runtime_measurement(
            lambda: struct.calcsize("P") * 8,
            source="python.struct",
            method="pointer_size",
            unit="bits",
        ),
    }


def _power_section(probes: CapabilityProbes) -> dict[str, dict[str, Any]]:
    source = "windows.kernel32"
    method = "GetSystemPowerStatus"
    try:
        raw = _call_probe(probes.power_status, _probe_windows_power_status)
        if not isinstance(raw, Mapping):
            raise ProbeUnavailable("power probe did not return a mapping")
    except Exception as exc:
        reason = _failure_reason(exc)
        return {
            "ac_line_status": _unavailable(reason, source=source, method=method),
            "battery_present": _unavailable(reason, source=source, method=method),
            "battery_status": _unavailable(reason, source=source, method=method),
            "battery_life_percent": _unavailable(
                reason, source=source, method=method, unit="percent"
            ),
            "battery_life_seconds": _unavailable(
                reason, source=source, method=method, unit="seconds"
            ),
        }

    records: dict[str, dict[str, Any]] = {}
    ac_status = raw.get("ac_line_status")
    if ac_status == "online" or ac_status == "offline":
        records["ac_line_status"] = _available(
            ac_status, source=source, method=method
        )
    elif ac_status == "unknown":
        records["ac_line_status"] = _unknown(
            "Windows reported an unknown AC line state",
            source=source,
            method=method,
        )
    else:
        records["ac_line_status"] = _unavailable(
            "power probe returned an invalid AC line state",
            source=source,
            method=method,
        )

    battery_present = raw.get("battery_present")
    if isinstance(battery_present, bool):
        records["battery_present"] = _available(
            battery_present, source=source, method=method
        )
    else:
        records["battery_present"] = _unavailable(
            "Windows did not report whether a battery is present",
            source=source,
            method=method,
        )

    battery_status = raw.get("battery_status")
    if isinstance(battery_status, str) and battery_status != "unknown":
        records["battery_status"] = _available(
            battery_status, source=source, method=method
        )
    elif battery_status == "unknown":
        records["battery_status"] = _unknown(
            "Windows reported an unknown battery state",
            source=source,
            method=method,
        )
    else:
        records["battery_status"] = _unavailable(
            "power probe returned an invalid battery state",
            source=source,
            method=method,
        )

    battery_percent = raw.get("battery_life_percent")
    if (
        not isinstance(battery_percent, bool)
        and isinstance(battery_percent, int)
        and 0 <= battery_percent <= 100
    ):
        records["battery_life_percent"] = _available(
            battery_percent, source=source, method=method, unit="percent"
        )
    else:
        records["battery_life_percent"] = _unavailable(
            "Windows did not report a usable battery percentage",
            source=source,
            method=method,
            unit="percent",
        )

    battery_seconds = raw.get("battery_life_seconds")
    if (
        not isinstance(battery_seconds, bool)
        and isinstance(battery_seconds, int)
        and battery_seconds >= 0
    ):
        records["battery_life_seconds"] = _available(
            battery_seconds, source=source, method=method, unit="seconds"
        )
    else:
        records["battery_life_seconds"] = _unavailable(
            "Windows did not report a usable battery runtime",
            source=source,
            method=method,
            unit="seconds",
        )
    return records


def _network_section() -> dict[str, dict[str, Any]]:
    reason = "Connectivity was not probed; capability collection performs no external network requests."
    return {
        "connectivity": _unknown(
            reason,
            source="worker.collection_policy",
            method="no_external_network_probe",
        ),
        "external_probe_performed": _available(
            False,
            source="worker.collection_policy",
            method="no_external_network_probe",
        ),
    }


def _load_section(
    probes: CapabilityProbes,
    *,
    sample_interval_seconds: float,
) -> dict[str, dict[str, Any]]:
    source = "windows.kernel32"
    method = "GetSystemTimes"
    probe = probes.system_times or _probe_windows_system_times
    try:
        first = probe()
        if sample_interval_seconds > 0:
            time.sleep(sample_interval_seconds)
        second = probe()
    except Exception as exc:
        return {
            "cpu_percent": _unavailable(
                _failure_reason(exc), source=source, method=method, unit="percent"
            )
        }

    try:
        idle_before, kernel_before, user_before = first
        idle_after, kernel_after, user_after = second
        idle_delta = int(idle_after) - int(idle_before)
        kernel_delta = int(kernel_after) - int(kernel_before)
        user_delta = int(user_after) - int(user_before)
        total_delta = kernel_delta + user_delta
        if total_delta <= 0 or idle_delta < 0:
            raise ProbeUnavailable("Windows CPU time counters did not advance")
        load_percent = max(0.0, min(100.0, (total_delta - idle_delta) * 100.0 / total_delta))
    except Exception as exc:
        return {
            "cpu_percent": _unavailable(
                _failure_reason(exc), source=source, method=method, unit="percent"
            )
        }
    return {
        "cpu_percent": _available(
            round(load_percent, 3),
            source=source,
            method=method,
            unit="percent",
            detail=f"counter delta over {sample_interval_seconds:.3f} seconds",
        )
    }


def _thermal_section() -> dict[str, dict[str, Any]]:
    return {
        "temperature_celsius": _unavailable(
            "No trusted thermal sensor observation was collected",
            source="worker.collection_policy",
            method="not_observed",
            unit="celsius",
        )
    }


def _disk_section(
    probes: CapabilityProbes,
    *,
    disk_path: Path,
) -> dict[str, dict[str, Any]]:
    source = "python.shutil"
    method = "disk_usage"
    detail = str(disk_path)
    try:
        if probes.disk_usage is None:
            raw = _default_disk_usage(disk_path)
        else:
            raw = probes.disk_usage()
        if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)):
            raise ProbeUnavailable("disk probe did not return a usage tuple")
        if len(raw) != 3:
            raise ProbeUnavailable("disk probe returned an invalid usage tuple")
        total, used, free = (int(value) for value in raw)
        if total < 0 or used < 0 or free < 0:
            raise ProbeUnavailable("disk probe returned a negative byte count")
        if total == 0:
            raise ProbeUnavailable("disk probe reported a zero-byte volume")
    except Exception as exc:
        reason = _failure_reason(exc)
        return {
            "path": _available(
                str(disk_path), source="worker.configuration", method="selected_path"
            ),
            "total_bytes": _unavailable(
                reason, source=source, method=method, unit="bytes", detail=detail
            ),
            "used_bytes": _unavailable(
                reason, source=source, method=method, unit="bytes", detail=detail
            ),
            "free_bytes": _unavailable(
                reason, source=source, method=method, unit="bytes", detail=detail
            ),
            "used_percent": _unavailable(
                reason, source=source, method=method, unit="percent", detail=detail
            ),
        }

    return {
        "path": _available(
            str(disk_path), source="worker.configuration", method="selected_path"
        ),
        "total_bytes": _available(
            total, source=source, method=method, unit="bytes", detail=detail
        ),
        "used_bytes": _available(
            used, source=source, method=method, unit="bytes", detail=detail
        ),
        "free_bytes": _available(
            free, source=source, method=method, unit="bytes", detail=detail
        ),
        "used_percent": _available(
            round(used * 100.0 / total, 3),
            source=source,
            method=method,
            unit="percent",
            detail=detail,
        ),
    }


def _normalize_timestamp(value: datetime, *, name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _format_timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def collect_capability_snapshot(
    *,
    observed_at: datetime | None = None,
    expires_at: datetime | None = None,
    ttl_seconds: int = DEFAULT_CAPABILITY_TTL_SECONDS,
    probes: CapabilityProbes | None = None,
    disk_path: str | os.PathLike[str] | None = None,
    cpu_load_sample_interval_seconds: float = DEFAULT_CPU_LOAD_SAMPLE_INTERVAL_SECONDS,
) -> CapabilitySnapshot:
    """Collect a versioned worker capability snapshot.

    The returned mapping contains JSON-compatible values only.  Hardware
    values use ``available``, ``unavailable``, or ``unknown`` records with
    provenance and a reason whenever no value is available.
    """

    if cpu_load_sample_interval_seconds < 0:
        raise ValueError("cpu_load_sample_interval_seconds must not be negative")
    observed = _normalize_timestamp(observed_at or datetime.now(UTC), name="observed_at")
    if expires_at is None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        expiry = observed + timedelta(seconds=ttl_seconds)
    else:
        expiry = _normalize_timestamp(expires_at, name="expires_at")
    if expiry <= observed:
        raise ValueError("expires_at must be later than observed_at")
    if (expiry - observed).total_seconds() > MAX_CAPABILITY_TTL_SECONDS:
        raise ValueError("capability TTL must not exceed 24 hours")

    active_probes = probes or CapabilityProbes()
    selected_disk_path = Path(disk_path).expanduser() if disk_path is not None else Path.cwd()

    snapshot: CapabilitySnapshot = {
        "schema_version": CAPABILITY_SCHEMA_VERSION,
        "observed_at": _format_timestamp(observed),
        "expires_at": _format_timestamp(expiry),
        "worker_software_version": WORKER_SOFTWARE_VERSION,
        "cpu": _cpu_section(active_probes),
        "ram": _ram_section(active_probes),
        "gpu": _gpu_section(active_probes),
        "runtime": _runtime_section(),
        "power": _power_section(active_probes),
        "network": _network_section(),
        "load": _load_section(
            active_probes,
            sample_interval_seconds=cpu_load_sample_interval_seconds,
        ),
        "thermal": _thermal_section(),
        "disk": _disk_section(active_probes, disk_path=selected_disk_path),
        "handlers": handler_manifest(),
    }
    return snapshot


build_capability_snapshot = collect_capability_snapshot
