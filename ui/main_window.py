"""
main_window.py - QMainWindow shell, layout orchestration.
"""

import asyncio
import fnmatch
from pathlib import Path
from urllib.parse import urlparse

from PyQt6.QtCore import Qt, QEvent, QTimer, QUrl, pyqtSlot, pyqtSignal
from PyQt6.QtGui import QAction, QDesktopServices
from PyQt6.QtWidgets import (
    QFileDialog,
    QMainWindow,
    QHBoxLayout,
    QWidget,
    QVBoxLayout,
    QTabBar,
    QLabel,
    QMenu,
)
from utils.icon_manager import icons
from resources.icons.icons import Icons

from qasync import asyncSlot, asyncWrap

from config import settings as app_settings
from config.constants import DownloadState, APP_NAME, APP_VERSION, category_for_filename
from core.acquisition import (
    AcquisitionContext,
    AcquisitionError,
    FailureCategory,
)
from core.download_engine import AuthenticationRequiredError, DownloadEngine
from core.github_adapter import GitHubAdapterError
from core.protocol_handler import (
    SandboxResourceError,
    is_sandbox_url,
    sandbox_explanation_message,
)
from core.queue_manager import QueueManager
from utils.security import redact_text, redact_url
from ui.dialogs.about import AboutDialog
from ui.dialogs.help_dialog import HelpDialog
from ui.dialogs.documentation_dialog import DocumentationDialog
from ui.dialogs.tutorial_dialog import TutorialDialog
from ui.dialogs.check_updates_dialog import CheckUpdatesDialog
from ui.dialogs.report_issue_dialog import ReportIssueDialog
from ui.dialogs.send_feedback_dialog import SendFeedbackDialog
from ui.dialogs.license_dialog import LicenseDialog
from ui.dialogs.changelog_dialog import ChangelogDialog
from ui.dialogs.download_file_info import DownloadFileInfoDialog
from ui.dialogs.download_progress import DownloadProgressDialog
from ui.dialogs.batch_download import BatchDownloadDialog
from ui.dialogs.preferences import PreferencesDialog
from ui.dialogs.scheduler_dialog import SchedulerDialog
from ui.dialogs.speed_limiter_dialog import SpeedLimiterDialog
from ui.download_bridge import DownloadBridge
from ui.themes.theme_manager import apply_theme_to_window
from utils.clipboard_monitor import ClipboardMonitor
from ui.system_tray import SystemTrayManager
from ui.downloads_window import DownloadsWindow
from ui.widgets.category_panel import CategoryPanel
from ui.widgets.download_table import DownloadTable
from ui.widgets.frameless_dialog import FramelessMessageBox
from ui.widgets.speed_graph import SpeedGraph
from ui.widgets.status_bar import DownloadStatusBar
from ui.widgets.toolbar import DownloadToolbar


