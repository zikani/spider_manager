"""
Tests for Browser Extension Plugin and Named Pipe communication.
"""

import pytest
import json
import sys
import os
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from plugins.browser_extension import (  # noqa: E402
    BrowserExtensionPlugin,
    DEPLOYED_IPC_PORT,
    DEV_IPC_PORT,
    ExtensionIPCHandler,
)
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
        """Test that IPC_PORT resolves to a valid runtime-specific port."""
        assert hasattr(BrowserExtensionPlugin, "IPC_PORT")
        assert BrowserExtensionPlugin.IPC_PORT in (DEPLOYED_IPC_PORT, DEV_IPC_PORT)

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

    def test_extension_js_detects_subtitles_and_page_hook_stealth(self, tmp_path):
        """page_hook stealth masking + HLS/DASH/JSON subtitles + popup UI rendering."""
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            pytest.skip("node not installed")

        script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const bgCode = fs.readFileSync("extension/background.js", "utf8");
const popupCode = fs.readFileSync("extension/popup.js", "utf8");
const hookCode = fs.readFileSync("extension/page_hook.js", "utf8");

function makeChromeEnv() {
    const messageListeners = [];
    const sessionData = {};
    return {
        messageListeners,
        chrome: {
            runtime: {
                id: "test-ext-id",
                lastError: null,
                onInstalled: { addListener: () => {} },
                onStartup: { addListener: () => {} },
                onMessage: { addListener: fn => messageListeners.push(fn) },
                sendMessage: (msg, cb) => { if (cb) cb({}); return Promise.resolve({}); },
            },
            storage: {
                local: {
                    get: (k, cb) => { if (cb) cb({}); return Promise.resolve({}); },
                    set: (_o, cb) => { if (cb) cb(); return Promise.resolve(); },
                },
                session: {
                    get: (k, cb) => { const r = { ...sessionData }; if (cb) cb(r); return Promise.resolve(r); },
                    set: (o, cb) => { Object.assign(sessionData, o); if (cb) cb(); return Promise.resolve(); },
                },
            },
            alarms: { create: () => {}, onAlarm: { addListener: () => {} } },
            action: { onClicked: { addListener: () => {} }, setBadgeText: () => {}, setBadgeBackgroundColor: () => {} },
            tabs: { onUpdated: { addListener: () => {} }, onRemoved: { addListener: () => {} }, query: (_q, cb) => { if (cb) cb([]); return Promise.resolve([]); }, sendMessage: async () => ({ ok: false }) },
            downloads: { onCreated: { addListener: () => {} }, onDeterminingFilename: { addListener: () => {} } },
            contextMenus: { removeAll: cb => cb && cb(), create: () => {}, onClicked: { addListener: () => {} } },
            cookies: { getAll: (_q, cb) => { if (cb) cb([]); return Promise.resolve([]); } },
            webRequest: { onHeadersReceived: { addListener: () => {} }, onBeforeSendHeaders: { addListener: () => {} } },
            scripting: { executeScript: async () => [] },
        },
    };
}

function dispatch(listeners, msg, sender = {}) {
    return new Promise((resolve, reject) => {
        let settled = false;
        const timer = setTimeout(() => {
            if (!settled) { settled = true; reject(new Error("timeout for " + msg.type)); }
        }, 2000);
        for (const fn of listeners) {
            fn(msg, sender, resp => {
                if (!settled) { settled = true; clearTimeout(timer); resolve(resp); }
            });
        }
    });
}

