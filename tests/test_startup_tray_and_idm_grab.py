"""Tests for OS startup registration fixes, start-minimized-to-tray, and IDM-style browser grabbing."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shutil
import subprocess
from unittest.mock import Mock

import pytest
from PyQt6.QtCore import QEvent, QSettings
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import QApplication, QSystemTrayIcon

from config import settings as app_settings
from core.download_engine import DownloadEngine
from core.queue_manager import QueueManager
from core.system_installer import InstallOptions, SystemInstaller, sync_startup_registration
from plugins.browser_extension import ExtensionIPCHandler
from ui.dialogs.batch_download import BatchDownloadDialog
from ui.dialogs.preferences import PreferencesDialog
from ui.download_bridge import DownloadBridge
from ui.main_window import SpiderMainWindow


@pytest.fixture
def isolated_qsettings(tmp_path, monkeypatch):
    ini_path = tmp_path / "settings.ini"
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    def _test_settings():
        return QSettings(str(ini_path), QSettings.Format.IniFormat)

    monkeypatch.setattr(app_settings, "_settings", _test_settings)
    return ini_path, fake_home


@pytest.fixture
def qt_app():
    return QApplication.instance() or QApplication([])


def test_qsettings_ini_string_bool_parsing(isolated_qsettings):
    """QSettings IniFormat stores 'false' as a string; getters must parse it as False."""
    ini_path, _ = isolated_qsettings
    qs = QSettings(str(ini_path), QSettings.Format.IniFormat)
    qs.setValue("launch_on_startup", "false")
    qs.setValue("start_minimized_to_tray", "false")
    qs.setValue("minimize_to_tray", "false")
    qs.setValue("close_to_tray", "false")
    qs.setValue("show_start_dialog", "false")
    qs.setValue("clipboard_monitor", "false")
    qs.sync()

    assert app_settings.get_launch_on_startup() is False
    assert app_settings.get_start_minimized_to_tray() is False
    assert app_settings.get_minimize_to_tray() is False
    assert app_settings.get_close_to_tray() is False
    assert app_settings.get_show_start_dialog() is False
    assert app_settings.get_clipboard_monitor() is False

    app_settings.set_launch_on_startup(True)
    app_settings.set_start_minimized_to_tray(True)
    assert app_settings.get_launch_on_startup() is True
    assert app_settings.get_start_minimized_to_tray() is True


def test_sync_startup_entry_linux_and_macos(tmp_path):
    """Enabling startup creates autostart with --minimized when requested; disabling removes it."""
    linux_home = tmp_path / "linux_home"
    linux_home.mkdir()
    li = SystemInstaller(platform_name="linux", home_dir=linux_home)

    li.sync_startup_entry(True, start_minimized=True)
    desktop_file = linux_home / ".config" / "autostart" / "spider-manager.desktop"
    assert desktop_file.is_file()
    content = desktop_file.read_text(encoding="utf-8")
    assert "--minimized" in content
    assert li.detect_status().autostart is True
    assert li.detect_status().start_minimized is True

    li.sync_startup_entry(True, start_minimized=False)
    assert "--minimized" not in desktop_file.read_text(encoding="utf-8")
    assert li.detect_status().start_minimized is False

    li.sync_startup_entry(False, start_minimized=False)
    assert not desktop_file.exists()
    assert li.detect_status().autostart is False

    mac_home = tmp_path / "mac_home"
    mac_home.mkdir()
    mi = SystemInstaller(platform_name="darwin", home_dir=mac_home)
    mi.sync_startup_entry(True, start_minimized=True)
    plist_file = mac_home / "Library" / "LaunchAgents" / "com.spidermanager.app.plist"
    assert plist_file.is_file()
    assert "<string>--minimized</string>" in plist_file.read_text(encoding="utf-8")
    assert mi.detect_status().autostart is True
    assert mi.detect_status().start_minimized is True

    mi.sync_startup_entry(False)
    assert not plist_file.exists()


def test_preferences_dialog_persists_startup_and_tray_options(
    qt_app, isolated_qsettings, monkeypatch
):
    synced_calls: list[tuple[bool, bool]] = []

    def _fake_sync(enabled: bool, *, start_minimized: bool = False):
        synced_calls.append((enabled, start_minimized))
        return True

    monkeypatch.setattr("core.system_installer.sync_startup_registration", _fake_sync)

    engine = DownloadEngine(segments=1)
    queue = QueueManager(engine, scheduler_allows_dispatch=lambda: False)
    dlg = PreferencesDialog(None, engine, queue)
    dlg.launch_startup.setChecked(True)
    assert dlg.start_minimized_tray.isEnabled() is True
    dlg.start_minimized_tray.setChecked(True)
    dlg.tray_min.setChecked(False)
    dlg.close_min.setChecked(True)
    dlg._save()

    assert app_settings.get_launch_on_startup() is True
    assert app_settings.get_start_minimized_to_tray() is True
    assert app_settings.get_minimize_to_tray() is False
    assert app_settings.get_close_to_tray() is True
    assert synced_calls == [(True, True)]

    dlg2 = PreferencesDialog(None, engine, queue)
    assert dlg2.launch_startup.isChecked() is True
    assert dlg2.start_minimized_tray.isChecked() is True
    assert dlg2.tray_min.isChecked() is False
    assert dlg2.close_min.isChecked() is True


def test_sync_startup_registration_wrapper(tmp_path, monkeypatch):
    home = tmp_path / "wrap_home"
    home.mkdir()
    ok = sync_startup_registration(
        True,
        start_minimized=True,
        platform_name="linux",
        home_dir=home,
    )
    assert ok is True
    assert (home / ".config" / "autostart" / "spider-manager.desktop").is_file()
    InstallOptions(install_dir=home, start_minimized=True)


def test_main_window_tray_minimize_and_close_behavior(qt_app, isolated_qsettings, monkeypatch):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest

    engine = DownloadEngine(segments=1)
    queue = QueueManager(engine, scheduler_allows_dispatch=lambda: False)
    bridge = DownloadBridge(queue)
    win = SpiderMainWindow(engine=engine, queue=queue, bridge=bridge)

    # Even when OS reports isSystemTrayAvailable() == False (e.g. Openbox/Xvfb/Wayland),
    # close_btn and minimize_btn should still hide to tray when enabled.
    monkeypatch.setattr(QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: False))
    monkeypatch.setattr(win.tray_manager.tray_icon, "isVisible", lambda: True)

    app_settings.set_close_to_tray(True)
    app_settings.set_minimize_to_tray(True)
    win.apply_saved_preferences()

    assert win.close_btn.toolTip() == "Close to Tray"
    assert win.minimize_btn.toolTip() == "Minimize to Tray"

    win.show()
    qt_app.processEvents()
    assert win.isVisible() is True

    # Clicking main window close_btn closes to tray without quitting
    QTest.mouseClick(win.close_btn, Qt.MouseButton.LeftButton)
    qt_app.processEvents()
    assert win.isVisible() is False
    assert win._force_quit is False

    # Restore brings window back
    win._restore_from_tray()
    assert win.isVisible() is True

    # Start minimized hides window into tray cleanly
    win.start_minimized_to_tray()
    assert win.isVisible() is False

    # Restore brings window back
    win._restore_from_tray()
    assert win.isVisible() is True

    # Close event with close_to_tray=True hides instead of accepting quit
    close_evt = QCloseEvent()
    win.closeEvent(close_evt)
    assert close_evt.isAccepted() is False
    assert win.isVisible() is False

    # WindowStateChange -> WindowMinimized with minimize_to_tray=True hides to tray
    win._restore_from_tray()
    win.showMinimized()
    win.changeEvent(QEvent(QEvent.Type.WindowStateChange))
    qt_app.processEvents()
    assert win.isVisible() is False

    # close_to_tray=False accepts closeEvent when idle
    win._restore_from_tray()
    app_settings.set_close_to_tray(False)
    win.apply_saved_preferences()
    assert win.close_btn.toolTip() == "Close"
    close_evt_exit = QCloseEvent()
    win.closeEvent(close_evt_exit)
    assert close_evt_exit.isAccepted() is True

    # File -> Quit forces quit even when close_to_tray=True
    app_settings.set_close_to_tray(True)
    win._force_quit = False
    quit_actions = [a for a in win._menu_bar.actions()[0].menu().actions() if a.text() == "Quit"]
    assert len(quit_actions) == 1
    quit_actions[0].trigger()
    assert win._force_quit is True


def test_main_window_ignore_sites_and_batch_dialog(qt_app, isolated_qsettings):
    app_settings.set_ignore_sites("docs.ignored.test, *.blocked.local")
    assert SpiderMainWindow._is_site_ignored("https://docs.ignored.test/file.zip") is True
    assert SpiderMainWindow._is_site_ignored("https://cdn.blocked.local/a.pdf") is True
    assert SpiderMainWindow._is_site_ignored("https://drive.usercontent.google.com/u/0/uc") is False

    engine = DownloadEngine(segments=1)
    queue = QueueManager(engine, scheduler_allows_dispatch=lambda: False)
    bridge = DownloadBridge(queue)
    dlg = BatchDownloadDialog(None, engine, queue, bridge)
    dlg.set_urls(["https://example.com/a.zip", "https://example.com/b.pdf"])
    assert dlg.urls_edit.toPlainText().splitlines() == [
        "https://example.com/a.zip",
        "https://example.com/b.pdf",
    ]


def test_ipc_handler_download_batch_and_filesize_forwarding(tmp_path):
    received_batches: list[dict] = []
    received_single: list[dict] = []
    handler = ExtensionIPCHandler(
        Mock(),
        dialog_callback=received_single.append,
        staging_dir=str(tmp_path / "blobs"),
        batch_callback=received_batches.append,
    )

    async def _run():
        class FakeWriter:
            def __init__(self):
                self.chunks: list[bytes] = []

            def write(self, data: bytes):
                self.chunks.append(data)

            async def drain(self):
                return None

            def close(self):
                return None

        class FakeReader:
            def __init__(self, payload: bytes):
                self._buf = payload
                self._read = False

            async def read(self, _n: int) -> bytes:
                if self._read:
                    return b""
                self._read = True
                return self._buf

        batch_msg = {
            "type": "DOWNLOAD_BATCH",
            "urls": [
                "https://example.com/archive.zip",
                "sandbox:/mnt/data/secret.pdf",
                "javascript:alert(1)",
                "https://example.com/manual.pdf",
                "https://example.com/archive.zip",
            ],
            "pageUrl": "https://example.com/downloads",
            "pageTitle": "Downloads",
        }
        w1 = FakeWriter()
        await handler.handle_client(FakeReader(json.dumps(batch_msg).encode()), w1)
        await asyncio.sleep(0.01)
        resp1 = json.loads(b"".join(w1.chunks).decode())
        assert resp1["status"] == "received"
        assert resp1["count"] == 2
        assert len(received_batches) == 1
        assert received_batches[0]["urls"] == [
            "https://example.com/archive.zip",
            "https://example.com/manual.pdf",
        ]

        single_msg = {
            "type": "DOWNLOAD_HIGH",
            "url": "https://dl.boxcloud.com/d/1/data.bin",
            "filename": "report.pdf",
            "fileSize": 10485760,
        }
        w2 = FakeWriter()
        await handler.handle_client(FakeReader(json.dumps(single_msg).encode()), w2)
        await asyncio.sleep(0.01)
        resp2 = json.loads(b"".join(w2.chunks).decode())
        assert resp2["status"] == "received"
        assert len(received_single) == 1
        assert received_single[0]["total_size"] == 10485760

    asyncio.run(_run())


def test_extension_idm_header_sniffing_final_url_and_batch_grab():
    if shutil.which("node") is None:
        pytest.skip("Node.js not installed")

    repo_root = Path(__file__).resolve().parent.parent
    script = rf"""
