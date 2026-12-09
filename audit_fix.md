# SpiderManager — Deep Source Audit & Remediation

**Audit scope:** Current source snapshot represented by the source blobs listed below (main was at the prior audit baseline; only audit documentation has since been committed).  
**Audit style:** Function- and line-range review of queue scheduling, download lifecycle, persistence, protocol routing and application shutdown. This is deeper than the prior risk summary, but it is **not a claim that every UI, extension, plugin and utility line in the repository has been exhaustively reviewed**.  
**Safety:** No downloads were run against real remote targets as part of this review.

## Source evidence reviewed

| File | Blob SHA | Lines | Reviewed areas |
|---|---|---:|---|
| `core/queue_manager.py` | `7ae07a59b0df346b2d3d4194ff3cd09c8db881af` | 673 | load/save, task state transitions, dispatch, task runner, clear, shutdown |
| `core/download_engine.py` | current source fetched | >780 | task model, direct/stream engine lifecycle and segment pipeline (partial range review) |
| `core/protocol_handler.py` | current source fetched | >300 | URL normalization, registry and routing (partial range review) |
| `core/history_manager.py` | current source fetched | >250 | SQLite initialization and entry persistence (partial range review) |
| `core/resume_handler.py` | current source fetched | 41 | partial-file hydration |
| `utils/persistence.py` | `ba02cc4ba7c2fe500fde485c09087f840e510e11` | 97 | legacy duplicate queue serializer |
| `main.py` | `9ade1f0cd4d82bd352f1c5cc114b81c0c0d74cb7` | 191 | app construction and quit cleanup |
| `tests/test_queue.py`, `tests/test_queue_advanced.py`, download tests | fetched from main | — | queue/download regression coverage spot-check |

## Confirmed findings

### SM-01 — Dispatch pass violates the concurrency ceiling
**Severity: Critical**  
**Location:** `core/queue_manager.py:419–436`

The `while` condition checks `len(self._active) < self.max_concurrent` at lines 421–425. Once inside, the `for` loop at 426 iterates over the entire queue. Each eligible task is removed, inserted into `_active`, and scheduled at 428–431. The active count is not checked again inside that loop. Therefore one pass can start every eligible queued task, even when the configured limit is 1 or 3.

**Impact:** Configured concurrency is not enforced. A large queue can create an unbounded burst of concurrent engine/plugin tasks, increasing sockets, memory, disk contention and remote load.

**Required fix:** Reserve at most one task per available slot while holding the lock; re-evaluate capacity after each reservation. Avoid a check-then-schedule race between concurrent dispatch callers.

**Required tests:** Queue 20 eligible tasks with limits 1, 3 and 10; instrument actual active task bodies and assert the observed maximum never exceeds the limit. Repeat with simultaneous add/resume/completion triggers and paused tasks.

### SM-02 — Completing a task does not schedule the next queued task
**Severity: High**  
**Location:** `core/queue_manager.py:438–477`

The task runner removes the finished task from `_active` and handles terminal state in its `finally` block. That completion path does not call `_try_dispatch()` or `wake_dispatch()`. Dispatch is explicitly requested by add/resume/retry/restart operations, not by ordinary completion.

**Impact:** Once SM-01 is corrected so the queue is no longer drained in one faulty pass, remaining tasks can stay queued after a running task finishes. The queue can stall until another unrelated user action triggers dispatch.

**Required fix:** Trigger one serialized dispatch after releasing the queue lock in every terminal/paused completion path. Ensure dispatch scheduling does not recursively await itself or deadlock on the lock.

**Required tests:** With concurrency 1 and 3 tasks, finish task 1 and assert task 2 starts without user interaction; repeat for failure, cancellation, pause/resume and plugin completion.

### SM-03 — Clear-all discards active bookkeeping without stopping active work
**Severity: High**  
**Location:** `core/queue_manager.py:558–565`

`clear_all()` clears `_queue`, `_active` and `_completed` under the lock. It does not cancel or pause the engine tasks represented by the entries removed from `_active`.

**Impact:** Download coroutines can continue writing files after the UI reports an empty queue. Their later `_run_task` cleanup sees no matching active entry and cannot perform normal terminal bookkeeping. A user can start a second download for the same target while the first continues invisibly.

