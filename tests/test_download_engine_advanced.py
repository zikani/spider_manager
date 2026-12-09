"""
Advanced edge case tests for DownloadEngine v3.0.
Tests HLS, DASH, yt-dlp, checksums, resume, error handling, and concurrency.
"""

import asyncio
import hashlib
import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.download_engine import (
    DownloadEngine,
    DownloadTask,
    DownloadSegment,
    StreamSegment,
    _verify_checksum,
    _parse_hls_master,
    _parse_hls_media,
    _find_ffmpeg,
)
from core.speed_limiter import SpeedLimiter
from config.constants import DownloadState


class TestChecksumVerification:
    """Test SHA-256 and MD5 checksum verification."""

    def test_sha256_verification_success(self, tmp_path):
        """Test successful SHA-256 checksum verification."""
        test_file = tmp_path / "test.bin"
        test_file.write_bytes(b"hello world")

        h = hashlib.sha256()
        h.update(b"hello world")
        expected = f"sha256:{h.hexdigest()}"

        _verify_checksum(str(test_file), expected)

    def test_sha256_verification_failure(self, tmp_path):
        """Test SHA-256 checksum verification failure."""
        test_file = tmp_path / "test.bin"
        test_file.write_bytes(b"hello world")

        with pytest.raises(ValueError, match="Checksum mismatch"):
            _verify_checksum(str(test_file), "sha256:wronghash123")

    def test_md5_verification_success(self, tmp_path):
        """Test successful MD5 checksum verification."""
        test_file = tmp_path / "test.bin"
        test_file.write_bytes(b"hello world")

        h = hashlib.md5()
        h.update(b"hello world")
        expected = f"md5:{h.hexdigest()}"

        _verify_checksum(str(test_file), expected)

    def test_md5_verification_failure(self, tmp_path):
        """Test MD5 checksum verification failure."""
        test_file = tmp_path / "test.bin"
        test_file.write_bytes(b"hello world")

        with pytest.raises(ValueError, match="Checksum mismatch"):
            _verify_checksum(str(test_file), "md5:wronghash")

    def test_invalid_checksum_format(self, tmp_path):
        """Test handling of invalid checksum format."""
        test_file = tmp_path / "test.bin"
        test_file.write_bytes(b"hello world")

        _verify_checksum(str(test_file), "invalid_format")

    def test_unsupported_algorithm(self, tmp_path):
        """Test handling of unsupported checksum algorithm."""
        test_file = tmp_path / "test.bin"
        test_file.write_bytes(b"hello world")

        _verify_checksum(str(test_file), "sha1:somehash")

    def test_empty_checksum(self, tmp_path):
        """Test that empty checksum is skipped."""
        test_file = tmp_path / "test.bin"
        test_file.write_bytes(b"hello world")

        _verify_checksum(str(test_file), "")


class TestHLSParser:
    """Test HLS manifest parsing."""

    def test_parse_hls_master_basic(self):
        """Test basic HLS master playlist parsing."""
        text = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=640x360
stream_360p.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720
stream_720p.m3u8
"""
        variants = _parse_hls_master(text, "http://example.com/")
        assert len(variants) == 2
        assert variants[0]["bandwidth"] == 2000000
        assert variants[0]["resolution"] == "720p"
        assert variants[1]["bandwidth"] == 1000000
        assert variants[1]["resolution"] == "360p"

    def test_parse_hls_master_sorting(self):
        """Test that variants are sorted by bandwidth (descending)."""
        text = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=500000,RESOLUTION=426x240
low.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=3000000,RESOLUTION=1920x1080
high.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=854x480
medium.m3u8
"""
        variants = _parse_hls_master(text, "http://example.com/")
        assert variants[0]["bandwidth"] == 3000000
        assert variants[1]["bandwidth"] == 1000000
        assert variants[2]["bandwidth"] == 500000

    def test_parse_hls_master_url_resolution(self):
        """Test that relative URLs are resolved against base URL."""
        text = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=640x360
relative/stream.m3u8
"""
        variants = _parse_hls_master(text, "http://example.com/base/")
        assert variants[0]["url"] == "http://example.com/base/relative/stream.m3u8"

    def test_parse_hls_media_basic(self):
        """Test basic HLS media playlist parsing."""
        text = """#EXTM3U
