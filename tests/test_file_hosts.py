"""Tests for core.file_hosts resolvers (mocked HTTP, no network)."""

import pytest

from core.file_hosts import (
    FileHostError,
    ResolvedFileLink,
    _looks_like_html,
    resolve_file_host_link,
    supported_file_host,
)


class _FakeSession:
    pass


@pytest.fixture
def session():
    return _FakeSession()


class TestHostMatching:
    def test_supported_hosts(self):
        for url in (
            "https://mediafire.com/file/abc123/file.zip",
            "https://www.mediafire.com/file/abc123/file.zip",
            "https://pixeldrain.com/u/AbCdEf",
            "https://gofile.io/d/XyZ123",
            "https://mega.nz/file/abc#key",
            "https://krakenfiles.com/abc123/file.bin",
            "https://1fichier.com/?abc123#pass",
            "https://bayfiles.com/abc123",
            "https://wetransfer.com/downloads/12345678-1234-1234-1234-123456789012#key",
            "https://terasharelink.com/abc/file.bin",
            "https://filemail.com/d/abc",
            "https://www.sendspace.com/file/abc/file.bin",
            "https://rapidgator.net/file/abc/file.bin",
            "https://nitroflare.com/view/abc/file.bin",
            "https://uploadgig.com/file/abc",
            "https://filefactory.com/file/abc/file.bin",
        ):
            assert supported_file_host(url), url

    def test_unsupported_and_cdn_hosts(self):
        for url in (
            "https://example.com/file.zip",
            "https://drive.google.com/file/d/abc/view",
            "https://dl.dropboxusercontent.com/s/abc/f.zip",
            "https://store1.gofile.io/download/web/abc/f.zip",
            "https://download123.mediafire.com/f.bin/xyz",
            "https://pixeldrain.com.evil.com/u/abc",
            "",
            "not a url",
        ):
            assert not supported_file_host(url), url

    @pytest.mark.asyncio
    async def test_resolve_unknown_host_returns_none(self, session):
        result = await resolve_file_host_link("https://example.com/file.zip", session)
        assert result is None


class TestLooksLikeHtml:
    def test_html_content_type(self):
        assert _looks_like_html({"Content-Type": "text/html"}, b"")

    def test_html_body(self):
        assert _looks_like_html({}, b"<!DOCTYPE html><html>")
        assert _looks_like_html({"Content-Type": "application/octet-stream"}, b"<html>x")

    def test_binary(self):
        assert not _looks_like_html(
            {"Content-Type": "application/zip"}, b"PK\x03\x04" + b"\x00" * 100
        )
        assert not _looks_like_html(
            {"Content-Type": "application/octet-stream"}, b"\x89PNG" + b"\x00" * 100
        )


class TestMediaFireResolver:
    @pytest.mark.asyncio
    async def test_resolves_download_button_link(self, session, monkeypatch):
        page = (
            '<html><script>var page_data = {"downloadButton":{'
            '"name":"f.bin","size":"1024","link":"https:\\/\\/download123'
            '.mediafire.com\\/f.bin\\/abcdef"},"filename":"f.bin"};'
            "</script></html>"
        )
        monkeypatch.setattr("core.file_hosts.fetch_text", lambda s, u, h=None: _coro(page))

        async def fake_probe(s, url, referer="", extra_headers=None):
            return 200, {"Content-Type": "application/octet-stream"}, b"data"

        monkeypatch.setattr("core.file_hosts.probe_url", fake_probe)

        result = await resolve_file_host_link(
            "https://www.mediafire.com/file/abc123/f.bin", session
        )
        assert isinstance(result, ResolvedFileLink)
        assert result.url == "https://download123.mediafire.com/f.bin/abcdef"
        assert result.referer == "https://www.mediafire.com/file/abc123/f.bin"

    @pytest.mark.asyncio
    async def test_missing_link_raises(self, session, monkeypatch):
        monkeypatch.setattr(
            "core.file_hosts.fetch_text",
            lambda s, u, h=None: _coro("<html>no links here</html>"),
        )
        with pytest.raises(FileHostError):
            await resolve_file_host_link("https://www.mediafire.com/file/abc123/f.bin", session)


class TestPixeldrainResolver:
    @pytest.mark.asyncio
    async def test_api_file_resolution(self, session, monkeypatch):
        async def fake_json(s, url, headers=None, payload=None, method="GET"):
            assert "api/file/AbCdEf/info" in url
            return {"name": "movie.mkv", "size": 12345, "mimetype": "video/x-matroska"}

        monkeypatch.setattr("core.file_hosts.fetch_json", fake_json)
        result = await resolve_file_host_link("https://pixeldrain.com/u/AbCdEf", session)
        assert result.url == "https://pixeldrain.com/api/file/AbCdEf?download"
        assert result.filename == "movie.mkv"
        assert result.size == 12345


class TestMegaResolver:
    @pytest.mark.asyncio
    async def test_mega_raises_clear_error(self, session):
        with pytest.raises(FileHostError, match="Mega"):
            await resolve_file_host_link("https://mega.nz/file/abc#key", session)


class TestGenericScrapeResolver:
    @pytest.mark.asyncio
    async def test_scraped_link_verified(self, session, monkeypatch):
        page = (
            '<html><a id="download" href="https://krakenfiles.com/dl/abc/f.bin">'
            "Download</a></html>"
        )
        monkeypatch.setattr("core.file_hosts.fetch_text", lambda s, u, h=None: _coro(page))

        async def fake_probe(s, url, referer="", extra_headers=None):
            return 200, {"Content-Type": "application/octet-stream"}, b"data"

        monkeypatch.setattr("core.file_hosts.probe_url", fake_probe)

        result = await resolve_file_host_link("https://krakenfiles.com/abc123/f.bin", session)
        assert result.url == "https://krakenfiles.com/dl/abc/f.bin"

    @pytest.mark.asyncio
    async def test_html_candidates_rejected(self, session, monkeypatch):
        page = '<html><a href="https://krakenfiles.com/dl/page2">next</a></html>'
        monkeypatch.setattr("core.file_hosts.fetch_text", lambda s, u, h=None: _coro(page))

        async def fake_probe(s, url, referer="", extra_headers=None):
            return 200, {"Content-Type": "text/html"}, b"<html>still html</html>"

        monkeypatch.setattr("core.file_hosts.probe_url", fake_probe)
        with pytest.raises(FileHostError):
            await resolve_file_host_link("https://krakenfiles.com/abc123/f.bin", session)


def _coro(value):
    async def _inner(*args, **kwargs):
        return value

    return _inner()
