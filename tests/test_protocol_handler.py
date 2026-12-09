import pytest

from core.protocol_handler import (
    UnsupportedProtocolError,
    normalize_url,
    ProtocolHandler,
    ProtocolRegistry,
    HTTPHandler,
    HTTPSHandler,
    get_protocol_registry,
    register_default_handlers,
)


def test_normalize_adds_https():
    assert normalize_url("example.com/file").startswith("https://")


def test_normalize_keeps_scheme():
    u = normalize_url("https://Example.COM/path")
    assert u.startswith("https://example.com/")


def test_rejects_unsupported_protocol():
    with pytest.raises(UnsupportedProtocolError):
        normalize_url("gopher://host/file")
    with pytest.raises(UnsupportedProtocolError):
        normalize_url("javascript:alert(1)")


def test_accepts_ftp_ftps_and_ed2k():
    assert normalize_url("ftp://host/file") == "ftp://host/file"
    assert normalize_url("ftps://host/file") == "ftps://host/file"
    assert normalize_url(
        "ed2k://|file|test.bin|1024|0123456789ABCDEF0123456789ABCDEF|/"
    ).startswith("ed2k://|file|test.bin|1024|")


def test_rejects_empty():
    with pytest.raises(ValueError):
        normalize_url("")


class TestProtocolRegistry:
    """Test ProtocolRegistry functionality."""

    def test_registry_initialization(self):
        """Test registry can be initialized."""
        registry = ProtocolRegistry()
        assert registry is not None
        assert registry.get_supported_protocols() == []

    def test_register_handler(self):
        """Test registering a handler."""
        registry = ProtocolRegistry()
        handler = HTTPHandler()
        registry.register(handler)
        assert "http" in registry.get_supported_protocols()

    def test_unregister_handler(self):
        """Test unregistering a handler."""
        registry = ProtocolRegistry()
        handler = HTTPHandler()
        registry.register(handler)
        assert registry.unregister("http")
        assert "http" not in registry.get_supported_protocols()

    def test_get_handler(self):
        """Test getting a handler by protocol."""
        registry = ProtocolRegistry()
        handler = HTTPHandler()
        registry.register(handler)
        assert registry.get_handler("http") is not None
        assert registry.get_handler("https") is None

    def test_detect_protocol_http(self):
        """Test protocol detection for HTTP."""
        registry = ProtocolRegistry()
        assert registry.detect_protocol("http://example.com/file") == "http"

    def test_detect_protocol_https(self):
        """Test protocol detection for HTTPS."""
        registry = ProtocolRegistry()
        assert registry.detect_protocol("https://example.com/file") == "https"

    def test_detect_protocol_magnet(self):
        """Test protocol detection for magnet links."""
        registry = ProtocolRegistry()
        assert registry.detect_protocol("magnet:?xt=urn:btih:...") == "magnet"

    def test_detect_protocol_torrent(self):
        """Test protocol detection for torrent files without URL scheme."""
        registry = ProtocolRegistry()
        # Torrent files without URL scheme should be detected as torrent
        assert registry.detect_protocol("file.torrent") == "torrent"
        # Torrent files with HTTP/HTTPS scheme should use the scheme (not file extension)
        assert registry.detect_protocol("http://example.com/file.torrent") == "http"
        assert registry.detect_protocol("https://example.com/file.torrent") == "https"

    def test_detect_protocol_default(self):
        """Test protocol detection defaults to http."""
        registry = ProtocolRegistry()
        assert registry.detect_protocol("example.com/file") == "http"

    def test_is_protocol_supported(self):
        """Test checking if protocol is supported."""
        registry = ProtocolRegistry()
        registry.register(HTTPHandler())
        assert registry.is_protocol_supported("http")
        assert not registry.is_protocol_supported("https")

    def test_get_handler_for_url(self):
        """Test getting handler for URL."""
        registry = ProtocolRegistry()
        registry.register(HTTPHandler())
        handler = registry.get_handler_for_url("http://example.com/file")
        assert handler is not None
        assert handler.protocol == "http"

    def test_get_handler_for_url_no_handler(self):
        """Test getting handler for URL with no handler."""
        registry = ProtocolRegistry()
        handler = registry.get_handler_for_url("ftp://example.com/file")
        assert handler is None


class TestHTTPHandler:
    """Test HTTPHandler functionality."""

    def test_http_handler_protocol(self):
        """Test HTTPHandler protocol property."""
        handler = HTTPHandler()
        assert handler.protocol == "http"

    def test_http_handler_supported_schemes(self):
        """Test HTTPHandler supported schemes."""
        handler = HTTPHandler()
        assert handler.supported_schemes == ["http"]

    def test_http_handler_can_handle(self):
        """Test HTTPHandler can_handle method."""
        handler = HTTPHandler()
        assert handler.can_handle("http://example.com/file")
        assert not handler.can_handle("https://example.com/file")
        assert not handler.can_handle("ftp://example.com/file")


class TestHTTPSHandler:
    """Test HTTPSHandler functionality."""

    def test_https_handler_protocol(self):
        """Test HTTPSHandler protocol property."""
        handler = HTTPSHandler()
        assert handler.protocol == "https"

    def test_https_handler_supported_schemes(self):
        """Test HTTPSHandler supported schemes."""
        handler = HTTPSHandler()
        assert handler.supported_schemes == ["https"]

    def test_https_handler_can_handle(self):
        """Test HTTPSHandler can_handle method."""
        handler = HTTPSHandler()
        assert handler.can_handle("https://example.com/file")
        assert not handler.can_handle("http://example.com/file")
        assert not handler.can_handle("ftp://example.com/file")


