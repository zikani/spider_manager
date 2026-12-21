"""Regression tests covering all audit findings SM-01 through SM-07 and RPC hardening."""

from __future__ import annotations

import asyncio
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

import aiohttp
import pytest

from config.constants import DownloadState
from core.aria2_rpc import Aria2RPCServer, is_strong_rpc_secret
from core.download_engine import (
    DownloadEngine,
    DownloadSegment,
    DownloadTask,
    RangeResumeError,
    StreamSegment,
)
from core.queue_manager import QueueManager
from main import run_app_shutdown
from utils import persistence


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Isolate ~/.spider_manager per test."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    return fake_home


class TestSM01ConcurrencyCeiling:
    """SM-01: Dispatch pass never exceeds configured max_concurrent."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("limit", [1, 3, 10])
    async def test_dispatch_enforces_concurrency_ceiling(self, tmp_path, limit):
        engine = DownloadEngine(segments=1)
        state = {"active": 0, "max_seen": 0, "done": 0}
        all_done = asyncio.Event()

        async def instrumented_start(task: DownloadTask):
            state["active"] += 1
            state["max_seen"] = max(state["max_seen"], state["active"])
            task.state = DownloadState.DOWNLOADING
            await asyncio.sleep(0.01)
            state["active"] -= 1
            state["done"] += 1
            task.state = DownloadState.COMPLETED
            if state["done"] >= 20:
                all_done.set()

        engine.start = instrumented_start
        allowed = {"val": False}
        q = QueueManager(
            engine,
            max_concurrent=limit,
            scheduler_allows_dispatch=lambda: allowed["val"],
        )

        tasks = [
            q.create_task(f"http://example.com/{i}.bin", f"{i}.bin", str(tmp_path))
            for i in range(20)
        ]
        for t in tasks:
            await q.add(t)
        assert state["max_seen"] == 0

        allowed["val"] = True
        await asyncio.gather(q.wake_dispatch(), q.wake_dispatch(), q._try_dispatch())
        await asyncio.wait_for(all_done.wait(), timeout=5.0)
        await asyncio.sleep(0.02)

        assert state["max_seen"] <= limit
        assert state["done"] == 20
        await q.shutdown()

    @pytest.mark.asyncio
    async def test_simultaneous_add_resume_paused_and_completion(self, tmp_path):
        engine = DownloadEngine(segments=1)
        state = {"active": 0, "max_seen": 0, "done": 0}

        async def instrumented_start(task: DownloadTask):
            state["active"] += 1
            state["max_seen"] = max(state["max_seen"], state["active"])
            task.state = DownloadState.DOWNLOADING
            await asyncio.sleep(0.015)
            state["active"] -= 1
            state["done"] += 1
            task.state = DownloadState.COMPLETED

        engine.start = instrumented_start
        q = QueueManager(engine, max_concurrent=2)

        paused = q.create_task("http://example.com/paused.bin", "paused.bin", str(tmp_path))
        paused.state = DownloadState.PAUSED
        await q.add(paused)

        others = [
            q.create_task(f"http://example.com/f{i}.bin", f"f{i}.bin", str(tmp_path))
            for i in range(8)
        ]
        await asyncio.gather(*(q.add(t) for t in others), q.resume(paused.id))
        for _ in range(100):
            if state["done"] == 9:
                break
            await asyncio.sleep(0.02)

        assert state["done"] == 9
        assert state["max_seen"] <= 2
        await q.shutdown()


class TestSM02CompletionDrivenDispatch:
    """SM-02: Completing/failing/cancelling/pausing a task dispatches the next queued task."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("terminal_state", [DownloadState.COMPLETED, DownloadState.ERROR])
    async def test_terminal_completion_triggers_next_queued_task(
        self, tmp_path, terminal_state, monkeypatch
    ):
        # Auto-retry would requeue ERROR tasks; this test only covers dispatch chaining.
        monkeypatch.setattr(QueueManager, "_auto_retry_eligible", staticmethod(lambda task: False))
        engine = DownloadEngine(segments=1)
        started: list[str] = []

        async def fake_start(task: DownloadTask):
            started.append(task.id)
            task.state = DownloadState.DOWNLOADING
            await asyncio.sleep(0.01)
            task.state = terminal_state

        engine.start = fake_start
        allowed = {"val": False}
        q = QueueManager(engine, max_concurrent=1, scheduler_allows_dispatch=lambda: allowed["val"])

        t1 = q.create_task("http://example.com/1.bin", "1.bin", str(tmp_path))
        t2 = q.create_task("http://example.com/2.bin", "2.bin", str(tmp_path))
        t3 = q.create_task("http://example.com/3.bin", "3.bin", str(tmp_path))
        await q.add(t1)
        await q.add(t2)
        await q.add(t3)

        allowed["val"] = True
        await q.wake_dispatch()
        for _ in range(50):
            if len(started) == 3 and not q._active:
                break
            await asyncio.sleep(0.01)

        assert started == [t1.id, t2.id, t3.id]
        assert all(t.state == terminal_state for t in (t1, t2, t3))
        await q.shutdown()

    @pytest.mark.asyncio
    async def test_pause_and_cancel_and_plugin_completion_dispatch_next(self, tmp_path):
        engine = DownloadEngine(segments=1)
        gate1 = asyncio.Event()
        gate2 = asyncio.Event()
        started: list[str] = []

        async def fake_start(task: DownloadTask):
            started.append(task.id)
            task.state = DownloadState.DOWNLOADING
            if task.filename == "t1.bin":
                await gate1.wait()
                return
            if task.filename == "t2.bin":
                await gate2.wait()
                return
            task.state = DownloadState.COMPLETED

        async def fake_pause(task: DownloadTask):
            task.state = DownloadState.PAUSED
            gate1.set()

        engine.start = fake_start
        engine.pause = fake_pause
        allowed = {"val": False}
        q = QueueManager(engine, max_concurrent=1, scheduler_allows_dispatch=lambda: allowed["val"])

        t1 = q.create_task("http://example.com/t1.bin", "t1.bin", str(tmp_path))
        t2 = q.create_task("http://example.com/t2.bin", "t2.bin", str(tmp_path))
        t3 = q.create_task("http://example.com/t3.bin", "t3.bin", str(tmp_path))
        t3._plugin_name = "dummy"

        async def fake_run_plugin(task: DownloadTask):
            started.append(task.id)
            task.state = DownloadState.COMPLETED

        q._run_plugin_task = fake_run_plugin

        await q.add(t1)
        await q.add(t2)
        await q.add(t3)

        allowed["val"] = True
        await q.wake_dispatch()
        await asyncio.sleep(0.02)
        assert started == [t1.id]

        # Pausing t1 should automatically start t2
        await q.pause(t1.id)
        for _ in range(30):
            if t2.id in started:
                break
            await asyncio.sleep(0.01)
        assert t2.id in started

        # Cancelling t2 should automatically start plugin task t3
        await q.cancel(t2.id)
        for _ in range(30):
            if t3.id in started and t3.state == DownloadState.COMPLETED:
                break
            await asyncio.sleep(0.01)
        assert t3.id in started
        assert t3.state == DownloadState.COMPLETED
        await q.shutdown()


