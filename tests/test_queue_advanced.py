"""
Advanced tests for QueueManager.
Tests queue ordering, persistence, scheduler integration, and signal emission.
"""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from config.constants import DownloadState
from core.download_engine import DownloadEngine
from core.queue_manager import QueueManager


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Isolate ~/.spider_manager/queue.json per test to prevent cross-test bleed."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    return fake_home


async def _wait_until(predicate, timeout: float = 3.0, interval: float = 0.01) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            break
        await asyncio.sleep(interval)


class TestQueueOrdering:
    """Test queue ordering operations (move_to_top, move_up, move_down, move_to_bottom)."""

    @pytest.mark.asyncio
    async def test_move_to_top_dispatched_first(self, tmp_path):
        """Test moving a queued task to the top causes it to dispatch first."""
        engine = DownloadEngine(segments=1)
        started_ids: list[str] = []

        async def fake_start(task):
            started_ids.append(task.id)
            task.state = DownloadState.COMPLETED

        engine.start = fake_start
        allowed = {"val": False}
        q = QueueManager(engine, max_concurrent=1, scheduler_allows_dispatch=lambda: allowed["val"])

        t1 = q.create_task("http://example.com/first.bin", "first.bin", str(tmp_path))
        t2 = q.create_task("http://example.com/second.bin", "second.bin", str(tmp_path))
        await q.add(t1)
        await q.add(t2)

        await q.move_to_top(t2.id)
        assert list(q._queue)[0].id == t2.id

        allowed["val"] = True
        await q.wake_dispatch()
        await _wait_until(lambda: len(started_ids) >= 1)

        assert started_ids[0] == t2.id
        await q.shutdown()
        await engine.close()

    @pytest.mark.asyncio
    async def test_fifo_dispatch_order(self, tmp_path):
        """Test tasks dispatch in FIFO queue order."""
        engine = DownloadEngine(segments=1)
        started_ids: list[str] = []

        async def fake_start(task):
            started_ids.append(task.id)
            task.state = DownloadState.COMPLETED

        engine.start = fake_start
        allowed = {"val": False}
        q = QueueManager(engine, max_concurrent=2, scheduler_allows_dispatch=lambda: allowed["val"])

        t1 = q.create_task("http://example.com/1.bin", "1.bin", str(tmp_path))
        t2 = q.create_task("http://example.com/2.bin", "2.bin", str(tmp_path))
        await q.add(t1)
        await q.add(t2)

        allowed["val"] = True
        await q.wake_dispatch()
        await _wait_until(lambda: len(started_ids) >= 2)

        assert started_ids == [t1.id, t2.id]
        await q.shutdown()
        await engine.close()

    @pytest.mark.asyncio
    async def test_move_up_down_bottom(self, tmp_path):
        """Test relative reordering with move_up, move_down, move_to_bottom."""
        engine = DownloadEngine(segments=1)
        q = QueueManager(engine, max_concurrent=1, scheduler_allows_dispatch=lambda: False)

        t1 = q.create_task("http://example.com/1.bin", "1.bin", str(tmp_path))
        t2 = q.create_task("http://example.com/2.bin", "2.bin", str(tmp_path))
        t3 = q.create_task("http://example.com/3.bin", "3.bin", str(tmp_path))
        await q.add(t1)
        await q.add(t2)
        await q.add(t3)

        await q.move_up(t3.id)
        assert [t.id for t in q._queue] == [t1.id, t3.id, t2.id]

        await q.move_down(t1.id)
        assert [t.id for t in q._queue] == [t3.id, t1.id, t2.id]

        await q.move_to_bottom(t3.id)
        assert [t.id for t in q._queue] == [t1.id, t2.id, t3.id]

        await q.shutdown()
        await engine.close()


