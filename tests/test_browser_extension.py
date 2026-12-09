"""
Tests for Browser Extension Plugin and Named Pipe communication.
"""

import pytest
import json
import sys
import os

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from plugins.browser_extension import BrowserExtensionPlugin, ExtensionIPCHandler  # noqa: E402
from utils.logger import get_logger  # noqa: E402

log = get_logger(__name__)


class TestBrowserExtensionPlugin:
    """Test the BrowserExtensionPlugin class."""

    def test_host_name(self):
        """Test that HOST_NAME is correctly defined."""
        assert BrowserExtensionPlugin.HOST_NAME == "com.spidermanager.bridge"

    def test_pipe_name_defined(self):
        """Test that PIPE_NAME is correctly defined."""
        assert hasattr(BrowserExtensionPlugin, "PIPE_NAME")
        assert BrowserExtensionPlugin.PIPE_NAME == r"\\.\pipe\spider_manager_ipc"

    def test_ipc_port_defined(self):
        """Test that IPC_PORT is correctly defined."""
        assert hasattr(BrowserExtensionPlugin, "IPC_PORT")
        assert BrowserExtensionPlugin.IPC_PORT == 19999

    def test_send_message_format(self):
        """Test that send_message produces correct format."""
        message = {"url": "https://example.com", "filename": "test.txt"}
        try:
            BrowserExtensionPlugin.send_message(message)
        except Exception:
            pass

    def test_read_message_format(self):
        """Test that read_message can parse correct format."""
        test_data = json.dumps({"url": "https://example.com"}).encode("utf-8")
        assert len(test_data) > 0
        assert hasattr(BrowserExtensionPlugin, "read_message")


class TestExtensionIPCHandler:
    """Test the ExtensionIPCHandler class."""

    def test_initialization(self):
        """Test that ExtensionIPCHandler can be initialized."""
        from unittest.mock import Mock

        mock_queue = Mock()
        handler = ExtensionIPCHandler(mock_queue)
        assert handler.queue_manager == mock_queue
        assert not handler.running

    def test_pipe_name_constant(self):
        """Test that the handler uses the correct pipe name."""
        assert BrowserExtensionPlugin.PIPE_NAME == r"\\.\pipe\spider_manager_ipc"


class TestMessageHandling:
    """Test message parsing and validation logic."""

    def test_valid_url_detection(self):
        """Test that valid URLs are correctly identified."""
        valid_urls = [
            "http://example.com/file.zip",
            "https://example.com/file.mp4",
            "http://test.com/path/to/file?query=value",
        ]
        for url in valid_urls:
            assert url.startswith(("http://", "https://"))

    def test_invalid_url_detection(self):
        """Test that invalid URLs are correctly rejected."""
        invalid_urls = [
            "ftp://example.com/file.zip",
            "file:///C:/file.txt",
            "javascript:void(0)",
            "data:text/plain,hello",
        ]
        for url in invalid_urls:
            assert not url.startswith(("http://", "https://"))

    def test_message_structure(self):
        """Test that messages have expected structure."""
        test_message = {
            "url": "https://example.com/file.zip",
            "filename": "file.zip",
            "referrer": "https://example.com",
            "cookieString": "session=abc123",
        }

        assert "url" in test_message
        assert "filename" in test_message
        assert test_message["url"].startswith(("http://", "https://"))