class TestSM03ClearAllSemantics:
    """SM-03: clear_all cancels active engine tasks, awaits runners, and persists empty state."""

    @pytest.mark.asyncio
    async def test_clear_all_stops_blocked_work_and_persists_empty(self, tmp_path, isolated_home):
        engine = DownloadEngine(segments=1)
        started = asyncio.Event()
        writes_after_clear = []
        clear_completed = {"done": False}
        cancelled_observed = []

        async def blocked_download(task: DownloadTask):
            task.state = DownloadState.DOWNLOADING
            started.set()
            try:
                while True:
                    await asyncio.sleep(0.01)
                    if clear_completed["done"]:
                        writes_after_clear.append(task.id)
            except asyncio.CancelledError:
                cancelled_observed.append(task.id)
                raise

        orig_cancel = engine.cancel

        async def spy_cancel(task: DownloadTask):
            cancelled_observed.append(f"engine:{task.id}")
            await orig_cancel(task)

        engine.start = blocked_download
        engine.cancel = spy_cancel

        q = QueueManager(engine, max_concurrent=1)
        t1 = q.create_task("http://example.com/active.bin", "active.bin", str(tmp_path))
        t2 = q.create_task("http://example.com/queued.bin", "queued.bin", str(tmp_path))
        await q.add(t1)
        await q.add(t2)
        await asyncio.wait_for(started.wait(), timeout=2.0)

        await q.clear_all()
        clear_completed["done"] = True
        await asyncio.sleep(0.04)

        assert f"engine:{t1.id}" in cancelled_observed
        assert writes_after_clear == []
        assert len(q._queue) == 0
        assert len(q._active) == 0
        assert len(q._completed) == 0
        assert len(q._runner_tasks) == 0

        qfile = isolated_home / ".spider_manager" / "queue.json"
        saved = json.loads(qfile.read_text(encoding="utf-8"))
        assert saved["queue"] == []
        assert saved["active"] == []
        assert saved["completed"] == []
        await q.shutdown()


