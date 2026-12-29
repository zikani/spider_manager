"""
Tests for the plugin system.
Tests plugin capability flags, error handling, stream processing, and download mode detection.
"""

from unittest.mock import patch
from urllib.parse import urljoin

import pytest

from plugins.browser_extension import (
    BrowserExtensionPlugin,
    DEPLOYED_IPC_PORT,
    DEV_IPC_PORT,
)
from plugins.plugin_base import (
    DownloadMode,
    MediaFormat,
    PluginCapability,
    PluginContext,
    PluginDependencyMissing,
    PluginError,
    PluginResult,
    PluginStreamError,
    StreamSegment,
)
from plugins.yt_dlp_plugin import YtDlpPlugin


class TestPluginBase:
    """Test base plugin functionality."""

    def test_plugin_result_basic(self):
        """Test basic PluginResult creation."""
        result = PluginResult(
            url="http://example.com/file.bin",
            filename="file.bin",
            download_mode=DownloadMode.DIRECT,
        )
        assert result.url == "http://example.com/file.bin"
        assert result.filename == "file.bin"
        assert result.download_mode == DownloadMode.DIRECT

    def test_plugin_result_with_metadata(self):
        """Test PluginResult with metadata."""
        result = PluginResult(
            url="http://example.com/file.bin",
            filename="file.bin",
            download_mode=DownloadMode.DIRECT,
            size=1000,
            title="Test File",
        )
        assert result.size == 1000
        assert result.title == "Test File"

    def test_plugin_context_basic(self):
        """Test basic PluginContext creation."""
        ctx = PluginContext(
            output_dir="/tmp",
            preferred_quality="720p",
            preferred_ext="mp4",
        )
        assert ctx.output_dir == "/tmp"
        assert ctx.preferred_quality == "720p"
        assert ctx.preferred_ext == "mp4"

    def test_plugin_capability_flags(self):
        """Test PluginCapability flags."""
        assert PluginCapability.NONE.value == 0
        assert PluginCapability.DIRECT_DOWNLOAD in (
            PluginCapability.DIRECT_DOWNLOAD | PluginCapability.RESUMABLE
        )
        assert PluginCapability.STREAMING != PluginCapability.NONE

    def test_download_mode_enum(self):
        """Test DownloadMode enum values."""
        assert DownloadMode.DIRECT.value == "direct"
        assert DownloadMode.STREAM_HLS.value == "stream_hls"
        assert DownloadMode.STREAM_DASH.value == "stream_dash"
        assert DownloadMode.YTDLP.value == "ytdlp"
        assert DownloadMode.BLOB.value == "blob"
        assert DownloadMode.TORRENT.value == "torrent"

    def test_media_format_dataclass(self):
        """Test MediaFormat descriptor behavior."""
        fmt = MediaFormat(
            format_id="137",
            label="1080p MP4",
            ext="mp4",
            width=1920,
            height=1080,
            is_hls=True,
        )
        assert fmt.resolution == "1920×1080"
        assert fmt.is_streaming is True


class TestPluginErrors:
    """Test plugin error handling."""

    def test_plugin_error_basic(self):
        """Test basic PluginError."""
        error = PluginError("Test error message")
        assert str(error) == "Test error message"
        assert isinstance(error, Exception)

    def test_plugin_dependency_missing(self):
        """Test PluginDependencyMissing error."""
        error = PluginDependencyMissing("yt-dlp")
        assert "yt-dlp" in str(error)
        assert isinstance(error, PluginError)

    def test_plugin_stream_error(self):
        """Test PluginStreamError error."""
        error = PluginStreamError("Stream extraction failed")
        assert "Stream extraction failed" in str(error)
        assert isinstance(error, PluginError)


class TestStreamSegment:
    """Test StreamSegment dataclass."""

    def test_stream_segment_basic(self):
        """Test basic StreamSegment creation."""
        segment = StreamSegment(
            url="http://example.com/segment0.ts",
            index=0,
            duration_sec=10.0,
        )
        assert segment.url == "http://example.com/segment0.ts"
        assert segment.index == 0
        assert segment.duration_sec == 10.0

    def test_stream_segment_with_encryption(self):
        """Test StreamSegment with encryption info."""
        segment = StreamSegment(
            url="http://example.com/segment0.ts",
            index=0,
            duration_sec=10.0,
            encryption_key_url="http://example.com/key.bin",
            encryption_iv="0123456789abcdef0123456789abcdef",
        )
        assert segment.encryption_key_url == "http://example.com/key.bin"
        assert segment.encryption_iv == "0123456789abcdef0123456789abcdef"

    def test_stream_segment_with_byterange(self):
        """Test StreamSegment with byte range."""
        segment = StreamSegment(
            url="http://example.com/segment0.ts",
            index=0,
            duration_sec=10.0,
            byterange=(0, 1024),
        )
        assert segment.byterange == (0, 1024)


