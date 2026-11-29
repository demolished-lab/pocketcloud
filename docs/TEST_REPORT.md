# Stage 1 and Stage 2 Host Test Report

**Run date:** 2026-11-02. Runtime evidence: Linux x86_64 sandbox, CPython 3.12.3, execution UID 1000, `.venv` installed from `requirements.lock`. Pairing-host evidence: Linux sandbox, CPython 3.12, temporary environment installed from `requirements-pairing.lock`. These are host results, not Android or Windows device results.

## Stage 1 runtime suite

Command:

```sh
PYTHONPATH=runtime .venv/bin/python -m unittest discover -s tests -p 'test_runtime.py' -v
```

Result: **20 tests passed** in 23.416 seconds. Coverage includes liveness/readiness; job persistence and idempotency across restart; changed-payload conflict; interrupted-job quarantine; strict schema, duplicate-key JSON rejection and oversized-body refusal; root, out-of-home and home-itself state-path rejection without permission mutation; single-instance ownership; concurrent capacity admission; 24 parallel identical idempotency submissions producing one persisted job; immutable/checksummed migration replay/tampering rejection; SQLite WAL/foreign-key/busy-timeout/synchronous FULL/page-count; injected page corruption detected by `PRAGMA quick_check`; corrupt database header rejected without changing damaged bytes; fixed supervisor verbs including nonzero outcome and PID-record preservation for an unrelated live PID; and final/parent-symlink, `..` traversal, and PID/temp/log symlink rejection before writing through state paths.

Additional checks passed:

```sh
PYTHONPATH=runtime .venv/bin/python -m compileall -q runtime tests scripts/testing/soak_runtime.py
.venv/bin/python -m pip check
bash -n scripts/termux/run.sh scripts/termux/supervisor.sh
```

## Stage 2 laptop pairing-host suite

Command, after installing the exact pairing lock into a disposable venv:

```sh
python -m unittest discover -s pairing_host/tests -v
```

Result: **17 tests passed** in 0.202 seconds on Linux, and the same current suite passed on hosted Windows CI. Coverage includes exact success schema and public-key-only storage; sanitized approval grant/denial audit events, redaction, private file mode and size cap; invalid signatures, curves and DER; expiry; replay; denial consumption; strict/oversized payloads; duplicate JSON keys; concurrent one-use handling; duplicate identity; corrupt-store fail-closed behavior; private/public address policy; exact-interface binding with wildcard rejection; TLS SAN/invitation contract; shared bidi/Unicode-separator rejection; and a slow TLS handshake test proving another request can proceed in a separate bounded worker. The live listener caps eight workers and applies handshake/header/body timeouts. `compileall` and CLI help checks also passed. Hosted Windows CI does not prove behavior on the user's laptop; physical LAN behavior, Android interoperability and security assurance remain open.

## Android dependency resolution evidence

A fresh binary-only package-index resolution succeeded for all eight versions in `requirements-termux.lock` using Android arm64 CPython 3.12 tags:

```sh
python -m pip download --dest /tmp/pocketcloud-termux-wheelhouse \
  --requirement requirements-termux.lock \
  --platform android_24_arm64_v8a --python-version 312 \
  --implementation cp --abi cp312 --only-binary=:all:
```

The selected set includes Starlette 1.10.0, Uvicorn 0.54.0, SQLAlchemy 2.1.6 and five support packages. This remains package-index evidence only; it does **not** prove actual Termux Python tags, installation, Android filesystem permissions, service behavior, or device power characteristics.

## Read-only target inventory preflight

The new `scripts/testing/target_preflight.py` collector has **eight mocked-ADB unit tests**. They cover one-device selection, ambiguity refusal, explicit selection with serial redaction, bounded fixed-command inventory, missing Termux reporting, emulator-property caveats, oversized output rejection, unauthorized-device refusal, and exclusive private/no-overwrite report creation. The command can be checked from the repository root with:

```sh
PYTHONPATH=runtime .venv/bin/python -m unittest discover -s tests -p 'test_target_preflight.py' -v
python3 scripts/testing/target_preflight.py --help
```

Tests use synthetic ADB responses and do not query or mutate a device. The collector reads only an allowlist of properties plus `/proc/meminfo`, `/data` free space, and the Termux package version. It does not install or launch apps, change settings, stop processes, or invoke root. Its report has `gate_status: not_evaluated`; a complete inventory is not a test pass. See `docs/HARDWARE_SUPPORT_MODEL.md` for the explicit mocks/virtual devices/physical-device evidence levels and the optional development-only REA boundary.

## Android source build attempt