class TestSM04DeterministicShutdown:
    """SM-04: Shutdown stops active runners, closes engine HTTP session, and reloads cleanly."""

    @pytest.mark.asyncio
    async def test_shutdown_stops_active_tasks_closes_session_and_reloads(self, tmp_path):
        engine = DownloadEngine(segments=1)
        await engine._get_session()
        assert engine._session is not None and not engine._session.closed

        http_started = asyncio.Event()
        plugin_started = asyncio.Event()

        async def active_http(task: DownloadTask):
            task.state = DownloadState.DOWNLOADING
            http_started.set()
            await asyncio.sleep(10)

        engine.start = active_http
        q = QueueManager(engine, max_concurrent=2)

        t_http = q.create_task("http://example.com/big.iso", "big.iso", str(tmp_path))
        t_stream = q.create_task("https://example.com/live.m3u8", "live.mp4", str(tmp_path))
        t_stream.download_mode = "stream_hls"
        t_plugin = q.create_task("ftp://example.com/pkg.tar.gz", "pkg.tar.gz", str(tmp_path))
        t_plugin._plugin_name = "ftp"

        async def active_plugin(_task: DownloadTask):
            plugin_started.set()
            await asyncio.sleep(10)

        q._run_plugin_task = active_plugin

        await q.add(t_http)
        await q.add(t_stream)
        await q.add(t_plugin)
        await asyncio.wait_for(http_started.wait(), timeout=2.0)

        stopped_calls = []

        class _FakeRPC:
            async def stop(self):
                stopped_calls.append("rpc")

        class _FakeIPC:
            async def stop(self):
                stopped_calls.append("ipc")

        rpc_holder = {"server": _FakeRPC()}
        await run_app_shutdown(queue=q, ipc_handler=_FakeIPC(), rpc_holder=rpc_holder)

        assert stopped_calls == ["rpc", "ipc"]
        assert rpc_holder["server"] is None
        assert engine._session is None
        assert len(q._active) == 0
        assert len(q._runner_tasks) == 0
        assert t_http.state == DownloadState.PAUSED
        assert t_stream.state == DownloadState.PAUSED

        # Verify persisted queue.json has no active tasks and reloads cleanly
        q2 = QueueManager(DownloadEngine(segments=1), max_concurrent=2)
        try:
            ids = {t.id for t in q2.all_tasks}
            assert {t_http.id, t_stream.id, t_plugin.id}.issubset(ids)
            assert len(q2._active) == 0
            assert all(
                t.state == DownloadState.PAUSED
                for t in q2._queue
                if t.id in {t_http.id, t_stream.id}
            )
        finally:
            await q2.shutdown()