class TestYtDlpPlugin:
    """Test yt-dlp plugin functionality."""

    def test_plugin_initialization(self):
        """Test YtDlpPlugin initialization."""
        plugin = YtDlpPlugin()
        assert plugin.name == "yt-dlp"
        assert "yt-dlp" in plugin.description.lower()

    def test_can_handle_youtube_urls(self):
        """Test that plugin can handle YouTube URLs."""
        plugin = YtDlpPlugin()
        youtube_urls = [
            "https://www.youtube.com/watch?v=abc123",
            "https://youtu.be/abc123",
            "https://m.youtube.com/watch?v=abc123",
        ]
        for url in youtube_urls:
            assert plugin.can_handle(url) is True

    def test_can_handle_vimeo_urls(self):
        """Test that plugin can handle Vimeo URLs."""
        plugin = YtDlpPlugin()
        vimeo_urls = [
            "https://vimeo.com/123456789",
            "https://player.vimeo.com/video/123456789",
        ]
        for url in vimeo_urls:
            assert plugin.can_handle(url) is True

    def test_cannot_handle_direct_downloads(self):
        """Test that plugin rejects direct download URLs."""
        plugin = YtDlpPlugin()
        assert plugin.can_handle("http://example.com/file.zip") is False
        assert plugin.can_handle("http://example.com/archive.tar.gz") is False

    def test_can_handle_twitch_urls(self):
        """Test that plugin can handle Twitch URLs."""
        plugin = YtDlpPlugin()
        twitch_urls = [
            "https://www.twitch.tv/videos/123456",
            "https://clips.twitch.tv/clip123",
        ]
        for url in twitch_urls:
            assert plugin.can_handle(url) is True

    @pytest.mark.asyncio
    async def test_process_with_mock_ytdlp(self):
        """Test process with mocked yt_dlp YoutubeDL extractor."""
        plugin = YtDlpPlugin()
        plugin._cache.clear()
        ctx = PluginContext(
            output_dir="/tmp",
            preferred_quality="720p",
            preferred_ext="mp4",
        )

        fake_info = {
            "id": "abc123",
            "title": "Sample Video",
            "ext": "mp4",
            "url": "https://cdn.example.com/video.mp4",
            "filesize": 1000,
            "protocol": "https",
            "formats": [
                {
                    "format_id": "22",
                    "ext": "mp4",
                    "url": "https://cdn.example.com/video.mp4",
                    "width": 1280,
                    "height": 720,
                    "vcodec": "avc1",
                    "acodec": "mp4a",
                    "filesize": 1000,
                    "protocol": "https",
                }
            ],
        }

        class FakeYDL:
            def __init__(self, opts):
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def extract_info(self, url, download=False):
                return fake_info

        with patch("yt_dlp.YoutubeDL", FakeYDL):
            result = await plugin.process("https://www.youtube.com/watch?v=abc123", ctx)

        assert result.url == "https://cdn.example.com/video.mp4"
        assert result.filename.endswith(".mp4")

    def test_domain_allowlist(self):
        """Test that domain allowlist works as expected."""
        plugin = YtDlpPlugin()
        test_domains = [
            ("youtube.com", True),
            ("vimeo.com", True),
            ("twitch.tv", True),
            ("twitter.com", True),
            ("example.com", False),
        ]
        for domain, expected in test_domains:
            url = f"https://{domain}/video"
            assert plugin.can_handle(url) == expected, f"Failed for {domain}"

    def test_can_handle_cloud_storage_urls(self):
        """Cloud-storage links (yt-dlp extractor backed) are claimed by the plugin."""
        plugin = YtDlpPlugin()
        cloud_urls = [
            "https://drive.google.com/file/d/1aBcDeFgHiJkLmNoPqRsTuVwXyZ0123456789/view",
            "https://drive.usercontent.google.com/download?id=1aBcDeFgHiJkLmNoPqRsTuVwXyZ0123456789&export=download",
            "https://docs.google.com/uc?id=1aBcDeFgHiJkLmNoPqRsTuVwXyZ0123456789&export=download",
            "https://www.dropbox.com/scl/fi/abc123/file.zip?rlkey=xyz&dl=0",
            "https://www.dropbox.com/s/nelirfsxnmcfbfh/file.zip?dl=1",
            "https://app.box.com/s/abc123def456ghi789",
            "https://tenant-my.sharepoint.com/:v:/s/site/abc/stream.aspx?id=xyz",
        ]
        for url in cloud_urls:
            assert plugin.can_handle(url) is True, f"Failed for {url}"

    def test_is_cloud_storage_url(self):
        """is_cloud_storage_url matches only extractor-backed cloud hosts."""
        assert YtDlpPlugin.is_cloud_storage_url("https://drive.google.com/file/d/abc/view")
        assert YtDlpPlugin.is_cloud_storage_url(
            "https://drive.usercontent.google.com/download?id=abc&export=download"
        )
        assert YtDlpPlugin.is_cloud_storage_url("https://www.dropbox.com/s/abc/f.zip")
        assert YtDlpPlugin.is_cloud_storage_url("https://app.box.com/s/abc")
        assert YtDlpPlugin.is_cloud_storage_url("https://t.sharepoint.com/:v:/s/x/abc")
        # Direct CDN endpoints stay on the direct-download path
        assert not YtDlpPlugin.is_cloud_storage_url(
            "https://dl.dropboxusercontent.com/s/abc/file.zip"
        )
        # Hosts without yt-dlp extractors are not claimed
        assert not YtDlpPlugin.is_cloud_storage_url("https://mega.nz/file/abc")
        assert not YtDlpPlugin.is_cloud_storage_url("https://onedrive.live.com/?id=abc")
        assert not YtDlpPlugin.is_cloud_storage_url("https://example.com/file.zip")
        assert not YtDlpPlugin.is_cloud_storage_url("")


