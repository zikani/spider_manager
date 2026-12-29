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

from PyQt6.QtWidgets import QApplication  # noqa: E402
from qasync import QEventLoop  # noqa: E402
from utils.icon_manager import icons  # noqa: E402
from utils.logger import setup_logging  # noqa: E402
from utils.sound_manager import get_sound_manager  # noqa: E402
from resources.icons.icons import Icons  # noqa: E402

from config import settings as app_settings  # noqa: E402
from core.download_engine import DownloadEngine  # noqa: E402
from core.queue_manager import QueueManager  # noqa: E402
from core.scheduler import downloads_allowed_now  # noqa: E402
from core.speed_limiter import SpeedLimiter  # noqa: E402
from ui.download_bridge import DownloadBridge  # noqa: E402
from ui.main_window import SpiderMainWindow  # noqa: E402
from plugins.browser_extension import ExtensionIPCHandler  # noqa: E402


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


async def run_app_shutdown(
    *,
    queue: QueueManager,
    ipc_handler=None,
    rpc_holder: dict | None = None,
) -> None:
    """
    Deterministic application shutdown sequence:
    1. Stop external acceptors (RPC + Extension IPC).
    2. Stop queue dispatch, cancel/pause & await active runners, save final queue, close engine.
    3. Tear down plugin background resources (libtorrent session, yt-dlp executor).
    """
    if rpc_holder is not None and rpc_holder.get("server") is not None:
        try:
            await rpc_holder["server"].stop()
        except Exception:
            pass
        rpc_holder["server"] = None

    if ipc_handler is not None:
        try:
            await ipc_handler.stop()
        except Exception:
            pass

    await queue.shutdown()

    try:
        from plugins.torrent_plugin import TorrentPlugin

        TorrentPlugin.shutdown_session()
    except Exception:
        pass

    try:
        from plugins.yt_dlp_plugin import YtDlpPlugin

        YtDlpPlugin.shutdown()
    except Exception:
        pass


def main():
    args = sys.argv[1:]
    if "--native-host" in args:
        from plugins.browser_extension import BrowserExtensionPlugin

        BrowserExtensionPlugin.run_as_host()
        return
    if "--ytdlp-cli" in args:
        # Hidden CLI mode used by the download engine in frozen builds, where
        # `sys.executable -m plugins.wreq_ytdlp_cli` cannot work.
        cli_args = [a for a in args if a != "--ytdlp-cli"]
        try:
            from plugins.wreq_ytdlp_cli import main as ytdlp_cli_main
        except Exception:
            import yt_dlp

            raise SystemExit(yt_dlp.main(cli_args))
        raise SystemExit(ytdlp_cli_main(cli_args))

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
    start_minimized = any(flag in args for flag in ("--minimized", "--tray")) or (
        app_settings.get_start_minimized_to_tray()
    )
    has_url_arg = False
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
            has_url_arg = True
            break

    if start_minimized and not has_url_arg:
        window.start_minimized_to_tray()
    else:
        window.show()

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

    ipc_handler = ExtensionIPCHandler(
        queue,
        dialog_callback=window._on_intercepted_download,
        batch_callback=window._on_batch_intercepted,
    )
    loop.call_soon(lambda: asyncio.create_task(ipc_handler.start()))

    from core.aria2_rpc import Aria2RPCServer, is_strong_rpc_secret
    from utils.logger import get_logger

    _log = get_logger(__name__)
    rpc_holder: dict[str, Aria2RPCServer | None] = {"server": None}

    async def sync_aria2_rpc():
        enabled = app_settings.get_aria2_rpc_enabled()
        port = app_settings.get_aria2_rpc_port()
        secret = app_settings.get_aria2_rpc_secret()
        allowed_origins = app_settings.get_aria2_rpc_allowed_origins()
        allowed_dirs = [app_settings.get_download_directory()]
        srv = rpc_holder["server"]
        if srv and (
            not enabled
            or not is_strong_rpc_secret(secret)
            or srv.port != port
            or srv.secret != secret
            or srv.allowed_origins != frozenset(allowed_origins)
        ):
            await srv.stop()
            rpc_holder["server"] = None
            srv = None
        if enabled and srv is None:
            if not is_strong_rpc_secret(secret):
                _log.warning(
                    "aria2 JSON-RPC server disabled: a high-entropy secret (>=16 chars) is required"
                )
                return
            srv = Aria2RPCServer(
                queue,
                port=port,
                secret=secret,
                allowed_origins=allowed_origins,
                allowed_dirs=allowed_dirs,
                on_task_added=lambda _t: bridge.tasks_changed.emit(),
            )
            try:
                await srv.start()
                rpc_holder["server"] = srv
            except Exception as exc:
                _log.warning("Failed to start aria2 JSON-RPC server on port %d: %s", port, exc)

    window.rpc_sync_callback = lambda: asyncio.create_task(sync_aria2_rpc())
    loop.call_soon(lambda: asyncio.create_task(sync_aria2_rpc()))

    cleanup_done = False

    async def cleanup():
        nonlocal cleanup_done
        if cleanup_done:
            return
        cleanup_done = True
        await run_app_shutdown(
            queue=queue,
            ipc_handler=ipc_handler,
            rpc_holder=rpc_holder,
        )

    cleanup_task_holder: dict[str, asyncio.Task | None] = {"task": None}

    def _schedule_cleanup():
        if cleanup_task_holder["task"] is None and not loop.is_closed():
            cleanup_task_holder["task"] = loop.create_task(cleanup())

    app.aboutToQuit.connect(_schedule_cleanup)

    with loop:
        try:
            loop.run_forever()
        finally:
            if not cleanup_done and not loop.is_closed():
                _schedule_cleanup()
                task = cleanup_task_holder["task"]
                if task is not None and not task.done():
                    loop.run_until_complete(task)
                pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                for t in pending:
                    t.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))


if __name__ == "__main__":
    main()
