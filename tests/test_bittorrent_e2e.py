"""
End-to-end and real libtorrent integration tests for BitTorrent & magnet support.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import MagicMock

import libtorrent as lt
import pytest
from aiohttp import web
from PyQt6.QtCore import Qt

from config.constants import DownloadState
from core.download_engine import DownloadEngine, DownloadTask
from core.protocol_handler import is_torrent_or_magnet_url, normalize_url
from core.queue_manager import QueueManager
from plugins.plugin_base import PluginContext
from plugins.torrent_plugin import TorrentPlugin, _lt_state_info


def _build_real_torrent(
    root: Path, pkg_name: str = "pkg", files_data: dict[str, bytes] | None = None
):
    """Create real payload files and a matching .torrent file using libtorrent."""
    pkg_dir = root / pkg_name
    pkg_dir.mkdir(parents=True, exist_ok=True)
    files_data = files_data or {
        "alpha.bin": b"SpiderManager-Alpha-" * 2048,
        "beta.bin": b"SpiderManager-Beta--" * 1024,
    }
    for rel, content in files_data.items():
        target = pkg_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    file_entries = lt.list_files(str(pkg_dir))
    ct = lt.create_torrent(file_entries)
    ct.add_tracker("udp://tracker.opentrackr.org:1337/announce", 0)
    lt.set_piece_hashes(ct, str(root))
    torrent_bytes = lt.bencode(ct.generate())
    torrent_path = root / f"{pkg_name}.torrent"
    torrent_path.write_bytes(torrent_bytes)
    ti = lt.torrent_info(torrent_bytes)
    return torrent_path, torrent_bytes, ti, sum(len(v) for v in files_data.values())


@pytest.fixture(autouse=True)
def _clean_torrent_session():
    TorrentPlugin.shutdown_session()
    yield
    TorrentPlugin.shutdown_session()


class TestProtocolAndStateMapping:
    """Verify extended BitTorrent path/hash handling and libtorrent 2.x state codes."""

    def test_relative_subdir_and_lowercase_b32_supported(self):
        assert is_torrent_or_magnet_url("downloads/ubuntu.torrent") is True
        assert is_torrent_or_magnet_url(r"sub\ubuntu.torrent") is True
        assert normalize_url("downloads/ubuntu.torrent") == "downloads/ubuntu.torrent"
        assert normalize_url("abcdefghijklmnopqrstuvwxyz234567") == (
            "magnet:?xt=urn:btih:ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
        )
        assert normalize_url("urn:btmh:1220" + "a" * 60) == f"magnet:?xt=urn:btmh:1220{'a' * 60}"

    def test_lt_state_info_does_not_mark_downloading_as_finished(self):
        labels, finished_codes = _lt_state_info(lt)
        dl_code = int(lt.torrent_status.states.downloading)
        fin_code = int(lt.torrent_status.states.finished)
        seed_code = int(lt.torrent_status.states.seeding)

        assert labels[dl_code] == "Downloading"
        assert dl_code not in finished_codes
        assert fin_code in finished_codes
        assert seed_code in finished_codes


class TestRealTorrentMetadataAndProbe:
    """Verify real .torrent parsing across local paths, file:// URIs, relative paths, and HTTP."""

    @pytest.mark.asyncio
    async def test_metadata_from_local_file_uri_and_relative_path(self, tmp_path, monkeypatch):
        torrent_path, _tbytes, ti, expected_size = _build_real_torrent(tmp_path, "bundle")
        plugin = TorrentPlugin()
        ctx = PluginContext(output_dir=str(tmp_path))

        # 1. Absolute path
        meta_abs = await plugin.get_metadata(str(torrent_path), ctx)
        assert meta_abs["name"] == "bundle"
        assert meta_abs["size"] == expected_size
        assert len(meta_abs["files"]) == 2
        assert meta_abs["info_hash"] == str(ti.info_hashes().get_best())
        assert "udp://tracker.opentrackr.org:1337/announce" in meta_abs["trackers"]

        # 2. file:// URI
        meta_uri = await plugin.get_metadata(torrent_path.as_uri(), ctx)
        assert meta_uri["info_hash"] == meta_abs["info_hash"]
        assert meta_uri["size"] == expected_size

        # 3. Relative path in subdirectory
        sub = tmp_path / "torrents"
        sub.mkdir()
        rel_torrent = sub / "rel.torrent"
        rel_torrent.write_bytes(torrent_path.read_bytes())
        monkeypatch.chdir(tmp_path)
        norm_rel = normalize_url("torrents/rel.torrent")
        assert norm_rel == "torrents/rel.torrent"
        meta_rel = await plugin.get_metadata(norm_rel, ctx)
        assert meta_rel["name"] == "bundle"
        assert meta_rel["size"] == expected_size

    @pytest.mark.asyncio
    async def test_engine_probe_http_torrent_url_returns_torrent_metadata(self, tmp_path):
        _tpath, tbytes, ti, expected_size = _build_real_torrent(tmp_path, "http_pkg")

        async def handle_torrent(_request):
            return web.Response(
                body=tbytes,
                content_type="application/x-bittorrent",
            )

        app = web.Application()
        app.router.add_get("/distro.torrent", handle_torrent)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        engine = DownloadEngine()
        try:
            url = f"http://127.0.0.1:{port}/distro.torrent?passkey=xyz"
            meta = await engine.probe(url)
            assert meta["is_torrent"] is True
            assert meta["filename"] == "http_pkg"
            assert meta["size"] == expected_size
            assert meta["content_type"] == "application/x-bittorrent"
            assert meta["torrent_info"]["info_hash"] == str(ti.info_hashes().get_best())
            assert len(meta["torrent_info"]["files"]) == 2
        finally:
            await engine.close()
            await runner.cleanup()


