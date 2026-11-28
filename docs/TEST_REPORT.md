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

The Android module contains eight Java/JUnit tests, including bidi/Unicode-name rejection and canonical base64url vectors. Local command `./gradlew --no-daemon testDebugUnitTest` was attempted. Gradle stopped before test execution or source compilation with `SDK location not found`; neither `ANDROID_HOME` nor `ANDROID_SDK_ROOT` is configured, no Android SDK is installed, and the sandbox has a Java runtime but no `javac`. The later hosted GitHub Actions run passed `testDebugUnitTest` and `assembleDebug` and uploaded the debug APK. The 365,215-byte downloaded APK passed ZIP integrity validation; SHA-256: `04af6e3e96722c1520d299c855ea800a15da2184dd2792ce0b7021b835d19a7a`. This establishes hosted compilation/unit-test/package evidence only, not emulator or phone installation/behavior.

## Hosted CI run

The [GitHub Actions run for commit `1856360`](https://github.com/demolished-lab/pocketcloud/actions/runs/41487865402) passed all five jobs: Linux runtime tests/static checks; Android arm64 CPython 3.12 wheel resolution; Android unit tests plus debug APK assembly/upload; and the current pairing-host suite on Linux and hosted Windows. The workflow's green status does not certify target devices.

## Bounded host soak

`scripts/testing/soak_runtime.py` ran for **900 seconds (15 minutes)** on the Linux sandbox with a five-second interval and returned **PASS**. It completed 180 readiness/idempotency cycles with zero failures and 361 request-latency samples. The harness reported p50 3.13 ms and p95 5.01 ms; process RSS ranged from 52,628 to 52,684 KiB, and the SQLite file stayed at 36,864 bytes. The [sanitized JSONL sample log](evidence/soak-host-linux-15m-2026-11-02.jsonl) preserves every health, latency, RSS and database-size sample without sandbox paths or process identifiers. This is a short host soak, not a reliability or Android-power soak; 1/6/12/24-hour runs and device-specific tests remain open.

## Interpretation and remaining gates

The suites demonstrate Linux sandbox behavior with fresh dependency environments. They do not establish Termux installation, Android foreground-service eligibility, notifications, Doze/background behavior, OEM battery restrictions, Android process death/reboot recovery, or actual `RUN_COMMAND` behavior. The supervisor script test invokes the Termux-facing shell locally on Linux and is not a phone test.

No Windows laptop, GPU driver, CUDA, sleep-state, or actual-laptop validation was performed. Hosted Windows pairing tests passed but do not prove the user's laptop. Phone-to-laptop pairing requires same-LAN physical-device validation and independent security review. Backup/restore, power-loss recovery, revocation/rotation, filesystem-specific crash tests and longer soaks remain open. The free-space check is point-in-time; no automatic retention/pruning is implemented.

## Follow-up verification — 2026-11-03

The final full local runtime-plus-preflight discovery passed **28 tests** in 23.433 seconds: 20 runtime integration tests and eight mocked ADB preflight tests. The pairing-host suite passed **17 tests** in 0.206 seconds. Python compile checks, preflight CLI help/missing-ADB behavior, Termux shell syntax, workflow/Dependabot YAML parsing, action SHA-format validation, and `git diff --check` also passed. The YAML parser was installed only in a disposable `/tmp` location; no project dependency was added.

The updated workflow uses official actions pinned by full commit SHA, with release-version comments, and fixed runner labels `ubuntu-24.04` and `windows-2025`. The current [run 41670206052](https://github.com/demolished-lab/pocketcloud/actions/runs/41670206052) on commit `c5c3dae` passed all five jobs. Linux ran the full runtime/preflight suite; hosted Windows explicitly passed the eight portable preflight tests and the pairing-host suite; Android unit tests/build and Termux wheel resolution also passed. Hosted CI remains software evidence only; no Android phone or target Windows laptop was tested.

## Distributed vertical-slice follow-up — 2026-11-28

The distributed work was validated in the uncommitted `feature/distributed-runtime-slice` working tree. Linux command:

```sh
PYTHONPATH=$HOME/.cache/pocketcloud-python:runtime:worker \
  python3 -m unittest discover -s tests -v
```

Result: **85 tests ran: 84 passed and one expected skip** in 71.099 seconds. The skip is the wheel-content test when `POCKETCLOUD_WHEEL` is not supplied. The suite includes 38 distributed-runtime tests, one phone-like authority/portable-worker E2E test, five worker-runtime tests, six capability tests, seven foundation/migration/packaging tests, the unchanged Stage 1 runtime suite, and the mocked ADB preflight suite.

The portable set also ran on Windows CPython 3.13.17: **56 passed and one expected wheel-environment skip** in 11.526 seconds from the working tree. A clean Windows virtual environment was then created, the current wheel and its locked runtime dependencies were installed, and the same installed-wheel set passed **57/57** with no skip in separate distributed (39), worker (11), and foundation (7) runs. The pairing-host command separately passed **17/17** in 0.248 seconds.

The wheel was `pocketcloud_runtime-0.3.0-py3-none-any.whl`, 82,898 bytes, SHA-256 `46041c733f5a48fb44705edf20003dc7fade445c8752865592304a04b6f44c59`. Inspection confirmed `pocketcloud`, `pocketcloud.distributed`, `pocketcloud_worker`, `pairing_host`, and both `0001_initial_jobs.sql` and `0002_distributed_runtime.sql`. Fresh-wheel `pip check`, Linux and Windows compile checks, Linux `pocketcloud`/`pocketcloud-worker` help checks, Windows `pocketcloud-worker` help, Termux shell syntax checks, and `git diff --check` passed. The POSIX-only phone CLI is not expected to import on Windows.

Distributed hardening coverage includes:

- concurrent local origin-sequence allocation and concurrent worker attempt claiming;
- concurrent read access without blocking an explicit writer and no cold-outbox deadlock;
- atomic assignment state/event/session-envelope persistence, including rollback after an injected envelope failure;
- exact assignment-envelope retransmission and strict session-stream ordering;
- full-envelope replay identity, including rejection of sequence reuse with a different kind;
- Stage 1 restart reconciliation that cannot resurrect distributed pending work;
- lease expiry sweep, explicit higher-epoch reconciliation, and worker application of expiry/reconciliation;
- worker-local heartbeat extension and authority lease extension;
- contiguous checkpoint enforcement on worker and authority;
- assignment aggregate/version binding to the current lease;
- monotonic remote origin sequences and event-ID/content conflict rejection;
- mirrored terminal/quarantined attempt state;
- protection of a reconciliation quarantine from a stale executor;
- expired-deadline rejection in both scheduling and atomic lease issuance;
- truthful, fresh, checksummed capability observations and trust/handler authorization;
- worker identity persistence, crash-releasable runtime locking, and approved-handler-only execution.

These are host software results from Linux and a Windows PC environment. They do not establish encrypted real-LAN interoperability, Android/Termux lifecycle behavior, physical phone/laptop operation, target Windows hardware behavior, backup/restore, power-loss recovery, or a long-duration reliability claim. The branch was not committed, pushed, merged, or submitted to CI.
