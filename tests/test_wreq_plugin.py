"""Tests for wreq browser-impersonation HTTP client, yt-dlp WreqRH handler, and anti-bot fallbacks."""

from __future__ import annotations

import http.cookiejar
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
import wreq
import yt_dlp
from yt_dlp.networking.common import Request, _REQUEST_HANDLERS
from yt_dlp.networking.exceptions import HTTPError
from yt_dlp.networking.impersonate import ImpersonateTarget

from core.download_engine import DownloadEngine, DownloadTask
from plugins.plugin_base import PluginContext
from plugins.wreq_client import (
    WREQ_AVAILABLE,
    default_emulation,
    match_emulation_from_ua,
    register_wreq_handler,
    wreq_fetch_bytes,
    wreq_fetch_text,
    wreq_probe,
)
from plugins.yt_dlp_plugin import YtDlpPlugin, _is_antibot_error


class _LocalTestHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Length", "11")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Type", "video/mp4")
        self.end_headers()

    def do_GET(self):
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/hello")
            self.end_headers()
            return

        if self.path == "/set-cookie":
            self.send_response(200)
            self.send_header("Set-Cookie", "cf_clearance=ok123; Path=/")
            self.send_header("Set-Cookie", "vis=abc; Path=/")
            self.end_headers()
            self.wfile.write(b"cookie-set")
            return

        if self.path == "/echo-cookie":
            body = json.dumps({"cookie": self.headers.get("Cookie", "")}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path == "/forbidden":
            self.send_response(403)
            self.end_headers()
            self.wfile.write(b"blocked")
            return

        if self.path == "/cf-challenge":
            self.send_response(403)
            self.send_header("cf-mitigated", "challenge")
            self.end_headers()
            self.wfile.write(b"cf")
            return

        if self.path == "/rfc2231":
            payload = b"0123456789"
            rng = self.headers.get("Range", "")
            if rng == "bytes=1-1":
                self.send_response(206)
                self.send_header("Content-Range", "bytes 1-1/10")
                self.send_header("Content-Length", "1")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header(
                    "Content-Disposition",
                    "attachment; filename*=UTF-8''%E6%B5%8B%E8%AF%95%20file.mp4",
                )
                self.end_headers()
                self.wfile.write(b"1")
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            self.wfile.write(payload)
            return

        if self.path.startswith("/track-"):
            payload = b"track-video-payload" if "video" in self.path else b"track-audio-payload"
            rng = self.headers.get("Range", "")
            if rng.startswith("bytes="):
                spec = rng.split("=", 1)[1].split(",")[0]
                s_str, _, e_str = spec.partition("-")
                start = int(s_str) if s_str else 0
                end = int(e_str) if e_str else len(payload) - 1
                end = min(end, len(payload) - 1)
                slice_bytes = payload[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
                self.send_header("Content-Length", str(len(slice_bytes)))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                self.wfile.write(slice_bytes)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            self.wfile.write(payload)
            return

        payload = b"hello-world"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length) if length > 0 else b""
        resp = json.dumps(
            {
                "body": raw.decode("utf-8", errors="replace"),
                "ua": self.headers.get("User-Agent", ""),
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(resp)))
        self.end_headers()
        self.wfile.write(resp)


@pytest.fixture(scope="module")
def local_server():
    srv = HTTPServer(("127.0.0.1", 0), _LocalTestHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        host, port = srv.server_address
        yield f"http://{host}:{port}"
    finally:
        srv.shutdown()
        srv.server_close()


def test_wreq_available_and_emulation_matching():
    assert WREQ_AVAILABLE is True
    assert isinstance(default_emulation(), wreq.Emulation)
    assert isinstance(
        match_emulation_from_ua("Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0"),
        wreq.Emulation,
    )
    assert isinstance(
        match_emulation_from_ua(
            "Mozilla/5.0 (X11; Linux x86_64; rv:136.0) Gecko/20100101 Firefox/136.0"
        ),
        wreq.Emulation,
    )
    assert isinstance(
        match_emulation_from_ua("com.google.android.youtube/19.29.37 (Linux; U; Android 14)"),
        wreq.Emulation,
    )


def test_register_wreq_handler_and_ytdlp_urlopen(local_server):
    assert register_wreq_handler() is True
    assert register_wreq_handler() is True
    assert "Wreq" in _REQUEST_HANDLERS

    cj = http.cookiejar.CookieJar()
    with yt_dlp.YoutubeDL({"quiet": True, "simulate": True, "cookiejar": cj}) as ydl:
        # Redirect + GET
        r1 = ydl.urlopen(f"{local_server}/redirect")
        assert r1.read() == b"hello-world"
        assert r1.url.endswith("/hello")

        # Set-Cookie -> persisted into cookiejar -> echoed back
        r2 = ydl.urlopen(f"{local_server}/set-cookie")
        assert r2.read() == b"cookie-set"

        r3 = ydl.urlopen(f"{local_server}/echo-cookie")
        echoed = json.loads(r3.read().decode())
        assert "cf_clearance=ok123" in echoed["cookie"]
        assert "vis=abc" in echoed["cookie"]

        # POST + explicit impersonate target
        req = Request(
            f"{local_server}/post",
            method="POST",
            data=b"ping=1",
            extensions={"impersonate": ImpersonateTarget.from_str("firefox")},
        )
        r4 = ydl.urlopen(req)
        posted = json.loads(r4.read().decode())
        assert posted["body"] == "ping=1"
        assert "Firefox/" in posted["ua"]

        # HTTP 403 maps cleanly to yt-dlp HTTPError
        with pytest.raises(yt_dlp.utils.DownloadError):
            ydl.extract_info(f"{local_server}/forbidden", download=False)
        with pytest.raises(HTTPError):
            ydl._request_director.send(Request(f"{local_server}/forbidden"))


@pytest.mark.asyncio
async def test_wreq_async_helpers_and_probe(local_server):
    txt = await wreq_fetch_text(f"{local_server}/hello")
    assert txt == "hello-world"

    raw = await wreq_fetch_bytes(f"{local_server}/hello")
    assert raw == b"hello-world"

    meta = await wreq_probe(f"{local_server}/video.mp4")
    assert meta["size"] == 11
    assert meta["accepts_ranges"] is True
    assert meta["content_type"] == "video/mp4"


@pytest.mark.asyncio
async def test_download_engine_probe_falls_back_to_wreq_on_403(local_server):
    engine = DownloadEngine(segments=1)
    mock_cm = MagicMock()
    mock_resp = MagicMock()
    mock_resp.status = 403
    mock_resp.raise_for_status = MagicMock(
        side_effect=aiohttp.ClientResponseError(
            request_info=MagicMock(),
            history=(),
            status=403,
            message="Forbidden",
        )
    )
    mock_cm.__aenter__ = AsyncMock(return_value=mock_resp)
    mock_cm.__aexit__ = AsyncMock(return_value=None)

    mock_session = MagicMock()
    mock_session.head = MagicMock(return_value=mock_cm)
    mock_session.get = MagicMock(return_value=mock_cm)

    with patch.object(engine, "_get_session", return_value=mock_session):
        meta = await engine.probe(f"{local_server}/video.mp4")

    assert meta["size"] == 11
    assert meta["resumable"] is True
    await engine.close()


def test_build_ytdlp_cmd_uses_wreq_cli_and_impersonate(tmp_path: Path):
    engine = DownloadEngine(segments=1)
    task = DownloadTask(
        id="t1",
        url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        filename="video.mp4",
        save_path=str(tmp_path),
    )
    cmd = engine._build_ytdlp_cmd(task.url, task)
    assert cmd[:3] == [sys.executable, "-m", "plugins.wreq_ytdlp_cli"]
    assert "--impersonate" in cmd
    idx = cmd.index("--impersonate")
    assert cmd[idx + 1] == "chrome"


@pytest.mark.asyncio
async def test_run_ytdlp_youtube_antibot_fallback(tmp_path: Path):
    engine = DownloadEngine(segments=1)
    task = DownloadTask(
        id="t2",
        url="https://www.youtube.com/watch?v=jNQXAC9IVRw",
        filename="test.mp4",
        save_path=str(tmp_path),
    )
    out_file = tmp_path / "Me at the zoo.mp4"
    out_file.write_bytes(b"mp4bytes")

    calls: list[list[str] | None] = []

    async def fake_exec(target_url, t, extra_args=None):
        calls.append(extra_args)
        if len(calls) == 1:
            return 1, "", "ERROR: [youtube] Sign in to confirm you're not a bot"
        return 0, str(out_file), ""

    with patch.object(engine, "_exec_ytdlp_url", side_effect=fake_exec):
        await engine._run_ytdlp(task)

    assert len(calls) == 2
    assert calls[0] is None
    assert calls[1] is not None
    assert "youtube:player_client=tv,web_safari,android_vr" in calls[1]
    assert task.downloaded == 8
    await engine.close()


@pytest.mark.asyncio
async def test_ytdlp_plugin_process_retries_youtube_antibot():
    plugin = YtDlpPlugin()
    ctx = PluginContext()
    calls: list[dict] = []

    class FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False):
            calls.append(self.opts)
            if len(calls) == 1:
                raise yt_dlp.utils.DownloadError("Sign in to confirm you're not a bot")
            return {
                "id": "jNQXAC9IVRw",
                "title": "Me at the zoo",
                "ext": "mp4",
                "url": "https://example.com/videoplayback",
                "formats": [],
            }

    assert _is_antibot_error("Sign in to confirm you're not a bot") is True
    with patch("yt_dlp.YoutubeDL", FakeYDL):
        res = await plugin.process("https://www.youtube.com/watch?v=jNQXAC9IVRw", ctx)

    assert len(calls) == 2
    assert calls[1]["extractor_args"]["youtube"]["player_client"] == [
        "tv",
        "web_safari",
        "android_vr",
    ]
    assert res.title == "Me at the zoo"
    YtDlpPlugin.clear_cache()


def test_wreq_profiles_identity_presets_and_header_filtering():
    from plugins.wreq_client import (
        match_identity_preset,
        prepare_request_headers,
        profile_families,
        profile_versions,
        resolve_client_options,
        to_emulation,
    )

    fams = profile_families()
    assert "chrome" in fams and "firefox" in fams
    assert len(profile_versions("chrome")) >= 1

    assert to_emulation("raw") is None
    assert isinstance(to_emulation("auto"), wreq.Emulation)
    assert isinstance(to_emulation("chrome"), wreq.Emulation)
    assert isinstance(to_emulation("Chrome136"), wreq.Emulation)

    preset = match_identity_preset("https://d11.pcs.baidu.com/file/abc")
    assert preset is not None and preset["user_agent"] == "pan.baidu.com"

    opts = resolve_client_options(
        "https://d11.pcs.baidu.com/file/abc",
        headers={"User-Agent": "Mozilla/5.0", "sec-ch-ua": '"Chromium"', "X-Custom": "1"},
    )
    assert opts["emulation"] is None
    assert opts["headers"]["User-Agent"] == "pan.baidu.com"
    assert "sec-ch-ua" not in opts["headers"]

    # When emulating a browser without preserved source UA, strip conflicting User-Agent & sec-ch-ua*
    sanitized = prepare_request_headers(
        {
            "User-Agent": "Spider-Manager/1.0",
            "sec-ch-ua-platform": '"Linux"',
            "Referer": "https://example.com",
        },
        emulation=default_emulation(),
        source_user_agent="",
    )
    assert "User-Agent" not in sanitized
    assert "sec-ch-ua-platform" not in sanitized
    assert sanitized["Referer"] == "https://example.com"


@pytest.mark.asyncio
async def test_wreq_ignores_env_proxy_when_proxy_none(local_server, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")
    txt = await wreq_fetch_text(f"{local_server}/hello", proxy=None)
    assert txt == "hello-world"


@pytest.mark.asyncio
async def test_wreq_probe_rfc2231_and_cf_mitigated_permanent_error(local_server):
    from plugins.wreq_client import WreqPermanentError, wreq_stream_download

    meta = await wreq_probe(f"{local_server}/rfc2231")
    assert meta["size"] == 10
    assert meta["resumable"] is True
    assert meta["filename"] == "测试 file.mp4"

    with pytest.raises(WreqPermanentError) as exc_info:
        await wreq_probe(f"{local_server}/cf-challenge")
    assert exc_info.value.status == 403
    assert exc_info.value.cf_mitigated is True

    with pytest.raises(WreqPermanentError):

        async def _noop(_c):
            return None

        await wreq_stream_download(f"{local_server}/cf-challenge", _noop)


def test_user_cookie_to_netscape_and_format_pair_selection():
    import time
    from plugins.yt_dlp_plugin import (
        build_format_pair,
        cookies_from_header_string,
        is_url_fresh,
    )

    cookie_io = cookies_from_header_string(
        "Cookie: SID=abc123; HSID=xyz789", url="https://www.youtube.com/watch?v=1"
    )
    assert cookie_io is not None
    content = cookie_io.getvalue()
    assert ".youtube.com\tTRUE\t/\tTRUE" in content
    assert "SID\tabc123" in content

    now = time.time()
    assert is_url_fresh(f"https://example.com/v?expire={int(now + 3600)}", now=now) is True
    assert is_url_fresh(f"https://example.com/v?expire={int(now + 30)}", now=now) is False

    formats = [
        {
            "format_id": "137",
            "url": f"https://cdn.example/v1080_h264?expire={int(now + 3600)}",
            "protocol": "https",
            "ext": "mp4",
            "height": 1080,
            "fps": 30,
            "vcodec": "avc1.640028",
            "acodec": "none",
            "tbr": 3000,
            "filesize": 5000,
        },
        {
            "format_id": "248",
            "url": f"https://cdn.example/v1080_vp9?expire={int(now + 3600)}",
            "protocol": "https",
            "ext": "webm",
            "height": 1080,
            "fps": 30,
            "vcodec": "vp9",
            "acodec": "none",
            "tbr": 2500,
            "filesize": 4000,
        },
        {
            "format_id": "313",
            "url": f"https://cdn.example/v2160_av1?expire={int(now + 3600)}",
            "protocol": "https",
            "ext": "mp4",
            "height": 2160,
            "fps": 60,
            "vcodec": "av01.0.12M.08",
            "acodec": "none",
            "tbr": 8000,
            "filesize": 12000,
        },
        {
            "format_id": "140",
            "url": f"https://cdn.example/a_aac?expire={int(now + 3600)}",
            "protocol": "https",
            "ext": "m4a",
            "vcodec": "none",
            "acodec": "mp4a.40.2",
            "abr": 128,
            "language": "en",
            "filesize": 1000,
        },
        {
            "format_id": "251",
            "url": f"https://cdn.example/a_opus?expire={int(now + 3600)}",
            "protocol": "https",
            "ext": "webm",
            "vcodec": "none",
            "acodec": "opus",
            "abr": 160,
            "language": "en",
            "filesize": 1200,
        },
    ]

    best_pair = build_format_pair(formats, preferred_quality="best", preferred_ext="mp4")
    assert best_pair is not None
    assert best_pair["mode"] == "split_av"
    assert best_pair["video_format"]["format_id"] == "313"
    assert best_pair["audio_format"]["format_id"] == "140"

    hd_pair = build_format_pair(formats, preferred_quality="1080p", preferred_ext="webm")
    assert hd_pair is not None
    assert hd_pair["video_format"]["format_id"] == "248"  # vp9 > h264 at 1080p
    assert hd_pair["audio_format"]["format_id"] == "251"  # opus preferred for webm


@pytest.mark.asyncio
async def test_ytdlp_plugin_retries_without_cookies_when_format_unavailable():
    plugin = YtDlpPlugin()
    plugin.clear_cache()
    ctx = PluginContext(user_cookie="SID=expired123; HSID=bad")
    calls: list[bool] = []

    class FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False):
            has_cookie = "cookiefile" in self.opts
            calls.append(has_cookie)
            if has_cookie:
                raise yt_dlp.utils.DownloadError("ERROR: Requested format is not available.")
            return {
                "id": "jNQXAC9IVRw",
                "title": "CookieRetryOK",
                "ext": "mp4",
                "url": "https://cdn.example/videoplayback?expire=9999999999",
                "formats": [],
            }

    with patch("yt_dlp.YoutubeDL", FakeYDL):
        res = await plugin.process("https://www.youtube.com/watch?v=jNQXAC9IVRw", ctx)

    assert calls == [True, False]
    assert res.title == "CookieRetryOK"
    plugin.clear_cache()


@pytest.mark.asyncio
async def test_run_ytdlp_split_reextracts_expired_and_merges(local_server, tmp_path: Path):
    import time
    from config.constants import DownloadState

    engine = DownloadEngine(segments=1)
    expired_ts = int(time.time()) - 100
    fresh_ts = int(time.time()) + 3600
    task = DownloadTask(
        id="split1",
        url=f"{local_server}/track-video?expire={expired_ts}",
        secondary_url=f"{local_server}/track-audio?expire={expired_ts}",
        source_url="https://www.youtube.com/watch?v=jNQXAC9IVRw",
        filename="merged_video.mp4",
        save_path=str(tmp_path),
        download_mode="ytdlp_split",
        stream_expires_at=float(expired_ts),
    )

    from plugins.plugin_base import DownloadMode, PluginResult

    reextracted = PluginResult(
        url=f"{local_server}/track-video?expire={fresh_ts}",
        secondary_url=f"{local_server}/track-audio?expire={fresh_ts}",
        filename="merged_video.mp4",
        download_mode=DownloadMode.YTDLP,
        stream_expires_at=float(fresh_ts),
        source_url="https://www.youtube.com/watch?v=jNQXAC9IVRw",
    )

    merged_calls: list[tuple[str, str, str]] = []

    async def fake_merge(v_path: str, a_path: str, out_path: str):
        merged_calls.append((v_path, a_path, out_path))
        v_bytes = Path(v_path).read_bytes()
        a_bytes = Path(a_path).read_bytes()
        Path(out_path).write_bytes(v_bytes + b"+" + a_bytes)

    with (
        patch(
            "plugins.yt_dlp_plugin.YtDlpPlugin.process", new=AsyncMock(return_value=reextracted)
        ) as mock_proc,
        patch("core.download_engine.ffmpeg_merge_av_tracks", side_effect=fake_merge),
    ):
        await engine.start(task)

    assert mock_proc.await_count == 1
    assert len(merged_calls) == 1
    assert task.state == DownloadState.COMPLETED
    out = tmp_path / "merged_video.mp4"
    assert out.exists()
    assert out.read_bytes() == b"track-video-payload+track-audio-payload"
    await engine.close()


@pytest.mark.asyncio
async def test_wreq_antibot_adaptive_impersonation_escalation():
    """Verify wreq_fetch_text escalates TLS/UA profile on 403/429 challenge and succeeds on fallback profile."""
    from http.server import BaseHTTPRequestHandler, HTTPServer

    seen_uas: list[str] = []

    class ChallengeHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            ua = self.headers.get("User-Agent", "")
            seen_uas.append(ua)
            if "Chrome/" not in ua:
                self.send_response(403)
                self.send_header("cf-mitigated", "challenge")
                self.end_headers()
                self.wfile.write(b"cf-blocked")
                return
            body = b"bypassed-ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = HTTPServer(("127.0.0.1", 0), ChallengeHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        host, port = srv.server_address
        txt = await wreq_fetch_text(f"http://{host}:{port}/protected")
        assert txt == "bypassed-ok"
        assert len(seen_uas) >= 2
        assert any("Chrome/" in ua for ua in seen_uas)
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.asyncio
async def test_download_engine_subtitles_parsing_and_generic_impersonate_retry(tmp_path: Path):
    """Verify HLS/DASH subtitle extraction and generic non-YouTube impersonate retry ladder."""
    from core.download_engine import _parse_dash_mpd, _parse_hls_master, _parse_hls_subtitles

    engine = DownloadEngine(segments=1)

    hls_master = "\n".join(
        [
            "#EXTM3U",
            '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="English",LANGUAGE="en",DEFAULT=YES,URI="subs/en.m3u8"',
            '#EXT-X-MEDIA:TYPE=CLOSED-CAPTIONS,GROUP-ID="cc",NAME="Spanish",LANGUAGE="es",URI="subs/es.vtt"',
            "#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720",
            "720p/index.m3u8",
        ]
    )
    variants = _parse_hls_master(hls_master, "https://cdn.example.com/hls/master.m3u8")
    subs = _parse_hls_subtitles(hls_master, "https://cdn.example.com/hls/master.m3u8")
    assert len(variants) == 1
    assert len(subs) == 2
    assert subs[0]["lang"] == "en"
    assert subs[1]["url"] == "https://cdn.example.com/hls/subs/es.vtt"

    dash_mpd = """<?xml version="1.0"?>
<MPD>
  <Period>
    <AdaptationSet mimeType="video/mp4">
      <Representation id="1080" width="1920" height="1080" bandwidth="4000000">
        <BaseURL>video_1080.mp4</BaseURL>
      </Representation>
    </AdaptationSet>
    <AdaptationSet contentType="text" lang="ja" mimeType="text/vtt">
      <Representation id="sub_ja">
        <BaseURL>subs/ja.vtt</BaseURL>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>"""
    dash_parsed = _parse_dash_mpd(dash_mpd, "https://cdn.example.com/dash/manifest.mpd")
    assert len(dash_parsed["video"]) == 1
    assert len(dash_parsed["subtitles"]) == 1
    assert dash_parsed["subtitles"][0]["lang"] == "ja"
    assert dash_parsed["subtitles"][0]["url"] == "https://cdn.example.com/dash/subs/ja.vtt"

    task = DownloadTask(
        id="generic_impersonate_1",
        url="https://video.example.org/watch/123",
        filename="clip.mp4",
        save_path=str(tmp_path),
    )
    out_file = tmp_path / "clip.mp4"
    out_file.write_bytes(b"videobytes")

    calls: list[list[str] | None] = []

    async def fake_exec(target_url, t, extra_args=None):
        calls.append(extra_args)
        if len(calls) == 1:
            return 1, "", "ERROR: HTTP Error 403: Forbidden (Cloudflare)"
        return 0, str(out_file), ""

    with patch.object(engine, "_exec_ytdlp_url", side_effect=fake_exec):
        await engine._run_ytdlp(task)

    assert len(calls) == 2
    assert calls[0] is None
    assert calls[1] is not None
    assert "--impersonate" in calls[1]
    assert "firefox" in calls[1]
    assert task.downloaded == 10
    await engine.close()


@pytest.mark.asyncio
async def test_ytdlp_plugin_probe_media_info_extracts_formats_and_subtitles():
    plugin = YtDlpPlugin()
    plugin.clear_cache()
    ctx = PluginContext()

    class FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False):
            return {
                "title": "Sample Multi-Format Video",
                "duration": 125,
                "is_live": False,
                "formats": [
                    {
                        "format_id": "v1080",
                        "height": 1080,
                        "width": 1920,
                        "ext": "mp4",
                        "vcodec": "avc1",
                        "acodec": "none",
                        "fps": 60,
                        "filesize": 1024 * 1024,
                    },
                    {
                        "format_id": "v720",
                        "height": 720,
                        "width": 1280,
                        "ext": "mp4",
                        "vcodec": "avc1",
                        "acodec": "mp4a",
                        "fps": 30,
                    },
                ],
                "subtitles": {
                    "en": [{"url": "https://cdn.example/en.vtt", "ext": "vtt", "name": "English"}],
                },
                "automatic_captions": {
                    "fr": [
                        {
                            "url": "https://cdn.example/fr.srv3",
                            "ext": "srv3",
                            "name": "French (auto)",
                        }
                    ],
                },
            }

    with patch("yt_dlp.YoutubeDL", FakeYDL):
        info = await plugin.probe_media_info("https://video.example.org/watch/999", ctx)

    assert info["title"] == "Sample Multi-Format Video"
    assert info["duration"] == 125.0
    assert len(info["formats"]) == 2
    assert {s["lang"] for s in info["subtitles"]} == {"en", "fr"}
    plugin.clear_cache()