**Required fix:** Define clear semantics explicitly (clear queued/completed only, or cancel all active). For cancel-all, snapshot active tasks, request engine cancellation, await runner completion, then clear state. Never erase active ownership before work has stopped.

**Required tests:** Start a blocked fake download, call clear-all, and assert the engine cancellation is observed, no writes occur after completion, no orphan coroutine remains, and the persisted queue matches the UI state.

### SM-04 — Queue shutdown saves state but does not stop downloads or close the engine
**Severity: High**  
**Locations:** `core/queue_manager.py:646–656`; `main.py:173–183`

`QueueManager.shutdown()` only cancels a pending save task and writes a queue snapshot. It does not stop active task coroutines or call `DownloadEngine.close()`. The application cleanup at main.py 173–180 stops IPC, awaits queue shutdown, and shuts down the torrent session, but never closes the DownloadEngine. At line 183 cleanup is launched with `asyncio.create_task()` from `aboutToQuit`; the Qt/qasync loop can be in the process of stopping while that task is still pending.

**Impact:** Session/socket/file handles and active writes may survive longer than intended or be cut off without deterministic state. The final queue snapshot may describe downloads as active even though their in-memory work is abandoned.

**Required fix:** Implement one application-owned async shutdown sequence: stop accepting work; cancel/await all active runners; persist final state; close HTTP session/engine; stop plugin resources; then stop the event loop. Await the cleanup task before loop teardown.

**Required tests:** Shutdown with active HTTP, stream and plugin tasks; assert all tasks finish/cancel, the session is closed, final state reloads correctly, and no pending-task warnings remain.

### SM-05 — Queue JSON writes are non-atomic and snapshots are not lock-consistent
**Severity: High**  
**Location:** `core/queue_manager.py:96–110`, especially 98–107.

The serializer builds a snapshot from mutable `_queue`, `_active` and `_completed` without taking `_lock`, then opens the live `queue.json` with mode `w` and writes JSON directly. A process crash or disk-full condition during the write can leave a truncated file. Concurrent state transitions can also produce a mixed snapshot.

**Impact:** Queue corruption or loss of the most recent state after crash/power loss.

**Required fix:** Capture an immutable snapshot under the same state lock; serialize to a sibling temporary file; flush and fsync; atomically replace the destination; retain a recoverable previous copy where appropriate. Coordinate concurrent save requests.

**Required tests:** Inject write/flush/replace failures and process interruption; verify the prior valid queue remains readable. Mutate state while saving and assert the saved snapshot is internally consistent.

### SM-06 — Two queue persistence implementations create divergent serialization contracts
**Severity: Medium**  
**Locations:** `core/queue_manager.py:139–246`; `utils/persistence.py:10–47,50–97`

The active QueueManager has its own broad task serializer/deserializer. `utils.persistence` contains a second, narrower serializer. The latter omits most stream/torrent/retry/checksum metadata and sets recovered active task state to literal `"ps"` at lines 38–41 rather than using the shared enum constant.

**Impact:** If both paths are used by different callers or tests, the same task can round-trip with different fidelity/state semantics.

**Required fix:** Establish one versioned persistence schema and one serializer. Remove or delegate the legacy path; validate schema version and malformed entries during load.

**Required tests:** Round-trip every DownloadTask field and verify migration from prior schema versions.

## Verified safeguards / do not regress

- The download engine has explicit task/segment models and checksum support; preserve integrity verification while changing lifecycle code.
- Resume hydration recalculates downloaded bytes from segment files (`core/resume_handler.py:9–33`), but add tests for oversized/corrupt part files and path ownership.
- URL normalization distinguishes torrent/magnet/local torrent inputs from HTTP(S); do not replace this with a permissive scheme fallback.

## Priority

1. P0: SM-01 concurrency reservation.
2. P0: SM-04 deterministic shutdown.
3. P1: SM-02 completion-driven dispatch and SM-03 clear semantics.
4. P1: SM-05 crash-safe persistence.
5. P2: SM-06 unify serializer.

## Audit limitations

