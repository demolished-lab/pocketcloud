"""Command-line interface for the portable PocketCloud worker."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .capabilities import canonical_json_text, collect_capability_snapshot, snapshot_checksum


def default_state_dir() -> Path:
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data) / "PocketCloud" / "worker"
    return Path.home() / ".local" / "share" / "pocketcloud-worker"


def _print_json(value: object) -> None:
    sys.stdout.write(canonical_json_text(value) + "\n")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pocketcloud-worker",
        description="Portable PocketCloud worker (registered handlers only)",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    capabilities = subparsers.add_parser(
        "capabilities", help="print a truthful local capability snapshot"
    )
    capabilities.add_argument("--worker-id", default=None)
    capabilities.add_argument("--ttl-seconds", type=int, default=60)

    init_db = subparsers.add_parser(
        "init-db", help="create the worker-local database and apply migrations"
    )
    init_db.add_argument("--state-dir", default=None)
    init_db.add_argument("--worker-id", default=None)
    init_db.add_argument("--worker-name", default=None)

    status = subparsers.add_parser("status", help="show local worker state")
    status.add_argument("--state-dir", default=None)
    status.add_argument("--worker-id", default=None)
    status.add_argument("--worker-name", default=None)

    publish = subparsers.add_parser(
        "publish-capability",
        help="persist a capability event in the worker-local outbox",
    )
    publish.add_argument("--state-dir", default=None)
    publish.add_argument("--worker-id", default=None)
    publish.add_argument("--worker-name", default=None)
    publish.add_argument("--ttl-seconds", type=int, default=60)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "capabilities":
        snapshot = collect_capability_snapshot(ttl_seconds=args.ttl_seconds)
        _print_json(
            {
                "worker_id": args.worker_id,
                "snapshot": snapshot,
                "snapshot_sha256": snapshot_checksum(snapshot),
            }
        )
        return 0

    state_dir = Path(args.state_dir) if args.state_dir else default_state_dir()
    from .runtime import WorkerRuntime

    runtime = WorkerRuntime(
        state_dir,
        worker_id=args.worker_id,
        worker_name=args.worker_name,
    )
    try:
        if args.command == "init-db":
            runtime.initialize()
            _print_json(runtime.status())
            return 0
        if args.command == "status":
            runtime.initialize(reconcile_interrupted=False, exclusive=False)
            _print_json(runtime.status())
            return 0
        if args.command == "publish-capability":
            runtime.initialize(reconcile_interrupted=False, exclusive=False)
            _print_json(
                runtime.publish_capability(ttl_seconds=args.ttl_seconds)
            )
            return 0
    finally:
        runtime.close()
    parser.error("unsupported command")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