class TestSM05AndSM06AtomicUnifiedPersistence:
    """SM-05 & SM-06: Atomic fsync+backup writes, lock-consistent snapshot, unified v2 schema."""

    @pytest.mark.asyncio
    async def test_atomic_write_failure_preserves_existing_queue_and_backup_recovery(
        self, tmp_path, isolated_home
    ):
        engine = DownloadEngine(segments=1)
        q = QueueManager(engine, max_concurrent=1, scheduler_allows_dispatch=lambda: False)
        t1 = q.create_task("http://example.com/good.bin", "good.bin", str(tmp_path))
        await q.add(t1)
        await q._save_queue_now()

        qfile = isolated_home / ".spider_manager" / "queue.json"
        original_text = qfile.read_text(encoding="utf-8")

        # Inject os.replace failure on second save
        t2 = q.create_task("http://example.com/new.bin", "new.bin", str(tmp_path))
        await q.add(t2)
        with patch("utils.persistence.os.replace", side_effect=OSError("disk full")):
            with pytest.raises(OSError, match="disk full"):
                await q._save_queue_now()

        assert qfile.read_text(encoding="utf-8") == original_text
        assert list(qfile.parent.glob("*.tmp")) == []

        # Save again normally so backup exists, then corrupt primary and verify backup fallback
        await q._save_queue_now()
        assert (qfile.parent / "queue.json.bak").exists()
        qfile.write_text("{CORRUPT-TRUNCATED-JSON", encoding="utf-8")

        reloaded = QueueManager(DownloadEngine(segments=1), max_concurrent=1)
        assert len(reloaded.all_tasks) >= 1
        await q.shutdown()
        await reloaded.shutdown()

    @pytest.mark.asyncio
    async def test_concurrent_mutation_during_save_is_lock_consistent(self, tmp_path):
        engine = DownloadEngine(segments=1)
        q = QueueManager(engine, max_concurrent=1, scheduler_allows_dispatch=lambda: False)
        for i in range(10):
            await q.add(q.create_task(f"http://example.com/{i}.bin", f"{i}.bin", str(tmp_path)))

        async def _mutate():
            for i in range(10, 25):
                await q.add(q.create_task(f"http://example.com/{i}.bin", f"{i}.bin", str(tmp_path)))
                await asyncio.sleep(0.001)

        await asyncio.gather(_mutate(), q._save_queue_now(), q._save_queue_now())
        qfile = Path.home() / ".spider_manager" / "queue.json"
        parsed = json.loads(qfile.read_text(encoding="utf-8"))
        assert parsed["version"] == persistence.QUEUE_SCHEMA_VERSION
        assert isinstance(parsed["queue"], list)
        await q.shutdown()

    def test_round_trip_all_task_fields_and_v1_migration(self, tmp_path):
        task = DownloadTask(
            id="roundtrip-1",
            url="https://gh-proxy.com/https://github.com/o/r/releases/download/v1/app.zip",
            filename="app.zip",
            save_path=str(tmp_path),
            total_size=4096,
            downloaded=1024,
            download_mode="stream_hls",
            stream_manifest_url="https://cdn.example.com/index.m3u8",
            stream_type="hls",
            stream_duration_sec=120.5,
            is_live=True,
            preferred_quality="1080p",
            selected_format_id="137+140",
            secondary_url="https://cdn.example.com/audio.m4a",
            secondary_headers={"X-Token": "abc"},
            stream_expires_at=123456.0,
            source_user_agent="Mozilla/5.0",
            source_url="https://example.com/watch",
            client_profile="chrome_131",
            original_url="https://github.com/o/r/releases/download/v1/app.zip",
            clip_start="00:00:10",
            clip_end="00:01:00",
            subtitle_langs="en.*",
            embed_subtitles=True,
            zero_merge=True,
            ftp_options={"passive": False, "tls": True},
            stop_live_requested=True,
            torrent_info_hash="a" * 40,
            torrent_files=[{"index": 0, "path": "app.zip", "size": 4096}],
            torrent_trackers=["udp://tracker.example.com:6969"],
            torrent_selected_files=[0],
            state=DownloadState.PAUSED,
            speed=500.0,
            peak_speed=900.0,
            eta=12,
            error="transient",
            retry_count=2,
            expected_checksum="sha256:" + "0" * 64,
            accepts_ranges=True,
            category="Program",
            referrer="https://github.com/",
            headers={"Authorization": "Bearer abc"},
            created_at=1000.0,
            started_at=1001.0,
            completed_at=None,
            segments=[
                DownloadSegment(
                    index=0, start=0, end=2047, downloaded=1024, temp_path="p0", complete=False
                )
            ],
            stream_segments=[
                StreamSegment(
                    url="https://cdn.example.com/s0.ts",
                    index=0,
                    duration_sec=4.0,
                    temp_path="s0.ts",
                    complete=True,
                )
            ],
        )

        # Canonical utils.persistence round-trip
        raw = persistence.task_to_dict(task)
        restored = persistence.dict_to_task(raw)
        assert persistence.task_to_dict(restored) == raw

        # Legacy persistence.save_queue / load_queue + v1 legacy "ps" migration
        v1_snapshot = {
            "queue": [
                {
                    "id": "v1-q",
                    "url": "https://example.com/a.zip",
                    "filename": "a.zip",
                    "save_path": str(tmp_path),
                    "total_size": 100,
                    "downloaded": 10,
                    "state": "ps",
                },
                {"bad": "missing required fields"},
            ],
            "active": [
                {
                    "id": "v1-a",
                    "url": "https://example.com/b.zip",
                    "filename": "b.zip",
                    "save_path": str(tmp_path),
                    "total_size": 200,
                    "downloaded": 50,
                    "state": "downloading",
                }
            ],
            "completed": [],
        }
        q_loaded, c_loaded = persistence.deserialize_queue_snapshot(v1_snapshot)
        assert [t.id for t in q_loaded] == ["v1-q", "v1-a"]
        assert q_loaded[0].state == DownloadState.PAUSED
        assert q_loaded[1].state == DownloadState.PAUSED
        assert c_loaded == []