class TestRealTorrentExecutionLifecycle:
    """Verify real libtorrent execution, selective priorities, pause/resume reuse, and engine routing."""

    @pytest.mark.asyncio
    async def test_download_torrent_does_not_finish_prematurely_when_state_is_downloading(
        self, tmp_path
    ):
        plugin = TorrentPlugin()
        ctx = PluginContext(output_dir=str(tmp_path))

        fake_handle = MagicMock()
        fake_ti = MagicMock()
        fake_ti.name.return_value = "sample"
        fake_fs = MagicMock()
        fake_fs.num_files.return_value = 0
        fake_ti.files.return_value = fake_fs
        fake_ti.info_hashes.return_value.get_best.return_value = "a" * 40
        fake_ti.trackers.return_value = []
        fake_ti.total_size.return_value = 1000
        fake_ti.piece_length.return_value = 16384
        fake_ti.num_pieces.return_value = 1

        dl_status = MagicMock()
        dl_status.errc.value.return_value = 0
        dl_status.state = lt.torrent_status.states.downloading
        dl_status.is_seeding = False
        dl_status.is_finished = False
        dl_status.paused = False
        dl_status.total_wanted = 1000
        dl_status.total_wanted_done = 250
        dl_status.all_time_download = 250
        dl_status.all_time_upload = 0
        dl_status.download_rate = 500.0
        dl_status.upload_rate = 0.0
        dl_status.progress = 0.25
        dl_status.num_peers = 2
        dl_status.num_seeds = 1

        done_status = MagicMock()
        done_status.errc.value.return_value = 0
        done_status.state = lt.torrent_status.states.finished
        done_status.is_seeding = True
        done_status.is_finished = True
        done_status.paused = False
        done_status.total_wanted = 1000
        done_status.total_wanted_done = 1000
        done_status.all_time_download = 1000
        done_status.all_time_upload = 0
        done_status.download_rate = 0.0
        done_status.upload_rate = 0.0
        done_status.progress = 1.0
        done_status.num_peers = 0
        done_status.num_seeds = 0

        fake_handle.has_metadata.return_value = True
        fake_handle.torrent_file.return_value = fake_ti
        fake_handle.trackers.return_value = []
        fake_handle.status.side_effect = [dl_status, done_status]

        statuses_seen: list[str] = []

        async def _fake_add(*_args, **_kwargs):
            return fake_handle

        plugin._get_or_create_session = lambda *_a, **_kw: MagicMock()
        plugin._add_torrent_source = _fake_add

        await plugin.download_torrent(
            "http://example.com/sample.torrent",
            tmp_path,
            ctx,
            progress_callback=lambda d: statuses_seen.append(d["status_text"]),
        )
        assert statuses_seen == ["Downloading", "Seeding"] or statuses_seen == [
            "Downloading",
            "Finished",
        ]

    @pytest.mark.asyncio
    async def test_pause_resume_reuses_handle_and_priorities_skip_unselected(self, tmp_path):
        torrent_path, _tbytes, _ti, _expected_size = _build_real_torrent(tmp_path, "selective")
        plugin = TorrentPlugin()
        session = plugin._get_or_create_session(lt)
        ctx = PluginContext(output_dir=str(tmp_path / "out"), extra={"selected_files": [0]})

        h1 = await plugin._add_torrent_source(
            lt, session, str(torrent_path), str(tmp_path / "out"), ctx
        )
        meta = await plugin.get_metadata(str(torrent_path), ctx)
        alpha_idx = next(f["index"] for f in meta["files"] if f["path"].endswith("alpha.bin"))
        beta_idx = next(f["index"] for f in meta["files"] if f["path"].endswith("beta.bin"))

        prios = list(h1.get_file_priorities())
        assert prios[alpha_idx] == 4
        assert prios[beta_idx] == 0
        plugin._prioritize_first_last(h1)
        prios_after = list(h1.get_file_priorities())
        assert prios_after[alpha_idx] == 4
        assert prios_after[beta_idx] == 0

        h1.pause()
        await asyncio.sleep(0.05)

        h2 = await plugin._add_torrent_source(
            lt, session, str(torrent_path), str(tmp_path / "out"), ctx
        )
        assert h2 == h1
        assert not bool(h2.status().flags & lt.torrent_flags.paused)

    @pytest.mark.asyncio
    async def test_download_engine_runs_real_torrent_to_completion(self, tmp_path):
        torrent_path, _tbytes, ti, expected_size = _build_real_torrent(tmp_path, "verified_pkg")

        engine = DownloadEngine()
        task = DownloadTask(
            id="tor-e2e-1",
            url=str(torrent_path),
            filename="verified_pkg",
            save_path=str(tmp_path),
            category="Torrents",
            download_mode="direct",  # Engine.start must auto-upgrade to 'torrent'
        )
        try:
            await asyncio.wait_for(engine.start(task), timeout=15.0)
            assert task.download_mode == "torrent"
            assert task.state == DownloadState.COMPLETED
            assert task.total_size == expected_size
            assert task.downloaded == expected_size
            assert task.torrent_info_hash == str(ti.info_hashes().get_best())
            assert len(task.torrent_files) == 2
        finally:
            await engine.close()

    @pytest.mark.asyncio
    async def test_download_engine_real_p2p_loopback_transfer(self, tmp_path):
        """End-to-end P2P piece transfer from a real local seeder session via DownloadEngine."""
        seed_root = tmp_path / "seed_root"
        dl_root = tmp_path / "dl_root"
        dl_root.mkdir()
        files_data = {"movie_sample.bin": b"SpiderManager-P2P-BitTorrent-" * 4096}
        torrent_path, _tbytes, ti, expected_size = _build_real_torrent(
            seed_root, "p2p_pkg", files_data
        )

        seeder = lt.session(
            {
                "enable_dht": False,
                "enable_lsd": False,
                "enable_upnp": False,
                "enable_natpmp": False,
                "enable_ip_notifier": False,
                "listen_interfaces": "127.0.0.1:0",
                "allow_multiple_connections_per_ip": True,
            }
        )
        atp = lt.add_torrent_params()
        atp.ti = ti
        atp.save_path = str(seed_root)
        atp.flags &= ~lt.torrent_flags.paused
        seeder_handle = seeder.add_torrent(atp)
        seeder_port = seeder.listen_port()
        for _ in range(40):
            if seeder_handle.status().is_seeding:
                break
            await asyncio.sleep(0.05)
        assert seeder_handle.status().is_seeding is True

        # Ensure client shared session also allows multiple connections on localhost
        shared = TorrentPlugin()._get_or_create_session(lt)
        shared.apply_settings({"allow_multiple_connections_per_ip": True})

        engine = DownloadEngine()
        task = DownloadTask(
            id="tor-p2p-1",
            url=str(torrent_path),
            filename="p2p_pkg",
            save_path=str(dl_root),
            category="Torrents",
            download_mode="torrent",
        )

        async def _connect_local_peer():
            for _ in range(60):
                h = engine._torrent_handles.get(task.id)
                if h is not None:
                    h.connect_peer(("127.0.0.1", seeder_port))
                    return
                await asyncio.sleep(0.05)

        try:
            await asyncio.wait_for(
                asyncio.gather(engine.start(task), _connect_local_peer()),
                timeout=15.0,
            )
            assert task.state == DownloadState.COMPLETED
            assert task.downloaded == expected_size
            out_file = dl_root / "p2p_pkg" / "movie_sample.bin"
            assert out_file.read_bytes() == files_data["movie_sample.bin"]
        finally:
            await engine.close()
            try:
                seeder.pause()
                seeder.remove_torrent(seeder_handle)
            except Exception:
                pass