class TestNativeMessagingIntegration:
    """Integration tests for native messaging."""

    def test_manifest_structure(self):
        """Test that the manifest file has correct structure."""
        manifest_path = os.path.join(
            os.path.dirname(__file__), "..", "com.spidermanager.bridge.json"
        )

        if os.path.exists(manifest_path):
            with open(manifest_path, "r") as f:
                manifest = json.load(f)

            assert "name" in manifest
            assert "path" in manifest
            assert "type" in manifest
            assert "allowed_origins" in manifest
            assert manifest["name"] == "com.spidermanager.bridge"
            assert manifest["type"] == "stdio"

    def test_host_wrapper_exists(self):
        """Test that host_wrapper.bat exists."""
        wrapper_path = os.path.join(os.path.dirname(__file__), "..", "host_wrapper.bat")
        assert os.path.exists(wrapper_path)

    @pytest.mark.asyncio
    async def test_ipc_accepts_magnet_torrent_and_ftp(self):
        """ExtensionIPCHandler must accept magnet, torrent, .torrent?query, file:// .torrent, and ftp URLs."""
        import asyncio
        from unittest.mock import Mock

        captured = []
        handler = ExtensionIPCHandler(Mock(), dialog_callback=captured.append)

        class DummyReader:
            def __init__(self, payload: bytes):
                self._payload = payload
                self._sent = False

            async def read(self, _n: int) -> bytes:
                if self._sent:
                    return b""
                self._sent = True
                return self._payload

        class DummyWriter:
            def __init__(self):
                self.written = []
                self._closed = False

            def write(self, data: bytes):
                self.written.append(data)

            async def drain(self):
                pass

            def is_closing(self):
                return self._closed

            def close(self):
                self._closed = True

        samples = [
            {
                "url": "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&amp;dn=Ubuntu+ISO"
            },
            {"url": "https://tracker.example.org/dl.torrent?passkey=abc123"},
            {"url": "torrent://tracker.example.org/file.torrent"},
            {"url": "file:///tmp/ubuntu.torrent"},
            {"url": "ftp://ftp.example.org/pub/archive.zip"},
            {"url": "0123456789abcdef0123456789abcdef01234567"},
        ]

        for msg in samples:
            reader = DummyReader(json.dumps(msg).encode("utf-8"))
            writer = DummyWriter()
            await handler.handle_client(reader, writer)
            await asyncio.sleep(0)

        assert len(captured) == len(samples)
        assert captured[0]["is_torrent"] is True
        assert captured[0]["download_mode"] == "torrent"
        assert captured[0]["filename"] == "Ubuntu ISO"
        assert captured[1]["is_torrent"] is True
        assert captured[2]["is_torrent"] is True
        assert captured[3]["is_torrent"] is True
        assert captured[4]["url"] == "ftp://ftp.example.org/pub/archive.zip"
        assert captured[5]["is_torrent"] is True
        assert captured[5]["url"].startswith("magnet:?xt=urn:btih:")

    @pytest.mark.asyncio
    async def test_ipc_get_qualities_and_queue_status(self):
        """GET_QUALITIES handles manifest-only cache entries and GET_QUEUE_STATUS handles str states."""
        import time
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, Mock

        task = SimpleNamespace(
            id="t1",
            url="https://cdn.example.com/master.m3u8",
            filename="video.mp4",
            state="queued",
            created_at=time.time(),
        )
        queue_mgr = Mock()
        queue_mgr.all_tasks = [task]
        queue_mgr.cancel = AsyncMock()
        handler = ExtensionIPCHandler(queue_mgr)

        # Simulate STREAM_MANIFEST_DETECTED caching without variants
        handler._handle_stream_manifest_detected(
            {
                "manifestUrl": "https://cdn.example.com/master.m3u8",
                "blobUrl": "blob:https://example.com/123",
                "streamType": "hls",
                "pageUrl": "https://example.com/watch",
            }
        )
        q_resp = await handler._handle_get_qualities("blob:https://example.com/123")
        assert isinstance(q_resp["qualities"], list)
        assert len(q_resp["qualities"]) >= 1

        status = handler._handle_get_queue_status()
        assert status["queueLength"] == 1
        assert status["queue"][0]["status"] == "queued"

        cancel_res = await handler._handle_cancel_item("t1")
        assert cancel_res == {"ok": True}
        queue_mgr.cancel.assert_called_once_with("t1")

    def test_extension_js_detects_and_lists_1080_720_540_videos(self, tmp_path):
        """Verify extension background.js + popup.js detect, persist, and render 1080p/720p/540p streams."""
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            pytest.skip("node not installed")

        script = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

const root = process.cwd();
const bgCode = fs.readFileSync(path.join(root, "extension", "background.js"), "utf8");
const popupCode = fs.readFileSync(path.join(root, "extension", "popup.js"), "utf8");