class TestSM07AndRPCHardening:
    """SM-07 & protocol hardening for Aria2RPCServer."""

    @pytest.mark.asyncio
    async def test_requires_strong_secret_and_loopback_host(self, tmp_path):
        engine = DownloadEngine(segments=1)
        q = QueueManager(engine, max_concurrent=1)

        with pytest.raises(ValueError, match="loopback"):
            Aria2RPCServer(q, host="0.0.0.0", port=0, secret="StrongSecret-12345678")

        for bad_secret in ("", "short", "aaaaaaaaaaaaaaaaaaaa"):
            assert not is_strong_rpc_secret(bad_secret)
            rpc = Aria2RPCServer(q, host="127.0.0.1", port=0, secret=bad_secret)
            with pytest.raises(ValueError, match="high-entropy secret"):
                await rpc.start()

        await q.shutdown()

    @pytest.mark.asyncio
    async def test_cors_origin_auth_and_allowed_dirs(self, tmp_path):
        allowed_dir = tmp_path / "downloads"
        allowed_dir.mkdir()
        outside_dir = tmp_path / "outside"
        outside_dir.mkdir()

        engine = DownloadEngine(segments=1)
        q = QueueManager(engine, max_concurrent=1, scheduler_allows_dispatch=lambda: False)
        secret = "VeryStrongAria2RpcToken_2026!"
        trusted_origin = "chrome-extension://abcdefghijklmnop"

        rpc = Aria2RPCServer(
            q,
            host="127.0.0.1",
            port=0,
            secret=secret,
            allowed_origins=[trusted_origin],
            allowed_dirs=[allowed_dir],
        )
        await rpc.start()
        try:
            endpoint = f"http://127.0.0.1:{rpc.port}/jsonrpc"
            async with aiohttp.ClientSession() as session:
                # 1. Untrusted Origin rejected even on OPTIONS preflight, with no wildcard CORS
                async with session.options(
                    endpoint,
                    headers={"Origin": "https://evil.example.com"},
                ) as resp:
                    assert resp.status == 403
                    assert "Access-Control-Allow-Origin" not in resp.headers

                # 2. Untrusted Origin rejected on POST even with valid Bearer token
                async with session.post(
                    endpoint,
                    headers={
                        "Origin": "https://evil.example.com",
                        "Authorization": f"Bearer {secret}",
                    },
                    json={"jsonrpc": "2.0", "id": "1", "method": "aria2.getVersion", "params": []},
                ) as resp:
                    assert resp.status == 403
                    assert "Access-Control-Allow-Origin" not in resp.headers

                # 3. Trusted extension Origin succeeds on OPTIONS preflight with exact Origin echo
                async with session.options(
                    endpoint,
                    headers={"Origin": trusted_origin},
                ) as resp:
                    assert resp.status == 204
                    assert resp.headers.get("Access-Control-Allow-Origin") == trusted_origin
                    assert resp.headers.get("Access-Control-Allow-Origin") != "*"

                # 4. Missing/wrong Bearer token cannot invoke mutating methods
                for bad_hdr in ({}, {"Authorization": "Bearer wrong-token"}):
                    async with session.post(
                        endpoint,
                        headers={"Origin": trusted_origin, **bad_hdr},
                        json={
                            "jsonrpc": "2.0",
                            "id": "2",
                            "method": "aria2.addUri",
                            "params": [["https://example.com/a.bin"], {"dir": str(allowed_dir)}],
                        },
                    ) as resp:
                        assert resp.status == 401
                        assert len(q.all_tasks) == 0

                # 5. Directory traversal / outside dir rejected
                async with session.post(
                    endpoint,
                    headers={"Origin": trusted_origin, "Authorization": f"Bearer {secret}"},
                    json={
                        "jsonrpc": "2.0",
                        "id": "3",
                        "method": "aria2.addUri",
                        "params": [
                            ["https://example.com/evil.bin"],
                            {"dir": str(outside_dir)},
                        ],
                    },
                ) as resp:
                    data = await resp.json()
                    assert data["error"]["code"] == -32602
                    assert "outside allowed directories" in data["error"]["message"]
                    assert len(q.all_tasks) == 0

                # 6. Traversal via '..' rejected
                async with session.post(
                    endpoint,
                    headers={"Origin": trusted_origin, "Authorization": f"Bearer {secret}"},
                    json={
                        "jsonrpc": "2.0",
                        "id": "4",
                        "method": "aria2.addUri",
                        "params": [
                            ["https://example.com/evil2.bin"],
                            {"dir": str(allowed_dir / ".." / "outside")},
                        ],
                    },
                ) as resp:
                    data = await resp.json()
                    assert data["error"]["code"] == -32602
                    assert len(q.all_tasks) == 0

                # 7. Trusted origin + valid Bearer token + allowed subdirectory succeeds
                sub = allowed_dir / "videos"
                async with session.post(
                    endpoint,
                    headers={"Origin": trusted_origin, "Authorization": f"Bearer {secret}"},
                    json={
                        "jsonrpc": "2.0",
                        "id": "5",
                        "method": "aria2.addUri",
                        "params": [
                            ["https://example.com/ok.mp4"],
                            {"dir": str(sub), "out": "ok.mp4"},
                        ],
                    },
                ) as resp:
                    assert resp.status == 200
                    assert resp.headers.get("Access-Control-Allow-Origin") == trusted_origin
                    gid = (await resp.json())["result"]
                    assert q._find(gid) is not None
        finally:
            await rpc.stop()
            await q.shutdown()

    @pytest.mark.asyncio
    async def test_rpc_protocol_hardening_validation(self, tmp_path):
        engine = DownloadEngine(segments=1)
        q = QueueManager(engine, max_concurrent=1, scheduler_allows_dispatch=lambda: False)
        secret = "VeryStrongAria2RpcToken_2026!"
        rpc = Aria2RPCServer(q, host="127.0.0.1", port=0, secret=secret, allowed_dirs=[tmp_path])
        await rpc.start()
        try:
            endpoint = f"http://127.0.0.1:{rpc.port}/jsonrpc"
            auth_hdr = {"Authorization": f"Bearer {secret}"}
            async with aiohttp.ClientSession() as session:
                # GET method blocked (no URL query secret leakage)
                async with session.get(f"{endpoint}?method=aria2.getVersion") as resp:
                    assert resp.status == 405

                # Unsupported Content-Type
                async with session.post(
                    endpoint,
                    headers={**auth_hdr, "Content-Type": "text/plain"},
                    data=b"{}",
                ) as resp:
                    assert resp.status == 415

                # Malformed JSON -> -32700
                async with session.post(
                    endpoint,
                    headers={**auth_hdr, "Content-Type": "application/json"},
                    data=b"{not-json",
                ) as resp:
                    assert resp.status == 400
                    assert (await resp.json())["error"]["code"] == -32700

                # Wrong jsonrpc version -> -32600
                async with session.post(
                    endpoint,
                    headers=auth_hdr,
                    json={"jsonrpc": "1.0", "id": "1", "method": "aria2.getVersion", "params": []},
                ) as resp:
                    assert (await resp.json())["error"]["code"] == -32600

                # Non-array params -> -32602
                async with session.post(
                    endpoint,
                    headers=auth_hdr,
                    json={
                        "jsonrpc": "2.0",
                        "id": "2",
                        "method": "aria2.getVersion",
                        "params": {"bad": 1},
                    },
                ) as resp:
                    assert (await resp.json())["error"]["code"] == -32602

                # Unknown method -> -32601
                async with session.post(
                    endpoint,
                    headers=auth_hdr,
                    json={"jsonrpc": "2.0", "id": "3", "method": "aria2.nonexistent", "params": []},
                ) as resp:
                    assert (await resp.json())["error"]["code"] == -32601

                # Empty batch -> -32600; oversized batch -> -32600
                async with session.post(endpoint, headers=auth_hdr, json=[]) as resp:
                    assert resp.status == 400
                    assert (await resp.json())["error"]["code"] == -32600

                oversized = [
                    {"jsonrpc": "2.0", "id": i, "method": "aria2.getVersion", "params": []}
                    for i in range(60)
                ]
                async with session.post(endpoint, headers=auth_hdr, json=oversized) as resp:
                    assert resp.status == 400
                    assert (await resp.json())["error"]["code"] == -32600

            # Invalid Content-Length and untrusted Host via raw socket
            reader, writer = await asyncio.open_connection("127.0.0.1", rpc.port)
            writer.write(
                b"POST /jsonrpc HTTP/1.1\r\n"
                b"Host: evil.attacker.com\r\n"
                b"Content-Length: 2\r\n\r\n{}"
            )
            await writer.drain()
            raw_resp = await reader.read(4096)
            writer.close()
            assert b"403 Forbidden" in raw_resp

            reader2, writer2 = await asyncio.open_connection("127.0.0.1", rpc.port)
            writer2.write(
                f"POST /jsonrpc HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{rpc.port}\r\n"
                f"Authorization: Bearer {secret}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: -5\r\n\r\n".encode("utf-8")
            )
            await writer2.drain()
            raw_resp2 = await reader2.read(4096)
            writer2.close()
            assert b"400 Bad Request" in raw_resp2
        finally:
            await rpc.stop()
            await q.shutdown()