class TestBrowserExtensionPluginAdvanced:
    """Advanced tests for browser extension plugin."""

    def test_plugin_handles_web_and_rejects_invalid_schemes(self):
        """Test BrowserExtensionPlugin scheme handling."""
        plugin = BrowserExtensionPlugin()
        assert plugin.can_handle("http://example.com/file.zip") is True
        assert plugin.can_handle("https://example.com/file.mp4") is True
        assert (
            plugin.can_handle("magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567")
            is True
        )
        assert plugin.can_handle("") is False
        assert plugin.can_handle("javascript:alert(1)") is False

    def test_plugin_priority(self):
        """Test that browser extension plugin has fallback priority 10."""
        plugin = BrowserExtensionPlugin()
        assert plugin.priority == 10

    def test_plugin_capabilities(self):
        """Test that browser extension plugin has no direct capabilities."""
        plugin = BrowserExtensionPlugin()
        assert plugin.capabilities == PluginCapability.NONE

    def test_ipc_port_constant(self):
        """Test IPC port resolves to a valid runtime-specific port."""
        assert BrowserExtensionPlugin.IPC_PORT in (
            DEPLOYED_IPC_PORT,
            DEV_IPC_PORT,
        )

    def test_pipe_name_constant(self):
        """Test pipe name constant."""
        assert BrowserExtensionPlugin.PIPE_NAME == r"\\.\pipe\spider_manager_ipc"

    def test_host_name_constant(self):
        """Test host name constant."""
        assert BrowserExtensionPlugin.HOST_NAME == "com.spidermanager.bridge"


class TestPluginContextAdvanced:
    """Test advanced PluginContext functionality."""

    def test_context_with_cookie_string(self):
        """Test PluginContext with user_cookie."""
        ctx = PluginContext(
            output_dir="/tmp",
            user_cookie="session=abc123",
        )
        assert ctx.user_cookie == "session=abc123"

    def test_context_with_extra(self):
        """Test PluginContext with extra metadata."""
        ctx = PluginContext(
            output_dir="/tmp",
            extra={"headers": {"User-Agent": "Custom"}},
        )
        assert ctx.extra["headers"] == {"User-Agent": "Custom"}

    def test_context_with_proxy(self):
        """Test PluginContext with proxy."""
        ctx = PluginContext(
            output_dir="/tmp",
            proxy="http://proxy.example.com:8080",
        )
        assert ctx.proxy == "http://proxy.example.com:8080"

    def test_context_with_subtitles(self):
        """Test PluginContext with subtitle options."""
        ctx = PluginContext(
            output_dir="/tmp",
            embed_subs=True,
        )
        assert ctx.embed_subs is True