class SpiderMainWindow(QMainWindow):
    # Signal for handling intercepted downloads from browser extension
    intercepted_download = pyqtSignal(dict)  # type: ignore[call-arg]
    batch_intercepted = pyqtSignal(dict)  # type: ignore[call-arg]

    def __init__(
        self,
        engine: DownloadEngine,
        queue: QueueManager,
        bridge: DownloadBridge,
    ):
        super().__init__()
        self._engine = engine
        self._queue = queue
        self._bridge = bridge

        self.setWindowTitle(f"{APP_NAME} v{APP_VERSION}")
        self.setWindowIcon(icons.get_icon(Icons.SPIDER_LOGO))
        self.resize(1000, 700)
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAcceptDrops(True)

        self._setup_ui()
        self._apply_theme()
        self._wire_toolbar()
        self._wire_menus()

        self._setup_tray()

        self._stats_timer = QTimer(self)
        self._stats_timer.timeout.connect(self._refresh_stats)
        self._stats_timer.start(1000)  # Increased from 500ms to 1000ms

        self._bridge.tasks_changed.connect(self._on_tasks_changed)
        self._bridge.stats_changed.connect(self._refresh_stats)
        self._bridge.pause_resume_requested.connect(self._on_pause_resume_requested)

        self._clipboard_monitor = ClipboardMonitor(self)
        self._clipboard_monitor.url_detected.connect(self._on_clipboard_url)
        self._sync_clipboard_monitor()

        # Connect intercepted download signal to handler
        self.intercepted_download.connect(self._on_intercepted_download_slot)
        self.batch_intercepted.connect(self._on_batch_intercepted_slot)

        self._folder_opening = False
        self._force_quit = False
        self._detached_dialogs: set = set()
        self.rpc_sync_callback = None

    def _track_detached_dialog(self, dlg) -> None:
        self._detached_dialogs.add(dlg)
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        dlg.finished.connect(lambda _res=0, d=dlg: self._detached_dialogs.discard(d))
        dlg.destroyed.connect(lambda _obj=None, d=dlg: self._detached_dialogs.discard(d))

    def _show_progress_dialog(self, prog_dlg, detached: bool = False) -> None:
        if detached:
            self._track_detached_dialog(prog_dlg)
        prog_dlg.show()

    def apply_saved_preferences(self) -> None:
        self._apply_theme()
        self._sync_clipboard_monitor()
        self._update_window_button_tooltips()
        if callable(self.rpc_sync_callback):
            try:
                self.rpc_sync_callback()
            except Exception:
                pass
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._queue.wake_dispatch())
        except RuntimeError:
            pass

    def _sync_clipboard_monitor(self) -> None:
        self._clipboard_monitor.set_enabled(app_settings.get_clipboard_monitor())

    def _setup_ui(self):
        app_container = QWidget()
        app_container.setObjectName("appContainer")
        self.setCentralWidget(app_container)

        container_layout = QVBoxLayout(app_container)
        container_layout.setContentsMargins(0, 0, 0, 0)
        container_layout.setSpacing(0)

        title_bar = QWidget()
        title_bar.setFixedHeight(36)
        title_bar.setObjectName("titleBar")
        title_bar_layout = QHBoxLayout(title_bar)
        title_bar_layout.setContentsMargins(14, 0, 14, 0)

        self.app_icon = QLabel()
        self.app_icon.setFixedSize(20, 20)
        self.app_icon.setPixmap(icons.get_icon(Icons.SPIDER_LOGO).pixmap(20, 20))
        self.app_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title_bar_layout.addWidget(self.app_icon)
        title_bar_layout.addSpacing(8)

        self.title_label = QLabel(f"{APP_NAME} v{APP_VERSION}")
        self.title_label.setObjectName("titleBarTitle")
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title_bar_layout.addWidget(self.title_label, stretch=1)

        self.state_indicator = QLabel()
        self.state_indicator.setFixedSize(16, 16)
        self.state_indicator.setStyleSheet("""
            QLabel {
                background: transparent;
                border: 1px solid #30363d;
                border-radius: 2px;
            }
        """)
        title_bar_layout.addWidget(self.state_indicator)
        title_bar_layout.addSpacing(8)

        controls_layout = QHBoxLayout()
        controls_layout.setSpacing(6)

        self.minimize_btn = QLabel("−")
        self.minimize_btn.setFixedSize(26, 26)
        self.minimize_btn.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.minimize_btn.setStyleSheet("""
            QLabel {
                background: transparent;
                color: #8b949e;
                border-radius: 6px;
                font-size: 14px;
                font-weight: 600;
            }
            QLabel:hover {
                background: rgba(139, 148, 158, 0.18);
                color: #e6edf3;
            }
        """)
        self.minimize_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.minimize_btn.setToolTip("Minimize")
        self.minimize_btn.mousePressEvent = self.minimize_window
        controls_layout.addWidget(self.minimize_btn)

        self.maximize_btn = QLabel("□")
        self.maximize_btn.setFixedSize(26, 26)
        self.maximize_btn.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.maximize_btn.setStyleSheet("""
            QLabel {
                background: transparent;
                color: #8b949e;
                border-radius: 6px;
                font-size: 13px;
                font-weight: 600;
            }
            QLabel:hover {
                background: rgba(139, 148, 158, 0.18);
                color: #e6edf3;
            }
        """)
        self.maximize_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.maximize_btn.setToolTip("Maximize / Restore")
        self.maximize_btn.mousePressEvent = self.toggle_maximize
        controls_layout.addWidget(self.maximize_btn)

        self.close_btn = QLabel("✕")
        self.close_btn.setFixedSize(26, 26)
        self.close_btn.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.close_btn.setStyleSheet("""
            QLabel {
                background: transparent;
                color: #8b949e;
                border-radius: 6px;
                font-size: 13px;
                font-weight: 600;
            }
            QLabel:hover {
                background: #e5484d;
                color: #ffffff;
            }
        """)
        self.close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_btn.mousePressEvent = self.close_window
        controls_layout.addWidget(self.close_btn)
        self._update_window_button_tooltips()

        title_bar_layout.addLayout(controls_layout)

        container_layout.addWidget(title_bar)

        menu_bar = self.menuBar()
        menu_bar.setFixedHeight(28)
        self._menu_bar = menu_bar
        container_layout.addWidget(menu_bar)

        self.toolbar = DownloadToolbar()
        container_layout.addWidget(self.toolbar)

        body_widget = QWidget()
        body_layout = QHBoxLayout(body_widget)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(0)

        self.category_panel = CategoryPanel(self._queue)
        body_layout.addWidget(self.category_panel)

        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(0)

        self.tab_bar = QTabBar()
        self.tab_bar.addTab("All Downloads")
        self.tab_bar.addTab("Queue")
        self.tab_bar.addTab("Scheduler")
        self.tab_bar.addTab("Speed Limiter")
        self.tab_bar.setCurrentIndex(0)
        content_layout.addWidget(self.tab_bar)

        self.download_table = DownloadTable(self._queue, self._bridge)
        self.download_table.set_parent_window(self)
        content_layout.addWidget(self.download_table, stretch=1)

        self.speed_graph = SpeedGraph()
        content_layout.addWidget(self.speed_graph)

        body_layout.addWidget(content)
        container_layout.addWidget(body_widget)

        self.status_bar = DownloadStatusBar()
        self.setStatusBar(self.status_bar)

        self.category_panel.filter_changed.connect(self.download_table.download_model.set_filter)
        self.toolbar.search_input.textChanged.connect(self.download_table.download_model.set_search)

    def _apply_theme(self):
        apply_theme_to_window(self)
        if hasattr(self, "download_table"):
            self.download_table.apply_theme()
        if hasattr(self, "category_panel"):
            self.category_panel.apply_theme()
        if hasattr(self, "speed_graph"):
            self.speed_graph.apply_theme()
        if hasattr(self, "status_bar"):
            self.status_bar.apply_theme()

    def _wire_menus(self):
        file_menu = self._menu_bar.addMenu("File")

        act_add_url = QAction(icons.get_icon(Icons.ADD), "Add URL...", self)
        act_add_url.setShortcut("Ctrl+N")
        act_add_url.triggered.connect(self._open_add_download)
        file_menu.addAction(act_add_url)

        act_batch = QAction(icons.get_icon(Icons.DOWNLOAD_ALL), "Batch Download...", self)
        act_batch.setShortcut("Ctrl+B")
        act_batch.triggered.connect(self._open_batch)
        file_menu.addAction(act_batch)

        act_open_torrent = QAction(icons.get_icon(Icons.LINK), "Open .torrent File...", self)
        act_open_torrent.setShortcut("Ctrl+Shift+O")
        act_open_torrent.triggered.connect(self._open_torrent_file)
        file_menu.addAction(act_open_torrent)

        file_menu.addSeparator()

        act_import = QAction(icons.get_icon(Icons.IMPORT), "Import from File...", self)
        act_import.setShortcut("Ctrl+I")
        act_import.triggered.connect(self._import_downloads)
        file_menu.addAction(act_import)

        act_export = QAction(icons.get_icon(Icons.EXPORT), "Export List...", self)
        act_export.setShortcut("Ctrl+E")
        act_export.triggered.connect(self._export_downloads)
        file_menu.addAction(act_export)

        file_menu.addSeparator()

        recent_menu = file_menu.addMenu(icons.get_icon(Icons.HISTORY), "Recent Files")
        self._update_recent_files(recent_menu)

        file_menu.addSeparator()

        act_open_folder = QAction(icons.get_icon(Icons.FOLDER_OPEN), "Open Download Folder", self)
        act_open_folder.setShortcut("Ctrl+O")
        act_open_folder.triggered.connect(self._open_download_folder)
        file_menu.addAction(act_open_folder)

        file_menu.addSeparator()

        act_quit = QAction(icons.get_icon(Icons.STOP), "Quit", self)
        act_quit.setShortcut("Ctrl+Q")
        act_quit.triggered.connect(self._force_quit_from_tray)
        file_menu.addAction(act_quit)

        edit_menu = self._menu_bar.addMenu("Edit")

        act_select_all = QAction(icons.get_icon(Icons.SELECT_ALL), "Select All", self)
        act_select_all.setShortcut("Ctrl+A")
        act_select_all.triggered.connect(self._select_all_downloads)
        edit_menu.addAction(act_select_all)

        act_invert_selection = QAction(
            icons.get_icon(Icons.TRANSFER_ARROWS), "Invert Selection", self
        )
        act_invert_selection.setShortcut("Ctrl+Shift+A")
        act_invert_selection.triggered.connect(self._invert_selection)
        edit_menu.addAction(act_invert_selection)

        edit_menu.addSeparator()

        act_find = QAction(icons.get_icon(Icons.SEARCH), "Find Downloads...", self)
        act_find.setShortcut("Ctrl+F")
        act_find.triggered.connect(self._focus_search)
        edit_menu.addAction(act_find)

        act_clear_search = QAction(icons.get_icon(Icons.CLEAR_ALL), "Clear Search", self)
        act_clear_search.setShortcut("Esc")
        act_clear_search.triggered.connect(self._clear_search)
        edit_menu.addAction(act_clear_search)

        view_menu = self._menu_bar.addMenu("View")

        act_prefs = QAction(icons.get_icon(Icons.SETTINGS), "Preferences...", self)
        act_prefs.setShortcut("Ctrl+,")
        act_prefs.triggered.connect(self._open_preferences)
        view_menu.addAction(act_prefs)

        view_menu.addSeparator()

        act_show_sidebar = QAction(icons.get_icon(Icons.SIDEBAR_TOGGLE), "Show Sidebar", self)
        act_show_sidebar.setCheckable(True)
        act_show_sidebar.setChecked(True)
        act_show_sidebar.setShortcut("F9")
        act_show_sidebar.triggered.connect(self._toggle_sidebar)
        view_menu.addAction(act_show_sidebar)

        act_show_graph = QAction(icons.get_icon(Icons.STATS), "Show Speed Graph", self)
        act_show_graph.setCheckable(True)
        act_show_graph.setChecked(True)
        act_show_graph.setShortcut("F8")
        act_show_graph.triggered.connect(self._toggle_speed_graph)
        view_menu.addAction(act_show_graph)

        act_show_status = QAction(icons.get_icon(Icons.INFO), "Show Status Bar", self)
        act_show_status.setCheckable(True)
        act_show_status.setChecked(True)
        act_show_status.setShortcut("F10")
        act_show_status.triggered.connect(self._toggle_status_bar)
        view_menu.addAction(act_show_status)

        view_menu.addSeparator()

        act_refresh = QAction(icons.get_icon(Icons.REFRESH), "Refresh", self)
        act_refresh.setShortcut("F5")
        act_refresh.triggered.connect(self._refresh_downloads)
        view_menu.addAction(act_refresh)

        act_fullscreen = QAction(icons.get_icon(Icons.FULLSCREEN), "Full Screen", self)
        act_fullscreen.setShortcut("F11")
        act_fullscreen.triggered.connect(self._toggle_fullscreen)
        view_menu.addAction(act_fullscreen)

        view_menu.addSeparator()

        act_theme = QAction(icons.get_icon(Icons.VIEW_GRID), "Switch Theme", self)
        act_theme.setShortcut("Ctrl+T")
        act_theme.triggered.connect(self._switch_theme)
        view_menu.addAction(act_theme)

        downloads_menu = self._menu_bar.addMenu("Downloads")

        act_start = QAction(icons.get_icon(Icons.PLAY), "Start Selected", self)
        act_start.setShortcut("Ctrl+S")
        act_start.triggered.connect(self._resume_selected)
        downloads_menu.addAction(act_start)

        act_pause = QAction(icons.get_icon(Icons.PAUSE), "Pause Selected", self)
        act_pause.setShortcut("Ctrl+P")
        act_pause.triggered.connect(self._pause_selected)
        downloads_menu.addAction(act_pause)

        act_cancel = QAction(icons.get_icon(Icons.STOP), "Cancel Selected", self)
        act_cancel.setShortcut("Del")
        act_cancel.triggered.connect(self._cancel_selected)
        downloads_menu.addAction(act_cancel)

        act_remove = QAction(icons.get_icon(Icons.DELETE), "Remove Selected", self)
        act_remove.setShortcut("Shift+Del")
        act_remove.triggered.connect(self._remove_selected)
        downloads_menu.addAction(act_remove)

        downloads_menu.addSeparator()

        act_resume_all = QAction(icons.get_icon(Icons.DOWNLOAD_ALL), "Resume All", self)
        act_resume_all.setShortcut("Ctrl+Shift+S")
        act_resume_all.triggered.connect(self._resume_all)
        downloads_menu.addAction(act_resume_all)

        act_pause_all = QAction(icons.get_icon(Icons.PAUSE), "Pause All", self)
        act_pause_all.setShortcut("Ctrl+Shift+P")
        act_pause_all.triggered.connect(self._pause_all)
        downloads_menu.addAction(act_pause_all)

        downloads_menu.addSeparator()

        act_restart_failed = QAction(
            icons.get_icon(Icons.RESTART), "Restart Failed Downloads", self
        )
        act_restart_failed.setShortcut("Ctrl+R")
        act_restart_failed.triggered.connect(self._restart_failed)
        downloads_menu.addAction(act_restart_failed)

        act_clear_completed = QAction(icons.get_icon(Icons.CLEAR_ALL), "Clear Completed", self)
        act_clear_completed.setShortcut("Ctrl+Shift+C")
        act_clear_completed.triggered.connect(self._clear_completed)
        downloads_menu.addAction(act_clear_completed)

        act_clear_failed = QAction(icons.get_icon(Icons.CLEAR_ALL), "Clear Failed", self)
        act_clear_failed.setShortcut("Ctrl+Shift+F")
        act_clear_failed.triggered.connect(self._clear_failed)
        downloads_menu.addAction(act_clear_failed)

        act_clear_all = QAction(icons.get_icon(Icons.CLEAR_ALL), "Clear All", self)
        act_clear_all.setShortcut("Ctrl+Shift+A")
        act_clear_all.triggered.connect(self._clear_all)
        downloads_menu.addAction(act_clear_all)

        queue_menu = self._menu_bar.addMenu("Queue")

        act_move_top = QAction(icons.get_icon(Icons.SKIP), "Move to Top", self)
        act_move_top.setShortcut("Ctrl+Home")
        act_move_top.triggered.connect(self._move_to_top)
        queue_menu.addAction(act_move_top)

        act_move_up = QAction("Move Up", self)
        act_move_up.setShortcut("Ctrl+Up")
        act_move_up.triggered.connect(self._move_up)
        queue_menu.addAction(act_move_up)

        act_move_down = QAction("Move Down", self)
        act_move_down.setShortcut("Ctrl+Down")
        act_move_down.triggered.connect(self._move_down)
        queue_menu.addAction(act_move_down)

        act_move_bottom = QAction(icons.get_icon(Icons.STOP), "Move to Bottom", self)
        act_move_bottom.setShortcut("Ctrl+End")
        act_move_bottom.triggered.connect(self._move_to_bottom)
        queue_menu.addAction(act_move_bottom)

        queue_menu.addSeparator()

        act_queue_sort = QAction(icons.get_icon(Icons.SORT), "Sort Queue...", self)
        act_queue_sort.triggered.connect(self._sort_queue)
        queue_menu.addAction(act_queue_sort)

        act_queue_shuffle = QAction(icons.get_icon(Icons.TRANSFER_ARROWS), "Shuffle Queue", self)
        act_queue_shuffle.triggered.connect(self._shuffle_queue)
        queue_menu.addAction(act_queue_shuffle)

        tools_menu = self._menu_bar.addMenu("Tools")

        act_speed_limiter = QAction(icons.get_icon(Icons.SPEED_LIMIT), "Speed Limiter...", self)
        act_speed_limiter.setShortcut("Ctrl+L")
        act_speed_limiter.triggered.connect(self._open_speed_limiter)
        tools_menu.addAction(act_speed_limiter)

        act_scheduler = QAction(icons.get_icon(Icons.SCHEDULER), "Scheduler...", self)
        act_scheduler.setShortcut("Ctrl+Shift+S")
        act_scheduler.triggered.connect(self._open_scheduler)
        tools_menu.addAction(act_scheduler)

        act_browser_integration = QAction(
            icons.get_icon(Icons.GLOBE), "Browser Integration...", self
        )
        act_browser_integration.triggered.connect(self._open_browser_integration)
        tools_menu.addAction(act_browser_integration)

        act_system_installer = QAction(
            icons.get_icon(Icons.SETTINGS), "Install / Uninstall Integration...", self
        )
        act_system_installer.triggered.connect(lambda: self._open_system_installer("auto"))
        tools_menu.addAction(act_system_installer)

        tools_menu.addSeparator()

        act_clipboard = QAction(icons.get_icon(Icons.COPY), "Clipboard Monitor", self)
        act_clipboard.setCheckable(True)
        act_clipboard.setChecked(app_settings.get_clipboard_monitor())
        act_clipboard.setShortcut("Ctrl+M")
        act_clipboard.triggered.connect(self._toggle_clipboard_monitor)
        tools_menu.addAction(act_clipboard)

        act_force_check = QAction(icons.get_icon(Icons.LINK), "Force Check URLs", self)
        act_force_check.triggered.connect(self._force_check_urls)
        tools_menu.addAction(act_force_check)

        tools_menu.addSeparator()

        act_cleanup = QAction(icons.get_icon(Icons.DELETE), "Cleanup...", self)
        act_cleanup.triggered.connect(self._cleanup_downloads)
        tools_menu.addAction(act_cleanup)

        act_stats = QAction(icons.get_icon(Icons.STATS), "Download Statistics...", self)
        act_stats.triggered.connect(self._show_statistics)
        tools_menu.addAction(act_stats)

        help_menu = self._menu_bar.addMenu("Help")

        act_help = QAction(icons.get_icon(Icons.INFO), "User Guide...", self)
        act_help.setShortcut("F1")
        act_help.triggered.connect(self.show_help)
        help_menu.addAction(act_help)

        help_menu.addSeparator()

        act_about = QAction(icons.get_icon(Icons.INFO), "About Spider Manager", self)
        act_about.triggered.connect(self.show_about)
        help_menu.addAction(act_about)

        help_menu.addSeparator()

        act_docs = QAction(icons.get_icon(Icons.NOTES), "Documentation", self)
        act_docs.triggered.connect(self._open_docs)
        help_menu.addAction(act_docs)

        act_tutorial = QAction(icons.get_icon(Icons.PLAY), "Tutorial", self)
        act_tutorial.triggered.connect(self._open_tutorial)
        help_menu.addAction(act_tutorial)

        act_check_updates = QAction(icons.get_icon(Icons.REFRESH), "Check for Updates...", self)
        act_check_updates.triggered.connect(self._check_updates)
        help_menu.addAction(act_check_updates)

        act_uninstall = QAction(icons.get_icon(Icons.DELETE), "Uninstall Spider Manager...", self)
        act_uninstall.triggered.connect(lambda: self._open_system_installer("uninstall"))
        help_menu.addAction(act_uninstall)

        help_menu.addSeparator()

        act_report = QAction(icons.get_icon(Icons.STATUS_ERROR), "Report Issue", self)
        act_report.triggered.connect(self._report_issue)
        help_menu.addAction(act_report)

        act_feedback = QAction(icons.get_icon(Icons.TRANSFER_ARROWS), "Send Feedback", self)
        act_feedback.triggered.connect(self._send_feedback)
        help_menu.addAction(act_feedback)

        help_menu.addSeparator()

        act_license = QAction(icons.get_icon(Icons.LOCK), "License", self)
        act_license.triggered.connect(self._show_license)
        help_menu.addAction(act_license)

        act_changelog = QAction(icons.get_icon(Icons.HISTORY), "Changelog", self)
        act_changelog.triggered.connect(self._show_changelog)
        help_menu.addAction(act_changelog)

        self._menu_actions = {
            "start_selected": act_start,
            "pause_selected": act_pause,
            "cancel_selected": act_cancel,
            "remove_selected": act_remove,
            "move_top": act_move_top,
            "move_up": act_move_up,
            "move_down": act_move_down,
            "move_bottom": act_move_bottom,
        }

        self._setup_context_menus()

        self._update_menu_states()

    def _update_recent_files(self, recent_menu):
        """Update recent files submenu with recently downloaded files."""
        recent_menu.clear()

        from config import settings as app_settings

        recent_files = app_settings.get_recent_files()

        if not recent_files:
            no_recent = QAction("No recent files", self)
            no_recent.setEnabled(False)
            recent_menu.addAction(no_recent)
        else:
            for file_path in recent_files[:10]:
                action = QAction(file_path, self)
                action.triggered.connect(
                    lambda checked, path=file_path: self._open_recent_file(path)
                )
                recent_menu.addAction(action)

            recent_menu.addSeparator()
            clear_recent = QAction("Clear Recent Files", self)
            clear_recent.triggered.connect(self._clear_recent_files)
            recent_menu.addAction(clear_recent)

    def _setup_context_menus(self):
        """Setup context menus for different UI areas."""

        self.category_panel.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.category_panel.customContextMenuRequested.connect(self._show_category_context_menu)

        self.speed_graph.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.speed_graph.customContextMenuRequested.connect(self._show_graph_context_menu)

    def _show_download_context_menu(self, position):
        """Show context menu for download table."""
        menu = QMenu(self)

        if self.download_table.selectedIndexes():
            menu.addAction(self._menu_actions["start_selected"])
            menu.addAction(self._menu_actions["pause_selected"])
            menu.addAction(self._menu_actions["cancel_selected"])
            menu.addAction(self._menu_actions["remove_selected"])
            menu.addSeparator()
            menu.addAction(self._menu_actions["move_top"])
            menu.addAction(self._menu_actions["move_up"])
            menu.addAction(self._menu_actions["move_down"])
            menu.addAction(self._menu_actions["move_bottom"])
        else:
            act_add = QAction("Add URL...", self)
            act_add.triggered.connect(self._open_add_download)
            menu.addAction(act_add)

            act_batch = QAction("Batch Download...", self)
            act_batch.triggered.connect(self._open_batch)
            menu.addAction(act_batch)

        menu.exec(self.download_table.mapToGlobal(position))

    def _show_category_context_menu(self, position):
        """Show context menu for category panel."""
        menu = QMenu(self)

        act_add_category = QAction("Add Category...", self)
        act_add_category.triggered.connect(self._add_category)
        menu.addAction(act_add_category)

        act_edit_category = QAction("Edit Category...", self)
        act_edit_category.triggered.connect(self._edit_category)
        menu.addAction(act_edit_category)

        menu.exec(self.category_panel.mapToGlobal(position))

    def _show_graph_context_menu(self, position):
        """Show context menu for speed graph."""
        menu = QMenu(self)

        act_clear_graph = QAction("Clear Graph", self)
        act_clear_graph.triggered.connect(self._clear_speed_graph)
        menu.addAction(act_clear_graph)

        act_export_graph = QAction("Export Graph...", self)
        act_export_graph.triggered.connect(self._export_speed_graph)
        menu.addAction(act_export_graph)

        menu.exec(self.speed_graph.mapToGlobal(position))

    def _update_menu_states(self):
        """Update menu item states based on current selection and application state."""
        has_selection = bool(self.download_table.selectedIndexes())

        if hasattr(self, "_menu_actions"):
            self._menu_actions["start_selected"].setEnabled(has_selection)
            self._menu_actions["pause_selected"].setEnabled(has_selection)
            self._menu_actions["cancel_selected"].setEnabled(has_selection)
            self._menu_actions["remove_selected"].setEnabled(has_selection)
            self._menu_actions["move_top"].setEnabled(has_selection)
            self._menu_actions["move_up"].setEnabled(has_selection)
            self._menu_actions["move_down"].setEnabled(has_selection)
            self._menu_actions["move_bottom"].setEnabled(has_selection)

    def _open_recent_file(self, file_path):
        """Open a recent file."""
        from PyQt6.QtGui import QDesktopServices
        from PyQt6.QtCore import QUrl

        QDesktopServices.openUrl(QUrl.fromLocalFile(file_path))

    def _clear_recent_files(self):
        """Clear recent files list."""
        pass

    def _add_category(self):
        """Add a new category."""
        pass

    def _edit_category(self):
        """Edit selected category."""
        pass

    def _clear_speed_graph(self):
        """Clear the speed graph."""
        self.speed_graph.clear()

    def _export_speed_graph(self):
        """Export speed graph data."""
        pass

    def _setup_tray(self):
        self.tray_manager = SystemTrayManager(self)
        self.tray_manager.show_window_requested.connect(self._restore_from_tray)
        self.tray_manager.quit_requested.connect(self._force_quit_from_tray)
        self.tray_manager.add_url_requested.connect(
            lambda: self._open_add_download(
                "", detached=(not self.isVisible() or self.isMinimized())
            )
        )
        self.tray_manager.pause_all_requested.connect(self._pause_all)
        self.tray_manager.resume_all_requested.connect(self._resume_all)
        self.tray_manager.show_downloads_requested.connect(self._show_downloads_window)

        self._downloads_window = None

    def _force_quit_from_tray(self):
        self._force_quit = True
        self.close()

    def start_minimized_to_tray(self):
        """Keep the main window hidden on startup while tray & background capture stay active."""
        try:
            self.tray_manager.tray_icon.show()
        except Exception:
            pass
        self.hide()

    def _show_downloads_window(self):
        if self._downloads_window is None or not self._downloads_window.isVisible():
            self._downloads_window = DownloadsWindow(self, self._bridge)
        self._downloads_window.show()
        self._downloads_window.raise_()
        self._downloads_window.activateWindow()

    @asyncSlot()
    async def _pause_all(self):
        await self._queue.pause_all()
        self._bridge.tasks_changed.emit()

    @asyncSlot()
    async def _resume_all(self):
        await self._queue.resume_all()
        self._bridge.tasks_changed.emit()

    def _restore_from_tray(self):
        self.showNormal()
        self.show()
        self.activateWindow()
        self.raise_()

    def _update_window_state(self):
        """Update window state indicator and title."""
        if self.isMaximized():
            self.state_indicator.setStyleSheet("""
                QLabel {
                    background: #28c840;
                    border: 1px solid #28c840;
                    border-radius: 2px;
                }
            """)
            self.title_label.setText("Spider Manager - Maximized")
        else:
            self.state_indicator.setStyleSheet("""
                QLabel {
                    background: transparent;
                    border: 1px solid #30363d;
                    border-radius: 2px;
                }
            """)
            self.title_label.setText("Spider Manager")

    def _update_title_context(self, context=""):
        """Update title bar with context information."""
        if context:
            self.title_label.setText(f"Spider Manager - {context}")
        else:
            self.title_label.setText("Spider Manager")

    def _wire_toolbar(self):
        t = self.toolbar
        t.action_add_url.triggered.connect(self._open_add_download)
        t.action_batch.triggered.connect(self._open_batch)
        t.action_resume.triggered.connect(self._resume_selected)
        t.action_pause.triggered.connect(self._pause_selected)
        t.action_cancel.triggered.connect(self._cancel_selected)
        t.action_delete.triggered.connect(self._remove_selected)
        t.action_open_folder.triggered.connect(self._open_selected_folder)
        t.action_settings.triggered.connect(self._open_preferences)

    def _selected_task_id(self) -> str | None:
        indexes = self.download_table.selectionModel().selectedRows()
        if not indexes:
            return None
        row = indexes[0].row()
        task = self.download_table.download_model.task_at_row(row)
        return task.id if task else None

    def _open_add_download(self, initial_url: str | bool = "", detached: bool = False):
        if isinstance(initial_url, bool):
            initial_url = ""

        def _launch() -> None:
            try:
                asyncio.get_running_loop().create_task(
                    self._handle_new_download(initial_url, detached=detached)
                )
            except RuntimeError:
                pass

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            try:
                asyncio.get_event_loop_policy().get_event_loop().call_soon(_launch)
            except RuntimeError:
                pass
            return
        _launch()

    def _open_torrent_file(self):
        from config.settings import get_download_directory

        fpath, _ = QFileDialog.getOpenFileName(
            self,
            "Open .torrent File",
            get_download_directory(),
            "Torrent Files (*.torrent);;All Files (*)",
        )
        if fpath:
            self._open_add_download(fpath)

    async def _handle_new_download(self, url: str, detached: bool = False):
        dlg_parent = None if detached else self
        if not url:
            from ui.dialogs.add_download import AddDownloadDialog

            add_dlg = AddDownloadDialog(dlg_parent, self._engine, self._queue, self._bridge)
            if await asyncWrap(add_dlg.exec) == AddDownloadDialog.DialogCode.Accepted:
                added_task = getattr(add_dlg, "added_task", None)
                if added_task and getattr(added_task, "download_mode", "") == "torrent":
                    prog_dlg = DownloadProgressDialog(
                        dlg_parent, added_task, self._bridge, self._queue
                    )
                    prog_dlg.speed_limit_changed.connect(self._engine.set_speed_limit)
                    self._show_progress_dialog(prog_dlg, detached=detached)
            return

        try:
            from core.protocol_handler import is_torrent_or_magnet_url, normalize_url
            from plugins.yt_dlp_plugin import YtDlpPlugin
            from plugins.torrent_plugin import TorrentPlugin, parse_magnet_uri_basic
            from plugins.browser_extension import ExtensionIPCHandler
            from plugins.plugin_base import PluginContext

            if is_sandbox_url(url):
                await asyncWrap(
                    FramelessMessageBox.warning,
                    dlg_parent,
                    "Unsupported Sandbox Link",
                    sandbox_explanation_message(url),
                )
                return

            try:
                url = normalize_url(url)
            except SandboxResourceError as sb_err:
                await asyncWrap(
                    FramelessMessageBox.warning,
                    dlg_parent,
                    "Unsupported Sandbox Link",
                    str(sb_err),
                )
                return
            except Exception:
                url = url.strip()

            url_lower = url.lower()
            is_magnet = url_lower.startswith("magnet:")
            is_torrent = is_torrent_or_magnet_url(url)
            is_streaming = ExtensionIPCHandler.is_streaming_url(
                url
            ) or YtDlpPlugin.is_streaming_url(url)

            from utils.logger import get_logger

            log = get_logger(__name__)
            log.debug(
                "[NewDownload] url=%r is_magnet=%s is_torrent=%s is_streaming=%s",
                url,
                is_magnet,
                is_torrent,
                is_streaming,
            )

            # Detect magnet/torrent URLs (including local .torrent files & bare info-hashes) and route to torrent handler
            if is_magnet or is_torrent:
                torrent_info = {}
                probed_name = "torrent_download"
                probed_size = 0
                if is_magnet:
                    basic = parse_magnet_uri_basic(url)
                    torrent_info = {
                        "info_hash": basic.get("info_hash", ""),
                        "trackers": list(basic.get("tr", [])),
                        "name": basic.get("dn", ""),
                    }
                    log.debug("[TorrentRoute] magnet parsed: %s", torrent_info)
                    if basic.get("dn"):
                        probed_name = basic["dn"]
                    elif basic.get("info_hash"):
                        probed_name = f"magnet_{basic['info_hash'][:12]}"
                else:
                    try:
                        t_plugin = TorrentPlugin()
                        ctx = PluginContext.from_settings()
                        meta = await asyncio.wait_for(t_plugin.get_metadata(url, ctx), timeout=6.0)
                        log.debug(
                            "[NewDownload] torrent metadata: %s",
                            (
                                {
                                    k: (len(v) if isinstance(v, list) else v)
                                    for k, v in (meta or {}).items()
                                    if k != "files"
                                }
                                | {"files": len((meta or {}).get("files") or [])}
                                if meta
                                else None
                            ),
                        )
                        if meta:
                            torrent_info = dict(meta)
                            if meta.get("name"):
                                probed_name = meta["name"]
                            if meta.get("size"):
                                probed_size = int(meta["size"])
                    except Exception:
                        pass

                dlg = DownloadFileInfoDialog(
                    dlg_parent,
                    url,
                    probed_name,
                    probed_size,
                    category="Torrents",
                    stream_type="magnet" if is_magnet else "torrent",
                    torrent_info=torrent_info,
                )
                if await asyncWrap(dlg.exec) == DownloadFileInfoDialog.DialogCode.Accepted:
                    info = dlg.get_info()
                    protocol_options = info.get("protocol_options") or getattr(
                        dlg, "protocol_options", None
                    )
                    await self._handle_torrent_download_with_queue(
                        url,
                        info["filename"],
                        info["save_path"],
                        "",
                        {},
                        protocol_options=protocol_options,
                        selected_files=info.get("selected_files"),
                        torrent_info=info.get("torrent_info") or torrent_info,
                        total_size=info.get("size_bytes", probed_size),
                        detached=detached,
                    )
                return

            plugin = YtDlpPlugin()
            can_handle = plugin.can_handle(url)
            is_youtube = YtDlpPlugin.is_youtube_url(url)

            if is_youtube or is_streaming or can_handle:
                probed_name = "video_download"
                probed_size = 0
                probed_formats = []
                probed_subtitles = []
                probed_stream_type = "youtube" if is_youtube else ""
                probed_manifest_url = ""
                probed_duration = 0.0
                try:
                    from plugins.plugin_base import PluginContext

                    ctx = PluginContext.from_settings()
                    res = await asyncio.wait_for(plugin.process(url, ctx), timeout=12.0)
                    if res.filename:
                        probed_name = res.filename
                    if res.size and res.size > 0:
                        probed_size = int(res.size)
                    probed_formats = list(res.all_formats or [])
                    if getattr(res, "subtitles", None):
                        raw_subs = res.subtitles
                        if isinstance(raw_subs, dict):
                            probed_subtitles = [
                                {"lang": str(k), "url": str(v), "label": str(k)}
                                for k, v in raw_subs.items()
                                if v
                            ]
                        elif isinstance(raw_subs, list):
                            probed_subtitles = list(raw_subs)
                    probed_stream_type = res.stream_type or probed_stream_type or "ytdlp"
                    probed_manifest_url = res.stream_manifest_url or ""
                    probed_duration = float(res.duration_sec or 0.0)
                except Exception:
                    pass
                dlg = DownloadFileInfoDialog(
                    dlg_parent,
                    url,
                    probed_name,
                    probed_size,
                    category="Video",
                    stream_type=probed_stream_type,
                    formats=probed_formats,
                    duration_sec=probed_duration,
                    subtitles=probed_subtitles,
                )
                if await asyncWrap(dlg.exec) == DownloadFileInfoDialog.DialogCode.Accepted:
                    info = dlg.get_info()
                    await self._handle_streaming_download_with_queue(
                        url,
                        info["filename"],
                        info["save_path"],
                        "",
                        {},
                        total_size=probed_size,
                        preferred_quality=info.get("selected_quality", ""),
                        selected_format_id=info.get("selected_format_id", ""),
                        stream_manifest_url=probed_manifest_url,
                        stream_type=probed_stream_type,
                        embed_subtitles=info.get("embed_subtitles"),
                        subtitles=info.get("subtitles") or probed_subtitles,
                        subtitle_langs=info.get("subtitle_langs"),
                        detached=detached,
                    )
                return

            acq_headers: dict = {}
            acq_cookies: list = []
            acq_checksum = ""
            try:
                acq = await self._engine.acquire(url, AcquisitionContext(provenance="manual"))
                if acq.resolved_url:
                    url = acq.resolved_url
                acq_headers = dict(acq.headers or {})
                acq_cookies = list(acq.cookie_records or [])
                acq_checksum = str(acq.expected_checksum or "")
            except AcquisitionError as acq_err:
                if acq_err.category == FailureCategory.EXPORT_REQUIRED and acq_err.suggestion_url:
                    choice = await asyncWrap(
                        FramelessMessageBox.question,
                        dlg_parent,
                        "Export / Archive Available",
                        f"{acq_err}\n\nDownload archive instead?\n{acq_err.suggestion_url}",
                    )
                    if choice == FramelessMessageBox.StandardButton.Yes:
                        url = acq_err.suggestion_url
                    else:
                        return
                else:
                    await asyncWrap(
                        FramelessMessageBox.warning,
                        dlg_parent,
                        "Download Cannot Proceed",
                        str(acq_err),
                    )
                    return

            meta = await self._engine.probe(
                url, headers=acq_headers or None, cookie_records=acq_cookies or None
            )
            filename = meta.get("filename", "download")
            size = int(meta.get("size", 0))
            ctype = (meta.get("content_type") or "").lower()
            is_probed_torrent = (
                bool(meta.get("is_torrent"))
                or "bittorrent" in ctype
                or filename.lower().endswith(".torrent")
            )

            if is_probed_torrent:
                torrent_info = dict(meta.get("torrent_info") or {})
                dlg = DownloadFileInfoDialog(
                    dlg_parent,
                    url,
                    torrent_info.get("name") or filename,
                    int(torrent_info.get("size") or size),
                    category="Torrents",
                    stream_type="torrent",
                    torrent_info=torrent_info,
                )
                if await asyncWrap(dlg.exec) == DownloadFileInfoDialog.DialogCode.Accepted:
                    info = dlg.get_info()
                    protocol_options = info.get("protocol_options") or getattr(
                        dlg, "protocol_options", None
                    )
                    await self._handle_torrent_download_with_queue(
                        url,
                        info["filename"],
                        info["save_path"],
                        "",
                        {},
                        protocol_options=protocol_options,
                        selected_files=info.get("selected_files"),
                        torrent_info=info.get("torrent_info") or torrent_info,
                        total_size=info.get("size_bytes", size),
                        detached=detached,
                    )
                return

            dlg = DownloadFileInfoDialog(dlg_parent, url, filename, size)
            if await asyncWrap(dlg.exec) == DownloadFileInfoDialog.DialogCode.Accepted:
                info = dlg.get_info()
                task = self._queue.create_task(
                    url=url,
                    filename=info["filename"],
                    save_path=info["save_path"],
                    category=info["category"],
                )

                task.total_size = size
                task.accepts_ranges = bool(meta.get("accepts_ranges", True))
                if meta.get("is_ed2k") or url.lower().startswith("ed2k://"):
                    task.download_mode = "ed2k"
                elif meta.get("is_ftp") or url.lower().startswith(("ftp://", "ftps://")):
                    task.download_mode = "ftp"
                if meta.get("original_url"):
                    task.original_url = meta["original_url"]
                    task.url = meta.get("url") or url
                if meta.get("expected_checksum") or acq_checksum:
                    task.expected_checksum = str(meta.get("expected_checksum") or acq_checksum)
                if acq_cookies:
                    task.cookie_records = acq_cookies
                merged_h = dict(task.headers or {})
                merged_h.update(acq_headers)
                if meta.get("lfs_headers") and isinstance(meta["lfs_headers"], dict):
                    merged_h.update(meta["lfs_headers"])
                if merged_h:
                    task.headers = merged_h

                def _pc(t):
                    self._bridge.task_progress.emit(t.id)

                def _sc(t):
                    self._bridge.tasks_changed.emit()
                    self._bridge.stats_changed.emit()

                task.progress_callback = _pc
                task.state_callback = _sc

                await self._queue.add(task)
                self._bridge.tasks_changed.emit()

                prog_dlg = DownloadProgressDialog(dlg_parent, task, self._bridge, self._queue)

                prog_dlg.speed_limit_changed.connect(self._engine.set_speed_limit)

                self._show_progress_dialog(prog_dlg, detached=detached)

        except (
            AuthenticationRequiredError,
            SandboxResourceError,
            GitHubAdapterError,
            AcquisitionError,
        ) as e:
            await asyncWrap(
                FramelessMessageBox.warning,
                dlg_parent,
                "Download Cannot Proceed",
                redact_text(str(e)),
            )
        except Exception as e:
            await asyncWrap(
                FramelessMessageBox.warning,
                dlg_parent,
                "Error",
                f"Failed to probe URL ({redact_url(url)}): {redact_text(str(e))}",
            )

    def _on_clipboard_url(self, url: str):
        if self._is_site_ignored(url):
            return
        self._open_add_download(initial_url=url, detached=True)

    def _on_intercepted_download(self, download_info: dict):
        """Handle download intercepted from browser extension."""
        # Emit signal instead of creating task directly to avoid async conflicts
        self.intercepted_download.emit(download_info)

    @pyqtSlot(dict)
    def _on_intercepted_download_slot(self, download_info: dict):
        """Slot for handling intercepted downloads from browser extension."""
        from utils.logger import get_logger

        get_logger(__name__).info(
            f"Intercepted download received: url={redact_url(str(download_info.get('url') or ''))[:200]!r} "
            f"filename={download_info.get('filename')!r} "
            f"stream_type={download_info.get('stream_type')!r} "
            f"download_mode={download_info.get('download_mode')!r}"
        )
        url = str(download_info.get("url") or "")
        filename = str(download_info.get("filename") or "")
        referrer = str(download_info.get("referrer") or "")
        save_path = str(download_info.get("save_path") or "")
        headers = dict(download_info.get("headers") or {})
        is_streaming = bool(download_info.get("is_streaming", False))
        hls_info = download_info.get("hls_info")
        video_info = download_info.get("video_info")
        extra_meta = {
            "selected_quality": download_info.get("selected_quality", ""),
            "selected_format_id": download_info.get("selected_format_id", ""),
            "stream_manifest_url": download_info.get("stream_manifest_url", ""),
            "stream_type": download_info.get("stream_type", ""),
            "download_mode": download_info.get("download_mode", ""),
            "source_user_agent": download_info.get("source_user_agent", ""),
            "is_torrent": bool(download_info.get("is_torrent", False)),
            "magnet_meta": download_info.get("magnet_meta") or {},
            "cookie_records": list(download_info.get("cookie_records") or []),
            "staged_blob_path": str(download_info.get("staged_blob_path") or ""),
            "expected_checksum": str(download_info.get("expected_checksum") or ""),
            "total_size": int(download_info.get("total_size") or 0),
            "subtitles": list(download_info.get("subtitles") or []),
            "subtitle_langs": list(download_info.get("subtitle_langs") or []),
            "embed_subtitles": download_info.get("embed_subtitles"),
        }

        # Use ensure_future to schedule the async task
        asyncio.ensure_future(
            self._handle_intercepted_download(
                url,
                filename,
                save_path,
                referrer,
                headers,
                is_streaming,
                hls_info if isinstance(hls_info, dict) else None,
                video_info if isinstance(video_info, dict) else None,
                extra_meta,
            )
        )

    def _on_batch_intercepted(self, batch_info: dict):
        """Handle batch link grab triggered from browser extension."""
        self.batch_intercepted.emit(batch_info)

    @pyqtSlot(dict)
    def _on_batch_intercepted_slot(self, batch_info: dict):
        urls = [str(u).strip() for u in (batch_info.get("urls") or []) if str(u).strip()]
        if not urls:
            return
        self._restore_from_tray()
        dlg = BatchDownloadDialog(self, self._engine, self._queue, self._bridge)
        dlg.set_urls(urls)
        dlg.exec()

    @staticmethod
    def _is_site_ignored(url: str, referrer: str = "") -> bool:
        raw_rules = (app_settings.get_ignore_sites() or "").strip()
        if not raw_rules:
            return False
        rules = [
            tok.strip().lower().lstrip(".")
            for tok in raw_rules.replace(",", "\n").splitlines()
            if tok.strip()
        ]
        if not rules:
            return False
        for candidate in (url, referrer):
            if not candidate:
                continue
            try:
                host = (urlparse(candidate).hostname or "").lower()
            except Exception:
                host = ""
            if not host:
                continue
            for rule in rules:
                if "*" in rule:
                    if fnmatch.fnmatch(host, rule):
                        return True
                elif host == rule or host.endswith("." + rule):
                    return True
        return False

    async def _handle_intercepted_download(
        self,
        url: str,
        filename: str,
        save_path: str,
        referrer: str,
        headers: dict,
        is_streaming: bool = False,
        hls_info: dict | None = None,
        video_info: dict | None = None,
        extra_meta: dict | None = None,
    ):
        """Handle intercepted download by showing dialog and adding to queue."""
        try:
            from plugins.yt_dlp_plugin import YtDlpPlugin
            from plugins.ftp_plugin import FTPPlugin
            from plugins.torrent_plugin import TorrentPlugin
            from utils.logger import get_logger

            log = get_logger(__name__)

            from core.protocol_handler import is_torrent_or_magnet_url, normalize_url

            extra_meta = extra_meta or {}
            if is_sandbox_url(url):
                await asyncWrap(
                    FramelessMessageBox.warning,
                    None,
                    "Unsupported Sandbox Link",
                    sandbox_explanation_message(url),
                )
                return

            if self._is_site_ignored(url, referrer):
                log.info(
                    f"Skipping intercepted download from ignored site: {redact_url(url)[:160]!r}"
                )
                return

            if extra_meta.get("download_mode") == "blob_staged" and extra_meta.get(
                "staged_blob_path"
            ):
                staged_path = str(extra_meta.get("staged_blob_path") or "")
                blob_size = int(extra_meta.get("total_size") or 0)
                dlg = DownloadFileInfoDialog(
                    None,
                    url or "blob:transfer",
                    filename or "download",
                    blob_size,
                )
                if await asyncWrap(dlg.exec) == DownloadFileInfoDialog.DialogCode.Accepted:
                    info = dlg.get_info()
                    task = self._queue.create_task(
                        url=url or "blob:transfer",
                        filename=info["filename"],
                        save_path=info["save_path"],
                        category=info["category"],
                        referrer=referrer,
                        headers={},
                    )
                    task.download_mode = "blob_staged"
                    task.staged_blob_path = staged_path
                    task.expected_checksum = str(extra_meta.get("expected_checksum") or "")
                    task.total_size = blob_size

                    def _pc_blob(t):
                        self._bridge.task_progress.emit(t.id)

                    def _sc_blob(t):
                        self._bridge.tasks_changed.emit()
                        self._bridge.stats_changed.emit()

                    task.progress_callback = _pc_blob
                    task.state_callback = _sc_blob
                    await self._queue.add(task)
                    self._bridge.tasks_changed.emit()
                    prog_dlg = DownloadProgressDialog(None, task, self._bridge, self._queue)
                    prog_dlg.speed_limit_changed.connect(self._engine.set_speed_limit)
                    self._show_progress_dialog(prog_dlg, detached=True)
                else:
                    try:
                        Path(staged_path).unlink(missing_ok=True)
                    except OSError:
                        pass
                return

            try:
                url = normalize_url(url)
            except SandboxResourceError as sb_err:
                await asyncWrap(
                    FramelessMessageBox.warning,
                    None,
                    "Unsupported Sandbox Link",
                    str(sb_err),
                )
                return
            except Exception:
                url = url.strip()

            # Check URL type
            url_lower = url.lower()
            url_path_lower = url_lower.split("#", 1)[0].split("?", 1)[0]
            is_youtube = "youtube.com" in url_lower or "youtu.be" in url_lower
            is_ftp = url_lower.startswith("ftp://") or url_lower.startswith("ftps://")
            is_torrent_file_over_http = url_path_lower.endswith(
                ".torrent"
            ) and url_lower.startswith(("http://", "https://"))
            is_local_torrent = is_torrent_or_magnet_url(url) and not url_lower.startswith(
                ("http://", "https://", "magnet:", "torrent:")
            )
            is_magnet = url_lower.startswith("magnet:")
            is_true_torrent = url_lower.startswith("torrent:")
            is_torrent_flagged = (
                bool(extra_meta.get("is_torrent"))
                or extra_meta.get("download_mode") == "torrent"
                or extra_meta.get("stream_type") in ("magnet", "torrent")
            )

            log.info(
                f"URL type detection: is_youtube={is_youtube}, is_ftp={is_ftp}, "
                f"is_torrent_file_over_http={is_torrent_file_over_http}, is_magnet={is_magnet}, is_true_torrent={is_true_torrent}"
            )

            # Check if plugins can handle
            yt_plugin = YtDlpPlugin()
            ftp_plugin = FTPPlugin()
            torrent_plugin = TorrentPlugin()

            yt_can_handle = yt_plugin.can_handle(url)
            ftp_can_handle = ftp_plugin.can_handle(url)
            torrent_can_handle = torrent_plugin.can_handle(url)

            log.info(
                f"Plugin can_handle: yt={yt_can_handle}, ftp={ftp_can_handle}, torrent={torrent_can_handle}"
            )

            # Handle magnet / .torrent / BitTorrent downloads before streaming fallback
            if (
                is_magnet
                or is_true_torrent
                or is_torrent_file_over_http
                or is_local_torrent
                or is_torrent_flagged
                or torrent_can_handle
            ):
                log.info("Routing to torrent/magnet download handler")
                from plugins.torrent_plugin import parse_magnet_uri_basic
                from plugins.plugin_base import PluginContext

                torrent_info = {}
                probed_name = filename or "torrent_download"
                probed_size = 0
                if is_magnet:
                    basic = parse_magnet_uri_basic(url)
                    torrent_info = {
                        "info_hash": basic.get("info_hash", ""),
                        "trackers": list(basic.get("tr", [])),
                        "name": basic.get("dn", ""),
                    }
                    log.debug("[TorrentRoute] magnet parsed: %s", torrent_info)
                    if basic.get("dn") and (
                        not filename or filename in ("download", "torrent_download")
                    ):
                        probed_name = basic["dn"]
                    elif basic.get("info_hash") and (
                        not filename or filename in ("download", "torrent_download")
                    ):
                        probed_name = f"magnet_{basic['info_hash'][:12]}"
                else:
                    try:
                        ctx = PluginContext.from_settings()
                        ctx.extra = {"headers": headers or {}, "referrer": referrer or ""}
                        meta = await asyncio.wait_for(
                            torrent_plugin.get_metadata(url, ctx), timeout=6.0
                        )
                        log.debug(
                            "[Intercepted] torrent metadata: %s",
                            (
                                {
                                    k: (len(v) if isinstance(v, list) else v)
                                    for k, v in (meta or {}).items()
                                    if k != "files"
                                }
                                | {"files": len((meta or {}).get("files") or [])}
                                if meta
                                else None
                            ),
                        )
                        if meta:
                            torrent_info = dict(meta)
                            if meta.get("name") and (
                                not filename or filename in ("download", "torrent_download")
                            ):
                                probed_name = meta["name"]
                            if meta.get("size"):
                                probed_size = int(meta["size"])
                    except Exception:
                        pass

                dlg = DownloadFileInfoDialog(
                    None,
                    url,
                    probed_name,
                    probed_size,
                    category="Torrents",
                    stream_type="magnet" if is_magnet else "torrent",
                    torrent_info=torrent_info,
                )
                if await asyncWrap(dlg.exec) == DownloadFileInfoDialog.DialogCode.Accepted:
                    info = dlg.get_info()
                    protocol_options = info.get("protocol_options") or getattr(
                        dlg, "protocol_options", None
                    )
                    await self._handle_torrent_download_with_queue(
                        url,
                        info["filename"],
                        info["save_path"],
                        referrer,
                        headers,
                        protocol_options=protocol_options,
                        selected_files=info.get("selected_files"),
                        torrent_info=info.get("torrent_info") or torrent_info,
                        total_size=info.get("size_bytes", probed_size),
                        detached=True,
                    )
                return

            # Handle streaming/video downloads
            if is_youtube or is_streaming or hls_info or video_info or yt_can_handle:
                log.info("Routing to streaming/video download handler")
                probed_name = filename or "video_download"
                probed_size = 0
                probed_formats = []
                probed_subtitles = list(extra_meta.get("subtitles") or [])
                if isinstance(hls_info, dict):
                    if hls_info.get("variants"):
                        probed_formats = list(hls_info["variants"])
                    if hls_info.get("subtitles") and not probed_subtitles:
                        probed_subtitles.extend(hls_info["subtitles"])
                elif isinstance(video_info, dict):
                    probed_formats = list(
                        video_info.get("variants") or video_info.get("qualities") or []
                    )
                    if video_info.get("subtitles") and not probed_subtitles:
                        probed_subtitles.extend(video_info["subtitles"])
                probed_stream_type = extra_meta.get("stream_type") or (
                    "youtube" if is_youtube else ("hls" if hls_info else "")
                )
                probed_manifest_url = extra_meta.get("stream_manifest_url") or ""
                probed_duration = 0.0
                if not filename or filename == "video_download" or not probed_formats:
                    try:
                        from plugins.plugin_base import PluginContext

                        ctx = PluginContext.from_settings()
                        ctx.extra = {"headers": headers or {}, "referrer": referrer or ""}
                        res = await asyncio.wait_for(yt_plugin.process(url, ctx), timeout=10.0)
                        if res.filename and (not filename or filename == "video_download"):
                            probed_name = res.filename
                        if res.size and res.size > 0:
                            probed_size = int(res.size)
                        if res.all_formats and not probed_formats:
                            probed_formats = list(res.all_formats)
                        if getattr(res, "subtitles", None) and not probed_subtitles:
                            raw_subs = res.subtitles
                            if isinstance(raw_subs, dict):
                                probed_subtitles = [
                                    {"lang": str(k), "url": str(v), "label": str(k)}
                                    for k, v in raw_subs.items()
                                    if v
                                ]
                            elif isinstance(raw_subs, list):
                                probed_subtitles = list(raw_subs)
                        if res.stream_type and not probed_stream_type:
                            probed_stream_type = res.stream_type
                        if res.stream_manifest_url and not probed_manifest_url:
                            probed_manifest_url = res.stream_manifest_url
                        probed_duration = float(res.duration_sec or 0.0)
                    except Exception:
                        pass
                dlg = DownloadFileInfoDialog(
                    None,
                    url,
                    probed_name,
                    probed_size,
                    category="Video",
                    stream_type=probed_stream_type,
                    formats=probed_formats,
                    duration_sec=probed_duration,
                    selected_quality=extra_meta.get("selected_quality", ""),
                    subtitles=probed_subtitles,
                    selected_format_id=extra_meta.get("selected_format_id", ""),
                    embed_subtitles=extra_meta.get("embed_subtitles"),
                )
                if await asyncWrap(dlg.exec) == DownloadFileInfoDialog.DialogCode.Accepted:
                    info = dlg.get_info()
                    await self._handle_streaming_download_with_queue(
                        url,
                        info["filename"],
                        info["save_path"],
                        referrer,
                        headers,
                        hls_info,
                        video_info,
                        total_size=probed_size,
                        preferred_quality=info.get("selected_quality")
                        or extra_meta.get("selected_quality", ""),
                        selected_format_id=info.get("selected_format_id")
                        or extra_meta.get("selected_format_id", ""),
                        stream_manifest_url=probed_manifest_url,
                        stream_type=probed_stream_type,
                        download_mode=extra_meta.get("download_mode", ""),
                        source_user_agent=extra_meta.get("source_user_agent", ""),
                        cookie_records=extra_meta.get("cookie_records"),
                        embed_subtitles=info.get("embed_subtitles"),
                        subtitles=info.get("subtitles") or probed_subtitles,
                        subtitle_langs=info.get("subtitle_langs")
                        or extra_meta.get("subtitle_langs"),
                        detached=True,
                    )
                return

            # Handle FTP or eD2k downloads
            if is_ftp or ftp_can_handle:
                log.info("Routing to FTP download handler")
                dlg = DownloadFileInfoDialog(None, url, filename or "ftp_download", 0)
                if await asyncWrap(dlg.exec) == DownloadFileInfoDialog.DialogCode.Accepted:
                    info = dlg.get_info()
                    await self._handle_plugin_download(
                        url,
                        info["filename"],
                        info["save_path"],
                        referrer,
                        headers,
                        "ftp",
                        info["category"],
                        cookie_records=extra_meta.get("cookie_records"),
                        detached=True,
                    )
                return

            if url_lower.startswith("ed2k://"):
                log.info("Routing to eD2k download handler")
                from plugins.ed2k_plugin import parse_ed2k_uri

                ed2k_size = 0
                ed2k_name = filename or "ed2k_download"
                try:
                    ed2k_meta = parse_ed2k_uri(url)
                    ed2k_size = int(ed2k_meta.get("size") or 0)
                    ed2k_name = ed2k_meta.get("filename") or ed2k_name
                except Exception:
                    pass
                dlg = DownloadFileInfoDialog(None, url, ed2k_name, ed2k_size)
                if await asyncWrap(dlg.exec) == DownloadFileInfoDialog.DialogCode.Accepted:
                    info = dlg.get_info()
                    await self._handle_plugin_download(
                        url,
                        info["filename"],
                        info["save_path"],
                        referrer,
                        headers,
                        "ed2k",
                        info["category"],
                        cookie_records=extra_meta.get("cookie_records"),
                        detached=True,
                    )
                return

            try:
                acq = await self._engine.acquire(
                    url,
                    AcquisitionContext(
                        provenance="browser_extension",
                        referrer=referrer,
                        filename_hint=filename,
                        headers=dict(headers or {}),
                        cookie_records=list(extra_meta.get("cookie_records") or []),
                        expected_checksum=str(extra_meta.get("expected_checksum") or ""),
                    ),
                )
                if acq.resolved_url:
                    url = acq.resolved_url
                if acq.filename and (
                    not filename or filename in ("download", "index.html", "index.htm")
                ):
                    filename = acq.filename
                if acq.headers:
                    headers = dict(acq.headers)
                if acq.cookie_records:
                    extra_meta["cookie_records"] = acq.cookie_records
                if acq.expected_checksum and not extra_meta.get("expected_checksum"):
                    extra_meta["expected_checksum"] = acq.expected_checksum
            except AcquisitionError as acq_err:
                if acq_err.category == FailureCategory.EXPORT_REQUIRED and acq_err.suggestion_url:
                    choice = await asyncWrap(
                        FramelessMessageBox.question,
                        None,
                        "Export / Archive Available",
                        f"{acq_err}\n\nDownload archive instead?\n{acq_err.suggestion_url}",
                    )
                    if choice == FramelessMessageBox.StandardButton.Yes:
                        url = acq_err.suggestion_url
                        filename = Path(acq_err.suggestion_url).name or filename
                    else:
                        return
                else:
                    await asyncWrap(
                        FramelessMessageBox.warning,
                        None,
                        "Download Cannot Proceed",
                        str(acq_err),
                    )
                    return

            # Handle direct HTTP downloads
            log.info("Routing to direct HTTP download handler")
            await self._handle_direct_download(
                url,
                filename,
                save_path,
                referrer,
                headers,
                cookie_records=extra_meta.get("cookie_records"),
                expected_checksum=str(extra_meta.get("expected_checksum") or ""),
                known_size=int(extra_meta.get("total_size") or 0),
                detached=True,
                instant_dialog=True,
            )

        except Exception as e:
            await asyncWrap(
                FramelessMessageBox.warning,
                None,
                "Error",
                f"Failed to handle intercepted download: {redact_text(str(e))}",
            )

    async def _handle_plugin_download(
        self,
        url: str,
        filename: str,
        save_path: str,
        referrer: str,
        headers: dict,
        protocol: str,
        category: str | None = None,
        cookie_records: list | None = None,
        detached: bool = False,
    ):
        """Handle plugin-based download (FTP, torrent) by adding to queue."""
        dlg_parent = None if detached else self
        try:
            from plugins.plugin_base import PluginRegistry

            # Get the appropriate plugin
            registry = PluginRegistry.instance()
            plugin = registry.find(url)

            if not plugin:
                await asyncWrap(
                    FramelessMessageBox.warning,
                    dlg_parent,
                    "Error",
                    f"No plugin found for URL: {redact_url(url)}",
                )
                return

            # Use provided category or default based on protocol
            if category is None:
                category = "Torrents" if protocol == "torrent" else "Documents"

            # Create task for plugin download
            task = self._queue.create_task(
                url=url,
                filename=filename,
                save_path=save_path,
                category=category,
                referrer=referrer,
                headers=headers,
            )
            if cookie_records:
                task.cookie_records = list(cookie_records)

            # Mark as plugin download
            task._plugin_name = plugin.name
            task._protocol = protocol

            def _pc(t):
                self._bridge.task_progress.emit(t.id)

            def _sc(t):
                self._bridge.tasks_changed.emit()
                self._bridge.stats_changed.emit()

            task.progress_callback = _pc
            task.state_callback = _sc

            await self._queue.add(task)
            self._bridge.tasks_changed.emit()

            # Show progress dialog
            prog_dlg = DownloadProgressDialog(dlg_parent, task, self._bridge, self._queue)
            self._show_progress_dialog(prog_dlg, detached=detached)

        except Exception as e:
            await asyncWrap(
                FramelessMessageBox.warning,
                dlg_parent,
                "Error",
                f"Failed to handle plugin download: {redact_text(str(e))}",
            )

    async def _handle_direct_download(
        self,
        url: str,
        filename: str,
        save_path: str,
        referrer: str,
        headers: dict,
        cookie_records: list | None = None,
        expected_checksum: str = "",
        known_size: int = 0,
        detached: bool = False,
        instant_dialog: bool = False,
    ):
        """Handle direct HTTP download by showing dialog and adding to queue."""
        dlg_parent = None if detached else self
        probe_task = None
        try:
            if instant_dialog:
                # Show the dialog immediately and probe in the background so a
                # slow/failed probe can't block or swallow the intercepted link.
                from utils.logger import get_logger

                get_logger(__name__).info(
                    f"Direct download: showing dialog immediately for {redact_url(url)[:160]!r}, "
                    "probing in background"
                )
                probe_task = asyncio.ensure_future(
                    asyncio.wait_for(
                        self._engine.probe(url, headers=headers, cookie_records=cookie_records),
                        timeout=15.0,
                    )
                )
                meta = {}
                size = max(0, int(known_size or 0))
                ctype = ""
                probed_name = filename or "download"
            else:
                meta = await self._engine.probe(url, headers=headers, cookie_records=cookie_records)
                size = int(meta.get("size", 0) or known_size or 0)
                ctype = (meta.get("content_type") or "").lower()
                probed_name = meta.get("filename") or filename or "download"
            if (
                bool(meta.get("is_torrent"))
                or "bittorrent" in ctype
                or probed_name.lower().endswith(".torrent")
            ):
                torrent_info = dict(meta.get("torrent_info") or {})
                dlg = DownloadFileInfoDialog(
                    dlg_parent,
                    url,
                    torrent_info.get("name") or probed_name,
                    int(torrent_info.get("size") or size),
                    category="Torrents",
                    stream_type="torrent",
                    torrent_info=torrent_info,
                )
                if await asyncWrap(dlg.exec) == DownloadFileInfoDialog.DialogCode.Accepted:
                    info = dlg.get_info()
                    protocol_options = info.get("protocol_options") or getattr(
                        dlg, "protocol_options", None
                    )
                    await self._handle_torrent_download_with_queue(
                        url,
                        info["filename"],
                        info["save_path"],
                        referrer,
                        headers,
                        protocol_options=protocol_options,
                        selected_files=info.get("selected_files"),
                        torrent_info=info.get("torrent_info") or torrent_info,
                        total_size=info.get("size_bytes", size),
                        detached=detached,
                    )
                return

            show_dialog = True if not instant_dialog else app_settings.get_show_start_dialog()
            accepted = True
            start_dlg: DownloadFileInfoDialog | None = None
            if show_dialog:
                start_dlg = DownloadFileInfoDialog(dlg_parent, url, filename, size)
                accepted = (
                    await asyncWrap(start_dlg.exec) == DownloadFileInfoDialog.DialogCode.Accepted
                )

            if accepted:
                if start_dlg is not None:
                    info = start_dlg.get_info()
                else:
                    default_dir = save_path or app_settings.get_download_directory()
                    base_name = filename or probed_name or "download"
                    info = {
                        "filename": base_name,
                        "save_path": default_dir,
                        "category": category_for_filename(base_name),
                    }

                if probe_task is not None:
                    try:
                        meta = await probe_task
                        from utils.logger import get_logger

                        get_logger(__name__).info(
                            f"Background probe finished for {redact_url(url)[:160]!r}: "
                            f"size={meta.get('size')} filename={meta.get('filename')!r} "
                            f"is_torrent={meta.get('is_torrent')}"
                        )
                        size = int(meta.get("size", 0) or known_size or 0)
                        ctype = (meta.get("content_type") or "").lower()
                        probed_name = meta.get("filename") or filename or "download"
                        if start_dlg is None and meta.get("filename"):
                            info["filename"] = meta["filename"]
                            info["category"] = category_for_filename(meta["filename"])
                    except (
                        AuthenticationRequiredError,
                        SandboxResourceError,
                        GitHubAdapterError,
                        AcquisitionError,
                    ) as auth_exc:
                        await asyncWrap(
                            FramelessMessageBox.warning,
                            dlg_parent,
                            "Download Cannot Proceed",
                            redact_text(str(auth_exc)),
                        )
                        return
                    except Exception as probe_exc:
                        from utils.logger import get_logger

                        get_logger(__name__).warning(
                            f"Background probe failed for {redact_url(url)[:160]!r}: {redact_text(str(probe_exc))}"
                        )
                        meta = {}
                        size = max(0, int(known_size or 0))
                        ctype = ""
                        probed_name = filename or "download"
                    if (
                        bool(meta.get("is_torrent"))
                        or "bittorrent" in ctype
                        or probed_name.lower().endswith(".torrent")
                    ):
                        torrent_info = dict(meta.get("torrent_info") or {})
                        await self._handle_torrent_download_with_queue(
                            url,
                            info["filename"],
                            info["save_path"],
                            referrer,
                            headers,
                            protocol_options=info.get("protocol_options")
                            or getattr(start_dlg, "protocol_options", None),
                            selected_files=info.get("selected_files"),
                            torrent_info=info.get("torrent_info") or torrent_info,
                            total_size=info.get("size_bytes", size),
                            detached=detached,
                        )
                        return

                task = self._queue.create_task(
                    url=url,
                    filename=info["filename"],
                    save_path=info["save_path"],
                    category=info["category"],
                    referrer=referrer,
                    headers=headers,
                )

                task.total_size = size
                task.accepts_ranges = bool(meta.get("accepts_ranges", True))
                task.source_user_agent = str(
                    (headers or {}).get("User-Agent") or (headers or {}).get("user-agent") or ""
                )
                if cookie_records:
                    task.cookie_records = list(cookie_records)
                if expected_checksum:
                    task.expected_checksum = expected_checksum
                if meta.get("original_url"):
                    task.original_url = str(meta["original_url"])
                    task.url = str(meta.get("url") or url)
                if meta.get("expected_checksum"):
                    task.expected_checksum = str(meta["expected_checksum"])
                if meta.get("lfs_headers") and isinstance(meta["lfs_headers"], dict):
                    merged_h = dict(task.headers or {})
                    merged_h.update(meta["lfs_headers"])
                    task.headers = merged_h

                def _pc(t):
                    self._bridge.task_progress.emit(t.id)

                def _sc(t):
                    self._bridge.tasks_changed.emit()
                    self._bridge.stats_changed.emit()

                task.progress_callback = _pc
                task.state_callback = _sc

                await self._queue.add(task)
                self._bridge.tasks_changed.emit()

                prog_dlg = DownloadProgressDialog(dlg_parent, task, self._bridge, self._queue)
                prog_dlg.speed_limit_changed.connect(self._engine.set_speed_limit)
                self._show_progress_dialog(prog_dlg, detached=detached)
            elif probe_task is not None:
                probe_task.cancel()

        except (AuthenticationRequiredError, SandboxResourceError, GitHubAdapterError) as e:
            await asyncWrap(
                FramelessMessageBox.warning,
                dlg_parent,
                "Download Cannot Proceed",
                redact_text(str(e)),
            )
        except Exception as e:
            await asyncWrap(
                FramelessMessageBox.warning,
                dlg_parent,
                "Error",
                f"Failed to handle direct download: {redact_text(str(e))}",
            )

    async def _handle_streaming_download_with_queue(
        self,
        url: str,
        filename: str,
        save_path: str,
        referrer: str,
        headers: dict,
        hls_info: dict | None = None,
        video_info: dict | None = None,
        total_size: int = 0,
        preferred_quality: str = "",
        selected_format_id: str = "",
        stream_manifest_url: str = "",
        stream_type: str = "",
        download_mode: str = "",
        source_user_agent: str = "",
        cookie_records: list | None = None,
        embed_subtitles: bool | None = None,
        subtitles: list | None = None,
        subtitle_langs: list[str] | None = None,
        detached: bool = False,
    ):
        """Handle streaming download through the download queue."""
        dlg_parent = None if detached else self
        try:
            from config.settings import get_download_directory
            from plugins.yt_dlp_plugin import YtDlpPlugin

            target_dir = save_path or get_download_directory()
            Path(target_dir).mkdir(parents=True, exist_ok=True)

            task = self._queue.create_task(
                url=url,
                filename=filename or "video_download",
                save_path=target_dir,
                category="Video",
                referrer=referrer,
                headers=headers,
            )

            task.preferred_quality = preferred_quality or ""
            task.selected_format_id = selected_format_id or ""
            task.stream_manifest_url = stream_manifest_url or ""
            task.stream_type = stream_type or ""
            task.source_url = url
            task.source_user_agent = source_user_agent or str(
                (headers or {}).get("User-Agent") or (headers or {}).get("user-agent") or ""
            )
            if embed_subtitles is not None:
                task.embed_subtitles = bool(embed_subtitles)
            if subtitles:
                task.subtitles = list(subtitles)
            if subtitle_langs:
                if isinstance(subtitle_langs, list):
                    task.subtitle_langs = ",".join(
                        str(x).strip() for x in subtitle_langs if str(x).strip()
                    )
                else:
                    task.subtitle_langs = str(subtitle_langs).strip()
            if cookie_records:
                task.cookie_records = list(cookie_records)

            url_lower = url.lower()
            if url_lower.startswith("blob:") and referrer:
                task.download_mode = "blob"
            elif download_mode in ("stream_hls", "stream_dash") and not selected_format_id:
                task.download_mode = download_mode
            elif (".m3u8" in url_lower or stream_type == "hls") and not selected_format_id:
                task.download_mode = "stream_hls"
            elif (".mpd" in url_lower or stream_type == "dash") and not selected_format_id:
                task.download_mode = "stream_dash"
            elif YtDlpPlugin.is_youtube_url(url):
                task.download_mode = "ytdlp_split"
            else:
                task.download_mode = "ytdlp"
            task.total_size = int(total_size or 0)

            def _pc(t):
                self._bridge.task_progress.emit(t.id)

            def _sc(t):
                self._bridge.tasks_changed.emit()
                self._bridge.stats_changed.emit()

            task.progress_callback = _pc
            task.state_callback = _sc

            await self._queue.add(task)
            self._bridge.tasks_changed.emit()

            prog_dlg = DownloadProgressDialog(dlg_parent, task, self._bridge, self._queue)
            prog_dlg.speed_limit_changed.connect(self._engine.set_speed_limit)
            self._show_progress_dialog(prog_dlg, detached=detached)

        except Exception as e:
            await asyncWrap(
                FramelessMessageBox.warning,
                dlg_parent,
                "Streaming Download Error",
                f"Failed to queue streaming download: {redact_text(str(e))}",
            )

    async def _handle_torrent_download_with_queue(
        self,
        url: str,
        filename: str,
        save_path: str,
        referrer: str,
        headers: dict,
        protocol_options: dict | None = None,
        selected_files: list | None = None,
        torrent_info: dict | None = None,
        total_size: int = 0,
        detached: bool = False,
    ):
        """Handle torrent/magnet download through the download queue."""
        dlg_parent = None if detached else self
        from utils.logger import get_logger

        log = get_logger(__name__)
        log.debug(
            "[TorrentQueue] queue torrent: url=%r filename=%r save_path=%r selected_files=%s options=%s",
            url,
            filename,
            save_path,
            selected_files,
            protocol_options,
        )
        try:
            from config.settings import get_download_directory
            from plugins.torrent_plugin import parse_magnet_uri_basic

            target_dir = save_path or get_download_directory()
            Path(target_dir).mkdir(parents=True, exist_ok=True)

            t_info = dict(torrent_info or {})
            task = self._queue.create_task(
                url=url,
                filename=filename or t_info.get("name") or "torrent_download",
                save_path=target_dir,
                category="Torrents",
                referrer=referrer,
                headers=dict(headers or {}),
            )

            task.download_mode = "torrent"
            task.total_size = int(total_size or t_info.get("size") or 0)
            task.torrent_info_hash = str(t_info.get("info_hash") or "")
            task.torrent_files = list(t_info.get("files") or [])
            task.torrent_trackers = list(t_info.get("trackers") or [])
            log.debug(
                "[TorrentQueue] task configured: info_hash=%r files=%d trackers=%d size=%d",
                task.torrent_info_hash,
                len(task.torrent_files),
                len(task.torrent_trackers),
                task.total_size,
            )
            if selected_files:
                task.torrent_selected_files = [int(i) for i in selected_files]

            if url.lower().startswith("magnet:") and not task.torrent_info_hash:
                basic = parse_magnet_uri_basic(url)
                task.torrent_info_hash = basic.get("info_hash", "")
                if not task.torrent_trackers:
                    task.torrent_trackers = list(basic.get("tr", []))

            if protocol_options:
                if not hasattr(task, "headers") or task.headers is None:
                    task.headers = {}
                task.headers["torrent_options"] = dict(protocol_options)

            def _pc(t):
                self._bridge.task_progress.emit(t.id)

            def _sc(t):
                self._bridge.tasks_changed.emit()
                self._bridge.stats_changed.emit()

            task.progress_callback = _pc
            task.state_callback = _sc

            await self._queue.add(task)
            self._bridge.tasks_changed.emit()

            prog_dlg = DownloadProgressDialog(dlg_parent, task, self._bridge, self._queue)
            prog_dlg.speed_limit_changed.connect(self._engine.set_speed_limit)
            self._show_progress_dialog(prog_dlg, detached=detached)

        except Exception as e:
            await asyncWrap(
                FramelessMessageBox.warning,
                dlg_parent,
                "Torrent Download Error",
                f"Failed to queue torrent download: {str(e)}",
            )

    async def _handle_streaming_download(
        self,
        url: str,
        filename: str,
        save_path: str,
        referrer: str,
        headers: dict,
        hls_info: dict | None = None,
        video_info: dict | None = None,
    ):
        """Handle streaming download using yt-dlp (legacy method - kept for fallback)."""
        try:
            import yt_dlp
            import shutil

            ffmpeg_available = shutil.which("ffmpeg") is not None

            output_template = f"{save_path}/%(title)s.%(ext)s"

            ydl_opts = {
                "format": "bestvideo+bestaudio/best" if ffmpeg_available else "best",
                "outtmpl": output_template,
                "quiet": True,
                "no_warnings": True,
                "http_headers": headers,
                "merge_output_format": "mp4" if ffmpeg_available else None,
                "ignoreerrors": True,
            }

            if headers.get("Cookie"):
                ydl_opts["cookiefile"] = None

            def run_ytdlp():
                from plugins.wreq_client import register_wreq_handler

                register_wreq_handler()
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    ydl.download([url])

            import concurrent.futures

            with concurrent.futures.ThreadPoolExecutor() as executor:
                await asyncio.get_running_loop().run_in_executor(executor, run_ytdlp)

            await asyncWrap(
                FramelessMessageBox.information,
                self,
                "Download Complete",
                "Streaming download completed successfully.",
            )

        except ImportError:
            await asyncWrap(
                FramelessMessageBox.warning,
                self,
                "Missing Dependency",
                "yt-dlp is not installed. Streaming downloads require yt-dlp.\n\nInstall it with: pip install yt-dlp",
            )
            await self._handle_direct_download(url, filename, save_path, referrer, headers)
        except Exception as e:
            await asyncWrap(
                FramelessMessageBox.warning,
                self,
                "Streaming Download Error",
                f"Failed to download streaming content: {str(e)}\n\nFalling back to direct download attempt.",
            )
            await self._handle_direct_download(url, filename, save_path, referrer, headers)

    def _open_batch(self):
        BatchDownloadDialog(self, self._engine, self._queue, self._bridge).exec()

    def _open_preferences(self):
        PreferencesDialog(
            self,
            self._engine,
            self._queue,
            on_saved=self.apply_saved_preferences,
        ).exec()

    @asyncSlot()
    async def _pause_selected(self):
        tid = self._selected_task_id()
        if tid:
            await self._queue.pause(tid)
            self._bridge.tasks_changed.emit()
            self._refresh_stats()

    @asyncSlot()
    async def _resume_selected(self):
        tid = self._selected_task_id()
        if tid:
            await self._queue.resume(tid)
            self._bridge.tasks_changed.emit()
            self._refresh_stats()

    @asyncSlot()
    async def _cancel_selected(self):
        tid = self._selected_task_id()
        if tid:
            await self._queue.cancel(tid)
            self._bridge.tasks_changed.emit()
            self._refresh_stats()

    def _remove_selected(self):
        tid = self._selected_task_id()
        if tid:
            self._queue.remove(tid)
            self._bridge.tasks_changed.emit()
            self._refresh_stats()

    def _open_selected_folder(self):
        if self._folder_opening:
            return

        self._folder_opening = True
        try:
            indexes = self.download_table.selectionModel().selectedRows()
            if not indexes:
                return
            row = indexes[0].row()
            task = self.download_table.download_model.task_at_row(row)
            if not task:
                return
            path = Path(task.save_path)
            if path.is_dir():
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.resolve())))
        finally:
            from PyQt6.QtCore import QTimer

            QTimer.singleShot(500, lambda: setattr(self, "_folder_opening", False))

    @pyqtSlot()
    def _on_tasks_changed(self):
        self.category_panel.update_counts()
        self._refresh_stats()

    @pyqtSlot(str)
    def _on_pause_resume_requested(self, task_id: str):
        """Handle pause/resume requests from progress dialogs."""
        import asyncio

        task = self._queue._find(task_id)
        if task:

            if task.state == DownloadState.PAUSED:
                asyncio.create_task(self._queue.resume(task_id))
            elif task.state in [DownloadState.DOWNLOADING, DownloadState.QUEUED]:
                asyncio.create_task(self._queue.pause(task_id))

    def _refresh_stats(self):
        stats = self._queue.get_stats()
        dl_path = app_settings.get_download_directory()
        self.status_bar.update_stats(stats, dl_path)
        spd = float(stats.get("total_speed") or 0)
        self.speed_graph.add_sample_mbps(spd)
        mbps = spd / (1024 * 1024)
        active_count = stats.get("active", 0)
        self.tray_manager.update_speed(mbps, active_count)
        self.category_panel.set_total_speed_mbps(mbps)
        self.title_label.setText(
            f"Spider Manager · {stats.get('active', 0)} active · {stats.get('queued', 0)} queued"
        )

        # Adaptive timer: slow down when idle, speed up when active
        if active_count > 0 or stats.get("queued", 0) > 0:
            if self._stats_timer.interval() != 1000:
                self._stats_timer.setInterval(1000)  # 1s when active
        else:
            if self._stats_timer.interval() != 5000:
                self._stats_timer.setInterval(5000)  # 5s when idle

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = event.globalPosition().toPoint()
            event.accept()

    def mouseMoveEvent(self, event):
        if event.buttons() & Qt.MouseButton.LeftButton:
            self.move(self.pos() + event.globalPosition().toPoint() - self._drag_pos)
            self._drag_pos = event.globalPosition().toPoint()
            event.accept()

    def _update_window_button_tooltips(self) -> None:
        if hasattr(self, "minimize_btn"):
            self.minimize_btn.setToolTip(
                "Minimize to Tray" if app_settings.get_minimize_to_tray() else "Minimize"
            )
        if hasattr(self, "close_btn"):
            self.close_btn.setToolTip(
                "Close to Tray" if app_settings.get_close_to_tray() else "Close"
            )

    def _ensure_tray_visible(self) -> bool:
        tray_mgr = getattr(self, "tray_manager", None)
        tray_icon = getattr(tray_mgr, "tray_icon", None)
        if tray_icon is None:
            return False
        try:
            if not tray_icon.isVisible():
                tray_icon.show()
            return True
        except Exception:
            return False

    def closeEvent(self, event):
        from PyQt6.QtWidgets import QApplication

        active_downloads = len(self._queue._active)
        tray_ready = self._ensure_tray_visible()

        if not self._force_quit and (
            active_downloads > 0 or (app_settings.get_close_to_tray() and tray_ready)
        ):
            self.hide()
            event.ignore()
            return

        # Cleanup is handled by main.py's cleanup function
        event.accept()
        app = QApplication.instance()
        if app is not None and not app.quitOnLastWindowClosed():
            app.quit()

    def minimize_window(self, event):
        if (
            event is not None
            and hasattr(event, "button")
            and event.button() != Qt.MouseButton.LeftButton
        ):
            return
        if event is not None and hasattr(event, "accept"):
            event.accept()
        if app_settings.get_minimize_to_tray() and self._ensure_tray_visible():
            self.hide()
        else:
            self.showMinimized()

    def toggle_maximize(self, event):
        if (
            event is not None
            and hasattr(event, "button")
            and event.button() != Qt.MouseButton.LeftButton
        ):
            return
        if event is not None and hasattr(event, "accept"):
            event.accept()
        if self.isMaximized():
            self.showNormal()
        else:
            self.showMaximized()
        self._update_window_state()

    def close_window(self, event):
        if (
            event is not None
            and hasattr(event, "button")
            and event.button() != Qt.MouseButton.LeftButton
        ):
            return
        if event is not None and hasattr(event, "accept"):
            event.accept()
        self.close()

    def changeEvent(self, event):
        """Handle window state changes."""
        if event.type() == QEvent.Type.WindowStateChange:
            self._update_window_state()
            if (
                self.isMinimized()
                and app_settings.get_minimize_to_tray()
                and self._ensure_tray_visible()
            ):
                QTimer.singleShot(0, self.hide)
        super().changeEvent(event)

    def show_about(self):
        """Show about dialog and update title context."""
        self._update_title_context("About")
        AboutDialog(self).exec()

    def show_help(self):
        """Show help dialog and update title context."""
        self._update_title_context("Help")
        HelpDialog(self).exec()
        self._update_title_context()

    def _open_docs(self):
        """Show documentation dialog."""
        self._update_title_context("Documentation")
        DocumentationDialog(self).exec()
        self._update_title_context()

    def _open_tutorial(self):
        """Show tutorial dialog."""
        self._update_title_context("Tutorial")
        TutorialDialog(self).exec()
        self._update_title_context()

    def _check_updates(self):
        """Show check updates dialog."""
        self._update_title_context("Check Updates")
        CheckUpdatesDialog(self).exec()
        self._update_title_context()

    def _report_issue(self):
        """Show report issue dialog."""
        self._update_title_context("Report Issue")
        ReportIssueDialog(self).exec()
        self._update_title_context()

    def _send_feedback(self):
        """Show send feedback dialog."""
        self._update_title_context("Send Feedback")
        SendFeedbackDialog(self).exec()
        self._update_title_context()

    def _show_license(self):
        """Show license dialog."""
        self._update_title_context("License")
        LicenseDialog(self).exec()
        self._update_title_context()

    def _show_changelog(self):
        """Show changelog dialog."""
        self._update_title_context("Changelog")
        ChangelogDialog(self).exec()
        self._update_title_context()

    def _import_downloads(self):
        pass

    def _export_downloads(self):
        pass

    def _toggle_sidebar(self, checked):
        self.category_panel.setVisible(checked)

    def _toggle_speed_graph(self, checked):
        self.speed_graph.setVisible(checked)

    def _switch_theme(self):
        current = app_settings.get_ui_theme()
        new_theme = "light" if current == "dark" else "dark"
        app_settings.set_ui_theme(new_theme)
        self._apply_theme()

    def _clear_completed(self):
        self._queue.clear_by_state("completed")
        self._bridge.tasks_changed.emit()

    def _clear_failed(self):
        self._queue.clear_by_state("error")
        self._bridge.tasks_changed.emit()

    def _open_speed_limiter(self):
        SpeedLimiterDialog(self, self._engine).exec()

    def _open_scheduler(self):
        SchedulerDialog(self).exec()
        asyncio.ensure_future(self._queue.wake_dispatch())

    def _toggle_clipboard_monitor(self, checked):
        app_settings.set_clipboard_monitor(checked)
        self._sync_clipboard_monitor()

    def _open_download_folder(self):
        if self._folder_opening:
            return

        self._folder_opening = True
        try:
            from PyQt6.QtGui import QDesktopServices
            from PyQt6.QtCore import QUrl

            path = app_settings.get_download_directory()
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))
        finally:
            from PyQt6.QtCore import QTimer

            QTimer.singleShot(500, lambda: setattr(self, "_folder_opening", False))

    def _select_all_downloads(self):
        self.download_table.selectAll()

    def _invert_selection(self):
        self.download_table.invertSelection()

    def _focus_search(self):
        self.toolbar.search_input.setFocus()
        self.toolbar.search_input.selectAll()

    def _clear_search(self):
        self.toolbar.search_input.clear()

    def _toggle_status_bar(self, checked):
        self.status_bar.setVisible(checked)

    def _refresh_downloads(self):
        self._refresh_stats()
        self._bridge.tasks_changed.emit()

    def _toggle_fullscreen(self):
        if self.isFullScreen():
            self.showNormal()
        else:
            self.showFullScreen()

    def _restart_failed(self):
        asyncio.ensure_future(self._queue.restart_failed())
        self._bridge.tasks_changed.emit()

    def _clear_all(self):
        asyncio.ensure_future(self._queue.clear_all())
        self._bridge.tasks_changed.emit()

    def _move_to_top(self):
        tid = self._selected_task_id()
        if tid:
            asyncio.ensure_future(self._queue.move_to_top(tid))
            self._bridge.tasks_changed.emit()

    def _move_up(self):
        tid = self._selected_task_id()
        if tid:
            asyncio.ensure_future(self._queue.move_up(tid))
            self._bridge.tasks_changed.emit()

    def _move_down(self):
        tid = self._selected_task_id()
        if tid:
            asyncio.ensure_future(self._queue.move_down(tid))
            self._bridge.tasks_changed.emit()

    def _move_to_bottom(self):
        tid = self._selected_task_id()
        if tid:
            asyncio.ensure_future(self._queue.move_to_bottom(tid))
            self._bridge.tasks_changed.emit()

    def _sort_queue(self):
        pass

    def _shuffle_queue(self):
        asyncio.ensure_future(self._queue.shuffle())
        self._bridge.tasks_changed.emit()

    def _open_browser_integration(self):
        self._open_system_installer("modify")

    def _open_system_installer(self, mode: str = "auto"):
        from ui.dialogs.installer_dialog import InstallerWizardDialog

        dlg = InstallerWizardDialog(self, mode=mode, standalone=False)
        dlg.exec()

    def _force_check_urls(self):
        asyncio.ensure_future(self._queue.force_check_all())
        self._bridge.tasks_changed.emit()

    def _cleanup_downloads(self):
        pass

    def _show_statistics(self):
        pass

    def _extract_dropped_source(self, mime_data) -> str:
        from core.protocol_handler import is_torrent_or_magnet_url, _clean_raw_source

        if mime_data.hasUrls():
            for qurl in mime_data.urls():
                local = qurl.toLocalFile()
                if local and is_torrent_or_magnet_url(local):
                    return local
                url_str = _clean_raw_source(qurl.toString())
                if is_torrent_or_magnet_url(url_str) or url_str.lower().startswith(
                    ("http://", "https://", "ftp://", "ftps://", "ed2k://")
                ):
                    return url_str
        if mime_data.hasText():
            txt = _clean_raw_source(mime_data.text().strip().splitlines()[0])
            low = txt.lower()
            if is_torrent_or_magnet_url(txt) or low.startswith(
                ("http://", "https://", "ftp://", "ftps://", "ed2k://")
            ):
                return txt
        return ""

    def dragEnterEvent(self, event):
        if self._extract_dropped_source(event.mimeData()):
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dropEvent(self, event):
        src = self._extract_dropped_source(event.mimeData())
        if src:
            event.acceptProposedAction()
            self._open_add_download(initial_url=src)
        else:
            super().dropEvent(event)
