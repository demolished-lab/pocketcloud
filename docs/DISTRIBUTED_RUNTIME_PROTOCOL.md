# PocketCloud Distributed Runtime Protocol

**Status:** Committed, pushed, and host-tested vertical slice; real phone/laptop LAN validation remains open.

## Scope

The distributed protocol carries assignments and worker events between a phone-authoritative coordinator and trusted workers. It is deliberately separate from the user-visible pairing bootstrap and from Android or Windows APIs.

The implementation in `runtime/pocketcloud/distributed/` provides:

- versioned, canonical JSON envelopes;
- directional HMAC-SHA256 session credentials;
- monotonic per-direction sequence numbers and a durable exact-envelope replay ledger;
- per-device durable trust, session, assignment, attempt, checkpoint, event, outbox, inbox, cursor, and lease-watermark records;
- phone-owned desired state and assignment;
- atomic assignment-event and exact session-envelope persistence;
- atomic inbound receipt advancement with event or assignment application;
- fenced leases, durable per-worker lease-epoch watermarks, and stale-epoch rejection;
- worker receipt-before-execution and result-before-report ordering;
- durable result checksums and acknowledgements;
- explicit quarantine of uncertain interrupted, failed, expired, or reconciled work;
- an event-based outbox/inbox model with idempotent event IDs, full-event checksums, and monotonic remote origin sequences.

SQLAlchemy sessions distinguish read-only access from explicit write transactions. Read-only sessions use a deferred transaction and remain concurrent; explicit writers acquire SQLite's writer reservation before their first read, avoiding SQLite's read-to-write upgrade deadlock while retaining the configured busy timeout.

It does **not** yet provide:

- a public or unauthenticated job-dispatch endpoint;
- encrypted real-LAN transport;
- service discovery or a background relay/transport;
- native Android pairing/session integration;
- Android control-centre actions;
- integration with the phone runtime's storage-admission and long-running production scheduler;
- arbitrary remote shell or unrestricted provider execution;
- physical phone, laptop, GPU, power, sleep, or OEM evidence.

## Authority

The phone is the logical authority. It persists desired state before exposing an assignment. Workers never self-assign phone-owned work. A worker may finish an already-authorized lease and buffer its result while the authority is unavailable.

The current host slice treats the Termux runtime as the canonical phone-side state owner. The Android application remains a control client and lifecycle supervisor.

## Envelope

Every authenticated message has this exact outer shape:

```json
{
  "v": 1,
  "kind": "assignment",
  "sender_device_id": "phone-authority",
  "session_id": "session-uuid",
  "sequence": 1,
  "sent_at": 1760000000,
  "body": {},
  "body_sha256": "64-lowercase-hex-characters",
  "signature": "64-lowercase-hex-characters"
}
```

The body digest covers canonical JSON with sorted keys, no insignificant whitespace, UTF-8, and rejected non-finite numbers. The signature covers the protocol version, kind, sender, session, sequence, timestamp, and body digest.

A receiver rejects malformed fields, an invalid body digest, an invalid signature, a revoked/expired session, a non-trusted peer, and a sequence gap. The durable replay ledger hashes the complete authenticated envelope, not only its body. An exact envelope replay is reported as a duplicate; re-use of a sequence with a different body, kind, timestamp, or signature is rejected.

The envelope kind is derived from the signed event type at the outbound persistence boundary: `assignment.issued` uses `assignment`, and every other event uses `event`. A persisted envelope whose kind disagrees with its body is rejected. Production signing must persist the exact signed envelope in the same transaction that advances the outbound sequence; detached signing and detached inbound receipt advancement are forbidden because either can strand a sequence without recoverable state.

## Session establishment

After the existing explicit phone/laptop pairing approval, each side creates independent directional keys. The current host slice persists the raw random directional keys in each device-owned protected local database and uses those bytes directly as the HMAC keys. Hashing a key and using the digest as the HMAC key would not protect the signing key from a database disclosure, so the protocol does not use that design. A session record stores independent send and receive sequence counters.

Revoking a peer revokes its trust grant and active sessions. Re-pairing or key rotation must create a new session and does not silently reuse an old credential. Moving the raw session keys into an Android Keystore or equivalent OS-backed secret store remains future hardening.

The HMAC layer authenticates and protects integrity. A production network transport must additionally use TLS or an equivalent protected channel for confidentiality.

## Assignment lifecycle

```text
phone: pending
  -> assigned (lease id + epoch N issued)
  -> running (worker receipt observed)
  -> completed (result checksum accepted and acknowledged)

lease expiry -> needs_reconciliation
explicit safe retry -> assigned (epoch N+1)
```