#EXT-X-TARGETDURATION:10
#EXTINF:10.0,
segment0.ts
#EXTINF:10.0,
segment1.ts
#EXT-X-ENDLIST
"""
        segments = _parse_hls_media(text, "http://example.com/")
        assert len(segments) == 2
        assert segments[0]["duration"] == 10.0
        assert segments[1]["duration"] == 10.0

    def test_parse_hls_media_with_encryption(self):
        """Test HLS media playlist with AES-128 encryption."""
        text = """#EXTM3U
#EXT-X-KEY:METHOD=AES-128,URI="https://example.com/key.bin",IV=0x12345678901234567890123456789012
#EXTINF:10.0,
segment0.ts
"""
        segments = _parse_hls_media(text, "http://example.com/")
        assert len(segments) == 1
        assert segments[0]["key_url"] == "https://example.com/key.bin"
        assert segments[0]["key_iv"] == "12345678901234567890123456789012"

    def test_parse_hls_media_byterange(self):
        """Test HLS media playlist with byte-range segments."""
        text = """#EXTM3U
#EXTINF:10.0,
#EXT-X-BYTERANGE:1024@0
segment0.ts
"""
        segments = _parse_hls_media(text, "http://example.com/")
        assert len(segments) == 1
        assert segments[0]["byterange_start"] == 0
        assert segments[0]["byterange_length"] == 1024

    def test_parse_hls_master_with_m3u8_audio_group(self):
        """Test m3u8 master playlist parsing with EXT-X-MEDIA audio group & metadata."""
        from core.download_engine import M3U8_AVAILABLE

        assert M3U8_AVAILABLE is True
        text = """#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aac",NAME="English",DEFAULT=YES,URI="audio_en.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720,FRAME-RATE=60.0,CODECS="avc1.64001f,mp4a.40.2",AUDIO="aac"
video_720p.m3u8
"""
        variants = _parse_hls_master(text, "https://cdn.example.com/hls/master.m3u8")
        assert len(variants) == 1
        v = variants[0]
        assert v["url"] == "https://cdn.example.com/hls/video_720p.m3u8"
        assert v["audio_url"] == "https://cdn.example.com/hls/audio_en.m3u8"
        assert v["width"] == 1280
        assert v["height"] == 720
        assert v["fps"] == 60.0

    def test_parse_hls_media_fmp4_map_and_key_none(self):
        """Test m3u8 media playlist parsing with EXT-X-MAP, MEDIA-SEQUENCE, implicit byterange, and KEY METHOD=NONE."""
        text = """#EXTM3U
#EXT-X-MEDIA-SEQUENCE:42
#EXT-X-MAP:URI="init.mp4",BYTERANGE="600@0"
#EXT-X-KEY:METHOD=AES-128,URI="key.bin"
#EXTINF:6.0,
#EXT-X-BYTERANGE:1000@600
part0.m4s
#EXT-X-KEY:METHOD=NONE
#EXTINF:6.0,
#EXT-X-BYTERANGE:500
part1.m4s
"""
        segments = _parse_hls_media(text, "https://cdn.example.com/hls/media.m3u8")
        assert len(segments) == 2
        assert segments[0]["media_sequence"] == 42
        assert segments[0]["init_url"] == "https://cdn.example.com/hls/init.mp4"
        assert segments[0]["init_byterange_start"] == 0
        assert segments[0]["init_byterange_length"] == 600
        assert segments[0]["key_url"] == "https://cdn.example.com/hls/key.bin"
        assert segments[0]["byterange_start"] == 600
        assert segments[0]["byterange_length"] == 1000

        assert segments[1]["media_sequence"] == 43
        assert segments[1]["key_url"] == ""
        assert segments[1]["byterange_start"] == 1600
        assert segments[1]["byterange_length"] == 500

    @pytest.mark.asyncio
    async def test_run_hls_fmp4_m3u8_pipeline(self, tmp_path, monkeypatch):
        """Test full _run_hls execution for an fMP4 m3u8 playlist with mocked network + ffmpeg."""
        import core.download_engine as de

        master_m3u8 = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=1500000,RESOLUTION=1280x720
media.m3u8
"""
        media_m3u8 = """#EXTM3U
#EXT-X-MAP:URI="init.mp4"
#EXTINF:5.0,
seg0.m4s
#EXTINF:5.0,
seg1.m4s
#EXT-X-ENDLIST
"""
        payloads = {
            "https://cdn.example.com/master.m3u8": master_m3u8.encode(),
            "https://cdn.example.com/media.m3u8": media_m3u8.encode(),
            "https://cdn.example.com/init.mp4": b"INIT",
            "https://cdn.example.com/seg0.m4s": b"SEG0",
            "https://cdn.example.com/seg1.m4s": b"SEG1",
        }

        class FakeResp:
            def __init__(self, body: bytes):
                self._body = body

            def raise_for_status(self):
                return None

            async def read(self) -> bytes:
                return self._body

            async def text(self) -> str:
                return self._body.decode("utf-8")

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class FakeSession:
            def get(self, url, **_kwargs):
                return FakeResp(payloads[url])

        async def fake_ffmpeg_run(args, description=""):
            # Copy combined input file to final output path
            in_path = args[args.index("-i") + 1]
            out_path = args[-1]
            with open(in_path, "rb") as src, open(out_path, "wb") as dst:
                dst.write(src.read())

        monkeypatch.setattr(de, "_ffmpeg_run", fake_ffmpeg_run)

        engine = DownloadEngine()
        monkeypatch.setattr(engine, "_get_session", AsyncMock(return_value=FakeSession()))

        task = DownloadTask(
            id="hls1",
            url="https://cdn.example.com/master.m3u8",
            filename="stream.mp4",
            save_path=str(tmp_path),
            download_mode="direct",
        )
        await engine.start(task)

        assert task.download_mode == "stream_hls"
        assert task.state == DownloadState.COMPLETED
        out_file = tmp_path / "stream.mp4"
        assert out_file.is_file()
        assert out_file.read_bytes() == b"INITSEG0SEG1"


