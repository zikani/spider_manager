"""
Spider Manager - Entry Point
"""

import asyncio
import os
import sys
from pathlib import Path

if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
    BASE_DIR = Path(sys._MEIPASS)
else:
    BASE_DIR = Path(__file__).parent.resolve()

if (
    __name__ == "__main__"
    and os.environ.get("PORT")
    and not os.environ.get("DISPLAY")
    and os.environ.get("SPIDER_VNC_CHILD") != "1"
    and (BASE_DIR / "scripts" / "run_vnc.py").exists()
):
    os.execv(sys.executable, [sys.executable, str(BASE_DIR / "scripts" / "run_vnc.py")])

if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

if __name__ == "__main__" and "--native-host" not in sys.argv[1:]:
    # libtorrent's session constructor crashes with an access violation
    # once Qt6 libraries are loaded, so the shared torrent session must be
    # created before the PyQt6 imports below. No-op if libtorrent is
    # missing or session creation fails.
    try:
        from plugins.torrent_plugin import TorrentPlugin

        TorrentPlugin.prewarm_session()
    except Exception:
        pass

from PyQt6.QtWidgets import QApplication
from PyQt6.QtGui import QIcon
from qasync import QEventLoop
from utils.icon_manager import icons
from utils.logger import setup_logging
from utils.sound_manager import get_sound_manager
from resources.icons.icons import Icons

from config import settings as app_settings
from core.download_engine import DownloadEngine
from core.queue_manager import QueueManager
from core.scheduler import downloads_allowed_now
from core.speed_limiter import SpeedLimiter
from ui.download_bridge import DownloadBridge
from ui.main_window import SpiderMainWindow
from plugins.browser_extension import ExtensionIPCHandler


def _scheduler_allows_dispatch() -> bool:
    return downloads_allowed_now(
        enabled=app_settings.get_scheduler_enabled(),
        start_hhmm=app_settings.get_scheduler_start(),
        end_hhmm=app_settings.get_scheduler_end(),
    )


def _cleanup_temp_files():
    """Clean up temporary files on startup if enabled."""
    if app_settings.get_temp_cleanup_enabled():
        try:
            from utils.file_categorizer import DownloadPathManager
            from config.settings import get_download_directory
            from utils.logger import get_logger

            log = get_logger(__name__)
            path_manager = DownloadPathManager(get_download_directory())
            hours = app_settings.get_temp_cleanup_hours()
            cleaned = path_manager.cleanup_temp_files(hours)
            if cleaned > 0:
                log.info(f"Cleaned up {cleaned} temporary files older than {hours} hours")
        except Exception as e:
            from utils.logger import get_logger

            log = get_logger(__name__)
            log.error(f"Error cleaning up temp files: {e}")


def main():
    args = sys.argv[1:]
    if "--native-host" in args:
        from plugins.browser_extension import BrowserExtensionPlugin

        BrowserExtensionPlugin.run_as_host()
        return

    setup_logging()

    if any(flag in args for flag in ("--install", "--setup", "--uninstall")):
        from ui.dialogs.installer_dialog import InstallerWizardDialog

        app = QApplication(sys.argv)
        app.setWindowIcon(icons.get_icon(Icons.SPIDER_LOGO))
        mode = "uninstall" if "--uninstall" in args else "install"
        wizard = InstallerWizardDialog(mode=mode, standalone=True)
        wizard.exec()
        if not wizard.launch_requested:
            return
    else:
        app = QApplication(sys.argv)
        app.setWindowIcon(icons.get_icon(Icons.SPIDER_LOGO))

    _cleanup_temp_files()

    # Load default plugins
    from plugins.plugin_base import PluginRegistry

    registry = PluginRegistry.instance()
    registry.load_defaults()

    app.setQuitOnLastWindowClosed(False)
    loop = QEventLoop(app)
    asyncio.set_event_loop(loop)

    limiter = SpeedLimiter()
    limiter.set_limit_bps(app_settings.get_speed_limit_kb() * 1024)

    engine = DownloadEngine(
        segments=app_settings.get_segment_count(),
        speed_limiter=limiter,
    )
    queue = QueueManager(
        engine,
        max_concurrent=app_settings.get_max_concurrent(),
        scheduler_allows_dispatch=_scheduler_allows_dispatch,
    )
    bridge = DownloadBridge()
    queue.tasks_loaded.connect(bridge.tasks_loaded.emit)

    sound_manager = get_sound_manager()
    if app_settings.get_sound_notifications_enabled():
        sound_manager.set_volume(app_settings.get_master_volume())

        events = ["download_complete", "download_failed", "queue_finished"]
        for event in events:
            sound_manager.set_event_enabled(event, app_settings.get_sound_enabled(event))
            sound_path = app_settings.get_sound_path(event)
            if sound_path:
                sound_manager.set_sound_path(event, sound_path)

    window = SpiderMainWindow(engine=engine, queue=queue, bridge=bridge)

    queue.download_completed.connect(
        lambda task_id: sound_manager.play(sound_manager.EVENT_DOWNLOAD_COMPLETE)
    )
    queue.download_failed.connect(
        lambda task_id: sound_manager.play(sound_manager.EVENT_DOWNLOAD_FAILED)
    )
    queue.queue_finished.connect(lambda: sound_manager.play(sound_manager.EVENT_QUEUE_FINISHED))
    window.show()

    from core.protocol_handler import is_torrent_or_magnet_url
    from plugins.ed2k_plugin import is_ed2k_url

    for arg in sys.argv[1:]:
        if not arg or arg.startswith("-"):
            continue
        if (
            is_torrent_or_magnet_url(arg)
            or is_ed2k_url(arg)
            or arg.lower().startswith(("http://", "https://", "ftp://", "ftps://"))
        ):
            loop.call_soon(lambda src=arg: window._open_add_download(initial_url=src))
            break

    ipc_handler = ExtensionIPCHandler(queue, dialog_callback=window._on_intercepted_download)
    loop.call_soon(lambda: asyncio.create_task(ipc_handler.start()))

    from core.aria2_rpc import Aria2RPCServer
    from utils.logger import get_logger

    _log = get_logger(__name__)
    rpc_holder: dict[str, Aria2RPCServer | None] = {"server": None}

    async def sync_aria2_rpc():
        enabled = app_settings.get_aria2_rpc_enabled()
        port = app_settings.get_aria2_rpc_port()
        secret = app_settings.get_aria2_rpc_secret()
        srv = rpc_holder["server"]
        if srv and (not enabled or srv.port != port or srv.secret != secret):
            await srv.stop()
            rpc_holder["server"] = None
            srv = None
        if enabled and srv is None:
            srv = Aria2RPCServer(
                queue,
                port=port,
                secret=secret,
                on_task_added=lambda _t: bridge.tasks_changed.emit(),
            )
            try:
                await srv.start()
                rpc_holder["server"] = srv
            except Exception as exc:
                _log.warning("Failed to start aria2 JSON-RPC server on port %d: %s", port, exc)

    window.rpc_sync_callback = lambda: asyncio.create_task(sync_aria2_rpc())
    loop.call_soon(lambda: asyncio.create_task(sync_aria2_rpc()))

    async def cleanup():
        if rpc_holder["server"] is not None:
            await rpc_holder["server"].stop()
            rpc_holder["server"] = None
        await ipc_handler.stop()
        await queue.shutdown()
        try:
            from plugins.torrent_plugin import TorrentPlugin

            TorrentPlugin.shutdown_session()
        except Exception:
            pass

    app.aboutToQuit.connect(lambda: asyncio.create_task(cleanup()))

    with loop:
        loop.run_forever()


if __name__ == "__main__":
    main()