class TestCategoryFiltering:
    """Test category tracking and statistics across queued tasks."""

    @pytest.mark.asyncio
    async def test_filter_by_category(self, tmp_path):
        """Test filtering tasks by category via all_tasks."""
        engine = DownloadEngine(segments=1)
        q = QueueManager(engine, max_concurrent=1, scheduler_allows_dispatch=lambda: False)

        video_task = q.create_task(
            "http://example.com/video.mp4", "video.mp4", str(tmp_path), category="Video"
        )
        audio_task = q.create_task(
            "http://example.com/audio.mp3", "audio.mp3", str(tmp_path), category="Audio"
        )
        doc_task = q.create_task(
            "http://example.com/doc.pdf", "doc.pdf", str(tmp_path), category="Document"
        )
        await q.add(video_task)
        await q.add(audio_task)
        await q.add(doc_task)

        video_tasks = [t for t in q.all_tasks if t.category == "Video"]
        audio_tasks = [t for t in q.all_tasks if t.category == "Audio"]
        assert len(video_tasks) == 1
        assert len(audio_tasks) == 1

        await q.shutdown()
        await engine.close()

    @pytest.mark.asyncio
    async def test_stats_counts(self, tmp_path):
        """Test QueueManager.get_stats tracking."""
        engine = DownloadEngine(segments=1)
        q = QueueManager(engine, max_concurrent=1, scheduler_allows_dispatch=lambda: False)

        await q.add(
            q.create_task("http://example.com/1.mp4", "1.mp4", str(tmp_path), category="Video")
        )
        await q.add(
            q.create_task("http://example.com/2.mp4", "2.mp4", str(tmp_path), category="Video")
        )
        await q.add(
            q.create_task("http://example.com/1.mp3", "1.mp3", str(tmp_path), category="Audio")
        )

        stats = q.get_stats()
        assert stats["queued"] == 3
        assert stats["active"] == 0

        await q.shutdown()
        await engine.close()


class TestQueuePersistence:
    """Test queue save and load functionality."""

    @pytest.mark.asyncio
    async def test_save_queue(self, tmp_path, isolated_home):
        """Test saving queue to disk via shutdown/_save_queue_now."""
        engine = DownloadEngine(segments=1)
        q = QueueManager(engine, max_concurrent=1, scheduler_allows_dispatch=lambda: False)

        task1 = q.create_task("http://example.com/1.bin", "1.bin", str(tmp_path))
        task2 = q.create_task("http://example.com/2.bin", "2.bin", str(tmp_path))
        await q.add(task1)
        await q.add(task2)

        await q._save_queue_now()

        config_path = isolated_home / ".spider_manager" / "queue.json"
        assert config_path.exists()

        data = json.loads(config_path.read_text(encoding="utf-8"))
        assert "queue" in data
        assert len(data["queue"]) == 2

        await engine.close()

    @pytest.mark.asyncio
    async def test_load_queue(self, tmp_path, isolated_home):
        """Test loading queue from disk."""
        engine = DownloadEngine(segments=1)
        config_dir = isolated_home / ".spider_manager"
        config_dir.mkdir(exist_ok=True)

        saved_data = {
            "queue": [
                {
                    "id": "test-1",
                    "url": "http://example.com/1.bin",
                    "filename": "1.bin",
                    "save_path": str(tmp_path),
                    "total_size": 1000,
                    "downloaded": 0,
                    "state": "queued",
                    "category": "Other",
                    "segments": [],
                }
            ],
            "active": [],
            "completed": [],
        }
        (config_dir / "queue.json").write_text(json.dumps(saved_data), encoding="utf-8")

        q = QueueManager(engine, max_concurrent=1)
        assert len(q._queue) == 1
        assert q._queue[0].id == "test-1"

        await engine.close()

    @pytest.mark.asyncio
    async def test_load_active_as_paused(self, tmp_path, isolated_home):
        """Test that active tasks are loaded as paused."""
        engine = DownloadEngine(segments=1)
        config_dir = isolated_home / ".spider_manager"
        config_dir.mkdir(exist_ok=True)

        saved_data = {
            "queue": [],
            "active": [
                {
                    "id": "active-1",
                    "url": "http://example.com/1.bin",
                    "filename": "1.bin",
                    "save_path": str(tmp_path),
                    "total_size": 1000,
                    "downloaded": 500,
                    "state": "downloading",
                    "category": "Other",
                    "segments": [],
                }
            ],
            "completed": [],
        }
        (config_dir / "queue.json").write_text(json.dumps(saved_data), encoding="utf-8")

        q = QueueManager(engine, max_concurrent=1)
        assert len(q._queue) == 1
        assert q._queue[0].state == DownloadState.PAUSED

        await engine.close()

    @pytest.mark.asyncio
    async def test_load_completed_tasks(self, tmp_path, isolated_home):
        """Test that completed tasks are loaded correctly."""
        engine = DownloadEngine(segments=1)
        config_dir = isolated_home / ".spider_manager"
        config_dir.mkdir(exist_ok=True)

        saved_data = {
            "queue": [],
            "active": [],
            "completed": [
                {
                    "id": "completed-1",
                    "url": "http://example.com/1.bin",
                    "filename": "1.bin",
                    "save_path": str(tmp_path),
                    "total_size": 1000,
                    "downloaded": 1000,
                    "state": "completed",
                    "category": "Other",
                    "segments": [],
                }
            ],
        }
        (config_dir / "queue.json").write_text(json.dumps(saved_data), encoding="utf-8")

        q = QueueManager(engine, max_concurrent=1)
        assert len(q._completed) == 1
        assert q._completed[0].state == DownloadState.COMPLETED

        await engine.close()


