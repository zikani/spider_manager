"""
Spider Manager - Dark Theme (Modern GitHub Dark / Linear inspired)
Comprehensive modern dark stylesheet for PyQt6 windows, dialogs, and widgets.
"""

DARK_QSS = """
/* ── Global ──────────────────────────────────────────── */
QWidget {
    background-color: #0d1117;
    color: #e6edf3;
    font-family: "Segoe UI", "SF Pro Text", "Inter", Ubuntu, sans-serif;
    font-size: 13px;
    border: none;
    outline: none;
}

QMainWindow {
    background-color: #0d1117;
}

QLabel {
    background-color: transparent;
}

/* ── Frameless Dialog Chrome ─────────────────────────── */
QDialog {
    background-color: transparent;
}
#dialogContainer {
    background-color: #0f141c;
    border: 1px solid #30363d;
    border-radius: 10px;
}
#dialogTitleBar {
    background-color: #161b22;
    border-bottom: 1px solid #262c36;
    border-top-left-radius: 10px;
    border-top-right-radius: 10px;
}
#dialogTitleLabel {
    color: #e6edf3;
    font-size: 12px;
    font-weight: 600;
    letter-spacing: 0.2px;
}
#dialogBody {
    background-color: #0f141c;
    border-bottom-left-radius: 10px;
    border-bottom-right-radius: 10px;
}
QPushButton#dialogMinBtn,
QPushButton#dialogCloseBtn {
    background-color: transparent;
    border: none;
    border-radius: 6px;
    color: #8b949e;
    font-size: 13px;
    font-weight: 600;
    padding: 0px;
    min-width: 26px;
    max-width: 26px;
    min-height: 26px;
    max-height: 26px;
}
QPushButton#dialogMinBtn:hover {
    background-color: #21262d;
    color: #e6edf3;
}
QPushButton#dialogCloseBtn:hover {
    background-color: #e5484d;
    color: #ffffff;
}
QPushButton#dialogCloseBtn:pressed {
    background-color: #c9343a;
    color: #ffffff;
}
QSizeGrip {
    background: transparent;
}

/* ── Buttons ─────────────────────────────────────────── */
QPushButton {
    background-color: #21262d;
    color: #e6edf3;
    border: 1px solid #30363d;
    border-radius: 6px;
    padding: 6px 14px;
    font-size: 12px;
    font-weight: 500;
}
QPushButton:hover {
    background-color: #292f38;
    border-color: #484f58;
}
QPushButton:pressed {
    background-color: #1b2027;
}
QPushButton:disabled {
    background-color: #161b22;
    color: #484f58;
    border-color: #21262d;
}
QPushButton#primary,
QPushButton#primaryButton,
QPushButton:default {
    background-color: #1f6feb;
    border: 1px solid #388bfd;
    color: #ffffff;
    font-weight: 600;
}
QPushButton#primary:hover,
QPushButton#primaryButton:hover,
QPushButton:default:hover {
    background-color: #388bfd;
    border-color: #58a6ff;
}
QPushButton#primary:pressed,
QPushButton#primaryButton:pressed {
    background-color: #1a5fd0;
}
QPushButton#danger {
    background-color: rgba(248, 81, 73, 0.14);
    border: 1px solid rgba(248, 81, 73, 0.45);
    color: #ff7b72;
}
QPushButton#danger:hover {
    background-color: #da3633;
    border-color: #f85149;
    color: #ffffff;
}

/* ── Inputs & Controls ───────────────────────────────── */
QLineEdit,
QTextEdit,
QPlainTextEdit,
QSpinBox,
QDoubleSpinBox,
QTimeEdit,
QDateEdit,
QComboBox {
    background-color: #0d1117;
    color: #e6edf3;
    border: 1px solid #30363d;
    border-radius: 6px;
    padding: 5px 10px;
    selection-background-color: #1f6feb;
    selection-color: #ffffff;
}
QLineEdit:focus,
QTextEdit:focus,
QPlainTextEdit:focus,
QSpinBox:focus,
QDoubleSpinBox:focus,
QTimeEdit:focus,
QDateEdit:focus,
QComboBox:focus,
QLineEdit#searchInput:focus {
    border-color: #58a6ff;
}
#dialogHeader {
    font-size: 16px;
    font-weight: 700;
    color: #e6edf3;
    padding: 4px 0px;
}
#mutedLabel {
    color: #8b949e;
    font-size: 12px;
}
QLineEdit:read-only {
    background-color: #131820;
    color: #c9d1d9;
}
QComboBox::drop-down {
    border: none;
    width: 24px;
}
QComboBox QAbstractItemView {
    background-color: #161b22;
    color: #e6edf3;
    border: 1px solid #30363d;
    border-radius: 6px;
    selection-background-color: rgba(31, 111, 235, 0.25);
    selection-color: #ffffff;
    padding: 4px;
}

/* ── Group Boxes & Cards ─────────────────────────────── */
QGroupBox {
    background-color: #141922;
    border: 1px solid #282f39;
    border-radius: 8px;
    margin-top: 12px;
    padding: 14px 12px 10px 12px;
    font-weight: 600;
    color: #c9d1d9;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 6px;
    color: #8b949e;
    font-size: 11px;
    font-weight: 600;
    letter-spacing: 0.4px;
}
#pathCard,
#cardPanel {
    background-color: #161b22;
    border: 1px solid #30363d;
    border-radius: 6px;
    padding: 6px 10px;
    color: #8b949e;
}
#propValueLabel {
    background-color: #0d1117;
    border: 1px solid #282f39;
    border-radius: 5px;
    padding: 4px 8px;
    color: #e6edf3;
}

/* ── CheckBoxes & Radios ─────────────────────────────── */
QCheckBox, QRadioButton {
    background-color: transparent;
    spacing: 8px;
    color: #e6edf3;
}
QCheckBox::indicator, QRadioButton::indicator {
    width: 16px;
    height: 16px;
    border: 1px solid #3d444d;
    background-color: #0d1117;
}
QCheckBox::indicator {
    border-radius: 4px;
}
QRadioButton::indicator {
    border-radius: 8px;
}
QCheckBox::indicator:hover, QRadioButton::indicator:hover {
    border-color: #58a6ff;
}
QCheckBox::indicator:checked, QRadioButton::indicator:checked {
    background-color: #1f6feb;
    border-color: #388bfd;
}

/* ── Lists & Tables ──────────────────────────────────── */
QListWidget,
QTableWidget,
QTreeWidget {
    background-color: #0d1117;
    border: 1px solid #282f39;
    border-radius: 8px;
    gridline-color: rgba(48, 54, 61, 0.45);
    alternate-background-color: #12171f;
    selection-background-color: rgba(31, 111, 235, 0.22);
    selection-color: #ffffff;
    padding: 2px;
}
QListWidget::item {
    padding: 5px 8px;
    border-radius: 5px;
}
QListWidget::item:selected,
QTableWidget::item:selected {
    background-color: rgba(31, 111, 235, 0.22);
    color: #ffffff;
}
QListWidget::item:hover {
    background-color: #161b22;
}

/* ── Menu Bar ─────────────────────────────────────────── */
QMenuBar {
    background-color: #161b22;
    color: #e6edf3;
    border-bottom: 1px solid #262c36;
    padding: 2px 6px;
}
QMenuBar::item { padding: 4px 10px; border-radius: 5px; }
QMenuBar::item:selected { background-color: #21262d; }

QMenu {
    background-color: #161b22;
    border: 1px solid #30363d;
    border-radius: 8px;
    padding: 5px;
}
QMenu::item { padding: 6px 24px 6px 12px; border-radius: 5px; }
QMenu::item:selected { background-color: rgba(31, 111, 235, 0.22); color: #ffffff; }
QMenu::separator { height: 1px; background: #262c36; margin: 4px 8px; }

/* ── Toolbar ──────────────────────────────────────────── */
QToolBar {
    background-color: #161b22;
    border-bottom: 1px solid #262c36;
    spacing: 6px;
    padding: 6px 12px;
}
QToolButton {
    background-color: rgba(33, 38, 45, 0.7);
    border: 1px solid #30363d;
    border-radius: 6px;
    padding: 5px 12px;
    color: #e6edf3;
    font-size: 12px;
    font-weight: 500;
}
QToolButton:hover { background-color: #21262d; border-color: #484f58; }
QToolButton:pressed { background-color: #30363d; }
QToolButton#primaryButton { background-color: #1f6feb; border-color: #388bfd; color: #ffffff; font-weight: 600; }
QToolButton#primaryButton:hover { background-color: #388bfd; }

/* ── Sidebar ──────────────────────────────────────────── */
#sidebar {
    background-color: #161b22;
    border-right: 1px solid #262c36;
}
#sidebar QLabel#section_header {
    color: #8b949e;
    font-size: 10px;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.8px;
    padding: 10px 16px 4px 16px;
}
#sidebar QPushButton {
    text-align: left;
    padding: 7px 16px;
    border-radius: 6px;
    margin: 1px 8px;
    color: #e6edf3;
    background: transparent;
    border: none;
    font-size: 12px;
}
#sidebar QPushButton:hover { background-color: #21262d; }
#sidebar QPushButton:checked {
    background-color: rgba(31, 111, 235, 0.18);
    color: #58a6ff;
    font-weight: 600;
}

/* ── Table ────────────────────────────────────────────── */
QTableView {
    background-color: #0d1117;
    alternate-background-color: #12171f;
    color: #e6edf3;
    gridline-color: rgba(48, 54, 61, 0.5);
    selection-background-color: rgba(31, 111, 235, 0.28);
    selection-color: #ffffff;
    border: none;
    outline: none;
}
QTableView::item {
    padding: 9px 12px;
    border-bottom: 1px solid rgba(48, 54, 61, 0.35);
}
QTableView::item:hover {
    background-color: rgba(139, 148, 158, 0.10);
}
QTableView::item:selected {
    background-color: rgba(31, 111, 235, 0.28);
    color: #ffffff;
}
QTableView::item:selected:!active {
    background-color: rgba(31, 111, 235, 0.20);
    color: #e6edf3;
}
QTableCornerButton::section {
    background-color: #161b22;
    border: none;
    border-bottom: 1px solid #262c36;
}
QHeaderView::section {
    background-color: #161b22;
    color: #8b949e;
    padding: 8px 12px;
    border: none;
    border-bottom: 1px solid #262c36;
    font-weight: 600;
    font-size: 10px;
    text-transform: uppercase;
    letter-spacing: 0.5px;
}

/* ── Progress Bar ─────────────────────────────────────── */
QProgressBar {
    background-color: #21262d;
    border: 1px solid #30363d;
    border-radius: 6px;
    min-height: 10px;
    text-align: center;
    color: #e6edf3;
    font-size: 11px;
    font-weight: 600;
}
QProgressBar::chunk {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
        stop:0 #1f6feb, stop:1 #58a6ff);
    border-radius: 5px;
}
QProgressBar#complete::chunk {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
        stop:0 #238636, stop:1 #3fb950);
}
QProgressBar#error::chunk {
    background-color: #f78166;
}

/* ── Tabs ─────────────────────────────────────────────── */
QTabBar::tab {
    background: transparent;
    padding: 8px 14px;
    color: #8b949e;
    border-bottom: 2px solid transparent;
    font-size: 12px;
    font-weight: 500;
}
QTabBar::tab:selected { color: #58a6ff; border-bottom: 2px solid #58a6ff; font-weight: 600; }
QTabBar::tab:hover { color: #e6edf3; }
QTabWidget::pane {
    border-top: 1px solid #262c36;
    padding-top: 6px;
}

/* ── Sliders & ScrollBars ────────────────────────────── */
QSlider::groove:horizontal {
    height: 4px;
    background: #21262d;
    border-radius: 2px;
}
QSlider::sub-page:horizontal {
    background: #1f6feb;
    border-radius: 2px;
}
QSlider::handle:horizontal {
    background: #58a6ff;
    border: 2px solid #0d1117;
    width: 14px;
    height: 14px;
    margin: -5px 0;
    border-radius: 7px;
}
QScrollArea {
    background: transparent;
    border: none;
}
QScrollBar:vertical {
    background: transparent;
    width: 8px;
    margin: 2px;
}
QScrollBar::handle:vertical {
    background: #30363d;
    border-radius: 4px;
    min-height: 28px;
}
QScrollBar::handle:vertical:hover {
    background: #484f58;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
    background: transparent;
    height: 0px;
}
QScrollBar:horizontal {
    background: transparent;
    height: 8px;
    margin: 2px;
}
QScrollBar::handle:horizontal {
    background: #30363d;
    border-radius: 4px;
    min-width: 28px;
}
QScrollBar::handle:horizontal:hover {
    background: #484f58;
}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal,
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {
    background: transparent;
    width: 0px;
}

/* ── Status Bar ───────────────────────────────────────── */
QStatusBar {
    background-color: #161b22;
    border-top: 1px solid #262c36;
    color: #8b949e;
    font-size: 11px;
    padding: 2px 8px;
}

/* ── Tooltip ──────────────────────────────────────────── */
QToolTip {
    background-color: #161b22;
    color: #e6edf3;
    border: 1px solid #30363d;
    border-radius: 6px;
    padding: 5px 9px;
    font-size: 12px;
}

/* ── Splitter ─────────────────────────────────────────── */
QSplitter::handle { background: #262c36; }
QSplitter::handle:horizontal { width: 1px; }

/* ── SpeedGraph frame ─────────────────────────────────── */
#speed_graph_frame {
    background-color: #161b22;
    border-top: 1px solid #262c36;
}
"""
