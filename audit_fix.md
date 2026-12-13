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


## Update — universal file-download compatibility audit (13 Dec 2026)

**Scope:** Focused static review of the current main-branch browser interception, URL/protocol validation, extension-to-native messaging and intercepted-download routing. This is not a full review of every downloader, API client or remote service. No external downloads were attempted and no credentials or private resources were accessed.

**Files reviewed:** core/protocol_handler.py; extension/background.js; extension/manifest.json; plugins/browser_extension.py; ui/main_window.py; core/download_engine.py.

### SM-10 — Browser interception deliberately excludes ordinary document/archive downloads
**Severity: High (feature gap; not a generic HTTP-engine limitation)**  
**Location:** extension/background.js, chrome.downloads.onDeterminingFilename listener.

The listener returns control to Chrome unless the URL/MIME/stream type is media-related: it checks video/audio MIME types, MEDIA_EXTENSIONS and detectStreamType(). Consequently, ordinary PDF, DOCX, XLSX, ZIP, JSON and text downloads are not handed to Spider Manager through this interception path. The downloads permission alone does not make every download eligible for takeover.

**Impact:** Common non-media browser downloads continue in Chrome, despite the extension description mentioning direct files.

**Required fix:** Add an explicit, configurable interception policy for ordinary downloads. Enable it only with user consent; retain allow/deny rules, MIME/size safeguards, duplicate/takeover-loop protection and a clear opt-out. Preserve media-specific routing. Do not silently intercept browser-internal, extension, data or unsupported schemes.

**Required tests:** PDF, DOCX, XLSX, ZIP, JSON, TXT, unknown MIME with Content-Disposition filename, media MIME, extensionless URLs, redirects, duplicate events and user exclusions. Assert Chrome is cancelled only after Spider Manager accepts the item.

### SM-11 — ChatGPT sandbox links are not ordinary network URLs
**Severity: High (unsupported resource class; requires product/API boundary handling)**  
**Locations:** core/protocol_handler.py::normalize_url; plugins/browser_extension.py URL-scheme allowlist; core/download_engine.py::validate_protocol.

The normalizer accepts HTTP, HTTPS, FTP and FTPS plus torrent/magnet/eD2k/local torrent cases. The native-host handler independently allows HTTP(S), FTP(S), magnet, torrent and eD2k (plus recognized torrent sources). A ChatGPT sandbox:/mnt/data/... reference is a ChatGPT-managed sandbox identifier, not a public HTTP URL. It is rejected by the current scheme validation and cannot be resolved by adding it to the HTTP downloader.

ChatGPT attachment links may instead be HTTPS URLs requiring an authenticated ChatGPT session, may be short-lived, or may use service-specific authorization. The reviewed paths contain no ChatGPT-specific attachment resolver or supported ChatGPT file API integration. A sandbox path itself is not converted into an accessible remote URL by copying it into Spider Manager.

**Impact:** A copied sandbox path produces an unsupported-scheme failure. A private HTTPS attachment may produce an authorization failure. Retrying the same URL cannot fix missing resource mapping or session authorization.

**Required fix:** Detect sandbox: and ChatGPT-internal file references early and return a clear, non-retryable explanation: the user must first export/save the file to a location Spider Manager can access, or use a documented authorized integration that supplies actual file bytes. For HTTPS attachment links, use only a supported authenticated flow with explicit consent. Do not scrape private endpoints, reuse unrelated cookies, bypass access controls or claim a sandbox path is downloadable over HTTP. If an official connector/API is added, isolate it behind a provider adapter and test token expiry, revocation and ownership.

**Required tests:** sandbox:/mnt/data/example.pdf is rejected with a specific explanation and no network request; ordinary HTTPS downloads remain supported; expired/unauthorized attachment responses surface an authentication-required error rather than endless retries.

### SM-12 — GitHub web URLs are accepted as HTTP URLs but are not resolved to file content
**Severity: High (common URL-shape mismatch)**  
**Locations:** core/protocol_handler.py::normalize_url; plugins/browser_extension.py native-host routing; ui/main_window.py::_handle_intercepted_download.

