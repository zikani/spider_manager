# SpiderManager — Audit Fix Plan

**Audit baseline:** `main` at `540afa5c2edaf8d3634d765ce3189738c0587375` (7 Dec 2026)  
**Document status:** Prioritised remediation plan; findings require regression tests before closure.  
**Scope:** Download dispatch, task lifecycle, persistence, protocol abstraction and shutdown.

## Executive summary

SpiderManager has a substantial download-engine feature set and its latest Build, Lint, Tests and Release workflows passed. The highest-priority work is not adding protocols: it is making concurrency limits real, making shutdown deterministic, and making queue persistence crash-safe.

## Findings and remediation

### SM-01 — Dispatch loop can exceed the configured concurrency limit

**Severity:** Critical  
**Primary file:** `core/queue_manager.py` — `_try_dispatch()`  
**Evidence:** The active-task count is checked before entering the queue iteration, but the loop can launch multiple eligible tasks without rechecking the limit after each launch.  
**Risk:** A configured limit such as 3 may launch more than 3 tasks in one dispatch pass, increasing connection count, memory use, disk contention and server load.

**Fix**
1. Enforce the limit at the point of every task launch: stop dispatching when `len(_active) >= max_concurrent`.
2. Make task reservation atomic with respect to other dispatch triggers; avoid a check-then-schedule race.
3. Ensure completion, pause, cancellation and retry paths trigger a fresh dispatch exactly once.
4. Reject or normalise invalid concurrency settings at configuration load.

**Acceptance tests**
- With 20 eligible tasks and limit 3, assert active tasks never exceed 3.
- Repeat with simultaneous task completions and dispatch triggers.
- Verify paused, failed, retried and cancelled tasks do not leak active slots.
- Test limits 1, maximum supported value, and invalid values.

### SM-02 — Application shutdown does not reliably await engine cleanup

**Severity:** High  
**Primary files:** `main.py`, `core/queue_manager.py`, `core/download_engine.py`, torrent plugin lifecycle  
**Evidence:** The application cleanup path schedules asynchronous cleanup from the Qt quit signal; queue shutdown saves state but does not itself guarantee cancellation of all active engine tasks or closure of the HTTP session. The inspected cleanup path does not establish that the event loop remains alive until all cleanup finishes.

**Fix**
1. Introduce one idempotent asynchronous application shutdown coordinator.
2. Stop accepting new downloads before cancelling active work.
3. Cancel and await active download tasks with a bounded grace period.
4. Flush partial/resume metadata and queue state.
5. Close HTTP sessions, torrent sessions, plugin resources and IPC.
6. Keep the asyncio loop alive until cleanup completes; do not rely on a fire-and-forget task from `aboutToQuit`.
7. Make repeated shutdown calls safe.

**Acceptance tests**
- Close while HTTP, segmented, torrent and media downloads are active.
- Assert no pending tasks, unclosed sessions or un-awaited coroutine warnings.
- Restart and verify partial downloads resume from valid state.
- Test shutdown timeout and forced termination behaviour.

### SM-03 — Queue JSON writes are not crash-safe

**Severity:** High  
**Primary file:** `core/queue_manager.py`  
**Evidence:** Queue persistence writes directly to `queue.json`; an interrupted write can leave invalid JSON and prevent queue restoration.

**Fix**
1. Serialize to a temporary file in the same directory.
2. Flush and `fsync` the temporary file.
3. Atomically replace the destination with `os.replace`.
4. Where supported, fsync the containing directory after replacement.
5. Preserve the previous valid queue if serialization or replacement fails.
6. Validate schema/version when loading and quarantine corrupt state rather than silently discarding it.

**Acceptance tests**
- Simulate exceptions before flush, after flush and before replacement.
- Load a deliberately truncated queue and verify recovery behaviour.
- Verify older schema migration and unknown fields.
- Confirm a failed save leaves the previous valid queue intact.

### SM-04 — Protocol registry has placeholder handlers and downgrade behaviour

**Severity:** Medium  
**Primary file:** `core/protocol_handler.py`  
**Evidence:** Inspected HTTP/HTTPS handler methods include placeholder implementations, while the operational HTTP implementation resides in `DownloadEngine`. The registry also contains HTTPS-to-HTTP fallback logic.

**Fix**
1. Choose one authoritative download execution interface.
2. Either implement protocol handlers fully or remove unused placeholder abstractions.
3. Never silently downgrade an HTTPS URL to HTTP.
4. Preserve the original URL and report TLS/protocol failures clearly.
5. Test redirects separately from protocol fallback.

**Acceptance tests**
- HTTPS certificate failure does not trigger an HTTP retry.
- Redirects to disallowed schemes are rejected.
- HTTP and HTTPS behaviour is consistent across normal and segmented downloads.

## Implementation order

1. **P0:** SM-01 concurrency enforcement.
2. **P0:** SM-02 deterministic shutdown.
3. **P1:** SM-03 atomic queue persistence.
4. **P2:** SM-04 protocol abstraction and downgrade removal.

## Verification checklist

- [ ] Add regression tests before changing each affected implementation.
- [ ] Run focused queue, download-engine, persistence and lifecycle tests.
- [ ] Run full test suite and lint.
- [ ] Run build and release workflows.
- [ ] Test real HTTP range/resume behaviour against servers that ignore or invalidate Range requests.
- [ ] Record any unsupported protocol behaviour in user-facing documentation.

**Audit limitation:** This is a source-level plan based on the baseline above. It is not evidence that the application was executed or that the findings have been reproduced on a live machine.