class TestPluginResultAdvanced:
    """Test advanced PluginResult functionality."""

    def test_result_with_stream_segments(self):
        """Test PluginResult with stream segments."""
        segments = [
            StreamSegment(url="seg0.ts", index=0, duration_sec=10.0),
            StreamSegment(url="seg1.ts", index=1, duration_sec=10.0),
        ]
        result = PluginResult(
            url="http://example.com/stream.m3u8",
            filename="stream.mp4",
            download_mode=DownloadMode.STREAM_HLS,
            stream_segments=segments,
        )
        assert len(result.stream_segments) == 2
        assert result.stream_segments[0].index == 0

    def test_result_with_thumbnail(self):
        """Test PluginResult with thumbnail URL."""
        result = PluginResult(
            url="http://example.com/video.mp4",
            filename="video.mp4",
            download_mode=DownloadMode.YTDLP,
            thumbnail_url="http://example.com/thumb.jpg",
        )
        assert result.thumbnail_url == "http://example.com/thumb.jpg"

    def test_result_with_formats(self):
        """Test PluginResult with MediaFormat metadata."""
        fmt = MediaFormat(
            format_id="137",
            label="1080p MP4",
            ext="mp4",
            width=1920,
            height=1080,
            fps=30.0,
        )
        result = PluginResult(
            url="http://example.com/video.mp4",
            filename="video.mp4",
            download_mode=DownloadMode.YTDLP,
            duration_sec=300,
            chosen_format=fmt,
            all_formats=[fmt],
        )
        assert result.duration_sec == 300
        assert result.chosen_format.width == 1920
        assert result.chosen_format.height == 1080
        assert result.chosen_format.fps == 30.0


class TestDownloadModeDetection:
    """Test download mode detection from URLs."""

    def test_detect_hls_mode(self):
        """Test HLS mode inference from .m3u8 URL."""
        res = PluginResult(url="http://example.com/stream.m3u8", filename="stream.mp4")
        assert res.download_mode == DownloadMode.STREAM_HLS

    def test_detect_dash_mode(self):
        """Test DASH mode inference from .mpd URL."""
        res = PluginResult(url="http://example.com/stream.mpd", filename="stream.mp4")
        assert res.download_mode == DownloadMode.STREAM_DASH

    def test_detect_blob_mode(self):
        """Test blob mode inference from blob: URL."""
        res = PluginResult(url="blob:https://example.com/abc123", filename="video.mp4")
        assert res.download_mode == DownloadMode.BLOB

    def test_detect_direct_mode(self):
        """Test direct mode inference from regular URL."""
        res = PluginResult(url="http://example.com/file.mp4", filename="file.mp4")
        assert res.download_mode == DownloadMode.DIRECT


class TestPluginIntegration:
    """Test plugin integration with download engine."""

    @pytest.mark.asyncio
    async def test_plugin_result_to_download_task(self):
        """Test converting PluginResult to DownloadTask."""
        from core.download_engine import DownloadTask

        result = PluginResult(
            url="http://example.com/file.bin",
            filename="file.bin",
            download_mode=DownloadMode.DIRECT,
            size=1000,
        )
        task = DownloadTask(
            id="test-1",
            url=result.url,
            filename=result.filename,
            save_path="/tmp",
            total_size=result.size,
            download_mode=result.download_mode.value,
        )
        assert task.url == result.url
        assert task.filename == result.filename
        assert task.download_mode == "direct"

    @pytest.mark.asyncio
    async def test_plugin_error_propagation(self):
        """Test that plugin errors are properly propagated."""
        import yt_dlp

        plugin = YtDlpPlugin()
        plugin._cache.clear()
        ctx = PluginContext(output_dir="/tmp")

        class FailingYDL:
            def __init__(self, opts):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def extract_info(self, url, download=False):
                raise yt_dlp.utils.DownloadError("boom")

        with patch("yt_dlp.YoutubeDL", FailingYDL):
            with pytest.raises(PluginError):
                await plugin.process("https://youtube.com/watch?v=abc", ctx)


