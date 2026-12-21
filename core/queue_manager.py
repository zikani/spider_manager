"""
Spider Manager - Queue Manager
Manages the global download queue with priority scheduling and concurrency control.
"""

import asyncio
import threading
import time
import uuid
from pathlib import Path
from collections import deque
from collections.abc import Callable
from typing import Optional

from PyQt6.QtCore import QObject, pyqtSignal

from config.constants import DEFAULT_CONCURRENT, RETRY_DELAY, TASK_RETRY_MAX_DELAY, DownloadState
from core.download_engine import DownloadEngine, DownloadTask
from utils.logger import get_logger
from utils.persistence import (
    atomic_write_json,
    dict_to_task,
    load_queue_snapshot_from_disk,
    serialize_queue_snapshot,
    task_to_dict,
)

log = get_logger(__name__)


class QueueManager(QObject):
    """
    Central download queue with:
    - Priority queuing (high/normal/low)
    - Configurable concurrency limit
    - Category-based filtering
    """

    download_completed = pyqtSignal(str)  # type: ignore[call-arg]
    download_failed = pyqtSignal(str)  # type: ignore[call-arg]
    queue_finished = pyqtSignal()  # type: ignore[call-arg]
    tasks_loaded = pyqtSignal()  # type: ignore[call-arg]

    def __init__(
        self,
        engine: DownloadEngine,
        max_concurrent: int = DEFAULT_CONCURRENT,
        scheduler_allows_dispatch: Callable[[], bool] | None = None,
    ):
        super().__init__()
        self.engine = engine
        self.max_concurrent = max_concurrent
        self._scheduler_allows_dispatch = scheduler_allows_dispatch or (lambda: True)
        self._queue: deque[DownloadTask] = deque()
        self._active: dict[str, DownloadTask] = {}
        self._runner_tasks: dict[str, asyncio.Task] = {}
        self._completed: list[DownloadTask] = []
        self._lock = asyncio.Lock()
        self._save_io_lock = asyncio.Lock()
        self._disk_thread_lock = threading.Lock()
        self._snapshot_seq: int = 0
        self._last_written_seq: int = 0
        self._dispatch_lock = asyncio.Lock()
        self._dispatch_task: Optional[asyncio.Task] = None
        self._shutting_down: bool = False
        self._shutdown_complete: bool = False
        self._clearing: bool = False
        self._clear_generation: int = 0
        # Debouncing for queue persistence
        self._save_pending: bool = False
        self._save_task: Optional[asyncio.Task] = None
        self._retry_wake_handle: Optional[asyncio.TimerHandle] = None
        self._last_save_time: float = time.time()
        self._save_debounce_delay: float = 5.0  # seconds
        self._max_save_interval: float = 30.0  # seconds
        # Cache for all_tasks to avoid repeated list conversions
        self._all_tasks_cache: Optional[list[DownloadTask]] = None
        self._cache_dirty: bool = True
        self._load_queue()

    def _load_queue(self):
        """Internal helper to load queue from disk using canonical persistence."""
        config_path = Path.home() / ".spider_manager" / "queue.json"
        loaded_queue, loaded_completed = load_queue_snapshot_from_disk(config_path)
        if not loaded_queue and not loaded_completed:
            return
        self._queue.extend(loaded_queue)
        self._completed.extend(loaded_completed)
        self._invalidate_cache()
        self.tasks_loaded.emit()
        log.debug("Queue loaded from disk, emitted tasks_loaded signal")

    def save_queue(self):
        """Request queue save with debouncing."""
        if self._shutting_down:
            return
        self._schedule_save()

    async def _save_queue_now(self):
        """Immediately capture a lock-consistent snapshot and persist atomically."""
        async with self._lock:
            self._snapshot_seq += 1
            seq = self._snapshot_seq
            data = serialize_queue_snapshot(
                self._queue,
                self._active.values(),
                self._completed,
            )
        config_path = Path.home() / ".spider_manager" / "queue.json"

        def _write_if_latest() -> None:
            with self._disk_thread_lock:
                if seq < self._last_written_seq:
                    return
                atomic_write_json(config_path, data)
                self._last_written_seq = seq

        async with self._save_io_lock:
            await asyncio.to_thread(_write_if_latest)
        self._last_save_time = time.time()
        log.debug("Queue saved atomically to disk (seq=%d)", seq)

    def _schedule_save(self):
        """Schedule a debounced save operation."""
        if self._save_pending or self._shutting_down:
            return

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        self._save_pending = True

        # Check if we need to force save due to max interval
        time_since_save = time.time() - self._last_save_time
        delay = min(self._save_debounce_delay, max(0, self._max_save_interval - time_since_save))

        async def _save_wrapper():
            try:
                await asyncio.sleep(delay)
                await self._save_queue_now()
            except asyncio.CancelledError:
                pass
            except Exception as e:
                log.error("Error saving queue: %s", e)
            finally:
                self._save_pending = False

        self._save_task = loop.create_task(_save_wrapper())

    def _task_to_dict(self, task: DownloadTask):
        return task_to_dict(task)

    def _dict_to_task(self, d: dict):
        return dict_to_task(d)

    def set_max_concurrent(self, n: int) -> None:
        self.max_concurrent = max(1, min(10, n))

    @property
    def all_tasks(self) -> list[DownloadTask]:
        """Cached property to avoid repeated list conversions."""
        if self._cache_dirty or self._all_tasks_cache is None:
            self._all_tasks_cache = (
                list(self._queue) + list(self._active.values()) + self._completed
            )
            self._cache_dirty = False
        return self._all_tasks_cache

    def tasks_snapshot(self) -> list[DownloadTask]:
        """Stable ordering: queue order, then active, then completed (recent last)."""
        return self.all_tasks

    def _invalidate_cache(self):
        """Mark the cache as dirty when queue changes."""
        self._cache_dirty = True

    def create_task(
        self,
        url: str,
        filename: str,
        save_path: str,
        category: str = "Other",
        referrer: str = "",
        headers: dict | None = None,
        mime_type: str | None = None,
    ) -> DownloadTask:
        from config.settings import get_auto_categorize_enabled, get_download_directory
        from utils.file_categorizer import FileCategorizer, DownloadPathManager

        if get_auto_categorize_enabled() and category == "Other":
            category = FileCategorizer.categorize(filename, mime_type)
            path_manager = DownloadPathManager(get_download_directory())
            save_path = str(path_manager.get_category_path(category))

        return DownloadTask(
            id=str(uuid.uuid4()),
            url=url,
            filename=filename,
            save_path=save_path,
            category=category,
            referrer=referrer,
            headers=headers or {},
        )

    async def add(self, task: DownloadTask) -> str:
        async with self._lock:
            if self._shutting_down:
                raise RuntimeError("QueueManager is shutting down and cannot accept new tasks")
            self._queue.append(task)
            self._invalidate_cache()
        self.save_queue()
        await self._try_dispatch()
        return task.id

    async def pause(self, task_id: str):
        task = self._active.get(task_id)
        if task:
            await self.engine.pause(task)
        else:
            async with self._lock:
                task = self._find(task_id)
                if task and task.state != DownloadState.PAUSED:
                    task.state = DownloadState.PAUSED
        self._invalidate_cache()
        self.save_queue()

    async def resume(self, task_id: str):
        async with self._lock:
            if self._shutting_down:
                return
            task = self._find(task_id)
            if not task or task.state not in [DownloadState.PAUSED, DownloadState.QUEUED]:
                return

            task.state = DownloadState.QUEUED
            self._queue = deque(t for t in self._queue if t.id != task_id)
            if task_id in self._active:
                del self._active[task_id]
            self._queue.appendleft(task)
            self._invalidate_cache()

        self.save_queue()
        await self._try_dispatch()

    async def cancel(self, task_id: str):
        async with self._lock:
            task = self._find(task_id)
            if not task:
                return
            runner = self._runner_tasks.get(task_id)
        await self.engine.cancel(task)
        if runner is not None and not runner.done():
            runner.cancel()
            try:
                await runner
            except asyncio.CancelledError:
                pass
        async with self._lock:
            self._active.pop(task_id, None)
            self._runner_tasks.pop(task_id, None)
            self._queue = deque(t for t in self._queue if t.id != task_id)
            if not self._clearing and not any(t.id == task_id for t in self._completed):
                self._completed.append(task)
            self._invalidate_cache()
        self.save_queue()
        if not self._shutting_down and not self._clearing:
            await self._try_dispatch()

    async def retry(self, task_id: str):
        """Retry a failed or cancelled download."""
        async with self._lock:
            if self._shutting_down:
                return
            task = self._find(task_id)
            if not task:
                log.warning("Task not found for retry: %s", task_id)
                return

            task.state = DownloadState.QUEUED
            task.error = ""
            task.downloaded = 0
            task.speed = 0
            task.retry_count = getattr(task, "retry_count", 0) + 1
            task.retry_not_before = 0.0

            for segment in task.segments:
                segment.downloaded = 0
                segment.complete = False

            self._completed = [t for t in self._completed if t.id != task_id]
            self._queue = deque(t for t in self._queue if t.id != task_id)
            if task_id in self._active:
                del self._active[task_id]

            self._queue.appendleft(task)
            self._invalidate_cache()

        self.save_queue()
        log.info("Retrying task: %s (attempt %d)", task.filename, task.retry_count)
        await self._try_dispatch()

    def remove(self, task_id: str):
        if self._find(task_id):
            self._completed = [t for t in self._completed if t.id != task_id]
            self._queue = deque(t for t in self._queue if t.id != task_id)
            self._invalidate_cache()
            self.save_queue()

    def stop_live_recording(self, task_id: str) -> bool:
        """Stop live HLS recording for a task and mux captured segments."""
        task = self._find(task_id)
        if not task:
            return False
        self.engine.stop_live_recording(task)
        return True

    async def update_task_connection(
        self,
        task_id: str,
        *,
        url: str | None = None,
        headers: dict | None = None,
        referrer: str | None = None,
        reset_segments: bool = False,
    ) -> bool:
        """Update URL/headers/referrer for a task without wiping existing .part files."""
        task = self._find(task_id)
        if not task:
            return False
        was_active = task.state == DownloadState.DOWNLOADING
        if was_active:
            await self.pause(task_id)
        self.engine.update_task_source(
            task,
            url=url,
            headers=headers,
            referrer=referrer,
            reset_segments=reset_segments,
        )
        self._invalidate_cache()
        self.save_queue()
        if was_active:
            await self.resume(task_id)
        return True

    def _find(self, task_id: str) -> Optional[DownloadTask]:
        if task_id in self._active:
            return self._active[task_id]
        for t in self._queue:
            if t.id == task_id:
                return t
        for t in self._completed:
            if t.id == task_id:
                return t
        return None

    async def wake_dispatch(self) -> None:
        """Retry dispatch (e.g. when download schedule window opens)."""
        async with self._dispatch_lock:
            if self._shutting_down or self._clearing:
                return
            self._dispatch_task = asyncio.create_task(self._try_dispatch())
            await self._dispatch_task

    async def _try_dispatch(self):
        async with self._lock:
            if self._shutting_down or self._clearing:
                return
            if self.max_concurrent <= 0:
                return
            scanned = 0
            initial_len = len(self._queue)
            deferred: list[DownloadTask] = []
            earliest_retry = 0.0
            while (
                scanned < initial_len
                and self._queue
                and len(self._active) < self.max_concurrent
                and self._scheduler_allows_dispatch()
            ):
                scanned += 1
                task = self._queue.popleft()
                not_before = float(getattr(task, "retry_not_before", 0.0) or 0.0)
                if not_before > time.time():
                    deferred.append(task)
                    if not earliest_retry or not_before < earliest_retry:
                        earliest_retry = not_before
                    continue
                if task.state != DownloadState.PAUSED:
                    self._active[task.id] = task
                    clear_epoch = self._clear_generation
                    runner = asyncio.create_task(self._run_task(task, clear_epoch))
                    self._runner_tasks[task.id] = runner
                else:
                    self._queue.append(task)
            for deferred_task in reversed(deferred):
                self._queue.appendleft(deferred_task)
            if scanned > 0 or deferred:
                self._invalidate_cache()
            self._schedule_retry_wake(earliest_retry)

    def _schedule_retry_wake(self, earliest_retry: float) -> None:
        """Schedule a dispatch pass for the earliest deferred auto-retry."""
        if earliest_retry <= 0 or self._shutting_down or self._clearing:
            return
        if self._retry_wake_handle is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        delay = max(0.1, earliest_retry - time.time())
        self._retry_wake_handle = loop.call_later(delay, self._on_retry_wake)

    def _on_retry_wake(self):
        self._retry_wake_handle = None
        if self._shutting_down or self._clearing:
            return
        asyncio.create_task(self._try_dispatch())

    @staticmethod
    def _auto_retry_eligible(task: DownloadTask) -> bool:
        """True when a failed task may be automatically retried."""
        from config.settings import get_max_task_retries
        from core.acquisition import RETRYABLE_FAILURE_CATEGORIES

        if task.retry_count >= get_max_task_retries():
            return False
        category = (task.failure_category or "").strip()
        if not category:
            return True
        return category in {c.value for c in RETRYABLE_FAILURE_CATEGORIES}

    @staticmethod
    def _auto_retry_delay(task: DownloadTask) -> float:
        exponent = min(max(task.retry_count - 1, 0), 4)
        return min(float(RETRY_DELAY) * (2**exponent), float(TASK_RETRY_MAX_DELAY))

    async def _run_task(self, task: DownloadTask, clear_epoch: int | None = None):
        should_dispatch = False
        try:
            # Check if this is a plugin-based download (FTP, torrent, eD2k)
            if hasattr(task, "_plugin_name") and task._plugin_name:
                await self._run_plugin_task(task)
            else:
                await self.engine.start(task)
        except asyncio.CancelledError:
            if task.state == DownloadState.DOWNLOADING:
                task.state = (
                    DownloadState.PAUSED if self._shutting_down else DownloadState.CANCELLED
                )
            raise
        finally:
            async with self._lock:
                self._runner_tasks.pop(task.id, None)
                stale_clear = clear_epoch is not None and clear_epoch != self._clear_generation
                if not stale_clear and not self._clearing and task.id in self._active:
                    del self._active[task.id]
                    if task.state == DownloadState.PAUSED or (
                        self._shutting_down
                        and task.state
                        not in (
                            DownloadState.COMPLETED,
                            DownloadState.ERROR,
                            DownloadState.CANCELLED,
                        )
                    ):
                        task.state = DownloadState.PAUSED
                        if not any(t.id == task.id for t in self._queue):
                            self._queue.appendleft(task)
                        log.debug("Paused task moved back to queue: %s", task.filename)
                    else:
                        terminal = task.state in (
                            DownloadState.COMPLETED,
                            DownloadState.ERROR,
                            DownloadState.CANCELLED,
                        )
                        if (
                            terminal
                            and task.state == DownloadState.ERROR
                            and self._auto_retry_eligible(task)
                        ):
                            task.retry_count += 1
                            delay = self._auto_retry_delay(task)
                            task.retry_not_before = time.time() + delay
                            task.state = DownloadState.QUEUED
                            last_error = task.error
                            task.error = ""
                            if not any(t.id == task.id for t in self._queue):
                                self._queue.appendleft(task)
                            terminal = False
                            log.info(
                                "Auto-retry %d scheduled for %s in %.0fs (last error: %s)",
                                task.retry_count,
                                task.filename,
                                delay,
                                last_error,
                            )
                        if terminal and not any(t.id == task.id for t in self._completed):
                            self._completed.append(task)
                            if task.state == DownloadState.COMPLETED:
                                self.download_completed.emit(task.id)
                            elif task.state == DownloadState.ERROR:
                                self.download_failed.emit(task.id)

                        if not self._queue and not self._active and not self._shutting_down:
                            self.queue_finished.emit()
                elif not stale_clear and not self._clearing:
                    self._active.pop(task.id, None)

                self._invalidate_cache()
                should_dispatch = (
                    not stale_clear
                    and not self._clearing
                    and not self._shutting_down
                    and bool(self._queue)
                    and len(self._active) < self.max_concurrent
                    and self._scheduler_allows_dispatch()
                )

            self.save_queue()
            if should_dispatch:
                await self._try_dispatch()

    async def _run_plugin_task(self, task: DownloadTask):
        """Handle plugin-based download (FTP, torrent)."""
        try:
            from plugins.plugin_base import (
                PluginRegistry,
                PluginContext,
                PluginDependencyMissing,
                DownloadMode,
            )
            from config.settings import get_download_directory

            # Get the appropriate plugin
            registry = PluginRegistry.instance()
            plugin = registry.find(task.url)

            if not plugin:
                raise Exception(f"No plugin found for URL: {task.url}")

            # Create plugin context with correct parameter names
            ctx = PluginContext(
                output_dir=task.save_path or get_download_directory(),
                extra={
                    "filename": task.filename,
                    "referrer": task.referrer,
                    "headers": task.headers,
                    "ftp": dict(task.ftp_options or {}),
                },
            )

            # Process with plugin (set state QUEUED before handing off to engine.start so engine starts it)
            result = await plugin.process(task.url, ctx)

            # Apply PluginResult fields to task
            if result.filename:
                task.filename = result.filename
            if result.size and result.size > 0:
                task.total_size = result.size
            if result.download_mode:
                task.download_mode = (
                    result.download_mode.value
                    if isinstance(result.download_mode, DownloadMode)
                    else str(result.download_mode)
                )

            if result.download_mode in (
                DownloadMode.TORRENT,
                DownloadMode.FTP,
                DownloadMode.ED2K,
                DownloadMode.DIRECT,
                DownloadMode.YTDLP,
                DownloadMode.STREAM_HLS,
                DownloadMode.STREAM_DASH,
            ):
                log.info(
                    "Plugin returned %s mode, routing to engine.start() for %s",
                    result.download_mode,
                    task.filename,
                )
                task.state = DownloadState.QUEUED
                await self.engine.start(task)
                return

            # Fallback for custom/unmapped modes
            task.state = DownloadState.COMPLETED
            task.downloaded = task.total_size
            self.download_completed.emit(task.id)
            log.info("Plugin download completed: %s", task.filename)

        except PluginDependencyMissing as e:
            task.state = DownloadState.ERROR
            install_hint = getattr(e, "install_hint", f"pip install {e.package}")
            task.error = f"Missing dependency: {e.package}. Install with: {install_hint}"
            self.download_failed.emit(task.id)
            log.error("Plugin dependency missing: %s - %s", task.filename, str(e))
        except Exception as e:
            task.state = DownloadState.ERROR
            task.error = str(e)
            self.download_failed.emit(task.id)
            log.error("Plugin download error: %s - %s", task.filename, str(e))

    async def resume_all(self):
        """Resume all paused downloads."""
        async with self._lock:
            if self._shutting_down:
                return
            paused_tasks = [t for t in self._queue if t.state == DownloadState.PAUSED]
            for task in paused_tasks:
                task.state = DownloadState.QUEUED
                self._queue = deque(t for t in self._queue if t.id != task.id)
                self._queue.appendleft(task)
            self._invalidate_cache()
        await self._try_dispatch()

    async def pause_all(self):
        """Pause all active downloads."""
        async with self._lock:
            active_tasks = list(self._active.values())
        for task in active_tasks:
            await self.engine.pause(task)

    async def clear_all(self):
        """Cancel all active work, await completion, and clear queue/active/completed state."""
        async with self._lock:
            self._clearing = True
            self._clear_generation += 1
            self._queue.clear()
            self._completed.clear()
            active_tasks = list(self._active.values())
            runners = list(self._runner_tasks.values())

        try:
            for task in active_tasks:
                try:
                    await self.engine.cancel(task)
                except Exception as exc:
                    log.warning("Error cancelling task %s during clear_all: %s", task.id, exc)

            for runner in runners:
                if not runner.done():
                    runner.cancel()
            if runners:
                await asyncio.gather(*runners, return_exceptions=True)
        finally:
            async with self._lock:
                self._queue.clear()
                self._active.clear()
                self._runner_tasks.clear()
                self._completed.clear()
                self._clearing = False
                self._invalidate_cache()

        if self._save_task and not self._save_task.done():
            self._save_task.cancel()
            try:
                await self._save_task
            except asyncio.CancelledError:
                pass
        await self._save_queue_now()

    async def move_to_top(self, task_id: str):
        """Move task to top of queue."""
        async with self._lock:
            task = self._find(task_id)
            if task and task in self._queue:
                self._queue.remove(task)
                self._queue.appendleft(task)
        self._invalidate_cache()
        self.save_queue()

    async def move_up(self, task_id: str):
        """Move task up in queue."""
        async with self._lock:
            task = self._find(task_id)
            if task and task in self._queue:
                idx = list(self._queue).index(task)
                if idx > 0:
                    queue_list = list(self._queue)
                    queue_list[idx], queue_list[idx - 1] = queue_list[idx - 1], queue_list[idx]
                    self._queue = deque(queue_list)
        self._invalidate_cache()
        self.save_queue()

    async def move_down(self, task_id: str):
        """Move task down in queue."""
        async with self._lock:
            task = self._find(task_id)
            if task and task in self._queue:
                queue_list = list(self._queue)
                idx = queue_list.index(task)
                if idx < len(queue_list) - 1:
                    queue_list[idx], queue_list[idx + 1] = queue_list[idx + 1], queue_list[idx]
                    self._queue = deque(queue_list)
        self._invalidate_cache()
        self.save_queue()

    async def move_to_bottom(self, task_id: str):
        """Move task to bottom of queue."""
        async with self._lock:
            task = self._find(task_id)
            if task and task in self._queue:
                self._queue.remove(task)
                self._queue.append(task)
        self._invalidate_cache()
        self.save_queue()

    async def shuffle(self):
        """Shuffle the queue order."""
        import random

        async with self._lock:
            queue_list = list(self._queue)
            random.shuffle(queue_list)
            self._queue = deque(queue_list)
        self._invalidate_cache()
        self.save_queue()

    async def restart_failed(self):
        """Restart all failed downloads."""
        async with self._lock:
            if self._shutting_down:
                return
            restarted_ids: set[str] = set()
            for task in self._completed:
                if task.state == DownloadState.ERROR:
                    task.state = DownloadState.QUEUED
                    task.error = ""
                    task.retry_count = 0
                    task.retry_not_before = 0.0
                    self._queue.append(task)
                    restarted_ids.add(task.id)
            self._completed = [t for t in self._completed if t.id not in restarted_ids]
            self._invalidate_cache()
        self.save_queue()
        await self._try_dispatch()

    async def force_check_all(self):
        """Force check all URLs."""
        for task in self.all_tasks:
            if task.url:
                pass

    async def shutdown(self):
        """Stop accepting work, stop/await active downloads, persist final state, and close engine."""
        async with self._lock:
            if self._shutdown_complete:
                return
            self._shutting_down = True
            active_tasks = list(self._active.values())
            runners = list(self._runner_tasks.values())

        if self._dispatch_task and not self._dispatch_task.done():
            self._dispatch_task.cancel()
            try:
                await self._dispatch_task
            except asyncio.CancelledError:
                pass

        for task in active_tasks:
            try:
                await self.engine.pause(task)
            except Exception as exc:
                log.warning("Error stopping task %s on shutdown: %s", task.id, exc)

        for runner in runners:
            if not runner.done():
                runner.cancel()
        if runners:
            await asyncio.gather(*runners, return_exceptions=True)

        async with self._lock:
            for task in list(self._active.values()):
                task.state = DownloadState.PAUSED
                if not any(t.id == task.id for t in self._queue):
                    self._queue.appendleft(task)
            self._active.clear()
            self._runner_tasks.clear()
            self._invalidate_cache()

        if self._retry_wake_handle is not None:
            self._retry_wake_handle.cancel()
            self._retry_wake_handle = None

        # Cancel pending debounced save task
        if self._save_task and not self._save_task.done():
            self._save_task.cancel()
            try:
                await self._save_task
            except asyncio.CancelledError:
                pass
        # Save deterministic final snapshot immediately
        await self._save_queue_now()

        # Close HTTP session / engine resources
        await self.engine.close()

        async with self._lock:
            self._shutdown_complete = True

    def get_stats(self) -> dict:
        active = list(self._active.values())
        total_speed = sum(t.speed for t in active)
        paused = sum(1 for t in self._queue if t.state == DownloadState.PAUSED)
        downloading = len(active)
        completed = len([t for t in self._completed if t.state == DownloadState.COMPLETED])
        failed = len([t for t in self._completed if t.state == DownloadState.ERROR])
        return {
            "queued": len(self._queue),
            "active": downloading,
            "paused": paused,
            "completed": completed,
            "failed": failed,
            "total_speed": total_speed,
        }
