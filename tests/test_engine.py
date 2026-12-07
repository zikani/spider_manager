import asyncio
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.download_engine import DownloadEngine, DownloadTask
from core.resume_handler import hydrate_partial_segments
from config.constants import DownloadState


def test_probe_parses_headers():
    """Test _parse_probe_response static method directly."""

    class MockResponse:
        headers = {
            "Content-Length": "1024",
            "Content-Disposition": 'attachment; filename="test.bin"',
            "Accept-Ranges": "bytes",
            "Content-Type": "application/octet-stream",
        }
        url = "https://x/test.bin"
        status = 200
        ok = True

        async def raise_for_status(self):
            pass

    mock_resp = MockResponse()
    info = DownloadEngine._parse_probe_response(mock_resp, str(mock_resp.url))

    assert info["size"] == 1024
    assert info["filename"] == "test.bin"
    assert info["resumable"] is True


def test_plan_segments():
    engine = DownloadEngine(segments=4)
    task = DownloadTask(
        id="1",
        url="u",
        filename="f.bin",
        save_path="/tmp",
        total_size=100,
    )
    segs = engine._plan_segments(task)
    assert len(segs) >= 1
    assert segs[0].start == 0
    assert segs[-1].end == task.total_size - 1


def test_merge_creates_final_file(tmp_path):
    async def _run():
        engine = DownloadEngine(segments=1)
        base = tmp_path / "out.bin"
        task = DownloadTask(
            id="test_engine_merge_1",
            url="u",
            filename="out.bin",
            save_path=str(tmp_path),
            total_size=8,
        )
        task.segments = engine._plan_segments(task)
        p0 = task.segments[0].temp_path
        os.makedirs(os.path.dirname(p0), exist_ok=True)
        try:
            with open(p0, "wb") as f:
                f.write(b"12345678")
            task.segments[0].complete = True
            await engine._merge_and_verify(task)
            assert base.is_file()
            assert base.read_bytes() == b"12345678"
            assert not os.path.exists(p0)
        finally:
            if os.path.exists(p0):
                os.unlink(p0)
            await engine.close()

    asyncio.run(_run())


def test_hydrate_partial_segments(tmp_path):
    task = DownloadTask(
        id="test_engine_hydrate_1",
        url="u",
        filename="f.bin",
        save_path=str(tmp_path),
        total_size=10,
    )
    engine = DownloadEngine(segments=2)
    task.segments = engine._plan_segments(task)
    p0 = task.segments[0].temp_path
    os.makedirs(os.path.dirname(p0), exist_ok=True)
    try:
        with open(p0, "wb") as f:
            f.write(b"12345")
        hydrate_partial_segments(task)
        assert task.segments[0].downloaded == 5
        assert task.downloaded == 5
    finally:
        if os.path.exists(p0):
            os.unlink(p0)


_NON_RANGE_PAYLOAD = bytes((i * 31 + 7) % 256 for i in range(3 * 1024 * 1024))


class _NoRangeHandler(BaseHTTPRequestHandler):
    """Simulates a streaming server that ignores Range and never splits."""

    payload = _NON_RANGE_PAYLOAD

    def log_message(self, format, *args):
        return

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Length", str(len(self.payload)))
        self.send_header("Content-Type", "video/mp4")
        self.end_headers()

    def do_GET(self):
        # Deliberately ignore the Range header: always return 200 + full body.
        self.send_response(200)
        self.send_header("Content-Length", str(len(self.payload)))
        self.send_header("Content-Type", "video/mp4")
        self.end_headers()
        try:
            self.wfile.write(self.payload)
        except (BrokenPipeError, ConnectionResetError):
            pass


@pytest.fixture(scope="module")
def no_range_server():
    srv = HTTPServer(("127.0.0.1", 0), _NoRangeHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        host, port = srv.server_address
        yield f"http://{host}:{port}/video.mp4"
    finally:
        srv.shutdown()
        srv.server_close()


def test_direct_download_non_range_server_single_part(no_range_server, tmp_path):
    """accepts_ranges=False (as reported by probe) -> single stream, merges fine."""

    async def _run():
        engine = DownloadEngine(segments=4)
        meta = await engine.probe(no_range_server)
        assert meta["accepts_ranges"] is False
        task = DownloadTask(
            id="norange1",
            url=no_range_server,
            filename="video.mp4",
            save_path=str(tmp_path),
            total_size=len(_NON_RANGE_PAYLOAD),
            accepts_ranges=meta["accepts_ranges"],
        )
        await engine.start(task)
        assert task.state == DownloadState.COMPLETED
        out = tmp_path / "video.mp4"
        assert out.read_bytes() == _NON_RANGE_PAYLOAD
        await engine.close()

    asyncio.run(_run())


def test_direct_download_server_ignores_range_runtime(no_range_server, tmp_path):
    """Server returns 200 to Range requests -> keeper part wins, file still merges."""

    async def _run():
        engine = DownloadEngine(segments=4)
        task = DownloadTask(
            id="norange2",
            url=no_range_server,
            filename="video2.mp4",
            save_path=str(tmp_path),
            total_size=len(_NON_RANGE_PAYLOAD),
        )
        await engine.start(task)
        assert task.state == DownloadState.COMPLETED
        assert (task._range_state or {}).get("broken") is True
        out = tmp_path / "video2.mp4"
        assert out.read_bytes() == _NON_RANGE_PAYLOAD
        await engine.close()

    asyncio.run(_run())