This report cites exact source lines for confirmed queue/lifecycle findings. It is not a statement that every UI widget, browser-extension script, plugin implementation, packaging script or every test in the repository has been line-reviewed. Those require separate file-by-file passes before declaring the repository fully audited.


## Update — current-main commit review (9 Dec 2026)

**New source commit reviewed:** `15256182fe88f6a9b95589418e709152c3647010` — `feat: add aria2 JSON-RPC server and mirror acceleration`.

### New code added and evidence snapshot

- `core/aria2_rpc.py`: 359 lines; current blob `5a125b77c117b72089dcd9210b623276b13cc74e`.
- `core/mirror_accelerator.py`: 105 lines; current blob `1fabf770cb357c7e8276081d125ed5a43a4cf5c4`.
- `core/queue_manager.py`: 734 lines; current blob `26287412bc82bc9ff29f8a8db7291fb5e5fa1581`.
- `core/download_engine.py`: 3,917 lines; current blob `7f759e8cc9c6c3e9e464c96600588516d38a19fc`.
- The commit also adds FTP/eD2k protocol plugins, settings, UI integration and `tests/test_ghost_features.py`. These new protocol paths are not exhaustively line-reviewed here; add dedicated credential, malformed-response, timeout, path and cancellation tests.

### New finding SM-07 — Optional unauthenticated RPC plus wildcard CORS permits cross-origin localhost control
**Severity: High (conditional on enabling the RPC server)**  
**Locations:** `core/aria2_rpc.py:35–56, 94–104, 153–161, 181–185, 231–249`.

The RPC server binds to `127.0.0.1` by default and is opt-in, which limits network exposure. However, its secret defaults to an empty string; authentication is only enforced when `self.secret` is truthy (lines 181–192). The HTTP response allows every origin (`Access-Control-Allow-Origin: *`) and permits POST/OPTIONS, while OPTIONS is answered before authentication. There is no Origin/Host allowlist. When the RPC feature is enabled without a secret, a webpage opened in the user's browser may be able to send cross-origin requests to the loopback RPC endpoint. The `aria2.addUri` method accepts a caller-supplied `dir` option and creates a download task using that path, so the endpoint can trigger local file writes to writable locations.

**Required fix:** Require a non-empty high-entropy RPC secret before enabling the listener; preferably accept it through an Authorization header rather than URL/query data or positional RPC parameters. Reject untrusted Origin/Host values, restrict CORS to explicitly configured browser-extension origins, and do not return permissive CORS headers to arbitrary origins. Keep the listener loopback-only unless a separately authenticated remote mode is deliberately implemented.

**Required tests:** With RPC enabled, prove requests from an untrusted Origin are rejected even during preflight; prove missing/incorrect credentials cannot invoke `aria2.addUri`, `aria2.remove`, or other mutating methods; verify a configured extension origin and valid token work. Test arbitrary `dir` values against an explicit allowed-directory policy.

### Existing queue findings remain open in the current blob

The concurrency defect is still visible at `core/queue_manager.py:470–487`: the capacity condition is checked by the outer `while`, then the inner loop schedules every non-paused queued task without rechecking `len(_active) < max_concurrent`. The new features did not close SM-01. The task runner remains at lines 489 onward; completion-driven redispatch still requires a regression test proving the next queued task starts without another user action. `clear_all()` and `shutdown()` remain at lines 619 and 707 respectively; retain the previous SM-03/SM-04 remediation requirements until cancellation and engine/session closure are proven.

### Additional RPC protocol hardening

The hand-written HTTP/RPC adapter caps POST bodies at 4 MiB (101–104), but does not validate that JSON-RPC `params` is an array or that the request version is exactly `2.0` before coercing params with `list(...)` (181–183). Add schema/arity checks, bounded batch length, consistent JSON-RPC error codes, and tests for malformed JSON, oversized batches, invalid content lengths and unsupported HTTP methods. This is a protocol robustness item, not evidence of remote code execution.

### Prior findings status

SM-01 through SM-06 are **not marked fixed** by this update. Current queue-manager changes retain the concurrency issue; no evidence in the new commit establishes atomic persistence, active-work cancellation, or deterministic engine shutdown. No test suite was run as part of this documentation update.


## Update — pushed commit review (9 Dec 2026, second pass)