class TestSchedulerIntegration:
    """Test scheduler integration with queue dispatch."""

    @pytest.mark.asyncio
    async def test_scheduler_blocks_dispatch(self, tmp_path):
        """Test that scheduler blocks dispatch when outside time window."""
        engine = DownloadEngine(segments=1)
        engine.start = AsyncMock()
        q = QueueManager(engine, max_concurrent=1, scheduler_allows_dispatch=lambda: False)

        task = q.create_task("http://example.com/file.bin", "file.bin", str(tmp_path))
        await q.add(task)
        await asyncio.sleep(0.05)

        engine.start.assert_not_awaited()
        await q.shutdown()
        await engine.close()

    @pytest.mark.asyncio
    async def test_scheduler_allows_dispatch(self, tmp_path):
        """Test that scheduler allows dispatch when inside time window."""
        engine = DownloadEngine(segments=1)
        engine.start = AsyncMock()
        q = QueueManager(engine, max_concurrent=1, scheduler_allows_dispatch=lambda: True)

        task = q.create_task("http://example.com/file.bin", "file.bin", str(tmp_path))
        await q.add(task)
        await _wait_until(lambda: engine.start.await_count >= 1)

        engine.start.assert_awaited()
        await q.shutdown()
        await engine.close()

    @pytest.mark.asyncio
    async def test_scheduler_dynamic_change(self, tmp_path):
        """Test that scheduler changes are respected dynamically."""
        engine = DownloadEngine(segments=1)
        engine.start = AsyncMock()
        scheduler_state = {"allowed": False}

        q = QueueManager(
            engine,
            max_concurrent=1,
            scheduler_allows_dispatch=lambda: scheduler_state["allowed"],
        )

        task = q.create_task("http://example.com/file.bin", "file.bin", str(tmp_path))
        await q.add(task)
        await asyncio.sleep(0.05)
        engine.start.assert_not_awaited()

        scheduler_state["allowed"] = True
        await q.wake_dispatch()
        await _wait_until(lambda: engine.start.await_count >= 1)

        engine.start.assert_awaited()
        await q.shutdown()
        await engine.close()


