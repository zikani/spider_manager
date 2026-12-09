"""Comprehensive tests for Ghost Downloader 3 5-in-1 parity features."""

import asyncio
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiohttp

from config.constants import DownloadState
from core.aria2_rpc import Aria2RPCServer
from core.download_engine import DownloadEngine, DownloadTask
from core.mirror_accelerator import apply_mirror_url, is_github_url, is_huggingface_url
from core.protocol_handler import normalize_url
from core.queue_manager import QueueManager
from plugins.browser_extension import BrowserExtensionPlugin
from plugins.ed2k_plugin import (
    _md4_digest,
    compute_ed2k_hash,
    is_ed2k_url,
    parse_ed2k_uri,
)
from plugins.ftp_plugin import FTPPlugin
from plugins.plugin_base import PluginContext, PluginRegistry


def test_ed2k_md4_rfc1320_and_parse(tmp_path):
    # Standard RFC 1320 MD4 test vectors
    assert _md4_digest(b"").hex() == "31d6cfe0d16ae931b73c59d7e0c089c0"
    assert _md4_digest(b"abc").hex() == "a448017aaf21d8525fc10ae87aa6729d"

    payload = b"SpiderManager-eD2k-test-payload!" * 64
    sample = tmp_path / "sample.bin"
    sample.write_bytes(payload)
    root_hex, part_hashes = compute_ed2k_hash(sample)
    expected_md4 = _md4_digest(payload).hex()
    assert root_hex == expected_md4
    assert part_hashes == [expected_md4]

    link = (
        f"ed2k://|file|Ubuntu%20Image.iso|{len(payload)}|{expected_md4.upper()}|"
        "s=http://127.0.0.1:9999/sample.bin|/"
    )
    assert is_ed2k_url(link)
    meta = parse_ed2k_uri(link)
    assert meta["filename"] == "Ubuntu Image.iso"
    assert meta["size"] == len(payload)
    assert meta["md4_hash"] == expected_md4
    assert meta["web_sources"] == ["http://127.0.0.1:9999/sample.bin"]
    assert normalize_url("ED2K://|file|a.zip|10|31D6CFE0D16AE931B73C59D7E0C089C0|/").startswith(
        "ed2k://"
    )
    assert BrowserExtensionPlugin().can_handle(link)