const assert = require("assert");
const fs = require("fs");
const vm = require("vm");
const path = require("path");

const root = {json.dumps(str(repo_root))};
const bgCode = fs.readFileSync(path.join(root, "extension/background.js"), "utf8");
const contentCode = fs.readFileSync(path.join(root, "extension/content.js"), "utf8");

const nativeSent = [];
const cancelledIds = [];
const determineListeners = [];
const headerReceivedListeners = [];
const sendHeaderListeners = [];
const msgListeners = [];
const localStore = {{
    spider_intercept_policy_v1: {{ interceptGenericDownloads: true, excludedDomains: [], excludedExtensions: [] }}
}};
const sessionStore = {{}};

const chrome = {{
    runtime: {{
        lastError: null,
        onInstalled: {{ addListener: () => {{}} }},
        onStartup: {{ addListener: () => {{}} }},
        onMessage: {{ addListener: fn => msgListeners.push(fn) }},
        sendMessage: () => Promise.resolve({{ ok: true }}),
        connectNative: () => ({{
            onMessage: {{ addListener: fn => setTimeout(() => fn({{ status: "received", ok: true }}), 2) }},
            onDisconnect: {{ addListener: () => {{}} }},
            postMessage: msg => nativeSent.push(msg),
            disconnect: () => {{}},
        }}),
    }},
    action: {{ onClicked: {{ addListener: () => {{}} }} }},
    contextMenus: {{ removeAll: cb => cb && cb(), create: () => {{}}, onClicked: {{ addListener: () => {{}} }} }},
    webRequest: {{
        onBeforeSendHeaders: {{ addListener: fn => sendHeaderListeners.push(fn) }},
        onBeforeRedirect: {{ addListener: () => {{}} }},
        onHeadersReceived: {{ addListener: fn => headerReceivedListeners.push(fn) }},
    }},
    downloads: {{
        onDeterminingFilename: {{ addListener: fn => determineListeners.push(fn) }},
        cancel: async id => cancelledIds.push(id),
    }},
    tabs: {{
        query: (_q, cb) => cb([{{ id: 12, url: "https://drive.google.com/file/d/123", title: "Drive File" }}]),
        get: async id => ({{ id, url: "https://drive.google.com/file/d/123", title: "Drive File" }}),
        onRemoved: {{ addListener: () => {{}} }},
        sendMessage: (_tabId, msg, cb) => {{
            if (msg.type === "SCAN_PAGE_LINKS") {{
                const payload = {{
                    ok: true,
                    links: [
                        {{ url: "https://example.com/archive.zip" }},
                        {{ url: "sandbox:/mnt/data/skip.pdf" }},
                        {{ url: "https://example.com/report.pdf" }},
                    ],
                }};
                if (cb) cb(payload);
                return Promise.resolve(payload);
            }}
            if (cb) cb({{ ok: true }});
            return Promise.resolve({{ ok: true }});
        }},
    }},
    storage: {{
        local: {{ get: async k => ({{ [k]: localStore[k] }}), set: async o => Object.assign(localStore, o) }},
        session: {{ get: async k => ({{ [k]: sessionStore[k] }}), set: async o => Object.assign(sessionStore, o) }},
    }},
    cookies: {{
        getAll: async ({{ url }}) => {{
            if (new URL(url).hostname === "drive.usercontent.google.com") {{
                return [{{ name: "AUTH_DL", value: "tok123", domain: "drive.usercontent.google.com", path: "/", secure: true }}];
            }}
            return [];
        }},
    }},
}};