class TestConcurrentLimit:
    """Test concurrent download limit enforcement."""

    @pytest.mark.asyncio
    async def test_max_concurrent_respected(self, tmp_path):
        """Test that max concurrent limit is respected while tasks are in flight."""
        engine = DownloadEngine(segments=1)
        release = asyncio.Event()

        async def slow_start(task):
            task.state = DownloadState.DOWNLOADING
            await release.wait()
            task.state = DownloadState.COMPLETED

        engine.start = slow_start
        q = QueueManager(engine, max_concurrent=2)

        for i in range(5):
            task = q.create_task(f"http://example.com/{i}.bin", f"{i}.bin", str(tmp_path))
            await q.add(task)

        await _wait_until(lambda: len(q._active) == 2)
        assert len(q._active) == 2

        release.set()
        await _wait_until(lambda: len(q._active) == 0)
        await q.shutdown()
        await engine.close()

    @pytest.mark.asyncio
    async def test_concurrent_limit_zero(self, tmp_path):
        """Test that concurrent limit of 0 blocks all downloads."""
        engine = DownloadEngine(segments=1)
        engine.start = AsyncMock()
        q = QueueManager(engine, max_concurrent=0)

        task = q.create_task("http://example.com/file.bin", "file.bin", str(tmp_path))
        await q.add(task)
        await asyncio.sleep(0.05)

        assert len(q._active) == 0
        await q.shutdown()
        await engine.close()

    @pytest.mark.asyncio
    async def test_concurrent_limit_update(self, tmp_path):
        """Test that concurrent limit can be updated dynamically."""
        engine = DownloadEngine(segments=1)
        release = asyncio.Event()

        async def slow_start(task):
            task.state = DownloadState.DOWNLOADING
            await release.wait()
            task.state = DownloadState.COMPLETED

        engine.start = slow_start
        q = QueueManager(engine, max_concurrent=1)

        for i in range(3):
            task = q.create_task(f"http://example.com/{i}.bin", f"{i}.bin", str(tmp_path))
            await q.add(task)

        await _wait_until(lambda: len(q._active) == 1)
        assert len(q._active) == 1

        q.set_max_concurrent(3)
        await q.wake_dispatch()
        await _wait_until(lambda: len(q._active) == 3)
        assert len(q._active) == 3

        release.set()
        await _wait_until(lambda: len(q._active) == 0)
        await q.shutdown()
        await engine.close()