The generic normalizer accepts an ordinary https://github.com/... URL. The reviewed code contains no GitHub-specific resolver that converts repository /blob/{ref}/{path} pages to raw.githubusercontent.com content URLs, distinguishes /tree/ directory pages from files, or resolves release assets and their redirects. A blob-page URL can therefore be downloaded as HTML rather than the intended file. A repository tree URL is a web page/directory view, not a single downloadable file.

Private repository files and some release assets require authorization. Generic browser cookie/header capture is not a GitHub token/API integration; the reviewed route has no GitHub token acquisition, permission checks, API rate-limit handling or Git LFS object resolution. A Git LFS pointer may be saved as small pointer text instead of the referenced binary.

**Impact:** GitHub downloads may appear successful while saving HTML or pointer text, or fail with 401/403/404 when authentication is required. Raw files, repository archives, release assets and LFS objects have different semantics.

**Required fix:** Add an optional GitHub provider adapter:
- Convert supported public /blob/{ref}/{path} URLs to the matching raw-content endpoint, preserving URL encoding and ref/path boundaries.
- Treat /tree/ and repository landing pages as navigation, not direct files; offer an archive or file-selection workflow.
- Resolve release assets through supported release metadata and follow redirects with safe filename/content-length handling.
- Support private repositories only with a user-approved least-privilege token or explicitly authorized browser session. Never log tokens or persist secrets in task history.
- Detect Git LFS pointer responses and resolve through the supported authenticated LFS flow, or clearly report unsupported LFS. Never present a pointer as the requested binary.
- Handle API rate limits, 401/403, redirects, large assets and token revocation.

**Required tests:** Public blob URL returns byte-identical raw content; encoded paths and branch names work; tree URL is not misreported as a file; release redirects retain filename; private repo without credentials fails clearly; valid least-privilege token works; expired token and rate-limit responses are classified; LFS pointer is resolved or explicitly reported.

### SM-13 — Browser request context is incomplete and cookie merging needs origin isolation
**Severity: High (authenticated-download reliability and credential safety)**  
**Locations:** extension/background.js::sendToApp and getCookiesForUrl; plugins/browser_extension.py header assembly; ui/main_window.py::_on_intercepted_download_slot.

The extension stores request headers by exact URL and later looks up only payload.url or the page/referrer URL. Redirects or related resource URLs can miss captured headers. Cookie lookup obtains cookies for the selected resource URL, then appends cookies from the page URL when those differ. The native host combines the resulting string into one Cookie header. This can send page-origin cookies to a different CDN/asset host, creating both credential-leak risk and incorrect authentication behavior. Cookie names can collide across domains/paths; flattening loses cookie scoping semantics.

The reviewed route has no per-redirect origin policy that re-evaluates which credentials may be forwarded. The engine's default aiohttp session sets a default User-Agent; authenticated context must be explicitly and safely propagated for each relevant request, including manifests, segments and keys.

**Impact:** Authenticated downloads can fail when headers are missed, while naive cookie merging can disclose unrelated session credentials to another host.

**Required fix:** Preserve structured cookie records and send only cookies valid for the current request URL. Do not merge page-origin cookies into a different resource origin. Match request metadata using safe canonical URL keys and bounded redirect context. On every redirect, strip Authorization/Cookie headers across origins unless an explicit provider policy authorizes forwarding; re-evaluate cookies for the destination. Redact secrets from logs, persisted queue/history and errors.

**Required tests:** Same-origin authenticated download succeeds; cross-origin CDN redirect receives no source-origin cookies/Authorization; domain/path cookies are selected correctly; duplicate cookie names do not collide; signed URLs preserve only safe headers; secrets are absent from logs and persisted history.

### SM-14 — Blob URL fallback is not a general file-download fallback
**Severity: High for blob-backed downloads; conditional**  
**Locations:** extension/background.js::captureBlobUrl; plugins/browser_extension.py blob handling; ui/main_window.py::_handle_intercepted_download.

The extension correctly notes that a blob: URL is scoped to its creating browser context and cannot be fetched by the native process. However, captureBlobUrl() does not transfer blob bytes; it forwards the page URL with fallbackYtdlp enabled and asks the native app to use yt-dlp. This may work for supported media sites where yt-dlp can independently extract media, but it cannot reproduce arbitrary generated documents, exports, images or application-created blobs. There is no native byte-stream fallback for large content.