The phone increments the fencing epoch for every new lease. The assignment state change, `assignment.issued` domain event, and its exact signed session envelope are committed in one SQLite transaction; a failure cannot leave an event that the worker would receive with the wrong envelope kind. Inbound session verification, receipt-ledger advancement, and the corresponding event or assignment application also commit in one caller-owned transaction. If application fails, the receipt and sequence head roll back, leaving the exact envelope available for retry. A completion is accepted only when its job, assignment, worker, lease ID, epoch, aggregate ID, and aggregate version match the current authoritative lease. A result completed after its lease expiry is rejected unless the authority has explicitly reconciled the uncertainty.

Each worker durably records the highest lease epoch it has committed for each job, bound to the exact assignment ID and lease ID. A lower epoch is stale; an equal epoch is accepted only for the exact same assignment and lease, and any other equal-epoch context is a conflict. Migration `0004` backfills this watermark from pre-existing worker attempts without lowering a newer committed value. Execution rechecks that the assignment is still the worker's current watermark before invoking a handler.

Expiry first moves the job to `needs_reconciliation`. A replacement lease requires an explicit reconciliation decision and a higher fencing epoch. The reconciliation binds the actual prior assignment, worker, lease, and epoch. Expiry, reconciliation, and replacement retain origin/session order, including when credentials rotate. The worker durably quarantines the superseded attempt before accepting or executing the replacement; a reconciliation that has only been authenticated but not applied is not sufficient.

## Worker ordering

The worker must follow this order:

1. persist the assignment and receipt;
2. execute only the registered handler named by the assignment;
3. persist the result and SHA-256 checksum;
4. append the completion event to the transactional outbox;
5. report the event;
6. persist the authority acknowledgement.

After a worker restart, an attempt still marked running/received/executing is changed to `needs_reconciliation`. It is not automatically executed again. A stale executor that resumes after this quarantine cannot overwrite the attempt with a completed or failed result. Immediately before claiming a handler, the worker revalidates that its durable lease watermark exactly matches the assignment ID, lease ID, and epoch. A replacement additionally requires a durably applied reconciliation event and inbox marker bound to the actual prior attempt. Checkpoint sequences are contiguous; a missing sequence is rejected rather than treated as a resumable checkpoint chain.

A heartbeat extends both the authority lease and the worker-local copy of that lease. The authority independently validates the current epoch before extending its copy; if it rejects the heartbeat, only the authority's fencing decision remains authoritative and a later result is rejected.

## Result acknowledgement

The phone validates the lease and recomputes the canonical result checksum before acknowledgement. The acknowledgement is itself a durable event. A result can be delivered again after reconnect; the event ID and inbox make that replay harmless.

## Event synchronization

Each device appends domain events transactionally with its state change and writes an outbox row. Every event has:

- a globally unique event ID;
- origin device ID;
- monotonic origin sequence;
- event type;
- aggregate ID and version;
- canonical payload;
- checksum over the complete event identity;
- creation time.

For assignment lifecycle events, the aggregate ID is the assignment ID and the aggregate version is the fencing lease epoch. `origin_sequence` is the event-ordering sequence; it is not interchangeable with the lease epoch. Capability events use the worker device ID as their aggregate, and job creation uses the job ID. Receivers require assignment aggregate metadata to match the event payload and current lease.

The receiver persists an inbox row before applying the event. Re-delivery of the same event ID and content is idempotent; reuse of an event ID with different content is rejected. Remote origin sequences must increase monotonically. The protocol stores peer cursors, while the host slice currently relies on session sequence continuity for immediate delivery. Bounded replay and explicit gap resynchronization are required before exposing the event stream across a real network.

## Capability snapshots

Workers publish versioned snapshots containing observed CPU, RAM, GPU/VRAM, runtime, power, network, load, thermal, disk, and handler information. Every value carries availability and provenance. Unknown or unavailable values are never converted into healthy-looking zero values.

A capability snapshot expires. The phone refuses to issue an assignment to a worker without a current capability record.

## Current host acceptance tests

The platform-neutral tests prove:

- the phone persists pending work with no worker present;
- Stage 1 restart reconciliation does not resurrect distributed pending work;
- a worker persists receipt, result, checksum, and acknowledgement state;
- duplicate assignment delivery does not execute twice;
- assignment state, event, and exact envelope persistence is atomic;
- a worker restart preserves a completed but unacknowledged result;
- an interrupted attempt is quarantined rather than replayed;
- a stale executor cannot overwrite a reconciliation quarantine;
- an expired lease can be explicitly failed over with a higher epoch;
- expiry and reconciliation events quarantine the worker attempt;
- heartbeat, checkpoint, deadline, and aggregate-binding rules fail closed;
- a stale worker cannot commit its old-epoch result;
- remote origin sequences cannot move backwards;
- tampering, sequence/body/kind reuse, and revocation are rejected.

These are host software tests, not physical phone/laptop evidence.