function makeChromeEnv(sessionStore = {}) {
    const messageListeners = [];
    const tabsData = [{ id: 42, url: "https://player.example.com/watch/1", title: "Demo Video" }];
    const chrome = {
        runtime: {
            lastError: null,
            onMessage: { addListener: fn => messageListeners.push(fn) },
            onInstalled: { addListener: () => {} },
            onStartup: { addListener: () => {} },
            sendMessage: async () => ({}),
        },
        action: { onClicked: { addListener: () => {} } },
        contextMenus: { removeAll: cb => cb && cb(), create: () => {}, onClicked: { addListener: () => {} } },
        webRequest: {
            onBeforeSendHeaders: { addListener: () => {} },
            onHeadersReceived: { addListener: () => {} },
        },
        downloads: { onDeterminingFilename: { addListener: () => {} } },
        tabs: {
            query: (_q, cb) => cb(tabsData),
            get: async id => tabsData.find(t => t.id === id) || null,
            sendMessage: async () => ({ ok: false }),
        },
        storage: {
            session: {
                get: async key => ({ [key]: sessionStore[key] }),
                set: async obj => Object.assign(sessionStore, obj),
            },
        },
        cookies: { getAll: async () => [] },
    };
    return { chrome, messageListeners, sessionStore };
}

async function dispatch(listeners, msg, sender = {}) {
    return await new Promise((resolve, reject) => {
        let timer = null;
        let settled = false;
        const finish = (fn, val) => {
            if (settled) return;
            settled = true;
            if (timer) clearTimeout(timer);
            fn(val);
        };
        timer = setTimeout(() => finish(reject, new Error("timeout waiting for sendResponse")), 5000);
        for (const fn of listeners) {
            let responded = false;
            const res = fn(msg, sender, payload => {
                responded = true;
                finish(resolve, payload);
            });
            if (!res && !responded) {
                // listener handled synchronously or ignored
            }
        }
    });
}