class TestTaskStateTransitions:
    """Test task state transitions."""

    @pytest.mark.asyncio
    async def test_queued_to_downloading(self, tmp_path):
        """Test transition from queued to downloading."""
        engine = DownloadEngine(segments=1)
        release = asyncio.Event()

        async def fake_start(task):
            task.state = DownloadState.DOWNLOADING
            await release.wait()
            task.state = DownloadState.COMPLETED

        engine.start = fake_start
        q = QueueManager(engine, max_concurrent=1)

        task = q.create_task("http://example.com/file.bin", "file.bin", str(tmp_path))
        assert task.state == DownloadState.QUEUED

        await q.add(task)
        await _wait_until(lambda: task.state == DownloadState.DOWNLOADING)
        assert task.state == DownloadState.DOWNLOADING

        release.set()
        await _wait_until(lambda: task.state == DownloadState.COMPLETED)
        await q.shutdown()
        await engine.close()

    @pytest.mark.asyncio
    async def test_downloading_to_completed(self, tmp_path):
        """Test transition from downloading to completed."""
        engine = DownloadEngine(segments=1)

        async def fake_start(task):
            task.state = DownloadState.DOWNLOADING
            await asyncio.sleep(0.02)
            task.state = DownloadState.COMPLETED
            task.downloaded = task.total_size

        engine.start = fake_start
        q = QueueManager(engine, max_concurrent=1)

        task = q.create_task("http://example.com/file.bin", "file.bin", str(tmp_path))
        task.total_size = 1000
        await q.add(task)
        await _wait_until(lambda: task.state == DownloadState.COMPLETED and task in q._completed)

        assert task.state == DownloadState.COMPLETED
        assert task in q._completed
        await q.shutdown()
        await engine.close()

    @pytest.mark.asyncio
    async def test_downloading_to_error(self, tmp_path, monkeypatch):
        """Test transition from downloading to error."""
        monkeypatch.setattr(QueueManager, "_auto_retry_eligible", staticmethod(lambda task: False))
        engine = DownloadEngine(segments=1)

        async def fake_start(task):
            task.state = DownloadState.DOWNLOADING
            await asyncio.sleep(0.02)
            task.state = DownloadState.ERROR
            task.error = "Connection failed"

        engine.start = fake_start
        q = QueueManager(engine, max_concurrent=1)

        task = q.create_task("http://example.com/file.bin", "file.bin", str(tmp_path))
        await q.add(task)
        await _wait_until(lambda: task.state == DownloadState.ERROR)

        assert task.state == DownloadState.ERROR
        assert task.error == "Connection failed"
        await q.shutdown()
        await engine.close()

    @pytest.mark.asyncio
    async def test_pause_resume_cycle(self, tmp_path):
        """Test pause and resume cycle."""
        engine = DownloadEngine(segments=1)
        paused_ev = asyncio.Event()
        finish_ev = asyncio.Event()

        async def fake_start(task):
            task.state = DownloadState.DOWNLOADING
            if not paused_ev.is_set():
                await paused_ev.wait()
            else:
                await finish_ev.wait()
                task.state = DownloadState.COMPLETED

        async def fake_pause(task):
            task.state = DownloadState.PAUSED
            paused_ev.set()

        engine.start = fake_start
        engine.pause = fake_pause
        q = QueueManager(engine, max_concurrent=1)

        task = q.create_task("http://example.com/file.bin", "file.bin", str(tmp_path))
        await q.add(task)
        await _wait_until(lambda: task.state == DownloadState.DOWNLOADING)

        await q.pause(task.id)
        await _wait_until(lambda: task.state == DownloadState.PAUSED)
        assert task.state == DownloadState.PAUSED

        await q.resume(task.id)
        await _wait_until(lambda: task.state == DownloadState.DOWNLOADING)
        assert task.state == DownloadState.DOWNLOADING

        finish_ev.set()
        await _wait_until(lambda: task.state == DownloadState.COMPLETED)
        await q.shutdown()
        await engine.close()


class TestAutoRetry:
    """Test automatic retry of failed downloads."""

    @pytest.mark.asyncio
    async def test_error_task_auto_retries_then_completes(self, tmp_path, monkeypatch):
        """A failed task is requeued and completes on the next attempt."""
        monkeypatch.setattr("config.settings.get_max_task_retries", lambda: 3)
        monkeypatch.setattr(QueueManager, "_auto_retry_delay", staticmethod(lambda task: 0.01))
        engine = DownloadEngine(segments=1)
        calls = {"n": 0}

        async def fake_start(task):
            calls["n"] += 1
            task.state = DownloadState.DOWNLOADING
            await asyncio.sleep(0.01)
            if calls["n"] == 1:
                task.state = DownloadState.ERROR
                task.error = "transient failure"
            else:
                task.state = DownloadState.COMPLETED

        engine.start = fake_start
        q = QueueManager(engine, max_concurrent=1)

        task = q.create_task("http://example.com/file.bin", "file.bin", str(tmp_path))
        await q.add(task)
        await _wait_until(lambda: task.state == DownloadState.COMPLETED and calls["n"] >= 2)

        assert task.state == DownloadState.COMPLETED
        assert task.retry_count == 1
        assert calls["n"] == 2
        await q.shutdown()
        await engine.close()

    @pytest.mark.asyncio
    async def test_error_task_gives_up_after_max_retries(self, tmp_path, monkeypatch):
        """A persistently failing task ends in ERROR after max retries."""
        monkeypatch.setattr("config.settings.get_max_task_retries", lambda: 2)
        monkeypatch.setattr(QueueManager, "_auto_retry_delay", staticmethod(lambda task: 0.01))
        engine = DownloadEngine(segments=1)

        async def fake_start(task):
            task.state = DownloadState.DOWNLOADING
            await asyncio.sleep(0.01)
            task.state = DownloadState.ERROR
            task.error = "always fails"

        engine.start = fake_start
        q = QueueManager(engine, max_concurrent=1)

        failed_ids = []
        q.download_failed.connect(lambda tid: failed_ids.append(tid))

        task = q.create_task("http://example.com/file.bin", "file.bin", str(tmp_path))
        await q.add(task)
        await _wait_until(lambda: task.state == DownloadState.ERROR and task.id in failed_ids)

        assert task.state == DownloadState.ERROR
        assert task.retry_count == 2
        assert task.id in failed_ids
        await q.shutdown()
        await engine.close()

    @pytest.mark.asyncio
    async def test_non_retryable_category_not_retried(self, tmp_path, monkeypatch):
        """Failures classified as non-retryable go straight to ERROR."""
        monkeypatch.setattr("config.settings.get_max_task_retries", lambda: 5)
        engine = DownloadEngine(segments=1)

        async def fake_start(task):
            task.state = DownloadState.DOWNLOADING
            await asyncio.sleep(0.01)
            task.state = DownloadState.ERROR
            task.error = "sign in required"
            task.failure_category = "sign_in_required"

        engine.start = fake_start
        q = QueueManager(engine, max_concurrent=1)

        task = q.create_task("http://example.com/file.bin", "file.bin", str(tmp_path))
        await q.add(task)
        await _wait_until(lambda: task.state == DownloadState.ERROR)

        assert task.state == DownloadState.ERROR
        assert task.retry_count == 0
        await q.shutdown()
        await engine.close()