**Impact:** A browser-generated PDF/ZIP/CSV can fail even though the browser page can download it. Passing the page URL to yt-dlp is not equivalent to retrieving the original blob.

**Required fix:** Implement bounded, chunked blob transfer from the originating tab to the native host for ordinary file blobs, with size limits, backpressure, cancellation, integrity hash and temporary-file cleanup. Keep yt-dlp as a media-specific fallback only when a supported extractor can resolve the page. For large blobs, use a resource-limited streaming protocol or return a clear unsupported-size error.

**Required tests:** Small generated PDF/ZIP/CSV matches source bytes; large blob follows bounded streaming or returns a clear error; tab closure/cancel cleans temporary data; media fallback works only for supported extractors; malformed/oversized chunks are rejected.

### Recommended remediation order

1. **P0 — SM-13 credential isolation:** prevent cross-origin cookie/Authorization leakage before expanding authenticated downloads.
2. **P1 — SM-10 generic browser downloads:** add user-controlled non-media interception.
3. **P1 — SM-11 ChatGPT boundary:** detect unsupported sandbox identifiers and explain the limitation; integrate only through a supported authorized API/session.
4. **P1 — SM-12 GitHub adapter:** distinguish raw files, archives, releases, private repositories and LFS.
5. **P1 — SM-14 blob transfer:** support browser-generated non-media files instead of relying on yt-dlp.
6. Add end-to-end tests across extension → native host → UI → queue → engine, including redirects and authentication failures.

### Audit corrections and limitations

- The extension's onDeterminingFilename listener explicitly intercepts media/stream URLs, not every ordinary browser download. This is an extension takeover-policy gap; it does not mean the HTTP engine cannot download a direct PDF/ZIP URL when manually supplied.
- A ChatGPT sandbox: reference is not a remote HTTP resource. Adding the scheme to the allowlist would be incorrect without a supported resolver that can access the actual file bytes.
- Public GitHub raw URLs may already work as ordinary HTTP downloads. The gap is GitHub web-page URL resolution, authenticated private resources, release semantics and Git LFS—not a claim that every GitHub URL fails.
- Cookie capture is not proof that a site's authenticated file flow is supported. Cookies are scoped credentials and must not be indiscriminately copied between origins.
- This is a static source audit only. No production code was modified, no authenticated downloads were attempted, and no test suite was run. Findings should be closed only after the required regression/integration tests pass.


## Architecture clarification — support document/file platforms generally (13 Dec 2026)

The remediation target is **not** a ChatGPT-only or GitHub-only downloader. SM-11 and SM-12 are concrete examples that exposed a broader architectural gap. The product requirement is to download files from arbitrary compatible websites and document/file platforms, including platforms not yet known when Spider Manager is released.

### SM-15 — No provider-neutral file acquisition and resolution layer
**Severity: Critical (architecture / extensibility)**  
**Scope:** Cross-cutting; extension → native host → UI → provider resolution → download engine → persistence.

The current path largely treats a user-supplied URL as the final resource URL, then validates its scheme and passes it to a protocol/download handler. That works for ordinary direct HTTP(S)/FTP links, but a document/file platform may provide a web-page URL, an authenticated browser resource, a signed/redirecting URL, a repository/file-view URL, a generated browser blob, or an export operation that must first be requested. These are different acquisition mechanisms and cannot all be solved by rewriting a URL or adding a site hostname to an allowlist.

**Required architectural fix:** Introduce a provider-neutral acquisition pipeline with a registry of optional site/platform adapters. The generic pipeline must remain useful without a dedicated adapter; adapters extend it for platforms that need special resolution or an authorized API/session.

Recommended stages and contracts:

