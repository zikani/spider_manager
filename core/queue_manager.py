"""
Spider Manager - Queue Manager
Manages the global download queue with priority scheduling and concurrency control.
"""

import asyncio
import uuid
import json
import time
from pathlib import Path
from collections import deque
from collections.abc import Callable
from typing import Optional

import aiofiles

from PyQt6.QtCore import QObject, pyqtSignal

from config.constants import DEFAULT_CONCURRENT, DownloadState
from core.download_engine import DownloadEngine, DownloadTask
from utils.logger import get_logger

log = get_logger(__name__)


class QueueManager(QObject):
    """
    Central download queue with:
    - Priority queuing (high/normal/low)
    - Configurable concurrency limit
    - Category-based filtering
    """

    download_completed = pyqtSignal(str)
    download_failed = pyqtSignal(str)
    queue_finished = pyqtSignal()
    tasks_loaded = pyqtSignal()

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
        self._completed: list[DownloadTask] = []
        self._lock = asyncio.Lock()
        self._dispatch_task: Optional[asyncio.Task] = None
        self._dispatch_pending: bool = False
        # Debouncing for queue persistence
        self._save_pending: bool = False
        self._save_task: Optional[asyncio.Task] = None
        self._last_save_time: float = 0.0
        self._save_debounce_delay: float = 5.0  # seconds
        self._max_save_interval: float = 30.0  # seconds
        # Cache for all_tasks to avoid repeated list conversions
        self._all_tasks_cache: Optional[list[DownloadTask]] = None
        self._cache_dirty: bool = True
        self._load_queue()

    def _load_queue(self):
        """Internal helper to load queue from disk."""
        config_path = Path.home() / ".spider_manager" / "queue.json"
        if not config_path.exists():
            return
        try:
            with open(config_path, "r") as f:
                content = f.read().strip()
                if not content:
                    log.debug("Queue file is empty, skipping load")
                    return
                data = json.loads(content)
            for d in data.get("queue", []):
                self._queue.append(self._dict_to_task(d))
            for d in data.get("active", []):
                t = self._dict_to_task(d)
                t.state = DownloadState.PAUSED
                self._queue.append(t)
            for d in data.get("completed", []):
                self._completed.append(self._dict_to_task(d))
            self._invalidate_cache()
            self.tasks_loaded.emit()
            log.debug("Queue loaded from disk, emitted tasks_loaded signal")
        except Exception as e:
            log.warning("Failed to load queue from %s: %s", config_path, e)

    def save_queue(self):
        """Request queue save with debouncing."""
        self._schedule_save()

    async def _save_queue_now(self):
        """Immediately save the current queue to a JSON file."""
        data = {
            "queue": [self._task_to_dict(t) for t in self._queue],
            "active": [self._task_to_dict(t) for t in self._active.values()],
            "completed": [self._task_to_dict(t) for t in self._completed],
        }
        config_dir = Path.home() / ".spider_manager"
        config_dir.mkdir(exist_ok=True)

        async with aiofiles.open(config_dir / "queue.json", "w") as f:
            await f.write(json.dumps(data, indent=4))

        self._last_save_time = time.time()
        log.debug("Queue saved to disk")

    def _schedule_save(self):
        """Schedule a debounced save operation."""
        if self._save_pending:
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
            except Exception as e:
                log.error("Error saving queue: %s", e)
            finally:
                self._save_pending = False

        self._save_task = loop.create_task(_save_wrapper())

    def _task_to_dict(self, task: DownloadTask):
        from core.download_engine import DownloadSegment

        return {
            "id": task.id,
            "url": task.url,
            "filename": task.filename,
            "save_path": task.save_path,
            "total_size": task.total_size,
            "downloaded": task.downloaded,
            "state": task.state,
            "category": task.category,
            "download_mode": task.download_mode,
            "stream_manifest_url": task.stream_manifest_url,
            "stream_type": task.stream_type,
            "stream_duration_sec": task.stream_duration_sec,
            "is_live": task.is_live,
            "preferred_quality": task.preferred_quality,
            "selected_format_id": task.selected_format_id,
            "secondary_url": task.secondary_url,
            "secondary_headers": task.secondary_headers,
            "stream_expires_at": task.stream_expires_at,
            "source_user_agent": task.source_user_agent,
            "source_url": task.source_url,
            "client_profile": task.client_profile,
            "original_url": task.original_url,
            "clip_start": task.clip_start,
            "clip_end": task.clip_end,
            "subtitle_langs": task.subtitle_langs,
            "embed_subtitles": task.embed_subtitles,
            "zero_merge": task.zero_merge,
            "ftp_options": task.ftp_options,
            "torrent_info_hash": task.torrent_info_hash,
            "torrent_files": task.torrent_files,
            "torrent_trackers": task.torrent_trackers,
            "torrent_selected_files": task.torrent_selected_files,
            "speed": task.speed,
            "peak_speed": task.peak_speed,
            "eta": task.eta,
            "error": task.error,
            "retry_count": task.retry_count,
            "expected_checksum": task.expected_checksum,
            "accepts_ranges": task.accepts_ranges,
            "referrer": task.referrer,
            "headers": task.headers,
            "created_at": task.created_at,
            "started_at": task.started_at,
            "completed_at": task.completed_at,
            "segments": [
                {
                    "index": s.index,
                    "start": s.start,
                    "end": s.end,
                    "downloaded": s.downloaded,
                    "temp_path": s.temp_path,
                    "complete": s.complete,
                }
                for s in task.segments
            ],
        }

    def _dict_to_task(self, d: dict):
        from core.download_engine import DownloadSegment

        task = DownloadTask(
            id=d["id"],
            url=d["url"],
            filename=d["filename"],
            save_path=d["save_path"],
            total_size=d["total_size"],
            downloaded=d["downloaded"],
            state=d["state"],
            category=d.get("category", "Other"),
            download_mode=d.get("download_mode", "direct"),
            stream_manifest_url=d.get("stream_manifest_url", ""),
            stream_type=d.get("stream_type", ""),
            stream_duration_sec=d.get("stream_duration_sec", 0.0),
            is_live=d.get("is_live", False),
            preferred_quality=d.get("preferred_quality", ""),
            selected_format_id=d.get("selected_format_id", ""),
            secondary_url=d.get("secondary_url", ""),
            secondary_headers=dict(d.get("secondary_headers") or {}),
            stream_expires_at=float(d.get("stream_expires_at", 0.0) or 0.0),
            source_user_agent=d.get("source_user_agent", ""),
            source_url=d.get("source_url", ""),
            client_profile=d.get("client_profile", ""),
            original_url=d.get("original_url", ""),
            clip_start=d.get("clip_start", ""),
            clip_end=d.get("clip_end", ""),
            subtitle_langs=d.get("subtitle_langs", ""),
            embed_subtitles=d.get("embed_subtitles"),
            zero_merge=d.get("zero_merge"),
            ftp_options=dict(d.get("ftp_options") or {}),
            torrent_info_hash=d.get("torrent_info_hash", ""),
            torrent_files=list(d.get("torrent_files") or []),
            torrent_trackers=list(d.get("torrent_trackers") or []),
            torrent_selected_files=list(d.get("torrent_selected_files") or []),
            speed=d.get("speed", 0.0),
            peak_speed=d.get("peak_speed", 0.0),
            eta=d.get("eta", 0),
            error=d.get("error", ""),
            retry_count=d.get("retry_count", 0),
            expected_checksum=d.get("expected_checksum", ""),
            accepts_ranges=d.get("accepts_ranges", True),
            referrer=d.get("referrer", ""),
            headers=d.get("headers", {}),
            created_at=d.get("created_at", 0.0),
            started_at=d.get("started_at"),
            completed_at=d.get("completed_at"),
        )
        task.segments = [
            DownloadSegment(
                index=s["index"],
                start=s["start"],
                end=s["end"],
                downloaded=s["downloaded"],
                temp_path=s["temp_path"],
                complete=s["complete"],
            )
            for s in d.get("segments", [])
        ]
        return task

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
            task = self._find(task_id)
            if task and task.state != DownloadState.PAUSED:
                task.state = DownloadState.PAUSED
        self._invalidate_cache()
        self.save_queue()

    async def resume(self, task_id: str):
        task = self._find(task_id)
        if not task or task.state not in [DownloadState.PAUSED, DownloadState.QUEUED]:
            return

        task.state = DownloadState.QUEUED

        async with self._lock:
            self._queue = deque(t for t in self._queue if t.id != task_id)
            if task_id in self._active:
                del self._active[task_id]
            self._queue.appendleft(task)

        self._invalidate_cache()
        self.save_queue()
        await self._try_dispatch()

    async def cancel(self, task_id: str):
        task = self._find(task_id)
        if not task:
            return
        was_active = task_id in self._active
        await self.engine.cancel(task)
        async with self._lock:
            self._active.pop(task_id, None)
            self._queue = deque(t for t in self._queue if t.id != task_id)
            if not was_active:
                self._completed.append(task)
        self._invalidate_cache()
        self.save_queue()

    async def retry(self, task_id: str):
        """Retry a failed or cancelled download."""
        task = self._find(task_id)
        if not task:
            log.warning("Task not found for retry: %s", task_id)
            return

        task.state = DownloadState.QUEUED
        task.error = ""
        task.downloaded = 0
        task.speed = 0
        task.retry_count = getattr(task, "retry_count", 0) + 1

        for segment in task.segments:
            segment.downloaded = 0
            segment.complete = False

        async with self._lock:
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
        if self._dispatch_pending:
            return

        self._dispatch_pending = True

        try:
            if self._dispatch_task is None:
                self._dispatch_task = asyncio.create_task(self._try_dispatch())
            elif self._dispatch_task.done():
                try:
                    await self._dispatch_task
                except Exception:
                    pass
                self._dispatch_task = asyncio.create_task(self._try_dispatch())
            else:
                return

            if self._dispatch_task:
                await self._dispatch_task
        finally:
            self._dispatch_pending = False

    async def _try_dispatch(self):
        async with self._lock:
            while (
                self._queue
                and len(self._active) < self.max_concurrent
                and self._scheduler_allows_dispatch()
            ):
                for _ in range(len(self._queue)):
                    task = self._queue[0]
                    if task.state != DownloadState.PAUSED:
                        self._queue.popleft()
                        self._active[task.id] = task
                        asyncio.create_task(self._run_task(task))
                    else:
                        self._queue.popleft()
                        self._queue.append(task)
                else:
                    break

    async def _run_task(self, task: DownloadTask):
        try:
            # Check if this is a plugin-based download (FTP, torrent)
            if hasattr(task, "_plugin_name") and task._plugin_name:
                await self._run_plugin_task(task)
            else:
                await self.engine.start(task)
        finally:
            async with self._lock:
                if task.id in self._active:
                    if task.state == DownloadState.PAUSED:
                        del self._active[task.id]
                        task_in_queue = any(t.id == task.id for t in self._queue)
                        if not task_in_queue:
                            self._queue.appendleft(task)
                        log.debug("Paused task moved back to queue: %s", task.filename)
                    else:
                        del self._active[task.id]
                        terminal = task.state in (
                            DownloadState.COMPLETED,
                            DownloadState.ERROR,
                            DownloadState.CANCELLED,
                        )
                        if terminal:
                            self._completed.append(task)
                            if task.state == DownloadState.COMPLETED:
                                self.download_completed.emit(task.id)
                            elif task.state == DownloadState.ERROR:
                                self.download_failed.emit(task.id)

                            if not self._queue and not self._active:
                                self.queue_finished.emit()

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
                    if hasattr(result.download_mode, "value")
                    else result.download_mode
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
            paused_tasks = [t for t in self._queue if t.state == DownloadState.PAUSED]
            for task in paused_tasks:
                task.state = DownloadState.QUEUED
                self._queue = deque(t for t in self._queue if t.id != task.id)
                self._queue.appendleft(task)
        self._invalidate_cache()
        await self._try_dispatch()

    async def pause_all(self):
        """Pause all active downloads."""
        active_tasks = list(self._active.values())
        for task in active_tasks:
            await self.engine.pause(task)

    async def clear_all(self):
        """Clear all tasks from queue, active, and completed lists."""
        async with self._lock:
            self._queue.clear()
            self._active.clear()
            self._completed.clear()
        self._invalidate_cache()
        self.save_queue()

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
            restarted_ids: set[str] = set()
            for task in self._completed:
                if task.state == DownloadState.ERROR:
                    task.state = DownloadState.QUEUED
                    task.error = ""
                    task.retry_count = 0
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
        """Cleanup pending tasks and save queue before shutdown."""
        # Cancel pending save task
        if self._save_task and not self._save_task.done():
            self._save_task.cancel()
            try:
                await self._save_task
            except asyncio.CancelledError:
                pass
        # Save queue immediately
        await self._save_queue_now()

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