The Android module contains eight Java/JUnit tests, including bidi/Unicode-name rejection and canonical base64url vectors. Local command `./gradlew --no-daemon testDebugUnitTest` was attempted. Gradle stopped before test execution or source compilation with `SDK location not found`; neither `ANDROID_HOME` nor `ANDROID_SDK_ROOT` is configured, no Android SDK is installed, and the sandbox has a Java runtime but no `javac`. Later hosted GitHub Actions runs passed `testDebugUnitTest` and `assembleDebug` and uploaded debug APKs. The 365,215-byte APK from the historical run passed ZIP integrity validation; SHA-256: `04af6e3e96722c1520d299c855ea800a15da2184dd2792ce0b7021b835d19a7a`. That hash is not the current run's artifact. This establishes hosted compilation/unit-test/package evidence only, not emulator or phone installation/behavior.

## Historical hosted CI baseline

The [GitHub Actions run for commit `1856360`](https://github.com/demolished-lab/pocketcloud/actions/runs/41487865402) passed its five then-current jobs: Linux runtime tests/static checks; Android arm64 CPython 3.12 wheel resolution; Android unit tests plus debug APK assembly/upload; and the pairing-host suite on Linux and hosted Windows. The current distributed run is recorded below. A workflow's green status does not certify target devices.

## Bounded host soak

`scripts/testing/soak_runtime.py` ran for **900 seconds (15 minutes)** on the Linux sandbox with a five-second interval and returned **PASS**. It completed 180 readiness/idempotency cycles with zero failures and 361 request-latency samples. The harness reported p50 3.13 ms and p95 5.01 ms; process RSS ranged from 52,628 to 52,684 KiB, and the SQLite file stayed at 36,864 bytes. The [sanitized JSONL sample log](evidence/soak-host-linux-15m-2026-11-02.jsonl) preserves every health, latency, RSS and database-size sample without sandbox paths or process identifiers. This is a short host soak, not a reliability or Android-power soak; 1/6/12/24-hour runs and device-specific tests remain open.

## Interpretation and remaining gates

The suites demonstrate Linux sandbox behavior with fresh dependency environments. They do not establish Termux installation, Android foreground-service eligibility, notifications, Doze/background behavior, OEM battery restrictions, Android process death/reboot recovery, or actual `RUN_COMMAND` behavior. The supervisor script test invokes the Termux-facing shell locally on Linux and is not a phone test.

No Windows laptop, GPU driver, CUDA, sleep-state, or actual-laptop validation was performed. Hosted Windows pairing tests passed but do not prove the user's laptop. Phone-to-laptop pairing requires same-LAN physical-device validation and independent security review. Backup/restore, power-loss recovery, revocation/rotation, filesystem-specific crash tests and longer soaks remain open. The free-space check is point-in-time; no automatic retention/pruning is implemented.

## Follow-up verification — 2026-11-03

The final full local runtime-plus-preflight discovery passed **28 tests** in 23.433 seconds: 20 runtime integration tests and eight mocked ADB preflight tests. The pairing-host suite passed **17 tests** in 0.206 seconds. Python compile checks, preflight CLI help/missing-ADB behavior, Termux shell syntax, workflow/Dependabot YAML parsing, action SHA-format validation, and `git diff --check` also passed. The YAML parser was installed only in a disposable `/tmp` location; no project dependency was added.

The updated workflow uses official actions pinned by full commit SHA, with release-version comments, and fixed runner labels `ubuntu-24.04` and `windows-2025`. The historical [run 41670206052](https://github.com/demolished-lab/pocketcloud/actions/runs/41670206052) on commit `c5c3dae` passed all five then-current jobs. The current distributed baseline instead passed all six jobs in [run 46157358558](https://github.com/demolished-lab/pocketcloud/actions/runs/46157358558) on commit `e48a3c8`. Hosted CI remains software evidence only; no Android phone or target Windows laptop was tested.

## Distributed vertical-slice final host verification — 2026-11-30

The distributed implementation is committed and pushed on `feature/distributed-runtime-slice`; final host verification used the final source fixes and the rebuilt final wheel. The branch remains unmerged and no pull request was opened.

Final source fix during this verification window: the host CLI no longer imports the POSIX-only `fcntl` module at module import time; lock acquisition imports it lazily, so `python -m pocketcloud --help` and the installed console entry point import and run on Windows. Actual host runtime use remains POSIX-only because `require_unprivileged` refuses non-POSIX user accounts.

### Final source discovery — 2026-11-30

Command, using the persistent locked dependency directory:

```sh
cd /mnt/c/Users/Raja/Desktop/pocketcloud
PYTHONPATH=/home/raja/.cache/pocketcloud-python:runtime:worker \
  python3 -m unittest discover -s tests -v
```

Result on WSL2 Ubuntu / CPython 3.14.4: **118 tests ran: 117 passed and one expected skip** in **87.608 seconds**. The skip is the wheel-content test when `POCKETCLOUD_WHEEL` is not supplied.

### Clean installed-wheel Linux discovery — final artifact

A fresh persistent virtual environment at `/home/raja/.cache/pocketcloud-wheel-20261128-linux-venv` installed the final built wheel and its declared dependencies. From a directory outside the source tree, the command was:

```sh
cd /home/raja/.cache
POCKETCLOUD_WHEEL=/mnt/c/Users/Raja/Desktop/pocketcloud/dist_temp/pocketcloud_runtime-0.3.0-py3-none-any.whl \
  /home/raja/.cache/pocketcloud-wheel-20261128-linux-venv/bin/python \
  -m unittest discover -s /mnt/c/Users/Raja/Desktop/pocketcloud/tests -v
```

Result: **118/118 passed** with no skip in **79.362 seconds**. Fresh-wheel `pip check`, the Linux `pocketcloud` and `pocketcloud-worker` help commands, compile checks, and Termux shell syntax checks passed; the lazy-`fcntl` CLI fix was re-verified through the installed console entry point on Linux and Windows.

### Windows portable source and installed-wheel verification — final artifact

On Windows CPython 3.13.17, the portable source suites ran the distributed, worker, and foundation tests; a separate fresh virtual environment installed the final wheel and its dependencies. From outside the source tree, the installed-wheel runs passed **70/70 distributed**, **11/11 worker**, and **9/9 foundation** tests with no skip. The Windows `pocketcloud --help`, `pocketcloud-worker --help`, and fresh-wheel `pip check` passed after the lazy-`fcntl` host CLI portability fix.

The full Windows discovery of **118 tests** produced failures confined to the POSIX-only Stage 1 runtime integration suite and one flaky distributed replay test; the flaky test passed in isolation and a clean distributed-pattern re-run finished **70/70 OK**.

The pairing-host suite independently passed **17/17** on Windows in 0.486 seconds and **17/17** on Linux in 0.217 seconds.

### Wheel identity and contents — final artifact

The verified artifact is `pocketcloud_runtime-0.3.0-py3-none-any.whl`, **90,935 bytes**, SHA-256 **`53b681b05822ad4c36ae65b6312597a817328f3b05a05eec4f2a544126eef2ea`**. Inspection confirmed the `pocketcloud`, `pocketcloud.distributed`, `pocketcloud_worker`, and `pairing_host` packages, both console entry points, and all five migrations:

- `0001_initial_jobs.sql`;
- `0002_distributed_runtime.sql`;
- `0003_worker_lease_watermarks.sql`;
- `0004_backfill_worker_lease_epoch_watermarks.sql`;
- `0005_scope_peer_cursors_to_sessions.sql`.

### Distributed hardening coverage

The final suite additionally proves:

- inbound session verification, receipt advancement, and event/assignment application commit atomically;
- wrong envelope kind, wrong event origin, unsupported authority event, and injected application failure do not consume the session stream head;
- exact session replay and event-application duplicate dimensions remain independent;
- only exact, durably persisted outbound envelopes may consume a session sequence;
- persisted envelope kind is derived from the signed event type and inconsistent records fail closed;
- a durable per-worker/per-job lease-epoch watermark rejects stale epochs and equal-epoch context conflicts;
- an upgrade backfills watermarks from existing worker attempts without lowering a newer committed watermark;
- execution rechecks the current watermark and requires a durably applied reconciliation marker before invoking a handler;
- reconciliation binds the actual prior assignment, worker, lease, and epoch, including same-worker expiry and cross-worker failover;
- expiry, reconciliation, and replacement retain causal origin/session order, including across rotated sessions;
- assignment/event/envelope persistence, watermark advancement, and prior-attempt quarantine roll back together on failure;
- concurrent local origin-sequence allocation and worker attempt claiming remain unique;
- concurrent read access does not block an explicit writer and cold-outbox routing cannot deadlock or skip an earlier routable event;
- Stage 1 restart reconciliation cannot resurrect distributed pending work;
- worker-local heartbeat extension, authority lease extension, contiguous checkpoints, aggregate/version binding, and event-ID/content conflict rejection remain enforced;
- truthful, fresh, checksummed capability observations and trust/handler authorization fail closed;
- worker identity persistence, crash-releasable runtime locking, and approved-handler-only execution remain enforced.

These are host software results from Linux/WSL and a Windows PC environment. They do not establish encrypted real-LAN interoperability, Android/Termux lifecycle behavior, physical phone/laptop operation, target Windows hardware behavior, backup/restore, power-loss recovery, or a long-duration reliability claim.