const bgCtx = vm.createContext({{ chrome, URL, URLSearchParams, console, setTimeout, clearTimeout, setInterval: () => 0, fetch: async () => ({{ ok: false }}) }});
vm.runInContext(bgCode, bgCtx);

const dispatchBg = (msg, sender = {{}}) => new Promise(resolve => {{
    for (const fn of msgListeners) {{
        let done = false;
        const r = fn(msg, sender, resp => {{ if (!done) {{ done = true; resolve(resp); }} }});
        if (r) break;
    }}
}});

(async () => {{
    // 1. Response sniffing captures Content-Disposition attachment filename & size for extensionless download URL
    await headerReceivedListeners[0]({{
        url: "https://drive.usercontent.google.com/download?id=abc",
        method: "GET",
        statusCode: 200,
        tabId: 12,
        responseHeaders: [
            {{ name: "Content-Type", value: "application/octet-stream" }},
            {{ name: "Content-Disposition", value: "attachment; filename*=UTF-8''Project%20Bundle.zip" }},
            {{ name: "Content-Length", value: "52428800" }},
        ],
    }});
    const mediaResp = await dispatchBg({{ type: "GET_MEDIA", tabId: 12, tabUrl: "https://drive.google.com/file/d/123" }});
    assert.strictEqual(mediaResp.media.length, 1);
    assert.strictEqual(mediaResp.media[0].type, "file");
    assert.strictEqual(mediaResp.media[0].title, "Project Bundle.zip");
    assert.strictEqual(mediaResp.media[0].contentLength, 52428800);

    // 2. onDeterminingFilename prefers item.finalUrl and forwards resolved URL, filename & fileSize
    await new Promise(resolve => {{
        determineListeners[0]({{
            id: 501,
            url: "https://drive.google.com/uc?id=abc",
            finalUrl: "https://drive.usercontent.google.com/download?id=abc",
            filename: "",
            mime: "application/octet-stream",
            fileSize: 52428800,
            referrer: "https://drive.google.com/file/d/123",
        }}, () => {{}});
        setTimeout(resolve, 60);
    }});
    assert.deepStrictEqual(cancelledIds, [501]);
    const intercepted = nativeSent.find(m => m.url && m.url.includes("drive.usercontent.google.com"));
    assert.ok(intercepted, "Must send resolved finalUrl");
    assert.strictEqual(intercepted.filename, "Project Bundle.zip");
    assert.strictEqual(intercepted.fileSize, 52428800);
    assert.strictEqual(intercepted.cookieString, "AUTH_DL=tok123");

    // 3. Batch link grabbing sends DOWNLOAD_BATCH filtering sandbox: URLs
    const batchResp = await dispatchBg({{ type: "GRAB_PAGE_LINKS", tabId: 12, pageUrl: "https://example.com/files", pageTitle: "Files" }});
    assert.strictEqual(batchResp.ok, true);
    const batchSent = nativeSent.find(m => m.type === "DOWNLOAD_BATCH");
    assert.ok(batchSent);
    assert.ok(batchSent.urls.includes("https://example.com/archive.zip"));
    assert.ok(batchSent.urls.includes("https://example.com/report.pdf"));
    assert.ok(!batchSent.urls.some(u => u.startsWith("sandbox:")));

    // 4. content.js SCAN_PAGE_LINKS finds anchors with file extensions & rejects sandbox:
    const fakeLinks = [
        {{ href: "https://files.example.com/setup.exe", getAttribute: () => "", hasAttribute: () => false, textContent: "Setup" }},
        {{ href: "sandbox:/mnt/data/out.csv", getAttribute: () => "", hasAttribute: () => false, textContent: "Sandbox" }},
        {{ href: "javascript:void(0)", getAttribute: () => "", hasAttribute: () => false, textContent: "JS" }},
    ];
    const cListeners = [];
    const cCtx = vm.createContext({{
        window: {{ location: {{ href: "https://files.example.com/", hostname: "files.example.com" }}, addEventListener: () => {{}} }},
        document: {{
            title: "Downloads",
            body: {{}},
            documentElement: {{}},
            querySelector: () => null,
            querySelectorAll: sel => (sel === "a[href]" ? fakeLinks : []),
            getElementById: () => ({{}}),
            addEventListener: () => {{}},
        }},
        MutationObserver: function() {{ return {{ observe: () => {{}} }}; }},
        URL, URLSearchParams, console, setTimeout, clearTimeout, setInterval: () => 0,
        chrome: {{ runtime: {{ onMessage: {{ addListener: fn => cListeners.push(fn) }}, sendMessage: async () => ({{}}) }} }},
    }});
    vm.runInContext(contentCode, cCtx);
    let scanResult = null;
    cListeners[0]({{ type: "SCAN_PAGE_LINKS" }}, {{}}, r => {{ scanResult = r; }});
    assert.strictEqual(scanResult.ok, true);
    assert.strictEqual(JSON.stringify(scanResult.links.map(l => l.url)), JSON.stringify(["https://files.example.com/setup.exe"]));

    console.log("IDM_JS_TESTS_OK");
    process.exit(0);
}})().catch(e => {{ console.error(e); process.exit(1); }});
"""
    res = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
    assert res.returncode == 0, f"stderr:\n{res.stderr}\nstdout:\n{res.stdout}"
    assert "IDM_JS_TESTS_OK" in res.stdout