class TestUIAndExtensionTorrentEntrypoints:
    """Verify UI dialogs/menu and browser extension accept all torrent/magnet formats."""

    @pytest.mark.asyncio
    async def test_main_window_has_open_torrent_action(self, qtbot, monkeypatch, tmp_path):
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
        from ui.download_bridge import DownloadBridge
        from ui.main_window import SpiderMainWindow

        engine = DownloadEngine()
        queue = QueueManager(engine)
        bridge = DownloadBridge()
        win = SpiderMainWindow(engine, queue, bridge)
        qtbot.addWidget(win)
        action_texts = [act.text() for act in win._menu_bar.actions()[0].menu().actions()]
        assert "Open .torrent File..." in action_texts
        win.close()
        await engine.close()

    @pytest.mark.asyncio
    async def test_add_download_dialog_detects_and_queues_real_torrent(
        self, qtbot, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
        from ui.download_bridge import DownloadBridge
        from ui.dialogs.add_download import AddDownloadDialog

        torrent_path, _tbytes, ti, expected_size = _build_real_torrent(tmp_path, "ui_pkg")
        engine = DownloadEngine()
        queue = QueueManager(engine)
        bridge = DownloadBridge()

        dlg = AddDownloadDialog(None, engine, queue, bridge)
        qtbot.addWidget(dlg)

        dlg.url_edit.setText(str(torrent_path))
        await dlg._do_detect()

        assert dlg.torrent_files_list.count() == 2
        assert not dlg.torrent_options_btn.isHidden()
        assert dlg.name_edit.text() == "ui_pkg"

        # Uncheck second file
        dlg._detect_timer.stop()
        dlg.torrent_files_list.item(1).setCheckState(Qt.CheckState.Unchecked)
        await dlg._do_add()
        dlg.close()

        added = dlg.added_task
        assert added is not None
        assert added.download_mode == "torrent"
        assert added.category == "Torrents"
        assert added.total_size == expected_size
        assert added.torrent_info_hash == str(ti.info_hashes().get_best())
        assert len(added.torrent_selected_files) == 1

        await queue.cancel(added.id)
        await engine.close()