1. **Input classifier:** Identify the input kind without assuming it is a final file URL: direct URL, HTML/document page, browser download event, browser blob, platform share/view link, repository/archive/release link, local file, or unsupported internal reference. Keep the original URL and provenance.
2. **Generic resolver:** For ordinary HTTP(S), inspect redirects, response status, Content-Disposition, MIME type, content length and a bounded response signature. Distinguish a real file response from an HTML login page, preview page, error page or repository directory. Never mark an HTML response as the requested document merely because the HTTP status is 200.
3. **Provider adapter registry:** Define a stable interface such as can_handle(input, context), resolve(input, context), list_files(...) where applicable, and open_download(...)/stream_to_sink(...). An adapter returns a normalized acquisition result: final resource or stream, safe filename, expected size/hash when available, MIME, origin/redirect policy, required auth scope, expiry, and cleanup/cancel operation. Register adapters by capability/provider identifier, not scattered hostname conditionals.
4. **Browser-session bridge:** For resources the logged-in browser can access, request a user-authorized download through the originating tab/session or pass a short-lived, origin-scoped authorization context. Do not export all browser cookies to the native app or reuse credentials across origins. If a platform uses a browser-generated blob, transfer bytes in bounded chunks with backpressure, cancellation and integrity verification.
5. **Authenticated API adapters:** Where a platform requires an API/export workflow, use its documented API or user-authorized integration. Ask for least-privilege authorization, handle token expiry/revocation/rate limits and never bypass paywalls, permissions, access controls or service restrictions. Do not assume a copied page URL grants access.
6. **Unified transfer engine:** Once an adapter has produced a real byte stream or authorized resource URL, route it through the same queue, segmented/resumable transfer, checksum, retry, progress, destination and history mechanisms. Preserve request context only for the resource origin and re-evaluate credentials on every redirect.
7. **Failure taxonomy and UX:** Report actionable categories such as unsupported link type, sign-in required, permission denied, expired share link, export required, rate limited, provider unavailable, HTML instead of file, unsupported blob size and network failure. Retry only transient failures; do not endlessly retry authorization or unsupported-input errors.
8. **Safe extension model:** Make adapters independently testable and versioned. A platform without a dedicated adapter should still work when it exposes a normal direct file URL or a browser download event. If it requires a proprietary export/API flow, report that a compatible adapter or authorized connector is needed rather than pretending universal support is already present.

**Coverage target:** Common direct-download hosts and document/file workflows should work through the generic path where possible. Dedicated adapters should be added for platforms whose link formats or export/authentication flows require them. Examples include cloud-drive/share links, online document editors/export endpoints, code/repository hosting, learning/document portals, webmail attachment downloads, and generated browser downloads. These are capability categories, not a promise that every vendor or private resource works without authorization.

**Required generic regression matrix:**
- Direct PDF/DOCX/XLSX/PPTX/CSV/TXT/JSON/ZIP and unknown-extension downloads.
- Content-Disposition filenames (including UTF-8), MIME mismatch, missing MIME, chunked/unknown length and large files.
- Redirect chains, signed/expiring URLs, cross-origin redirects and credential stripping.
- Public and authenticated resources; logged-out, expired-token, revoked-access and insufficient-permission cases.
- HTML login/preview/error pages returned with HTTP 200; detect and report rather than saving them as the requested file.
- Browser-managed downloads, browser blobs, tab closure, cancellation, interrupted transfer and integrity mismatch.
- Provider adapters: match/no-match, malformed response, timeout, rate limit, cancellation, token expiry, and fallback to generic handling.
- Verify the same queue/progress/resume/checksum/history behavior regardless of which adapter acquired the bytes.

### Updated implementation priority

1. **P0:** Build the provider-neutral acquisition contract and credential/origin isolation (SM-13, SM-15).
2. **P1:** General browser download interception and generic response/file detection (SM-10).
3. **P1:** Browser-session and bounded blob transfer support (SM-14).
4. **P1:** Add initial reference adapters for GitHub and ChatGPT-compatible authorized file acquisition (SM-11, SM-12), using them to validate the adapter interface—not as the only supported providers.
5. **P2:** Add further provider adapters based on actual user demand and platform API availability.
6. Run the full generic regression matrix and provider-specific integration tests before closing any finding.

**Acceptance criterion:** Adding support for a new platform that exposes a standard direct file response must not require a new provider adapter. Adding support for a platform with a proprietary link/export/authentication workflow should require only a new adapter implementing the documented contract, not changes throughout the queue or transfer engine.