class TestSignalEmission:
    """Test signal emission for events."""

    @pytest.mark.asyncio
    async def test_download_completed_signal(self, tmp_path):
        """Test download_completed signal emission."""
        engine = DownloadEngine(segments=1)

        async def fake_start(task):
            task.state = DownloadState.DOWNLOADING
            await asyncio.sleep(0.02)
            task.state = DownloadState.COMPLETED

        engine.start = fake_start
        q = QueueManager(engine, max_concurrent=1)

        completed_ids = []
        q.download_completed.connect(lambda tid: completed_ids.append(tid))

        task = q.create_task("http://example.com/file.bin", "file.bin", str(tmp_path))
        await q.add(task)
        await _wait_until(lambda: task.id in completed_ids)

        assert task.id in completed_ids
        await q.shutdown()
        await engine.close()

    @pytest.mark.asyncio
    async def test_download_failed_signal(self, tmp_path, monkeypatch):
        """Test download_failed signal emission."""
        monkeypatch.setattr(QueueManager, "_auto_retry_eligible", staticmethod(lambda task: False))
        engine = DownloadEngine(segments=1)

        async def fake_start(task):
            task.state = DownloadState.DOWNLOADING
            await asyncio.sleep(0.02)
            task.state = DownloadState.ERROR

        engine.start = fake_start
        q = QueueManager(engine, max_concurrent=1)

        failed_ids = []
        q.download_failed.connect(lambda tid: failed_ids.append(tid))

        task = q.create_task("http://example.com/file.bin", "file.bin", str(tmp_path))
        await q.add(task)
        await _wait_until(lambda: task.id in failed_ids)

        assert task.id in failed_ids
        await q.shutdown()
        await engine.close()

    @pytest.mark.asyncio
    async def test_queue_finished_signal(self, tmp_path):
        """Test queue_finished signal emission."""
        engine = DownloadEngine(segments=1)

        async def fake_start(task):
            task.state = DownloadState.DOWNLOADING
            await asyncio.sleep(0.02)
            task.state = DownloadState.COMPLETED

        engine.start = fake_start
        q = QueueManager(engine, max_concurrent=1)

        finished_called = []
        q.queue_finished.connect(lambda: finished_called.append(True))

        task = q.create_task("http://example.com/file.bin", "file.bin", str(tmp_path))
        await q.add(task)
        await _wait_until(lambda: len(finished_called) > 0)

        assert len(finished_called) > 0
        await q.shutdown()
        await engine.close()