class TestSM09Http416Handling:
    """SM-09: HTTP 416 is checked before raise_for_status() and validated against representation."""

    @pytest.mark.asyncio
    async def test_416_fully_downloaded_segment_completes(self, tmp_path):
        total = 4096

        class _Handler416(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{total}")
                self.send_header("Content-Length", "0")
                self.end_headers()

        srv = HTTPServer(("127.0.0.1", 0), _Handler416)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            host, port = srv.server_address
            url = f"http://{host}:{port}/done.bin"
            engine = DownloadEngine(segments=1)
            session = await engine._get_session()

            # Zero-merge tail segment already at exact expected size
            zm_path = tmp_path / "zm_done.bin"
            zm_path.write_bytes(b"A" * total)
            seg_zm = DownloadSegment(index=0, start=0, end=total - 1, downloaded=total)
            task_zm = DownloadTask(
                id="sm09-zm-done",
                url=url,
                filename="zm_done.bin",
                save_path=str(tmp_path),
                total_size=total,
                segments=[seg_zm],
            )
            fd = os.open(zm_path, os.O_RDWR | int(getattr(os, "O_BINARY", 0)))
            try:
                await engine._download_segment_offset(
                    session, task_zm, seg_zm, fd, threading.Lock()
                )
            finally:
                os.close(fd)
            assert seg_zm.complete is True

            # Direct .part segment already at exact expected size
            part_path = tmp_path / "dir_done.part0"
            part_path.write_bytes(b"B" * total)
            seg_dir = DownloadSegment(
                index=0,
                start=0,
                end=total - 1,
                downloaded=total,
                temp_path=str(part_path),
            )
            task_dir = DownloadTask(
                id="sm09-dir-done",
                url=url,
                filename="dir_done.bin",
                save_path=str(tmp_path),
                total_size=total,
                segments=[seg_dir],
            )
            await engine._download_segment(session, task_dir, seg_dir)
            assert seg_dir.complete is True
            await engine.close()
        finally:
            srv.shutdown()
            srv.server_close()

    @pytest.mark.asyncio
    async def test_416_stale_oversized_offset_raises_structured_error(self, tmp_path):
        remote_size = 2048

        class _Handler416Small(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{remote_size}")
                self.send_header("Content-Length", "0")
                self.end_headers()

        srv = HTTPServer(("127.0.0.1", 0), _Handler416Small)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            host, port = srv.server_address
            url = f"http://{host}:{port}/oversize.bin"
            engine = DownloadEngine(segments=1)
            session = await engine._get_session()

            # Case 1: seg.downloaded > seg.expected_bytes on zero-merge path
            zm_path = tmp_path / "zm_over.bin"
            zm_path.write_bytes(b"X" * 4096)
            seg_over = DownloadSegment(index=0, start=0, end=2047, downloaded=3000)
            task_over = DownloadTask(
                id="sm09-over",
                url=url,
                filename="zm_over.bin",
                save_path=str(tmp_path),
                total_size=2048,
                segments=[seg_over],
            )
            fd = os.open(zm_path, os.O_RDWR | int(getattr(os, "O_BINARY", 0)))
            try:
                with pytest.raises(RangeResumeError) as exc_info:
                    await engine._download_segment_offset(
                        session, task_over, seg_over, fd, threading.Lock()
                    )
                assert exc_info.value.reason == "oversized_offset"
                assert seg_over.complete is False
            finally:
                os.close(fd)

            # Case 2: 416 response shows remote_size < range_start (end=0 unknown size)
            seg_unbounded = DownloadSegment(index=0, start=0, end=0, downloaded=4096)
            task_unbounded = DownloadTask(
                id="sm09-over-416",
                url=url,
                filename="oversize.bin",
                save_path=str(tmp_path),
                total_size=0,
                segments=[seg_unbounded],
            )
            with pytest.raises(RangeResumeError) as exc_info2:
                engine._validate_http_416(
                    task_unbounded,
                    seg_unbounded,
                    4096,
                    {"Content-Range": f"bytes */{remote_size}"},
                )
            assert exc_info2.value.reason == "oversized_offset"
            assert seg_unbounded.complete is False

            # Case 3: oversized .part file in _download_segment
            part_over = tmp_path / "over.part0"
            part_over.write_bytes(b"Z" * 3000)
            seg_part = DownloadSegment(
                index=0, start=0, end=2047, downloaded=0, temp_path=str(part_over)
            )
            task_part = DownloadTask(
                id="sm09-part-over",
                url=url,
                filename="over.bin",
                save_path=str(tmp_path),
                total_size=2048,
                segments=[seg_part],
            )
            with pytest.raises(RangeResumeError) as exc_info3:
                await engine._download_segment(session, task_part, seg_part)
            assert exc_info3.value.reason == "oversized_offset"
            assert seg_part.complete is False
            await engine.close()
        finally:
            srv.shutdown()
            srv.server_close()

    @pytest.mark.asyncio
    async def test_416_changed_remote_file_raises_structured_error(self, tmp_path):
        old_total = 4096
        new_remote_total = 1024

        class _HandlerChanged(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{new_remote_total}")
                self.send_header("Content-Length", "0")
                self.end_headers()

        srv = HTTPServer(("127.0.0.1", 0), _HandlerChanged)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            host, port = srv.server_address
            url = f"http://{host}:{port}/changed.bin"
            engine = DownloadEngine(segments=1)
            session = await engine._get_session()

            zm_path = tmp_path / "changed.bin"
            zm_path.write_bytes(b"C" * old_total)
            seg = DownloadSegment(index=0, start=0, end=old_total - 1, downloaded=2048)
            task = DownloadTask(
                id="sm09-changed",
                url=url,
                filename="changed.bin",
                save_path=str(tmp_path),
                total_size=old_total,
                segments=[seg],
            )
            fd = os.open(zm_path, os.O_RDWR | int(getattr(os, "O_BINARY", 0)))
            try:
                with pytest.raises(RangeResumeError) as exc_info:
                    await engine._download_segment_offset(session, task, seg, fd, threading.Lock())
                assert exc_info.value.reason == "remote_file_changed"
                assert exc_info.value.remote_total_size == new_remote_total
                assert seg.complete is False
            finally:
                os.close(fd)

            # Also verify incomplete segment with 416 and no Content-Range is rejected
            seg_no_hdr = DownloadSegment(index=0, start=0, end=old_total - 1, downloaded=512)
            with pytest.raises(RangeResumeError) as exc_info2:
                engine._validate_http_416(task, seg_no_hdr, 512, {})
            assert exc_info2.value.reason == "unsatisfiable_incomplete_range"
            assert seg_no_hdr.complete is False
            await engine.close()
        finally:
            srv.shutdown()
            srv.server_close()