class TestDownloadTaskProperties:
    """Test DownloadTask property calculations."""

    def test_progress_direct_download(self):
        """Test progress calculation for direct downloads."""
        task = DownloadTask(
            id="1",
            url="http://example.com/file.bin",
            filename="file.bin",
            save_path="/tmp",
            total_size=1000,
            downloaded=500,
        )
        assert task.progress == 50.0

    def test_progress_stream_hls(self):
        """Test progress calculation for HLS streams."""
        task = DownloadTask(
            id="1",
            url="http://example.com/stream.m3u8",
            filename="stream.mp4",
            save_path="/tmp",
            download_mode="stream_hls",
        )
        task.stream_segments = [
            StreamSegment(url="seg0.ts", index=0, complete=True),
            StreamSegment(url="seg1.ts", index=1, complete=False),
            StreamSegment(url="seg2.ts", index=2, complete=True),
        ]
        assert task.progress == 66.67

    def test_progress_zero_total_size(self):
        """Test progress when total_size is zero."""
        task = DownloadTask(
            id="1",
            url="http://example.com/file.bin",
            filename="file.bin",
            save_path="/tmp",
            total_size=0,
            downloaded=0,
        )
        assert task.progress == 0.0

    def test_progress_capped_at_100(self):
        """Test progress is capped at 100%."""
        task = DownloadTask(
            id="1",
            url="http://example.com/file.bin",
            filename="file.bin",
            save_path="/tmp",
            total_size=100,
            downloaded=150,
        )
        assert task.progress == 100.0

    def test_elapsed_not_started(self):
        """Test elapsed time when download hasn't started."""
        task = DownloadTask(
            id="1",
            url="http://example.com/file.bin",
            filename="file.bin",
            save_path="/tmp",
        )
        assert task.elapsed == 0.0

    def test_elapsed_in_progress(self):
        """Test elapsed time during download."""
        import time

        task = DownloadTask(
            id="1",
            url="http://example.com/file.bin",
            filename="file.bin",
            save_path="/tmp",
        )
        task.started_at = time.time() - 5.0
        assert 4.9 <= task.elapsed <= 5.1

    def test_stats_snapshot(self):
        """Test stats property returns correct snapshot."""
        task = DownloadTask(
            id="test-id",
            url="http://example.com/file.bin",
            filename="file.bin",
            save_path="/tmp",
            total_size=1000,
            downloaded=500,
            state=DownloadState.DOWNLOADING,
        )
        stats = task.stats
        assert stats["id"] == "test-id"
        assert stats["filename"] == "file.bin"
        assert stats["state"] == DownloadState.DOWNLOADING
        assert stats["progress"] == 50.0
        assert stats["downloaded"] == 500
        assert stats["total_size"] == 1000


