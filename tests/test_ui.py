"""
Tests for UI components.
Tests download table model, speed graph, category panel, theme switching, and dialogs.
"""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from config.constants import DownloadState
from core.download_engine import DownloadEngine, DownloadTask
from core.queue_manager import QueueManager

try:
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QApplication, QMainWindow, QTableView

    PYQT6_AVAILABLE = True
except ImportError:
    PYQT6_AVAILABLE = False

if PYQT6_AVAILABLE:
    from ui.download_bridge import DownloadBridge
    from ui.themes.theme_manager import apply_theme_to_window
    from ui.widgets.category_panel import CategoryPanel
    from ui.widgets.download_table import DownloadModel, DownloadTable
    from ui.widgets.speed_graph import SpeedGraph


@pytest.fixture(autouse=True)
def isolated_ui_home(tmp_path, monkeypatch):
    """Isolate ~/.spider_manager/queue.json per UI test."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    return fake_home


@pytest.fixture
def qt_app():
    if not PYQT6_AVAILABLE:
        pytest.skip("PyQt6 not available")
    return QApplication.instance() or QApplication([])


def _make_model_stack():
    engine = DownloadEngine(segments=1)
    queue = QueueManager(engine, scheduler_allows_dispatch=lambda: False)
    bridge = DownloadBridge(queue)
    model = DownloadModel(queue, bridge)
    return engine, queue, bridge, model


class TestDownloadModelAndTable:
    """Test DownloadModel and DownloadTable functionality."""

    def test_model_initialization(self, qt_app):
        """Test model initialization."""
        _engine, _queue, _bridge, model = _make_model_stack()
        assert model.rowCount() == 0
        assert model.columnCount() == len(DownloadModel.HEADERS)

    def test_add_and_remove_task(self, qt_app):
        """Test adding and removing a task reflected in DownloadModel."""
        _engine, queue, bridge, model = _make_model_stack()
        task = DownloadTask(
            id="test-1",
            url="http://example.com/file.bin",
            filename="file.bin",
            save_path="/tmp",
            total_size=1000,
            downloaded=500,
            state=DownloadState.DOWNLOADING,
        )
        queue._queue.append(task)
        queue._invalidate_cache()
        bridge.tasks_changed.emit()
        assert model.rowCount() == 1
        assert model.task_at_row(0).id == "test-1"

        queue.remove(task.id)
        bridge.tasks_changed.emit()
        assert model.rowCount() == 0

    def test_filter_and_search(self, qt_app):
        """Test filtering and search in DownloadModel."""
        _engine, queue, bridge, model = _make_model_stack()
        t1 = DownloadTask(
            id="t1",
            url="http://example.com/movie.mp4",
            filename="movie.mp4",
            save_path="/tmp",
            category="Video",
            state=DownloadState.COMPLETED,
        )
        t2 = DownloadTask(
            id="t2",
            url="http://example.com/song.mp3",
            filename="song.mp3",
            save_path="/tmp",
            category="Audio",
            state=DownloadState.PAUSED,
        )
        queue._queue.append(t2)
        queue._completed.append(t1)
        queue._invalidate_cache()
        bridge.tasks_changed.emit()

        assert model.rowCount() == 2
        model.set_filter("completed")
        assert model.rowCount() == 1
        assert model.task_at_row(0).id == "t1"

        model.set_filter("all")
        model.set_search("song")
        assert model.rowCount() == 1
        assert model.task_at_row(0).id == "t2"

    def test_data_display_and_header(self, qt_app):
        """Test data and header display in DownloadModel."""
        _engine, queue, bridge, model = _make_model_stack()
        task = DownloadTask(
            id="test-1",
            url="http://example.com/file.bin",
            filename="file.bin",
            save_path="/tmp",
            total_size=1000,
            downloaded=500,
            state=DownloadState.DOWNLOADING,
        )
        queue._queue.append(task)
        queue._invalidate_cache()
        bridge.tasks_changed.emit()

        assert model.data(model.index(0, 1)) == "file.bin"
        header = model.headerData(1, Qt.Orientation.Horizontal)
        assert header == "Filename"

    def test_table_widget_initialization(self, qt_app):
        """Test DownloadTable creation."""
        _engine, queue, bridge, _model = _make_model_stack()
        table = DownloadTable(queue, bridge)
        assert table.download_model is not None


class TestSpeedGraph:
    """Test SpeedGraph widget functionality."""

    def test_initialization(self, qt_app):
        """Test speed graph initialization."""
        graph = SpeedGraph()
        assert graph is not None
        assert len(graph.data) == 60
        assert graph.peak == 0.0

    def test_add_sample_mbps(self, qt_app):
        """Test adding speed samples updates peak."""
        graph = SpeedGraph()
        graph.add_sample_mbps(2 * 1024 * 1024)
        assert graph.peak == pytest.approx(2.0)
        assert graph.data[-1] == pytest.approx(2.0)

    def test_max_points_limit(self, qt_app):
        """Test that history deque is bounded to 60 points."""
        graph = SpeedGraph()
        for _ in range(100):
            graph.add_sample_mbps(1024 * 1024)
        assert len(graph.data) == 60


class TestCategoryPanel:
    """Test CategoryPanel widget functionality."""

    def test_initialization_and_update_counts(self, qt_app):
        """Test category panel initialization and update_counts."""
        _engine, queue, _bridge, _model = _make_model_stack()
        panel = CategoryPanel(queue)
        assert panel is not None

        queue._queue.append(
            DownloadTask(
                id="v1",
                url="http://example.com/a.mp4",
                filename="a.mp4",
                save_path="/tmp",
                category="Video",
                state=DownloadState.DOWNLOADING,
            )
        )
        queue._invalidate_cache()
        panel.update_counts()

        assert panel.all_dl.count == 1
        assert panel.item_downloading.count == 1

    def test_select_filter_emits_signal(self, qt_app):
        """Test selecting a category item updates active state and emits filter_changed."""
        _engine, queue, _bridge, _model = _make_model_stack()
        panel = CategoryPanel(queue)
        received: list[str] = []
        panel.filter_changed.connect(received.append)

        panel.item_completed.mousePressEvent(None)
        assert panel.item_completed.active is True
        assert received == ["completed"]


class TestThemeManager:
    """Test theme manager functionality."""

    def test_apply_dark_and_light_theme(self, qt_app):
        """Test applying dark and light themes."""
        from config import settings as app_settings

        original = app_settings.get_ui_theme()
        try:
            window = MagicMock()
            window.setStyleSheet = MagicMock()

            app_settings.set_ui_theme("dark")
            apply_theme_to_window(window)
            dark_qss = window.setStyleSheet.call_args[0][0]
            assert "#0d1117" in dark_qss

            app_settings.set_ui_theme("light")
            apply_theme_to_window(window)
            light_qss = window.setStyleSheet.call_args[0][0]
            assert "#ffffff" in light_qss
        finally:
            app_settings.set_ui_theme(original)


class TestDialogs:
    """Test dialog initialization."""

    def test_add_download_dialog_initialization(self, qt_app):
        from ui.dialogs.add_download import AddDownloadDialog

        engine, queue, bridge, _ = _make_model_stack()
        dialog = AddDownloadDialog(None, engine, queue, bridge)
        assert dialog is not None
        dialog.close()

    def test_preferences_dialog_initialization(self, qt_app):
        from ui.dialogs.preferences import PreferencesDialog

        engine, queue, _bridge, _ = _make_model_stack()
        dialog = PreferencesDialog(None, engine, queue)
        assert dialog is not None
        dialog.close()

    def test_batch_download_dialog_initialization(self, qt_app):
        from ui.dialogs.batch_download import BatchDownloadDialog

        engine, queue, bridge, _ = _make_model_stack()
        dialog = BatchDownloadDialog(None, engine, queue, bridge)
        assert dialog is not None
        dialog.close()

    def test_scheduler_dialog_initialization(self, qt_app):
        from ui.dialogs.scheduler_dialog import SchedulerDialog

        dialog = SchedulerDialog()
        assert dialog is not None
        dialog.close()


class TestProgressDelegate:
    """Test progress bar delegate for download table."""

    def test_delegate_initialization(self, qt_app):
        from ui.widgets.progress_delegate import ProgressDelegate

        table = QTableView()
        delegate = ProgressDelegate(table)
        assert delegate is not None


class TestStatusBar:
    """Test status bar functionality."""

    def test_status_bar_update_stats(self, qt_app):
        from ui.widgets.status_bar import DownloadStatusBar

        status_bar = DownloadStatusBar()
        status_bar.update_stats(
            {
                "active": 3,
                "paused": 1,
                "completed": 10,
                "total_speed": 1024 * 1024,
            }
        )
        assert "3 downloading" in status_bar._dl_label.text()
        assert "1 paused" in status_bar._ps_label.text()
        assert "10 completed" in status_bar._ok_label.text()


class TestToolbar:
    """Test toolbar functionality."""

    def test_toolbar_initialization_and_actions(self, qt_app):
        from ui.widgets.toolbar import DownloadToolbar

        toolbar = DownloadToolbar()
        assert toolbar is not None
        assert len(toolbar.actions()) > 0


class TestSystemTray:
    """Test system tray functionality."""

    def test_tray_initialization_and_speed_badge(self, qt_app):
        from ui.system_tray import SystemTrayManager

        tray = SystemTrayManager(None)
        assert tray is not None
        tray.update_speed(2.5, active_downloads=1)
        assert tray._speed_mbps == pytest.approx(2.5)


class TestClipboardMonitor:
    """Test clipboard monitor functionality."""

    def test_clipboard_monitor_initialization(self, qt_app):
        from utils.clipboard_monitor import ClipboardMonitor

        window = QMainWindow()
        monitor = ClipboardMonitor(window)
        assert monitor is not None
        monitor.set_enabled(True)
        QApplication.clipboard().setText("http://example.com/file.zip")
        monitor._flush_check()
        assert monitor._last_emit == "http://example.com/file.zip"

    @pytest.mark.parametrize(
        "noise",
        [
            "",
            "   ",
            "hello",
            "hello world",
            "12345",
            "3.14159",
            "1,234.56",
            "v1.2.3",
            "self.close",
            "notes.txt",
            "user@example.com",
            "0123456789abcdef0123456789abcdef01234567",
            "sandbox:/mnt/data/secret.pdf",
            "http://12345",
            "https://notadomain/file.zip",
            "magnet: invalid",
            "https://example.com/a.zip\nsecond line",
            "copied sentence with https://example.com/a.zip",
        ],
    )
    def test_clipboard_monitor_ignores_random_text_and_numbers(self, qt_app, noise):
        from utils.clipboard_monitor import ClipboardMonitor, extract_clipboard_url

        assert extract_clipboard_url(noise) is None
        window = QMainWindow()
        monitor = ClipboardMonitor(window)
        emitted: list[str] = []
        monitor.url_detected.connect(emitted.append)
        monitor.set_enabled(True)
        QApplication.clipboard().setText(noise)
        monitor._flush_check()
        assert emitted == []

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("https://example.com/archive.zip", "https://example.com/archive.zip"),
            ('"https://example.com/archive.zip"', "https://example.com/archive.zip"),
            ("https://example.com/archive.zip\n", "https://example.com/archive.zip"),
            ("www.example.com/file.bin", "https://www.example.com/file.bin"),
            ("http://127.0.0.1:8080/test.bin", "http://127.0.0.1:8080/test.bin"),
            ("http://localhost:3000/test.bin", "http://localhost:3000/test.bin"),
            (
                "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567",
                "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567",
            ),
            ("file:///tmp/ubuntu.torrent", "file:///tmp/ubuntu.torrent"),
        ],
    )
    def test_clipboard_monitor_accepts_valid_links(self, raw, expected):
        from utils.clipboard_monitor import extract_clipboard_url

        assert extract_clipboard_url(raw) == expected


class TestDownloadTableThemeSelection:
    """Verify DownloadTable selection and alternating row colors in dark/light themes."""

    def test_dark_and_light_table_selection_styling(self, qt_app, monkeypatch, tmp_path):
        from PyQt6.QtCore import Qt
        from PyQt6.QtGui import QColor, QPalette
        from config import settings as app_settings
        from core.download_engine import DownloadEngine, DownloadTask
        from core.queue_manager import QueueManager
        from ui.download_bridge import DownloadBridge
        from ui.main_window import SpiderMainWindow
        from ui.themes.dark_theme import DARK_QSS
        from ui.themes.light_theme import LIGHT_QSS

        assert "QTableView::item:selected" in DARK_QSS
        assert "alternate-background-color: #12171f" in DARK_QSS
        assert "QTableView::item:selected" in LIGHT_QSS
        assert "alternate-background-color: #f8fafc" in LIGHT_QSS

        monkeypatch.setattr(app_settings, "get_ui_theme", lambda: "dark")
        engine = DownloadEngine(segments=1)
        queue = QueueManager(engine, scheduler_allows_dispatch=lambda: False)
        t1 = DownloadTask(
            id="t1",
            url="https://example.com/a.zip",
            filename="a.zip",
            save_path=str(tmp_path),
            total_size=1024,
            category="Archive",
        )
        t2 = DownloadTask(
            id="t2",
            url="https://example.com/b.mp4",
            filename="b.mp4",
            save_path=str(tmp_path),
            total_size=2048,
            category="Video",
        )
        queue._queue = [t1, t2]
        queue._invalidate_cache()
        bridge = DownloadBridge(queue)

        win = SpiderMainWindow(engine=engine, queue=queue, bridge=bridge)
        tbl = win.download_table

        bg0 = tbl.download_model.data(tbl.model().index(0, 0), Qt.ItemDataRole.BackgroundRole)
        bg7 = tbl.download_model.data(tbl.model().index(0, 7), Qt.ItemDataRole.BackgroundRole)
        assert isinstance(bg0, QColor) and bg0.isValid()
        assert isinstance(bg7, QColor) and bg7.isValid()

        pal = tbl.palette()
        assert pal.color(QPalette.ColorRole.Base).name() == "#0d1117"
        assert pal.color(QPalette.ColorRole.AlternateBase).name() == "#12171f"
        assert pal.color(QPalette.ColorRole.HighlightedText).name() == "#ffffff"

        win.show()
        tbl.selectRow(0)
        qt_app.processEvents()
        img = tbl.viewport().grab().toImage()
        r0_c1 = tbl.visualRect(tbl.model().index(0, 1))
        r0_c3 = tbl.visualRect(tbl.model().index(0, 3))
        r1_c1 = tbl.visualRect(tbl.model().index(1, 1))
        sel_bg = img.pixelColor(r0_c1.left() + 4, r0_c1.top() + 4)
        prog_sel_bg = img.pixelColor(r0_c3.left() + 1, r0_c3.top() + 2)
        alt_bg = img.pixelColor(r1_c1.left() + 4, r1_c1.top() + 4)

        assert sel_bg.red() < 60 and sel_bg.blue() > sel_bg.red()
        assert prog_sel_bg == sel_bg
        assert alt_bg.name() == "#12171f"

        monkeypatch.setattr(app_settings, "get_ui_theme", lambda: "light")
        win._apply_theme()
        pal_light = tbl.palette()
        assert pal_light.color(QPalette.ColorRole.Base).name() == "#ffffff"
        assert pal_light.color(QPalette.ColorRole.AlternateBase).name() == "#f8fafc"
        win.close()