class TestTaskManagement:
    """Test task management operations."""

    @pytest.mark.asyncio
    async def test_remove_task_from_queue(self, tmp_path):
        """Test removing a queued task from queue."""
        engine = DownloadEngine(segments=1)
        q = QueueManager(engine, max_concurrent=1, scheduler_allows_dispatch=lambda: False)

        task = q.create_task("http://example.com/file.bin", "file.bin", str(tmp_path))
        await q.add(task)
        q.remove(task.id)

        assert task not in q._queue
        assert task.id not in q._active
        await q.shutdown()
        await engine.close()

    @pytest.mark.asyncio
    async def test_clear_queue(self, tmp_path):
        """Test clearing all tasks from queue."""
        engine = DownloadEngine(segments=1)
        q = QueueManager(engine, max_concurrent=1, scheduler_allows_dispatch=lambda: False)

        for i in range(5):
            task = q.create_task(f"http://example.com/{i}.bin", f"{i}.bin", str(tmp_path))
            await q.add(task)

        await q.clear_all()
        assert len(q._queue) == 0
        await q.shutdown()
        await engine.close()

    @pytest.mark.asyncio
    async def test_restart_failed(self, tmp_path):
        """Test restarting failed tasks back to queue."""
        engine = DownloadEngine(segments=1)
        q = QueueManager(engine, max_concurrent=1, scheduler_allows_dispatch=lambda: False)

        task = q.create_task("http://example.com/file.bin", "file.bin", str(tmp_path))
        task.state = DownloadState.ERROR
        task.error = "Network failure"
        q._completed.append(task)

        await q.restart_failed()
        assert len(q._completed) == 0
        assert len(q._queue) == 1
        assert q._queue[0].state == DownloadState.QUEUED
        await q.shutdown()
        await engine.close()

    @pytest.mark.asyncio
    async def test_get_task_by_id(self, tmp_path):
        """Test retrieving task by ID via _find."""
        engine = DownloadEngine(segments=1)
        q = QueueManager(engine, max_concurrent=1, scheduler_allows_dispatch=lambda: False)

        task = q.create_task("http://example.com/file.bin", "file.bin", str(tmp_path))
        await q.add(task)

        found = q._find(task.id)
        assert found is not None
        assert found.id == task.id

        not_found = q._find("non-existent")
        assert not_found is None
        await q.shutdown()
        await engine.close()


class TestCloudStorageRouting:
    """Cloud-storage URLs on 'direct' tasks are routed to the yt-dlp pipeline."""

    @pytest.mark.asyncio
    async def test_cloud_url_routes_to_ytdlp(self, tmp_path):
        from core.download_engine import DownloadTask

        engine = DownloadEngine(segments=1)
        ran = {}

        async def fake_ytdlp(task):
            ran["mode"] = task.download_mode
            task.state = DownloadState.COMPLETED

        engine._run_ytdlp = fake_ytdlp
        task = DownloadTask(
            id="cloud-1",
            url="https://drive.usercontent.google.com/download?id=abc123&export=download",
            filename="file.bin",
            save_path=str(tmp_path),
            download_mode="direct",
        )
        await engine.start(task)

        assert ran["mode"] == "ytdlp"
        assert task.download_mode == "ytdlp"
        await engine.close()

    @pytest.mark.asyncio
    async def test_direct_cdn_url_stays_direct(self, tmp_path):
        from core.download_engine import DownloadTask

        engine = DownloadEngine(segments=1)
        ran = {}

        async def fake_direct(task):
            ran["mode"] = task.download_mode
            task.state = DownloadState.COMPLETED

        engine._run_direct = fake_direct
        task = DownloadTask(
            id="cdn-1",
            url="https://dl.dropboxusercontent.com/s/abc/file.zip",
            filename="file.zip",
            save_path=str(tmp_path),
            download_mode="direct",
        )
        await engine.start(task)

        assert ran["mode"] == "direct"
        assert task.download_mode == "direct"
        await engine.close()