**Commit reviewed:** `1950c80ec03d813b6e404265090f59927331b06a` — `test: add test coverage config and enhance test mocks`.

### New finding SM-08 — Windows zero-merge regression test fails in the committed CI transcript
**Severity: High (Windows download correctness / release gate)**  
**Evidence:** The committed Windows pytest transcript reports `test_zero_merge_direct_offset_download` failed because the task state was `error` rather than `completed`; suite summary is **1 failed, 373 passed, 1 skipped**. The failing assertion is at `tests/test_ghost_features.py:248`. The transcript does not print `task.error` or the underlying exception, so the precise root cause is not established from this artifact. Do not claim the Windows zero-merge path is fixed until the failure is reproduced with the actual task error captured and the test passes.

### New finding SM-09 — HTTP 416 handling in zero-merge segment path is unreachable
**Severity: Medium (resume/range correctness)**  
**Location:** `core/download_engine.py::_download_segment_offset()`.

The method calls `resp.raise_for_status()` before checking `if resp.status == 416`. aiohttp raises a `ClientResponseError` for HTTP 416 at the first call, so the subsequent explicit 416 branch cannot execute. The intended “range not satisfiable” handling is therefore dead code and the response is routed into the retry/error path.

**Required fix:** Inspect the response status before calling `raise_for_status()`. Treat 416 as complete only after validating that the local segment/file state is consistent with the server's current representation; otherwise surface a structured range/resume error. Add tests for a fully downloaded segment, a stale oversized offset and a changed remote file.

### Additional commit observations

- The added Windows `O_BINARY` test is useful but does not explain or resolve the separate failing zero-merge test in the recorded run.
- Coverage exclusions for vendored `wreq` and `.venv` are reasonable, but the reported overall coverage is 58%; this is not comprehensive coverage of the UI, installer, main lifecycle or plugin code.
- The commit also adds a 682-line CI transcript under `public/assets/aistudio/`. This is build/test output, not a runtime asset; remove it from the public tree and store logs as CI artifacts instead.

**Disposition:** SM-01 through SM-07 remain open unless separately fixed. The recorded Windows failure is a release gate; no root cause is inferred from the incomplete transcript. No tests were executed during this static review.


## Latest commit re-audit — 9 Dec 2026

**Commit:** `0628986815712ec3b2c6b81db3c005766ee29d59` — `test(browser-extension): fix test timeout and add async response handling`.

### Review

The browser-extension integration test now uses a one-shot `finish` helper that clears its timeout and prevents double settlement; it raises the response timeout from 2 to 5 seconds, writes the JavaScript harness to a temporary file rather than passing a long script via `node -e`, supplies `stdin=DEVNULL`, extends the subprocess timeout from 15 to 30 seconds, and reports rejected async errors through a catch handler. These changes directly address the earlier hanging/timeout test harness.

**CI evidence:** The Build, Tests and Lint workflows for this exact commit all completed successfully. The committed 820-line test transcript is stale: it records the earlier 15-second browser-extension timeout and 1 failed test, whereas the actual workflow for this commit is green. Remove this log from `public/assets/aistudio/` and keep logs as CI artifacts.

### Previous Windows zero-merge failure — status update

The earlier transcript recorded a Windows failure in `test_zero_merge_direct_offset_download`. The newer transcript's only reported failure is the browser-extension timeout; the latest actual Tests workflow is successful. This means the zero-merge failure was not reproduced by the latest successful CI run, but this commit changes the browser-extension test harness rather than the zero-merge production path. Keep the zero-merge regression test and require repeated Windows runs before treating the underlying behavior as conclusively resolved.

### Remaining confirmed finding SM-09 — HTTP 416 handling order

The previous source finding in `_download_segment_offset()` remains applicable until the response handling is changed: `resp.raise_for_status()` occurs before the explicit `resp.status == 416` branch, so aiohttp raises before that branch can run. Validate remote representation and local offset before treating 416 as completion.

**Disposition:** Latest CI is green and the browser-extension test fix is accepted. Do not treat the stale transcript as current CI status. SM-09 remains open; previous queue/persistence/RPC findings should be retained as open until their production implementations, not only targeted tests, are fully reconciled. No local test suite was run during this review.
