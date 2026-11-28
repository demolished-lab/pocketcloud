from __future__ import annotations

import copy
import json
import sys
import unittest
from datetime import UTC, datetime
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
WORKER_PATH = str(REPOSITORY_ROOT / "worker")
try:
    from pocketcloud_worker import capabilities
except ModuleNotFoundError:
    if WORKER_PATH not in sys.path:
        sys.path.insert(0, WORKER_PATH)
    from pocketcloud_worker import capabilities
from pocketcloud_worker.capabilities import (
    CAPABILITY_SCHEMA_VERSION,
    CapabilityProbes,
    ProbeUnavailable,
    canonical_json_text,
    collect_capability_snapshot,
    snapshot_checksum,
)
from pocketcloud_worker.handlers import (
    HandlerNotRegisteredError,
    HandlerValidationError,
    SELF_TEST_DESCRIPTOR,
    execute,
    execute_handler,
    handler_manifest,
    registered_handler_ids,
    validate_self_test_payload,
)

OBSERVED_AT = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


class SequenceSystemTimes:
    def __init__(self, samples: list[tuple[int, int, int]]) -> None:
        self._samples = iter(samples)
        self.calls = 0

    def __call__(self) -> tuple[int, int, int]:
        self.calls += 1
        return next(self._samples)


def complete_probes() -> CapabilityProbes:
    return CapabilityProbes(
        cpu_model=lambda: "Test Windows CPU",
        logical_cpu_count=lambda: 8,
        physical_cpu_count=lambda: 4,
        memory_status=lambda: {
            "total_bytes": 16 * 1024**3,
            "available_bytes": 8 * 1024**3,
            "load_percent": 50,
        },
        power_status=lambda: {
            "ac_line_status": "online",
            "battery_present": True,
            "battery_status": "charging",
            "battery_life_percent": 80,
            "battery_life_seconds": 3600,
        },
        system_times=SequenceSystemTimes([(100, 200, 300), (110, 210, 330)]),
        disk_usage=lambda: (1000, 400, 600),
        nvidia_gpus=lambda: [
            {
                "name": "Test NVIDIA GPU",
                "driver_version": "999.99",
                "vram_mebibytes": 6144,
            }
        ],
    )


def fixed_snapshot(probes: CapabilityProbes | None = None):
    return collect_capability_snapshot(
        observed_at=OBSERVED_AT,
        ttl_seconds=60,
        probes=probes or complete_probes(),
        disk_path="C:\\worker-disk",
        cpu_load_sample_interval_seconds=0,
    )