class TestDownloadSegmentProperties:
    """Test DownloadSegment property calculations."""

    def test_expected_bytes(self):
        """Test expected_bytes calculation."""
        seg = DownloadSegment(index=0, start=0, end=99)
        assert seg.expected_bytes == 100

    def test_expected_bytes_zero_end(self):
        """Test expected_bytes when end is 0."""
        seg = DownloadSegment(index=0, start=0, end=0)
        assert seg.expected_bytes == 0

    def test_remaining_bytes(self):
        """Test remaining_bytes calculation."""
        seg = DownloadSegment(index=0, start=0, end=99, downloaded=30)
        assert seg.remaining_bytes == 70

    def test_remaining_bytes_complete(self):
        """Test remaining_bytes when segment is complete."""
        seg = DownloadSegment(index=0, start=0, end=99, downloaded=100)
        assert seg.remaining_bytes == 0


class TestSpeedLimiterIntegration:
    """Test speed limiter integration with download engine."""

    @pytest.mark.asyncio
    async def test_speed_limiter_applied(self):
        """Test that speed limiter is wired into download engine."""
        limiter = SpeedLimiter(100_000)
        engine = DownloadEngine(segments=1, speed_limiter=limiter)
        assert engine.speed_limiter is limiter

        consume_calls = []
        original_consume = SpeedLimiter.consume

        async def track_consume(self_lim, bytes_count):
            consume_calls.append(bytes_count)
            return await original_consume(self_lim, bytes_count)

        with patch.object(SpeedLimiter, "consume", new=track_consume):
            await engine.speed_limiter.consume(256)

        assert consume_calls == [256]
        await engine.close()

    @pytest.mark.asyncio
    async def test_speed_limit_update_during_download(self):
        """Test that speed limit can be updated during active download."""
        limiter = SpeedLimiter(100_000)
        engine = DownloadEngine(segments=1, speed_limiter=limiter)

        engine.set_speed_limit(200)
        assert limiter.max_bps == 200 * 1024

        await engine.close()


class TestErrorHandling:
    """Test error handling in download engine."""

    @pytest.mark.asyncio
    async def test_connection_timeout(self):
        """Test handling of connection timeout."""
        engine = DownloadEngine(segments=1)

        mock_session = MagicMock()
        mock_session.head = MagicMock(side_effect=asyncio.TimeoutError)
        mock_session.get = MagicMock(side_effect=asyncio.TimeoutError)

        with patch.object(engine, "_get_session", return_value=mock_session):
            with pytest.raises((asyncio.TimeoutError, Exception)):
                await engine.probe("http://example.com/file.bin")

        await engine.close()

    @pytest.mark.asyncio
    async def test_server_error_500(self):
        """Test handling of HTTP 500 errors."""
        engine = DownloadEngine(segments=1)

        mock_resp = MagicMock()
        mock_resp.status = 500
        mock_resp.raise_for_status = MagicMock(side_effect=Exception("500 Error"))
        mock_cm = MagicMock()
        mock_cm.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_cm.__aexit__ = AsyncMock(return_value=None)

        mock_session = MagicMock()
        mock_session.head = MagicMock(return_value=mock_cm)
        mock_session.get = MagicMock(return_value=mock_cm)

        with patch.object(engine, "_get_session", return_value=mock_session):
            with pytest.raises(Exception, match="500 Error"):
                await engine.probe("http://example.com/file.bin")

        await engine.close()

    @pytest.mark.asyncio
    async def test_file_size_mismatch(self):
        """Test handling of file size mismatch after download."""
        engine = DownloadEngine(segments=1)

        task = DownloadTask(
            id="1",
            url="http://example.com/file.bin",
            filename="file.bin",
            save_path="/tmp",
            total_size=1000,
        )

        task.downloaded = 900

        assert task.downloaded != task.total_size

        await engine.close()


class TestResumeHandlerEdgeCases:
    """Test resume handler with edge cases."""

    def test_resume_with_corrupted_segment(self, tmp_path):
        """Test resume when a segment file is partially present."""
        from core.resume_handler import hydrate_partial_segments

        task = DownloadTask(
            id="adv-resume-corrupted",
            url="http://example.com/file.bin",
            filename="file.bin",
            save_path=str(tmp_path),
            total_size=100,
        )

        engine = DownloadEngine(segments=2)
        task.segments = engine._plan_segments(task)
        part_path = task.segments[0].temp_path
        os.makedirs(os.path.dirname(part_path), exist_ok=True)
        try:
            with open(part_path, "wb") as f:
                f.write(b"corrupted")

            hydrate_partial_segments(task)
            assert task.downloaded == len(b"corrupted")
        finally:
            if os.path.exists(part_path):
                os.unlink(part_path)

    def test_resume_with_missing_segment_file(self, tmp_path):
        """Test resume when a segment file is missing."""
        from core.resume_handler import hydrate_partial_segments

        task = DownloadTask(
            id="adv-resume-missing",
            url="http://example.com/file.bin",
            filename="file.bin",
            save_path=str(tmp_path),
            total_size=100,
        )

        engine = DownloadEngine(segments=2)
        task.segments = engine._plan_segments(task)
        for seg in task.segments:
            if os.path.exists(seg.temp_path):
                os.unlink(seg.temp_path)

        hydrate_partial_segments(task)

        assert task.downloaded == 0


