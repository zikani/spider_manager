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