def test_ed2k_engine_web_source_download_and_verify(tmp_path):
    payload = b"ed2k-payload-block-" * 512
    md4_hex = _md4_digest(payload).hex()

    class _Ed2kWebHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv = HTTPServer(("127.0.0.1", 0), _Ed2kWebHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        host, port = srv.server_address
        ed2k_url = (
            f"ed2k://|file|distro.iso|{len(payload)}|{md4_hex.upper()}|"
            f"s=http://{host}:{port}/distro.iso|/"
        )

        async def _run():
            engine = DownloadEngine(segments=2)
            try:
                probe_meta = await engine.probe(ed2k_url)
                assert probe_meta["is_ed2k"] is True
                assert probe_meta["size"] == len(payload)
                assert probe_meta["filename"] == "distro.iso"

                task = DownloadTask(
                    id="ed2k_task_1",
                    url=ed2k_url,
                    filename="distro.iso",
                    save_path=str(tmp_path),
                    total_size=len(payload),
                )
                await engine.start(task)
                assert task.download_mode == "ed2k"
                assert task.state == DownloadState.COMPLETED
                out = tmp_path / "distro.iso"
                assert out.read_bytes() == payload
            finally:
                await engine.close()

        asyncio.run(_run())
    finally:
        srv.shutdown()
        srv.server_close()


def test_mirror_accelerator_github_and_huggingface():
    gh_url = "https://github.com/owner/repo/releases/download/v1.0/app.zip"
    hf_url = "https://huggingface.co/meta-llama/Model/resolve/main/weights.bin?download=true"

    assert is_github_url(gh_url)
    assert is_huggingface_url(hf_url)

    assert (
        apply_mirror_url(
            gh_url,
            github_enabled=True,
            github_mirror="https://gh-proxy.com/",
            huggingface_enabled=False,
        )
        == f"https://gh-proxy.com/{gh_url}"
    )
    assert (
        apply_mirror_url(
            hf_url,
            github_enabled=False,
            huggingface_enabled=True,
            huggingface_mirror="https://hf-mirror.com",
        )
        == "https://hf-mirror.com/meta-llama/Model/resolve/main/weights.bin?download=true"
    )
    assert (
        apply_mirror_url(
            gh_url,
            github_enabled=False,
            huggingface_enabled=False,
        )
        == gh_url
    )


def test_ftp_client_kwargs_and_queue_plugin_routing(tmp_path):
    from urllib.parse import urlparse

    plugin = FTPPlugin()
    ctx = PluginContext(
        output_dir=str(tmp_path),
        extra={"ftp": {"username": "alice", "password": "secret", "passive": False}},
    )
    opts = plugin._extract_ftp_options("ftps://files.example.com/archive.tar.gz", ctx)
    kwargs = plugin._client_kwargs(urlparse("ftps://files.example.com/archive.tar.gz"), opts)
    assert kwargs["port"] == 990
    assert kwargs["username"] == "alice"
    assert kwargs["password"] == "secret"
    assert kwargs["passive"] is False
    assert "ssl" in kwargs

    async def _run():
        PluginRegistry.instance().load_defaults()
        engine = DownloadEngine(segments=2)
        queue = QueueManager(engine)
        queue._save_queue_now = AsyncMock()
        called_modes = []

        async def _fake_start(task):
            called_modes.append(task.download_mode)
            task.state = DownloadState.COMPLETED

        engine.start = _fake_start

        ed2k_hash = _md4_digest(b"hello").hex()
        task = DownloadTask(
            id="plugin_ed2k_route",
            url=f"ed2k://|file|hello.txt|5|{ed2k_hash.upper()}|/",
            filename="hello.txt",
            save_path=str(tmp_path),
        )
        task._plugin_name = "ed2k"
        await queue._run_plugin_task(task)
        assert called_modes == ["ed2k"]
        assert task.state == DownloadState.COMPLETED
        await engine.close()

    asyncio.run(_run())


def test_zero_merge_direct_offset_download(tmp_path):
    payload = bytes(((i * 17 + 3) % 256) for i in range(3 * 1024 * 1024))

    class _RangeHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_HEAD(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()

        def do_GET(self):
            rng = self.headers.get("Range")
            if rng and rng.startswith("bytes="):
                start_s, end_s = rng[6:].split("-", 1)
                start = int(start_s)
                end = int(end_s) if end_s else len(payload) - 1
                chunk = payload[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
                self.send_header("Content-Length", str(len(chunk)))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                self.wfile.write(chunk)
            else:
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

    srv = HTTPServer(("127.0.0.1", 0), _RangeHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        host, port = srv.server_address
        url = f"http://{host}:{port}/zero_merge.bin"

        async def _run():
            engine = DownloadEngine(segments=3)
            task = DownloadTask(
                id="zm_task_1",
                url=url,
                filename="zero_merge.bin",
                save_path=str(tmp_path),
                total_size=len(payload),
                accepts_ranges=True,
                zero_merge=True,
            )
            with patch.object(engine, "_temp_dir_for", return_value=str(tmp_path)):
                await engine.start(task)
            assert task.state == DownloadState.COMPLETED
            assert (tmp_path / "zero_merge.bin").read_bytes() == payload
            assert list(tmp_path.glob("*.part*")) == []
            await engine.close()

        asyncio.run(_run())
    finally:
        srv.shutdown()
        srv.server_close()


def test_zero_merge_uses_binary_flag_when_available(tmp_path):
    """Ensure Windows O_BINARY flag is passed to os.open for zero-merge offset writes."""
    payload = b"line1\nline2\nline3\n" * (128 * 1024)
    seen_flags: list[int] = []
    real_open = os.open
    had_real_o_binary = hasattr(os, "O_BINARY")
    fake_binary = int(getattr(os, "O_BINARY", 0x8000))

    def _spy_open(path, flags, mode=0o777):
        seen_flags.append(flags)
        call_flags = flags if had_real_o_binary else (flags & ~fake_binary)
        return real_open(path, call_flags, mode)

    class _SimpleRangeHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            rng = self.headers.get("Range")
            start_s, end_s = rng[6:].split("-", 1)
            start = int(start_s)
            end = int(end_s) if end_s else len(payload) - 1
            chunk = payload[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
            self.send_header("Content-Length", str(len(chunk)))
            self.end_headers()
            self.wfile.write(chunk)

    srv = HTTPServer(("127.0.0.1", 0), _SimpleRangeHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        host, port = srv.server_address
        url = f"http://{host}:{port}/zm_bin.bin"

        async def _run():
            engine = DownloadEngine(segments=2)
            task = DownloadTask(
                id="zm_bin_1",
                url=url,
                filename="zm_bin.bin",
                save_path=str(tmp_path),
                total_size=len(payload),
                accepts_ranges=True,
                zero_merge=True,
            )
            with (
                patch("os.O_BINARY", fake_binary, create=True),
                patch("os.open", side_effect=_spy_open),
            ):
                await engine.start(task)
            assert task.state == DownloadState.COMPLETED
            assert (tmp_path / "zm_bin.bin").read_bytes() == payload
            assert seen_flags and (seen_flags[0] & fake_binary) == fake_binary
            await engine.close()

        asyncio.run(_run())
    finally:
        srv.shutdown()
        srv.server_close()


def test_live_hls_recording_and_stop(tmp_path):
    seg_bytes = {
        "seg0.ts": b"SEG0-" * 200,
        "seg1.ts": b"SEG1-" * 200,
        "seg2.ts": b"SEG2-" * 200,
    }
    state = {"polls": 0}

    class _LiveHLSHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            if self.path == "/live.m3u8":
                state["polls"] += 1
                if state["polls"] == 1:
                    body = (
                        "#EXTM3U\n"
                        "#EXT-X-VERSION:3\n"
                        "#EXT-X-TARGETDURATION:1\n"
                        "#EXT-X-MEDIA-SEQUENCE:0\n"
                        "#EXTINF:1.0,\nseg0.ts\n"
                    )
                elif state["polls"] == 2:
                    body = (
                        "#EXTM3U\n"
                        "#EXT-X-VERSION:3\n"
                        "#EXT-X-TARGETDURATION:1\n"
                        "#EXT-X-MEDIA-SEQUENCE:0\n"
                        "#EXTINF:1.0,\nseg0.ts\n"
                        "#EXTINF:1.0,\nseg1.ts\n"
                    )
                else:
                    body = (
                        "#EXTM3U\n"
                        "#EXT-X-VERSION:3\n"
                        "#EXT-X-TARGETDURATION:1\n"
                        "#EXT-X-MEDIA-SEQUENCE:0\n"
                        "#EXTINF:1.0,\nseg0.ts\n"
                        "#EXTINF:1.0,\nseg1.ts\n"
                        "#EXTINF:1.0,\nseg2.ts\n"
                        "#EXT-X-ENDLIST\n"
                    )
                raw = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return

            name = self.path.lstrip("/")
            if name in seg_bytes:
                raw = seg_bytes[name]
                self.send_response(200)
                self.send_header("Content-Type", "video/mp2t")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            self.send_response(404)
            self.end_headers()

    srv = HTTPServer(("127.0.0.1", 0), _LiveHLSHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        host, port = srv.server_address
        manifest_url = f"http://{host}:{port}/live.m3u8"

        async def _fake_concat(seg_paths, out_path, filename=""):
            os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
            with open(out_path, "wb") as out:
                for p in seg_paths:
                    out.write(Path(p).read_bytes())

        async def _run():
            engine = DownloadEngine(segments=2)
            task = DownloadTask(
                id="live_hls_1",
                url=manifest_url,
                filename="live_capture.mp4",
                save_path=str(tmp_path),
                download_mode="stream_hls",
                stream_type="hls",
                stream_manifest_url=manifest_url,
            )
            with patch("core.download_engine.ffmpeg_concat_segments", side_effect=_fake_concat):
                await engine.start(task)
            assert task.state == DownloadState.COMPLETED
            assert task.is_live is True
            assert len(task.stream_segments) == 3
            assert (tmp_path / "live_capture.mp4").read_bytes() == (
                seg_bytes["seg0.ts"] + seg_bytes["seg1.ts"] + seg_bytes["seg2.ts"]
            )
            await engine.close()

        asyncio.run(_run())
    finally:
        srv.shutdown()
        srv.server_close()


def test_ytdlp_cmd_clip_and_subtitles(tmp_path):
    engine = DownloadEngine(segments=2)
    task = DownloadTask(
        id="yt_clip_subs",
        url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        filename="clip.mp4",
        save_path=str(tmp_path),
        download_mode="ytdlp",
        clip_start="00:01:00",
        clip_end="00:02:30",
        embed_subtitles=True,
    )
    cmd = engine._build_ytdlp_cmd(task.url, task)
    assert "--download-sections" in cmd
    sec_idx = cmd.index("--download-sections")
    assert cmd[sec_idx + 1] == "*00:01:00-00:02:30"
    assert "--write-subs" in cmd
    assert "--write-auto-subs" in cmd
    assert "--sub-langs" in cmd


def test_mid_download_update_task_connection_preserves_parts(tmp_path):
    async def _run():
        engine = DownloadEngine(segments=2)
        queue = QueueManager(engine)
        queue._save_queue_now = AsyncMock()
        task = DownloadTask(
            id="edit_mid_1",
            url="https://old.example.com/file.bin",
            filename="file.bin",
            save_path=str(tmp_path),
            total_size=4 * 1024 * 1024,
            state=DownloadState.PAUSED,
        )
        task.segments = engine._plan_segments(task)
        p0 = Path(task.segments[0].temp_path)
        p0.parent.mkdir(parents=True, exist_ok=True)
        p0.write_bytes(b"PARTIAL-BYTES-KEPT")
        try:
            await queue.add(task)
            ok = await queue.update_task_connection(
                task.id,
                url="https://new-cdn.example.com/file.bin?token=fresh",
                headers={"Authorization": "Bearer xyz"},
                referrer="https://new-cdn.example.com/",
                reset_segments=False,
            )
            assert ok is True
            assert task.url == "https://new-cdn.example.com/file.bin?token=fresh"
            assert task.headers["Authorization"] == "Bearer xyz"
            assert task.referrer == "https://new-cdn.example.com/"
            assert p0.read_bytes() == b"PARTIAL-BYTES-KEPT"
        finally:
            if p0.exists():
                p0.unlink()
            await engine.close()

    asyncio.run(_run())


def test_aria2_jsonrpc_server(tmp_path):
    async def _run():
        engine = DownloadEngine(segments=2)
        queue = QueueManager(engine)
        queue._save_queue_now = AsyncMock()
        queue._try_dispatch = AsyncMock()

        secret = "GhostRpcSecret-2026-StrongToken!"
        rpc = Aria2RPCServer(
            queue,
            host="127.0.0.1",
            port=0,
            secret=secret,
            allowed_dirs=[tmp_path],
        )
        await rpc.start()
        try:
            endpoint = f"http://127.0.0.1:{rpc.port}/jsonrpc"
            auth_hdr = {"Authorization": f"Bearer {secret}"}
            async with aiohttp.ClientSession() as session:
                # 1. Rejected without Bearer token
                async with session.post(
                    endpoint,
                    json={"jsonrpc": "2.0", "id": "1", "method": "aria2.getVersion", "params": []},
                ) as resp:
                    assert resp.status == 401
                    data = await resp.json()
                    assert data["error"]["message"] == "Unauthorized"

                # 2. Authorized getVersion
                async with session.post(
                    endpoint,
                    headers=auth_hdr,
                    json={
                        "jsonrpc": "2.0",
                        "id": "2",
                        "method": "aria2.getVersion",
                        "params": [],
                    },
                ) as resp:
                    assert resp.status == 200
                    data = await resp.json()
                    assert "version" in data["result"]
                    assert "eD2k" in data["result"]["enabledFeatures"]

                # 3. addUri + tellStatus + pause + unpause + multicall
                async with session.post(
                    endpoint,
                    headers=auth_hdr,
                    json={
                        "jsonrpc": "2.0",
                        "id": "3",
                        "method": "aria2.addUri",
                        "params": [
                            ["https://example.com/rpc_file.zip"],
                            {"dir": str(tmp_path), "out": "rpc_file.zip"},
                        ],
                    },
                ) as resp:
                    assert resp.status == 200
                    gid = (await resp.json())["result"]
                    assert gid

                async with session.post(
                    endpoint,
                    headers=auth_hdr,
                    json={
                        "jsonrpc": "2.0",
                        "id": "4",
                        "method": "system.multicall",
                        "params": [
                            [
                                {"methodName": "aria2.tellStatus", "params": [gid]},
                                {"methodName": "aria2.pause", "params": [gid]},
                                {"methodName": "aria2.tellStatus", "params": [gid]},
                                {"methodName": "aria2.unpause", "params": [gid]},
                                {"methodName": "aria2.getGlobalStat", "params": []},
                            ]
                        ],
                    },
                ) as resp:
                    assert resp.status == 200
                    multi = (await resp.json())["result"]
                    assert multi[0][0]["gid"] == gid
                    assert multi[2][0]["status"] == "paused"
                    assert multi[3][0] == gid
                    assert int(multi[4][0]["numWaiting"]) >= 1
        finally:
            await rpc.stop()
            await engine.close()

    asyncio.run(_run())