(async () => {
    // 1. Verify page_hook.js native masking + JSON player config + subtitle sniffing
    const postedMsgs = [];
    function NativeFetch() {
        return Promise.resolve({
            ok: true,
            status: 200,
            headers: { get: (k) => (k.toLowerCase() === "content-type" ? "application/json" : null) },
            clone() { return this; },
            text: async () => JSON.stringify({
                streamingData: {
                    formats: [
                        { itag: 22, url: "https://cdn.example.com/video_720.mp4", height: 720, mimeType: "video/mp4" },
                        { itag: 137, url: "https://cdn.example.com/video_1080.mp4", height: 1080, mimeType: "video/mp4" },
                    ],
                },
                captions: {
                    playerCaptionsTracklistRenderer: {
                        captionTracks: [
                            { baseUrl: "https://cdn.example.com/subs/en.vtt", languageCode: "en", name: { simpleText: "English" } },
                        ],
                    },
                },
            }),
        });
    }
    function NativeXHR() {}
    NativeXHR.prototype.open = function() {};
    NativeXHR.prototype.send = function() {};
    NativeXHR.prototype.addEventListener = function() {};
    function NativeMedia() {}
    Object.defineProperty(NativeMedia.prototype, "src", { get() { return ""; }, set() {}, configurable: true });

    const hookWin = {
        fetch: NativeFetch,
        XMLHttpRequest: NativeXHR,
        URL: { createObjectURL: () => "blob:https://player.example.com/1", revokeObjectURL: () => {} },
        MediaSource: function() {},
        HTMLMediaElement: NativeMedia,
        postMessage: (m) => postedMsgs.push(m),
        location: { href: "https://player.example.com/watch/1" },
    };
    hookWin.window = hookWin;
    hookWin.self = hookWin;
    const hookCtx = vm.createContext({
        ...hookWin,
        document: { title: "Stealth Player" },
        setTimeout,
        clearTimeout,
        URL,
        URLSearchParams,
    });
    vm.runInContext(hookCode, hookCtx);

    const fnStr = vm.runInContext("Function.prototype.toString.call(window.fetch)", hookCtx);
    assert.ok(fnStr.includes("streamingData") && !fnStr.includes("emitToContent"), "hooked fetch must return original function string, not hook wrapper");
    const nativeBoundStr = vm.runInContext("Function.prototype.toString.call(Math.max)", hookCtx);
    assert.ok(nativeBoundStr.includes("[native code]"), "unhooked native functions stay native");
    const toStrSelf = vm.runInContext("Function.prototype.toString.call(Function.prototype.toString)", hookCtx);
    assert.ok(toStrSelf.includes("[native code]"), "toString itself must preserve native representation");

    await vm.runInContext('window.fetch("https://player.example.com/api/player_config.json")', hookCtx);
    await new Promise(r => setTimeout(r, 30));

    const foundMedia = postedMsgs.some(m => m && m.source === "spider-page-hook" && m.type === "MEDIA_URL_DETECTED");
    const foundSub = postedMsgs.some(m => m && m.source === "spider-page-hook" && m.type === "SUBTITLE_DETECTED");
    assert.ok(foundMedia, "page_hook should extract player config video formats");
    assert.ok(foundSub, "page_hook should extract player config subtitle tracks");

    // 2. Verify background.js parses HLS & DASH subtitles and DOM subtitle reports
    const env = makeChromeEnv();
    const bgCtx = vm.createContext({
        chrome: env.chrome,
        URL,
        URLSearchParams,
        console,
        setTimeout,
        clearTimeout,
        setInterval: () => 0,
        fetch: async () => ({ ok: false, status: 404, text: async () => "" }),
    });
    vm.runInContext(bgCode, bgCtx);

    const hlsWithSubs = [
        "#EXTM3U",
        '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="English",LANGUAGE="en",DEFAULT=YES,URI="subs/en.m3u8"',
        '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="Spanish",LANGUAGE="es",URI="subs/es.vtt"',
        '#EXT-X-STREAM-INF:BANDWIDTH=4500000,RESOLUTION=1920x1080,SUBTITLES="subs"',
        "1080/index.m3u8",
    ].join("\n");

    await dispatch(
        env.messageListeners,
        {
            type: "STREAM_MANIFEST_DETECTED",
            manifestUrl: "https://cdn.example.com/hls/master.m3u8",
            manifestText: hlsWithSubs,
            streamType: "hls",
            pageUrl: "https://player.example.com/watch/1",
            pageTitle: "Subtitled Video",
        },
        { tab: { id: 77, url: "https://player.example.com/watch/1", title: "Subtitled Video" } }
    );

    await dispatch(
        env.messageListeners,
        {
            type: "SUBTITLE_DETECTED",
            url: "https://cdn.example.com/tracks/fr.srt",
            lang: "fr",
            label: "French",
            format: "srt",
            pageUrl: "https://player.example.com/watch/1",
        },
        { tab: { id: 77, url: "https://player.example.com/watch/1" } }
    );

    const mediaResp = await dispatch(env.messageListeners, {
        type: "GET_MEDIA",
        tabId: 77,
        tabUrl: "https://player.example.com/watch/1",
    });
    assert.strictEqual(mediaResp.subtitles.length, 3);
    assert.ok(mediaResp.subtitles.some(s => s.lang === "en"));
    assert.ok(mediaResp.subtitles.some(s => s.lang === "es"));
    assert.ok(mediaResp.subtitles.some(s => s.lang === "fr"));

    // Verify DASH <AdaptationSet contentType="text"> parser helper directly
    const dashXml = `<MPD><Period><AdaptationSet contentType="text" lang="de" mimeType="text/vtt"><Representation id="sub_de"><BaseURL>subs/de.vtt</BaseURL></Representation></AdaptationSet></Period></MPD>`;
    const dashParsed = bgCtx.parseDASHManifestText("https://cdn.example.com/dash/manifest.mpd", dashXml);
    assert.strictEqual(dashParsed.subtitles.length, 1);
    assert.strictEqual(dashParsed.subtitles[0].lang, "de");
    assert.strictEqual(dashParsed.subtitles[0].url, "https://cdn.example.com/dash/subs/de.vtt");

    // 3. Verify popup.js renders subtitle rows and populates dynamic quality select
    function makeEl(tag = "div") {
        const el = {
            tagName: tag.toUpperCase(),
            className: "",
            textContent: "",
            innerHTML: "",
            value: "best",
            children: [],
            options: [],
            selectedIndex: 0,
            dataset: {},
            style: {},
            classList: { add: () => {}, remove: () => {}, toggle: () => {} },
            addEventListener: () => {},
            appendChild: c => {
                el.children.push(c);
                if (c.tagName === "OPTION") el.options.push(c);
            },
            querySelector: () => makeEl(),
            querySelectorAll: () => [],
        };
        return el;
    }
    const subListEl = makeEl("div");
    const subSecEl = makeEl("div");
    const subCountEl = makeEl("span");
    const qualSelectEl = makeEl("select");
    const domMap = {
        "media-list": makeEl("div"),
        "media-count": makeEl("span"),
        "subtitles-section": subSecEl,
        "subtitles-list": subListEl,
        "subtitles-count": subCountEl,
        "page-quality-select": qualSelectEl,
        "page-include-subs-row": makeEl("label"),
        "page-include-subs": makeEl("input"),
        "download-all-magnets": makeEl("button"),
        "download-page": makeEl("button"),
        "download-page-quality": makeEl("button"),
        "refresh-media": makeEl("button"),
        "download-manual-url": makeEl("button"),
        "manual-url-input": makeEl("input"),
    };
    const popupCtx = vm.createContext({
        chrome: env.chrome,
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
    popupCtx.renderSubtitlesList(mediaResp.subtitles);
    assert.strictEqual(subCountEl.textContent, "3");
    assert.strictEqual(subListEl.children.length, 3);
    assert.ok(subListEl.children[0].innerHTML.includes("English"));

    popupCtx.renderPageStreamBanner(
        mediaResp.media[0],
        { url: "https://player.example.com/watch/1", title: "Subtitled Video" },
        mediaResp.subtitles
    );
    assert.ok(qualSelectEl.options.some(o => o.value === "1080p"));
    assert.strictEqual(domMap["page-include-subs-row"].style.display, "flex");
    console.log("SUBTITLES_AND_STEALTH_OK");
    process.exit(0);
})().catch(err => {
    console.error(err);
    process.exit(1);
});
"""
        script_path = tmp_path / "ext_sub_stealth_test.js"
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
        assert "SUBTITLES_AND_STEALTH_OK" in proc.stdout

    @pytest.mark.asyncio
    async def test_ipc_get_qualities_formats_subtitles_and_download_forwarding(self):
        """GET_QUALITIES merges HLS/DASH/yt-dlp formats+subtitles and DOWNLOAD forwards subtitles."""
        forwarded = []
        handler = ExtensionIPCHandler(
            queue_manager=MagicMock(),
            dialog_callback=lambda info: forwarded.append(info),
        )

        hls_master = "\n".join(
            [
                "#EXTM3U",
                '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="English",LANGUAGE="en",URI="subs/en.vtt"',
                "#EXT-X-STREAM-INF:BANDWIDTH=3500000,RESOLUTION=1920x1080",
                "1080p.m3u8",
                "#EXT-X-STREAM-INF:BANDWIDTH=1500000,RESOLUTION=1280x720",
                "720p.m3u8",
            ]
        )

        with patch.object(handler, "_fetch_text_for_probe", AsyncMock(return_value=hls_master)):
            hls_res = await handler._handle_get_qualities(
                {
                    "url": "https://cdn.example.com/master.m3u8",
                    "headers": {"Referer": "https://player.example.com/"},
                }
            )

        assert len(hls_res["qualities"]) >= 2
        assert any(s.get("lang") == "en" for s in hls_res["subtitles"])

        with patch.object(
            handler,
            "_probe_ytdlp_qualities",
            AsyncMock(
                return_value={
                    "title": "Demo Stream",
                    "qualities": [
                        {
                            "resolution": "1080p",
                            "label": "1080p (vp9)",
                            "formatId": "248",
                            "ext": "webm",
                            "codec": "vp9",
                        }
                    ],
                    "subtitles": [
                        {
                            "lang": "es",
                            "label": "Spanish",
                            "url": "https://cdn.example/es.vtt",
                            "format": "vtt",
                        }
                    ],
                }
            ),
        ):
            page_res = await handler._handle_get_qualities(
                {
                    "url": "https://player.example.com/watch/demo",
                    "headers": {"Referer": "https://player.example.com/"},
                }
            )

        assert page_res["title"] == "Demo Stream"
        assert page_res["qualities"][0]["formatId"] == "248"
        assert any(s.get("lang") == "es" for s in page_res["subtitles"])

        combined_subs = list(hls_res["subtitles"]) + list(page_res["subtitles"])
        msg = json.dumps(
            {
                "type": "DOWNLOAD_HIGH",
                "url": "https://cdn.example.com/master.m3u8",
                "filename": "movie.mp4",
                "selected_format_id": "248",
                "embed_subtitles": True,
                "subtitle_langs": ["en", "es"],
                "subtitles": combined_subs,
            }
        )
        import asyncio

        writer = AsyncMock()
        writer.write = MagicMock()
        writer.drain = AsyncMock()
        writer.close = MagicMock()
        writer.wait_closed = AsyncMock()
        writer.is_closing = MagicMock(return_value=False)

        reader = AsyncMock()
        reader.read = AsyncMock(side_effect=[msg.encode("utf-8"), b""])
        await handler.handle_client(reader, writer)
        await asyncio.sleep(0)

        assert len(forwarded) == 1
        assert forwarded[0]["selected_format_id"] == "248"
        assert forwarded[0]["embed_subtitles"] is True
        assert forwarded[0]["subtitle_langs"] == ["en", "es"]
        assert len(forwarded[0]["subtitles"]) == 2


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