class WorkerCapabilityTests(unittest.TestCase):
    def test_snapshot_is_versioned_and_contains_explicit_capability_sections(self) -> None:
        snapshot = fixed_snapshot()

        self.assertEqual(snapshot["schema_version"], CAPABILITY_SCHEMA_VERSION)
        self.assertEqual(snapshot["observed_at"], "2026-01-02T03:04:05.000Z")
        self.assertEqual(snapshot["expires_at"], "2026-01-02T03:05:05.000Z")
        self.assertEqual(snapshot["worker_software_version"], capabilities.WORKER_SOFTWARE_VERSION)
        for section in (
            "cpu",
            "ram",
            "gpu",
            "runtime",
            "power",
            "network",
            "load",
            "thermal",
            "disk",
            "handlers",
        ):
            self.assertIn(section, snapshot)

        self.assertEqual(snapshot["cpu"]["model"]["value"], "Test Windows CPU")
        self.assertEqual(snapshot["cpu"]["logical_cores"]["value"], 8)
        self.assertEqual(snapshot["cpu"]["physical_cores"]["value"], 4)
        self.assertEqual(snapshot["ram"]["total_bytes"]["value"], 16 * 1024**3)
        self.assertEqual(snapshot["gpu"]["driver_version"]["value"], "999.99")
        self.assertEqual(snapshot["gpu"]["vram_total_bytes"]["value"], 6144 * 1024**2)
        self.assertEqual(snapshot["power"]["ac_line_status"]["value"], "online")
        self.assertEqual(snapshot["load"]["cpu_percent"]["value"], 75.0)
        self.assertEqual(snapshot["disk"]["free_bytes"]["value"], 600)
        self.assertEqual(len(snapshot["handlers"]), 1)
        self.assertEqual(snapshot["handlers"][0]["handler_id"], "self_test.v1")

        def assert_explicit_records(value: object) -> None:
            if isinstance(value, dict):
                if "availability" in value:
                    self.assertIn(value["availability"], {"available", "unavailable", "unknown"})
                    self.assertIn("value", value)
                    self.assertIn("reason", value)
                    self.assertIn("provenance", value)
                    self.assertIn("source", value["provenance"])
                    self.assertIn("method", value["provenance"])
                for child in value.values():
                    assert_explicit_records(child)
            elif isinstance(value, list):
                for child in value:
                    assert_explicit_records(child)

        assert_explicit_records(snapshot)

    def test_failed_and_not_probed_values_remain_explicitly_unavailable(self) -> None:
        def unavailable() -> None:
            raise ProbeUnavailable("probe source unavailable")

        snapshot = fixed_snapshot(
            CapabilityProbes(
                cpu_model=unavailable,
                logical_cpu_count=lambda: 8,
                physical_cpu_count=unavailable,
                memory_status=unavailable,
                power_status=unavailable,
                system_times=unavailable,
                disk_usage=unavailable,
                nvidia_gpus=unavailable,
            )
        )

        self.assertEqual(snapshot["cpu"]["model"]["availability"], "unavailable")
        self.assertIsNone(snapshot["cpu"]["model"]["value"])
        self.assertIn("probe source unavailable", snapshot["cpu"]["model"]["reason"])
        self.assertEqual(snapshot["ram"]["total_bytes"]["availability"], "unavailable")
        self.assertIsNone(snapshot["ram"]["total_bytes"]["value"])
        self.assertEqual(snapshot["gpu"]["devices"]["availability"], "unavailable")
        self.assertIsNone(snapshot["gpu"]["vram_total_bytes"]["value"])
        self.assertEqual(snapshot["power"]["battery_present"]["availability"], "unavailable")
        self.assertEqual(snapshot["load"]["cpu_percent"]["availability"], "unavailable")
        self.assertEqual(snapshot["disk"]["total_bytes"]["availability"], "unavailable")

        self.assertEqual(snapshot["thermal"]["temperature_celsius"]["availability"], "unavailable")
        self.assertIsNone(snapshot["thermal"]["temperature_celsius"]["value"])
        self.assertTrue(snapshot["thermal"]["temperature_celsius"]["reason"])
        self.assertEqual(snapshot["network"]["connectivity"]["availability"], "unknown")
        self.assertIsNone(snapshot["network"]["connectivity"]["value"])
        self.assertFalse(snapshot["network"]["external_probe_performed"]["value"])

    def test_canonical_json_and_checksum_are_stable(self) -> None:
        first = fixed_snapshot()
        second = fixed_snapshot()

        self.assertEqual(canonical_json_text(first), canonical_json_text(second))
        self.assertEqual(snapshot_checksum(first), snapshot_checksum(second))
        self.assertEqual(len(snapshot_checksum(first)), 64)
        self.assertRegex(snapshot_checksum(first), r"^[0-9a-f]{64}$")

        reordered = dict(reversed(list(first.items())))
        self.assertEqual(canonical_json_text(first), canonical_json_text(reordered))
        self.assertEqual(snapshot_checksum(first), snapshot_checksum(reordered))

        changed = copy.deepcopy(first)
        changed["cpu"]["logical_cores"]["value"] = 9
        self.assertNotEqual(snapshot_checksum(first), snapshot_checksum(changed))
        with self.assertRaises(ValueError):
            canonical_json_text({"invalid": float("nan")})

    def test_nvidia_smi_uses_a_fixed_argv_without_command_interpretation(self) -> None:
        completed = CompletedProcess(
            args=["nvidia-smi"],
            returncode=0,
            stdout="Test NVIDIA GPU, 999.99, 6144\n",
            stderr="",
        )
        with (
            patch.object(capabilities.shutil, "which", return_value="C:\\nvidia-smi.exe"),
            patch.object(capabilities.subprocess, "run", return_value=completed) as run,
        ):
            devices = capabilities._probe_nvidia_gpus()

        self.assertEqual(
            devices,
            [
                {
                    "name": "Test NVIDIA GPU",
                    "driver_version": "999.99",
                    "vram_mebibytes": 6144,
                }
            ],
        )
        command = run.call_args.args[0]
        self.assertEqual(
            command,
            [
                "C:\\nvidia-smi.exe",
                "--query-gpu=name,driver_version,memory.total",
                "--format=csv,noheader,nounits",
            ],
        )
        self.assertFalse(run.call_args.kwargs["shell"])
        self.assertEqual(run.call_args.kwargs["timeout"], capabilities.NVIDIA_SMI_TIMEOUT_SECONDS)

    def test_self_test_handler_payload_validation_is_strict(self) -> None:
        self.assertEqual(validate_self_test_payload({"message": "  hello  "}), {"message": "hello"})
        self.assertEqual(
            execute({"message": "hello"}),
            {"handler": "self_test.v1", "echo": "hello"},
        )
        self.assertEqual(
            execute_handler("self_test.v1", {"message": "hello"}),
            {"handler": "self_test.v1", "echo": "hello"},
        )

        invalid_payloads = [
            None,
            [],
            "hello",
            {},
            {"other": "hello"},
            {"message": "hello", "extra": True},
            {"message": 42},
            {"message": True},
            {"message": ""},
            {"message": "   "},
            {"message": "x" * 257},
        ]
        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(HandlerValidationError):
                    validate_self_test_payload(payload)
                with self.assertRaises(ValueError):
                    execute(payload)

        with self.assertRaises(HandlerNotRegisteredError):
            execute_handler("not.registered", {"message": "hello"})

    def test_manifest_contains_only_the_safe_self_test_handler(self) -> None:
        self.assertEqual(registered_handler_ids(), ("self_test.v1",))
        self.assertEqual(len(handler_manifest()), 1)
        descriptor = handler_manifest()[0]
        self.assertEqual(descriptor["handler_id"], "self_test.v1")
        self.assertEqual(descriptor["payload_schema_version"], "1")
        self.assertTrue(descriptor["deterministic"])
        self.assertTrue(descriptor["side_effect_free"])
        self.assertEqual(SELF_TEST_DESCRIPTOR.handler_id, "self_test.v1")
        self.assertEqual(SELF_TEST_DESCRIPTOR.version, "1")
        self.assertEqual(SELF_TEST_DESCRIPTOR.payload_schema_version, "1")
        json.dumps(handler_manifest())


if __name__ == "__main__":
    unittest.main(verbosity=2)