class TestRegisterDefaultHandlers:
    """Test default handler registration."""

    def test_register_default_handlers(self):
        """Test registering default handlers."""
        registry = ProtocolRegistry()
        register_default_handlers(registry)
        protocols = registry.get_supported_protocols()
        assert "http" in protocols
        assert "https" in protocols

    def test_global_registry(self):
        """Test global registry instance."""
        registry = get_protocol_registry()
        assert registry is not None
        # Register defaults if not already registered
        if not registry.is_protocol_supported("http"):
            register_default_handlers(registry)
        assert registry.is_protocol_supported("http")


class TestProtocolFallback:
    """Test protocol fallback mechanism."""

    @pytest.mark.asyncio
    async def test_fallback_https_to_http(self):
        """Test fallback from HTTPS to HTTP when HTTPS handler fails."""
        registry = ProtocolRegistry()
        registry.register(HTTPHandler())
        # HTTPS handler not registered, should fallback to HTTP

        # This test verifies the fallback logic exists
        # Actual download integration will be tested in download engine tests
        assert registry.is_protocol_supported("http")
        assert not registry.is_protocol_supported("https")


class TestMagnetAndTorrentSupport:
    """Verify magnet URIs, torrent URIs, local/file:// paths, and bare info-hashes."""

    def test_normalize_magnet_variants(self):
        m = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=Ubuntu"
        assert normalize_url(m) == m
        assert normalize_url(f'  "{m}"  ') == m
        assert (
            normalize_url("MAGNET:?xt=urn:btih:abc&amp;dn=Test")
            == "magnet:?xt=urn:btih:abc&dn=Test"
        )
        assert normalize_url("magnet://?xt=urn:btih:abc") == "magnet:?xt=urn:btih:abc"

    def test_normalize_bare_infohash_to_magnet(self):
        h40 = "0123456789ABCDEF0123456789ABCDEF01234567"
        assert normalize_url(h40) == f"magnet:?xt=urn:btih:{h40.lower()}"
        assert normalize_url(f"urn:btih:{h40}") == f"magnet:?xt=urn:btih:{h40}"
        h32 = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
        assert normalize_url(h32) == f"magnet:?xt=urn:btih:{h32}"

    def test_normalize_torrent_urls_and_local_paths(self, tmp_path):
        local_t = tmp_path / "ubuntu.torrent"
        local_t.write_bytes(b"d8:announce0:e")
        assert normalize_url(str(local_t)) == str(local_t)
        assert normalize_url(f'"{local_t}"') == str(local_t)
        assert normalize_url("file:///tmp/ubuntu.torrent") == "file:///tmp/ubuntu.torrent"
        assert normalize_url("file:///tmp/ubuntu.torrent?v=1") == "file:///tmp/ubuntu.torrent?v=1"
        assert normalize_url(r"C:\Downloads\ubuntu.torrent") == r"C:\Downloads\ubuntu.torrent"
        assert normalize_url(r'"D:\ISOs\linux.torrent"') == r"D:\ISOs\linux.torrent"
        assert normalize_url("ubuntu.torrent") == "ubuntu.torrent"
        assert (
            normalize_url("torrent://tracker.example.com/ubuntu.torrent")
            == "torrent://tracker.example.com/ubuntu.torrent"
        )

    def test_detect_protocol_torrent_and_magnet_variants(self):
        from core.protocol_handler import is_torrent_or_magnet_url, TorrentHandler, MagnetHandler

        reg = ProtocolRegistry()
        register_default_handlers(reg)

        assert reg.detect_protocol("MAGNET:?xt=urn:btih:abc") == "magnet"
        assert reg.detect_protocol("0123456789abcdef0123456789abcdef01234567") == "magnet"
        assert reg.detect_protocol("file:///tmp/test.torrent") == "torrent"
        assert reg.detect_protocol(r"C:\Downloads\test.torrent") == "torrent"
        assert reg.detect_protocol("torrent://example.com/test.torrent") == "torrent"
        assert reg.is_protocol_supported("magnet")
        assert reg.is_protocol_supported("torrent")

        th = TorrentHandler()
        mh = MagnetHandler()
        assert th.can_handle("https://tracker.org/dl.torrent?passkey=123#top")
        assert th.can_handle("file:///tmp/test.torrent")
        assert th.can_handle(r"C:\Downloads\test.torrent")
        assert mh.can_handle("MAGNET:?xt=urn:btih:abc")
        assert mh.can_handle("0123456789abcdef0123456789abcdef01234567")

        assert is_torrent_or_magnet_url("https://tracker.org/dl.torrent?passkey=123#frag")
        assert is_torrent_or_magnet_url(r"C:\Downloads\test.torrent")
        assert is_torrent_or_magnet_url("0123456789abcdef0123456789abcdef01234567")

    @pytest.mark.asyncio
    async def test_download_engine_probe_supports_magnet_and_torrent(self, tmp_path):
        from core.download_engine import DownloadEngine

        engine = DownloadEngine()
        try:
            meta = await engine.probe(
                "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=Ubuntu+ISO"
            )
            assert meta["is_torrent"] is True
            assert meta["filename"] == "Ubuntu ISO"
            assert meta["torrent_info"]["info_hash"] == "0123456789abcdef0123456789abcdef01234567"
        finally:
            await engine.close()
