# Decision Log

## D-001 — Stage-gated implementation

**Status:** Accepted from the supplied engineering brief. Stage 1 scope was approved by the user on 2026-11-02 with “continue”; Stage 2 scope was explicitly requested on 2026-11-02. Work proceeds only within reviewed stage boundaries. Stage 1 and Stage 2 target-hardware gates remain open until their respective phone/laptop evidence is collected.

## D-002 — Phone is the authority, not a single executor

**Status:** Accepted. The phone owns identity, desired state and assignment. A worker may finish an already-authorized lease and buffer a result during phone downtime, but does not assign new phone-owned jobs.

## D-003 — Rootless, local-first runtime

**Status:** Accepted and enforced in the Stage 1 host implementation. No root/exploit/system changes, mandatory hosted control plane, paid relay/API, or public admin endpoint. Each device owns its own local data store.

## D-004 — Approved handlers only

**Status:** Accepted and implemented for Stage 1. Registered handler IDs and strict payloads only; no arbitrary shell API or claim of strong isolation. The only current handler is deterministic `self_test.v1`. PRoot is not a VM/security boundary.

## D-005 — Delivery model

**Status:** Accepted. At-least-once delivery, persisted receipts/results, idempotency/deduplication, leases/fencing and explicit reconciliation. No universal exactly-once claim. Stage 1 quarantines unfinished jobs instead of replaying them.

## D-006 — Portable Stage 1 dependency set

**Status:** Revised and implemented. Direct pins are Starlette 1.10.0, Uvicorn 0.54.0 and SQLAlchemy 2.1.6. FastAPI/Pydantic Core and Alembic/Mako were removed from the runtime dependency path. A clean Linux environment resolves eight exact packages; an Android arm64 CPython 3.12 binary-only wheel resolution passed for the separate Termux lock. This is not a Termux-device test; device Python tags and install behavior remain open.

## D-007 — Repository license

**Status:** Accepted and implemented. The user chose MIT on 2026-11-02. See the repository `LICENSE` file; third-party components retain their own licenses.

## D-008 — Exclusive runtime ownership and protected storage

**Status:** Accepted and implemented on the Linux host. Refuse UID 0; require a dedicated child directory beneath the current user's home and reject the home directory itself before permission changes; verify owner/private modes; use one advisory runtime lock before migration/recovery so concurrent startup cannot quarantine live work. Operators must keep state on local app-private storage; the runtime does not reliably fingerprint every filesystem/mount type.

## D-009 — Storage admission, never auto-prune

**Status:** Accepted and implemented for Stage 1 submissions. Default to a configurable 64 MiB SQLite footprint cap and 8 MiB free-space reserve; reject new work before persistence when capacity is insufficient. Never silently delete active or unresolved state. Backup, restore and retention management remain future work.

## D-010 — Checksummed project-owned SQLite migrations

**Status:** Accepted and implemented. Stage 1 applies immutable numbered SQL migrations with SHA-256 checksums and refuses modified applied migrations or schema gaps. This avoids shipping Alembic/Mako into the Termux runtime; the migration runner is intentionally small and must remain covered by tampering tests.

## D-011 — User-started, visible Android supervisor

**Status:** Accepted for the Stage 2 foundation. Start only from a visible user action; declare an appropriate foreground-service type; provide a persistent notification and explicit Stop; consume Termux 0.109+ one-shot result callbacks and remove the Stop notification only after exit code zero. Do not add boot auto-start, hidden persistence, arbitrary shell input, or an uptime guarantee. Android `specialUse`/distribution policy and target-device lifecycle behavior remain open gates.

## D-012 — Pairing is bootstrap, not remote execution

**Status:** Accepted for protocol v1. Use a five-minute one-use QR token, TLS SPKI pin, Android Keystore P-256 phone proof-of-possession, and explicit phone/laptop approval. The pairing endpoint only records a public phone key; no remote shell or job-dispatch endpoint is included. See `docs/PAIRING_PROTOCOL.md`.

## D-013 — Reproducible and pinned CI actions