class TestPluginCapabilities:
    """Test plugin capability flags and combinations."""

    def test_capability_combination(self):
        """Test combining multiple capabilities."""
        combined = PluginCapability.DIRECT_DOWNLOAD | PluginCapability.STREAMING
        assert PluginCapability.DIRECT_DOWNLOAD in combined
        assert PluginCapability.STREAMING in combined

    def test_capability_none(self):
        """Test NONE capability."""
        assert PluginCapability.NONE.value == 0

    def test_capability_all(self):
        """Test combining multiple stream/meta capabilities."""
        all_caps = (
            PluginCapability.RESUMABLE | PluginCapability.STREAMING | PluginCapability.METADATA_ONLY
        )
        assert PluginCapability.RESUMABLE in all_caps
        assert PluginCapability.STREAMING in all_caps
        assert PluginCapability.METADATA_ONLY in all_caps


class TestStreamProcessing:
    """Test stream segment processing."""

    def test_stream_segment_url_resolution(self):
        """Test that stream segment URLs are resolved correctly."""
        base_url = "http://example.com/"
        relative_url = "segment0.ts"
        assert urljoin(base_url, relative_url) == "http://example.com/segment0.ts"

    def test_stream_segment_duration_validation(self):
        """Test stream segment duration validation."""
        segment = StreamSegment(
            url="http://example.com/seg0.ts",
            index=0,
            duration_sec=10.5,
        )
        assert 0 < segment.duration_sec < 3600

    def test_stream_segment_index_ordering(self):
        """Test that stream segments maintain index order."""
        segments = [
            StreamSegment(url="seg0.ts", index=0, duration_sec=10.0),
            StreamSegment(url="seg1.ts", index=1, duration_sec=10.0),
            StreamSegment(url="seg2.ts", index=2, duration_sec=10.0),
        ]
        for i, seg in enumerate(segments):
            assert seg.index == i


class TestPluginMetadata:
    """Test plugin metadata extraction."""

    def test_plugin_name_property(self):
        """Test that plugins have name property."""
        ytdlp = YtDlpPlugin()
        browser = BrowserExtensionPlugin()
        assert ytdlp.name == "yt-dlp"
        assert browser.name == "browser-extension"

    def test_plugin_description_property(self):
        """Test that plugins have description property."""
        ytdlp = YtDlpPlugin()
        browser = BrowserExtensionPlugin()
        assert len(ytdlp.description) > 0
        assert len(browser.description) > 0

    def test_plugin_version_property(self):
        """Test that plugins have version property."""
        ytdlp = YtDlpPlugin()
        assert hasattr(ytdlp, "version")


class TestM3U8PluginParsing:
    """Test m3u8 library integration in YtDlpPlugin."""

    @pytest.mark.asyncio
    async def test_parse_hls_formats_master_and_media_m3u8(self, monkeypatch):
        ytdlp = YtDlpPlugin()
        ctx = PluginContext()

        master_text = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360,CODECS="avc1.4d401e,mp4a.40.2"
360p/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=3200000,RESOLUTION=1920x1080,FRAME-RATE=60.0,CODECS="avc1.64002a,mp4a.40.2"
1080p/index.m3u8
"""

        async def fake_run_master(fn, *args, **kwargs):
            return master_text

        monkeypatch.setattr(ytdlp, "_run", fake_run_master)
        formats = await ytdlp._parse_hls_formats("https://cdn.example.com/live/master.m3u8", ctx)
        assert len(formats) == 2
        assert formats[0].height == 1080
        assert formats[0].fps == 60.0
        assert formats[0].manifest_url == "https://cdn.example.com/live/1080p/index.m3u8"
        assert formats[1].height == 360

        media_text = """#EXTM3U
#EXTINF:5.5,
seg0.ts
#EXTINF:4.5,
seg1.ts
#EXT-X-ENDLIST
"""

        async def fake_run_media(fn, *args, **kwargs):
            return media_text

        monkeypatch.setattr(ytdlp, "_run", fake_run_media)
        res = await ytdlp._handle_raw_stream("https://cdn.example.com/live/stream.m3u8", "hls", ctx)
        assert res.download_mode == DownloadMode.STREAM_HLS
        assert res.duration_sec == pytest.approx(10.0)
        assert len(res.all_formats) == 1
        assert res.all_formats[0].segment_count == 2