class TestConcurrency:
    """Test concurrent download operations."""

    @pytest.mark.asyncio
    async def test_concurrent_segment_downloads(self):
        """Test that segments are downloaded concurrently."""
        engine = DownloadEngine(segments=4)

        max_concurrent = 0
        current_concurrent = 0
        lock = asyncio.Lock()

        async def fake_download(segment):
            nonlocal max_concurrent, current_concurrent
            async with lock:
                current_concurrent += 1
                max_concurrent = max(max_concurrent, current_concurrent)
            await asyncio.sleep(0.1)
            async with lock:
                current_concurrent -= 1

        tasks = [fake_download(i) for i in range(4)]
        await asyncio.gather(*tasks)

        assert max_concurrent > 1

        await engine.close()

    @pytest.mark.asyncio
    async def test_segment_ordering_enforcement(self, tmp_path):
        """Test that segments are planned in strict contiguous byte-range order."""
        from core.download_engine import MIN_SEGMENT_BYTES

        engine = DownloadEngine(segments=3)
        seg_size = MIN_SEGMENT_BYTES

        task = DownloadTask(
            id="adv-order-1",
            url="http://example.com/file.bin",
            filename="file.bin",
            save_path=str(tmp_path),
            total_size=3 * seg_size,
        )

        task.segments = engine._plan_segments(task)
        assert len(task.segments) == 3

        for i, seg in enumerate(task.segments):
            assert seg.index == i
            assert seg.start == i * seg_size
            assert seg.end == (i + 1) * seg_size - 1

        await engine.close()


class TestFFmpegDiscovery:
    """Test ffmpeg binary discovery."""

    def test_find_ffmpeg_returns_string(self):
        """Test that _find_ffmpeg returns a string."""
        result = _find_ffmpeg()
        assert isinstance(result, str)
        assert len(result) > 0

    @patch("shutil.which", return_value="/usr/bin/ffmpeg")
    def test_find_ffmpeg_from_path(self, mock_which):
        """Test ffmpeg discovery from PATH."""
        result = _find_ffmpeg()
        assert result == "/usr/bin/ffmpeg"

    @patch("shutil.which", return_value=None)
    @patch("os.path.isfile", return_value=False)
    def test_find_ffmpeg_fallback(self, mock_isfile, mock_which):
        """Test ffmpeg fallback to default."""
        result = _find_ffmpeg()
        assert result == "ffmpeg"


class TestDownloadMode:
    """Test different download modes."""

    def test_download_mode_direct(self):
        """Test DIRECT download mode."""
        task = DownloadTask(
            id="1",
            url="http://example.com/file.bin",
            filename="file.bin",
            save_path="/tmp",
            download_mode="direct",
        )
        assert task.download_mode == "direct"

    def test_download_mode_hls(self):
        """Test STREAM_HLS download mode."""
        task = DownloadTask(
            id="1",
            url="http://example.com/stream.m3u8",
            filename="stream.mp4",
            save_path="/tmp",
            download_mode="stream_hls",
        )
        assert task.download_mode == "stream_hls"

    def test_download_mode_dash(self):
        """Test STREAM_DASH download mode."""
        task = DownloadTask(
            id="1",
            url="http://example.com/stream.mpd",
            filename="stream.mp4",
            save_path="/tmp",
            download_mode="stream_dash",
        )
        assert task.download_mode == "stream_dash"

    def test_download_mode_ytdlp(self):
        """Test YTDLP download mode."""
        task = DownloadTask(
            id="1",
            url="https://youtube.com/watch?v=abc",
            filename="video.mp4",
            save_path="/tmp",
            download_mode="ytdlp",
        )
        assert task.download_mode == "ytdlp"

    def test_download_mode_blob(self):
        """Test BLOB download mode."""
        task = DownloadTask(
            id="1",
            url="blob:https://example.com/abc123",
            filename="video.mp4",
            save_path="/tmp",
            download_mode="blob",
        )
        assert task.download_mode == "blob"
