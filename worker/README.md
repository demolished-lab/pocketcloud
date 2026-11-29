# PocketCloud portable worker

`pocketcloud_worker` is the portable worker runtime. It is separate from the
short-lived phone/laptop pairing host and does not import the POSIX-only
Termux phone CLI.

## Current scope

The first distributed vertical slice provides:

- a worker-owned SQLite database and artifact-ready state directory;
- checksummed, project-owned migrations;
- truthful, versioned capability snapshots for CPU, RAM, GPU/VRAM, runtime,
  power, network, load, thermal, disk, and registered handlers;
- durable receipt-before-execution and result-before-report ordering;
- persistent authenticated session records, monotonic sequences, exact-envelope
  replay protection, leases, fencing epochs, heartbeats, contiguous
  checkpoints, and durable acknowledgements;
- atomic inbound receipt and assignment/event application, including rollback of
  receipt, inbox, domain state, and lease-watermark changes on failure;
- durable per-job/per-worker lease-epoch watermarks, upgraded safely by
  migration `0004`;
- execution-time watermark validation and a locally applied reconciliation
  marker as prerequisites for replacement execution;
- durable quarantine for interrupted, expired, or authority-reconciled work,
  including protection against a stale executor overwriting the quarantine;
- a deterministic `self_test.v1` handler and no arbitrary shell endpoint.

The current host slice drives the protocol directly. The worker owns its
local database and stores raw directional session keys in that protected local
store; an OS-keystore-backed secret store is future hardening. Encrypted
real-LAN transport, native Android session integration, and physical
phone/laptop validation remain open.

## Capability discovery

The collector uses local Windows APIs when available and a fixed
`nvidia-smi` query for NVIDIA devices. It performs no external network probe.
Each value is one of:

- `available`, with a value, unit, source, and method;
- `unknown`, with a reason and provenance;
- `unavailable`, with a reason and provenance.

A missing GPU, thermal sensor, power signal, or load observation is never
converted into a healthy-looking zero.

## Commands

After installing the project distribution:

```powershell
pocketcloud-worker capabilities --worker-id my-laptop
pocketcloud-worker init-db --state-dir "$env:LOCALAPPDATA\PocketCloud\worker" --worker-id my-laptop
pocketcloud-worker status --state-dir "$env:LOCALAPPDATA\PocketCloud\worker" --worker-id my-laptop
pocketcloud-worker publish-capability --state-dir "$env:LOCALAPPDATA\PocketCloud\worker" --worker-id my-laptop
```

`capabilities` is read-only. `init-db` creates only the worker-local database.
`publish-capability` appends a signed-session-ready capability event to the
local transactional outbox; a configured trusted session is still required
before that event can be sent to a phone authority.

## Security boundary

The worker executes only handlers in its local registry. The current registry
contains the deterministic, side-effect-free `self_test.v1` handler. There is
no command string, shell, remote-code, or provider-bypass execution path.