**Status:** Implemented and verified in hosted CI run [41660601371](https://github.com/demolished-lab/pocketcloud/actions/runs/41660601371). Use full commit SHAs, with version comments, for GitHub Actions and pin stable runner labels to `ubuntu-24.04` and `windows-2025`. The SHAs were resolved from the official release refs: [checkout v7.0.1](https://github.com/actions/checkout/releases/tag/v7.0.1), [setup-python v7.0.0](https://github.com/actions/setup-python/releases/tag/v7.0.0), [setup-java v6.0.1](https://github.com/actions/setup-java/releases/tag/v6.0.1), [upload-artifact v7.0.1](https://github.com/actions/upload-artifact/releases/tag/v7.0.1), and the existing [setup-android v4](https://github.com/android-actions/setup-android/tree/v4). GitHub recommends full commit SHA pins for immutable action references [security guidance](https://docs.github.com/en/actions/security-for-github-actions/security-guides/security-hardening-for-github-actions); the workflow is configured for weekly GitHub Actions dependency updates. This CI result verifies hosted execution only, not target hardware.

## D-014 — Stage 3 remains gated by Stage 2 device evidence

**Status:** Accepted. `docs/STAGE_3_PLAN.md` is preparation only. Do not implement resource admission/yielding or claim the Stage 3 gate until Stage 2 lifecycle behavior has been tested on the actual phone and target Android/Termux versions are known. Numeric thresholds require device evidence, and no missing signal may be fabricated as healthy.

## D-015 — One canonical phone runtime owns distributed state

**Status:** Accepted for the distributed vertical slice. The Termux Python runtime remains the single canonical owner of phone-side desired state, assignments, leases, attempts, events, and acknowledgements. The native Android application is a control-centre client and visible lifecycle supervisor, not a second authority or a second database owner. A future change that moves authority into the native application requires a new decision and migration plan.

## D-016 — Durable sessions, fenced leases, and explicit reconciliation

**Status:** Accepted and implemented in the platform-neutral host slice. Paired peers use directional HMAC session credentials, monotonic per-direction sequences, and a durable replay ledger. Every assignment has a lease ID and monotonically increasing fencing epoch. Each worker durably records the highest lease epoch it has committed for a job and binds that watermark to the exact assignment and lease. A stale epoch cannot commit a result, and a replacement cannot execute until its prior attempt has been durably reconciled and quarantined locally. Uncertain interrupted work is quarantined as `needs_reconciliation`; it is not replayed blindly. Expiry, reconciliation, and replacement preserve causal order, including across session rotation. Delivery remains at-least-once and never claims universal exactly-once effects.

## D-017 — Android autonomy is bounded by Android

**Status:** Accepted. PocketCloud may recover automatically after ordinary process, network, or runtime interruption when Android permits it, but it must not claim to defeat user force-stop, OEM termination, or universal uptime. The phone remains authoritative and preserves pending work when no worker is available. Physical lifecycle evidence is still required before device claims.

## D-018 — The Windows worker is a separate portable runtime

**Status:** Accepted and implemented in the initial vertical slice. `pocketcloud_worker` is separate from the short-lived pairing host and from the POSIX phone CLI. It owns a local database, publishes truthful versioned capability snapshots, executes only registered handlers, persists receipt before execution and result before reporting, and never exposes arbitrary remote shell execution.

## D-019 — Distributed protocol and transport are separate layers

**Status:** Accepted. Versioned envelopes provide canonical serialization, peer/session authentication, replay detection, and event identity. A production LAN transport must additionally provide confidentiality through TLS or an equivalent protected local channel. Host fault tests may exercise the protocol directly, but they do not establish encrypted real-LAN interoperability or physical phone/laptop behavior.

## D-020 — Raw directional session keys with future OS-keystore hardening

**Status:** Accepted and implemented in the host slice. Each device stores its own raw random directional HMAC key and uses those bytes directly as the key. Persisting only a digest and using that digest as the HMAC key would not protect the signing key from a database disclosure. The device database is local and permission-protected; moving session keys into an Android Keystore or equivalent OS-backed store remains required before a production Android release.

## D-021 — Assignment state, event, and exact envelope are one transaction

**Status:** Accepted and implemented. On the outbound path, an issued lease, its domain event, and its exact persisted session envelope commit together. On the inbound path, session verification/receipt advancement and the corresponding event or assignment application also commit in one caller-owned transaction. A failure may not leave an assignment event that recovery later sends with the wrong envelope kind, consume an authenticated stream head without applying its payload, or partially advance a worker's lease watermark. Session replay identity covers the complete authenticated envelope, not only the body, so sequence reuse with a different kind or timestamp is rejected. Detached signing and detached receipt advancement are forbidden.

## D-022 — Assignment aggregates use lease generations; origin sequences order events

**Status:** Accepted and implemented. Assignment lifecycle events use the assignment ID as aggregate ID and the fencing lease epoch as aggregate version. Receivers bind that metadata to the event payload and current lease. The separate origin sequence is monotonic per sending device and is the event-ordering sequence; it is not a second lease counter.

## D-023 — Uncertainty, expiry, reconciliation, and checkpoints fail closed

**Status:** Accepted and implemented. Stage 1 startup reconciliation does not resurrect distributed pending work. Lease expiry first persists `needs_reconciliation`; a replacement requires an explicit reconciliation decision and a higher epoch. Expiry/reconciliation quarantine the worker attempt, a stale executor cannot overwrite that quarantine, heartbeat extends the worker-local lease, and checkpoint sequences must be contiguous. Immediately before execution, the worker revalidates the exact durable lease watermark and requires the matching reconciliation event and inbox marker to have been applied locally.

## D-024 — SQLite write intent is explicit

**Status:** Accepted and implemented. Read-only SQLAlchemy sessions use deferred transactions and may remain concurrent. Explicit write transactions acquire SQLite's writer reservation before their first read, preventing the read-then-write upgrade deadlock that SQLite cannot resolve with its busy timeout. The shared database remains device-local; this does not introduce a network or shared-SQLite database.

## D-025 — Inbound session receipt and payload application are atomic

**Status:** Accepted and implemented. The authenticated envelope, session receipt/cursor, sequence head, inbox row, domain or assignment state, and any worker lease-watermark change are applied in one caller-owned SQLite transaction. A failed application rolls them back together, leaving the exact envelope available for retry. Exact session-envelope replay is reported independently from an already-applied domain event or non-executed duplicate assignment.

## D-026 — Worker lease watermarks survive upgrades

**Status:** Accepted and implemented. Migration `0003` creates the durable per-job/per-worker lease-epoch watermark table. Immutable migration `0004` backfills watermarks from existing worker attempts without lowering a newer committed value. Rejected applications roll the watermark back, and execution fails closed unless its durable watermark exactly matches the current assignment and lease.

## D-027 — Failover and outbox delivery preserve causal order

**Status:** Accepted and implemented. Expiry, reconciliation, and replacement remain ordered by the authority's origin sequence and session stream even when credentials rotate. A cold or rollback-journal outbox may apply a delivery filter only after an earlier routable envelope has been delivered; it may not skip that envelope. These rules preserve causal failover state without claiming a production transport or bounded replay-resynchronization implementation.