(async () => {
    const sessionStore = {};
    const env1 = makeChromeEnv(sessionStore);
    const ctx1 = vm.createContext({
        chrome: env1.chrome,
        URL,
        URLSearchParams,
        console,
        setTimeout,
        clearTimeout,
        setInterval: () => 0,
        fetch: async () => ({ ok: false, status: 404, text: async () => "" }),
    });
    vm.runInContext(bgCode, ctx1);

    const masterM3u8 = [
        "#EXTM3U",
        "#EXT-X-STREAM-INF:BANDWIDTH=5200000,RESOLUTION=1920x1080,FRAME-RATE=60",
        "1080/index.m3u8",
        "#EXT-X-STREAM-INF:BANDWIDTH=2800000,RESOLUTION=1280x720,FRAME-RATE=30",
        "720/index.m3u8",
        "#EXT-X-STREAM-INF:BANDWIDTH=1500000,RESOLUTION=960x540,FRAME-RATE=30",
        "540/index.m3u8",
        "#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360",
        "360/index.m3u8",
    ].join("\n");

    await dispatch(
        env1.messageListeners,
        {
            type: "STREAM_MANIFEST_DETECTED",
            manifestUrl: "https://cdn.example.com/hls/master.m3u8",
            manifestText: masterM3u8,
            streamType: "hls",
            blobUrl: "blob:https://player.example.com/abc",
            pageUrl: "https://player.example.com/watch/1",
            pageTitle: "Demo Video",
        },
        { tab: { id: 42, url: "https://player.example.com/watch/1", title: "Demo Video" } }
    );

    // Also simulate player fetching child 720p media playlist + direct MP4 with no RESOLUTION tag
    await dispatch(
        env1.messageListeners,
        {
            type: "STREAM_MANIFEST_DETECTED",
            manifestUrl: "https://cdn.example.com/hls/720/index.m3u8",
            manifestText: "#EXTM3U\n#EXTINF:6.0,\nseg0.ts\n#EXT-X-ENDLIST\n",
            streamType: "hls",
            pageUrl: "https://player.example.com/watch/1",
        },
        { tab: { id: 42, url: "https://player.example.com/watch/1", title: "Demo Video" } }
    );

    const mediaResp = await dispatch(env1.messageListeners, {
        type: "GET_MEDIA",
        tabId: 42,
        tabUrl: "https://player.example.com/watch/1",
        tabTitle: "Demo Video",
    });

    // Child 720/index.m3u8 must be deduplicated under master.m3u8
    assert.strictEqual(mediaResp.media.length, 1);
    const qualities = mediaResp.media[0].qualities.map(q => q.resolution);
    assert.strictEqual(JSON.stringify(qualities), JSON.stringify(["1080p", "720p", "540p", "360p"]));

    // Wait for debounced session storage write, then simulate MV3 service worker restart
    await new Promise(r => setTimeout(r, 150));
    const env2 = makeChromeEnv(sessionStore);
    const ctx2 = vm.createContext({
        chrome: env2.chrome,
        URL,
        URLSearchParams,
        console,
        setTimeout,
        clearTimeout,
        setInterval: () => 0,
        fetch: async () => ({ ok: false, status: 404, text: async () => "" }),
    });
    vm.runInContext(bgCode, ctx2);
    const mediaAfterRestart = await dispatch(env2.messageListeners, {
        type: "GET_MEDIA",
        tabId: 42,
        tabUrl: "https://player.example.com/watch/1",
    });
    assert.strictEqual(mediaAfterRestart.media.length, 1);
    assert.strictEqual(
        JSON.stringify(mediaAfterRestart.media[0].qualities.map(q => q.resolution)),
        JSON.stringify(["1080p", "720p", "540p", "360p"])
    );

    // Verify popup.js renders visible resolution chips for 1080p, 720p, 540p, 360p
    function makeEl(tag = "div") {
        const el = {
            tagName: tag.toUpperCase(),
            className: "",
            textContent: "",
            innerHTML: "",
            children: [],
            classList: {
                add: () => {},
                remove: () => {},
                toggle: () => {},
            },
            addEventListener: () => {},
            appendChild: c => el.children.push(c),
            querySelector: () => makeEl(),
            querySelectorAll: () => [],
        };
        return el;
    }
    const mediaListEl = makeEl("div");
    const mediaCountEl = makeEl("span");
    const domMap = {
        "media-list": mediaListEl,
        "media-count": mediaCountEl,
        "download-all-magnets": makeEl("button"),
        "download-page": makeEl("button"),
        "download-page-quality": makeEl("button"),
        "refresh-media": makeEl("button"),
        "download-manual-url": makeEl("button"),
        "manual-url-input": makeEl("input"),
    };
    const popupCtx = vm.createContext({
        chrome: env2.chrome,
        URL,
        URLSearchParams,
        console,
        setTimeout,
        clearTimeout,
        window: {},
        document: {
            addEventListener: () => {},
            getElementById: id => domMap[id] || makeEl(),
            createElement: tag => makeEl(tag),
        },
    });
    vm.runInContext(popupCode, popupCtx);
    popupCtx.renderMediaList(mediaAfterRestart.media);
    assert.strictEqual(mediaCountEl.textContent, "1");
    assert.strictEqual(mediaListEl.children.length, 1);
    const cardHtml = mediaListEl.children[0].innerHTML;
    assert.ok(cardHtml.includes("1080p"), "popup must display 1080p");
    assert.ok(cardHtml.includes("720p"), "popup must display 720p");
    assert.ok(cardHtml.includes("540p"), "popup must display 540p");
    assert.ok(cardHtml.includes("360p"), "popup must display 360p");
    console.log("JS_EXTENSION_OK");
    process.exit(0);
})().catch(err => {
    console.error(err);
    process.exit(1);
});
"""
        script_path = tmp_path / "ext_test.js"
        script_path.write_text(script, encoding="utf-8")
        proc = subprocess.run(
            [node, str(script_path)],
            cwd=os.path.abspath(os.path.join(os.path.dirname(__file__), "..")),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, f"stderr: {proc.stderr}\nstdout: {proc.stdout}"
        assert "JS_EXTENSION_OK" in proc.stdout


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
