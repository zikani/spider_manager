"""Light stylesheet for Spider Manager (modern crisp light UI)."""

LIGHT_QSS = """
QWidget {
    background-color: #ffffff;
    color: #1f2328;
    font-family: "Segoe UI", "SF Pro Text", "Inter", "Helvetica Neue", Arial, sans-serif;
    font-size: 13px;
    border: none;
    outline: none;
}
QMainWindow { background-color: #ffffff; }
QLabel { background-color: transparent; }

/* ── Frameless Dialog Chrome ─────────────────────────── */
QDialog {
    background-color: transparent;
}
#dialogContainer {
    background-color: #ffffff;
    border: 1px solid #d0d7de;
    border-radius: 10px;
}
#dialogTitleBar {
    background-color: #f6f8fa;
    border-bottom: 1px solid #d8dee4;
    border-top-left-radius: 10px;
    border-top-right-radius: 10px;
}
#dialogTitleLabel {
    color: #1f2328;
    font-size: 12px;
    font-weight: 600;
    letter-spacing: 0.2px;
}
#dialogBody {
    background-color: #ffffff;
    border-bottom-left-radius: 10px;
    border-bottom-right-radius: 10px;
}
QPushButton#dialogMinBtn,
QPushButton#dialogCloseBtn {
    background-color: transparent;
    border: none;
    border-radius: 6px;
    color: #59636e;
    font-size: 13px;
    font-weight: 600;
    padding: 0px;
    min-width: 26px;
    max-width: 26px;
    min-height: 26px;
    max-height: 26px;
}
QPushButton#dialogMinBtn:hover {
    background-color: #eaeef2;
    color: #1f2328;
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
    background-color: #f6f8fa;
    color: #1f2328;
    border: 1px solid #d0d7de;
    border-radius: 6px;
    padding: 6px 14px;
    font-size: 12px;
    font-weight: 500;
}
QPushButton:hover {
    background-color: #eaeef2;
    border-color: #afb8c1;
}
QPushButton:pressed {
    background-color: #d8dee4;
}
QPushButton:disabled {
    background-color: #f6f8fa;
    color: #8c959f;
    border-color: #d8dee4;
}
QPushButton#primary,
QPushButton#primaryButton,
QPushButton:default {
    background-color: #0969da;
    border: 1px solid #0969da;
    color: #ffffff;
    font-weight: 600;
}
QPushButton#primary:hover,
QPushButton#primaryButton:hover,
QPushButton:default:hover {
    background-color: #0550ae;
    border-color: #0550ae;
}
QPushButton#danger {
    background-color: rgba(207, 34, 46, 0.08);
    border: 1px solid rgba(207, 34, 46, 0.35);
    color: #cf222e;
}
QPushButton#danger:hover {
    background-color: #cf222e;
    border-color: #cf222e;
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
    background-color: #ffffff;
    color: #1f2328;
    border: 1px solid #d0d7de;
    border-radius: 6px;
    padding: 5px 10px;
    selection-background-color: #0969da;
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
    border-color: #0969da;
}
#dialogHeader {
    font-size: 16px;
    font-weight: 700;
    color: #1f2328;
    padding: 4px 0px;
}
#mutedLabel {
    color: #59636e;
    font-size: 12px;
}
QLineEdit:read-only {
    background-color: #f6f8fa;
    color: #59636e;
}
QComboBox::drop-down {
    border: none;
    width: 24px;
}
QComboBox QAbstractItemView {
    background-color: #ffffff;
    color: #1f2328;
    border: 1px solid #d0d7de;
    border-radius: 6px;
    selection-background-color: rgba(9, 105, 218, 0.14);
    selection-color: #1f2328;
    padding: 4px;
}

/* ── Group Boxes & Cards ─────────────────────────────── */
QGroupBox {
    background-color: #f8fafc;
    border: 1px solid #d8dee4;
    border-radius: 8px;
    margin-top: 12px;
    padding: 14px 12px 10px 12px;
    font-weight: 600;
    color: #1f2328;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 6px;
    color: #59636e;
    font-size: 11px;
    font-weight: 600;
    letter-spacing: 0.4px;
}
#pathCard,
#cardPanel {
    background-color: #f6f8fa;
    border: 1px solid #d0d7de;
    border-radius: 6px;
    padding: 6px 10px;
    color: #59636e;
}
#propValueLabel {
    background-color: #ffffff;
    border: 1px solid #d8dee4;
    border-radius: 5px;
    padding: 4px 8px;
    color: #1f2328;
}

/* ── CheckBoxes & Radios ─────────────────────────────── */
QCheckBox, QRadioButton {
    background-color: transparent;
    spacing: 8px;
    color: #1f2328;
}
QCheckBox::indicator, QRadioButton::indicator {
    width: 16px;
    height: 16px;
    border: 1px solid #afb8c1;
    background-color: #ffffff;
}
QCheckBox::indicator { border-radius: 4px; }
QRadioButton::indicator { border-radius: 8px; }
QCheckBox::indicator:hover, QRadioButton::indicator:hover {
    border-color: #0969da;
}
QCheckBox::indicator:checked, QRadioButton::indicator:checked {
    background-color: #0969da;
    border-color: #0969da;
}

/* ── Lists & Tables ──────────────────────────────────── */
QListWidget,
QTableWidget,
QTreeWidget {
    background-color: #ffffff;
    border: 1px solid #d8dee4;
    border-radius: 8px;
    gridline-color: rgba(208, 215, 222, 0.7);
    alternate-background-color: #f8fafc;
    selection-background-color: rgba(9, 105, 218, 0.12);
    selection-color: #1f2328;
    padding: 2px;
}
QListWidget::item { padding: 5px 8px; border-radius: 5px; }
QListWidget::item:selected,
QTableWidget::item:selected {
    background-color: rgba(9, 105, 218, 0.14);
    color: #0550ae;
}
QListWidget::item:hover { background-color: #f3f4f6; }

/* ── Menu Bar ─────────────────────────────────────────── */
QMenuBar {
    background-color: #f6f8fa;
    color: #1f2328;
    border-bottom: 1px solid #d0d7de;
    padding: 2px 6px;
}
QMenuBar::item { padding: 4px 10px; border-radius: 5px; }
QMenuBar::item:selected { background-color: #eaeef2; }

QMenu {
    background-color: #ffffff;
    border: 1px solid #d0d7de;
    border-radius: 8px;
    padding: 5px;
}
QMenu::item { padding: 6px 24px 6px 12px; border-radius: 5px; }
QMenu::item:selected { background-color: #eef2ff; color: #0969da; }
QMenu::separator { height: 1px; background: #d0d7de; margin: 4px 8px; }

/* ── Toolbar ──────────────────────────────────────────── */
QToolBar {
    background-color: #f6f8fa;
    border-bottom: 1px solid #d0d7de;
    spacing: 6px;
    padding: 6px 12px;
}
QToolButton {
    background-color: #ffffff;
    border: 1px solid #d0d7de;
    border-radius: 6px;
    padding: 5px 12px;
    color: #1f2328;
    font-size: 12px;
    font-weight: 500;
}
QToolButton:hover { background-color: #eaeef2; }
QToolButton:pressed { background-color: #d0d7de; }
QToolButton#primaryButton { background-color: #0969da; border-color: #0969da; color: #ffffff; font-weight: 600; }
QToolButton#primaryButton:hover { background-color: #0550ae; }

/* ── Sidebar ──────────────────────────────────────────── */
#sidebar {
    background-color: #f6f8fa;
    border-right: 1px solid #d0d7de;
}
#sidebar QLabel#section_header {
    color: #59636e;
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
    color: #1f2328;
    background: transparent;
    border: none;
    font-size: 12px;
}
#sidebar QPushButton:hover { background-color: #eaeef2; }
#sidebar QPushButton:checked {
    background-color: rgba(9, 105, 218, 0.1);
    color: #0969da;
    font-weight: 600;
}

/* ── Table ────────────────────────────────────────────── */
QTableView {
    background-color: #ffffff;
    alternate-background-color: #f8fafc;
    color: #1f2328;
    gridline-color: rgba(208, 215, 222, 0.7);
    selection-background-color: rgba(9, 105, 218, 0.14);
    selection-color: #0550ae;
    border: none;
    outline: none;
}
QTableView::item {
    padding: 9px 12px;
    border-bottom: 1px solid rgba(208, 215, 222, 0.45);
}
QTableView::item:hover {
    background-color: #f3f4f6;
}
QTableView::item:selected {
    background-color: rgba(9, 105, 218, 0.14);
    color: #0550ae;
}
QTableView::item:selected:!active {
    background-color: rgba(9, 105, 218, 0.10);
    color: #1f2328;
}
QTableCornerButton::section {
    background-color: #f6f8fa;
    border: none;
    border-bottom: 1px solid #d0d7de;
}
QHeaderView::section {
    background-color: #f6f8fa;
    color: #59636e;
    padding: 8px 12px;
    border: none;
    border-bottom: 1px solid #d0d7de;
    font-weight: 600;
    font-size: 10px;
    text-transform: uppercase;
    letter-spacing: 0.5px;
}

/* ── Progress Bar ─────────────────────────────────────── */
QProgressBar {
    background-color: #eaeef2;
    border: 1px solid #d0d7de;
    border-radius: 6px;
    min-height: 10px;
    text-align: center;
    color: #1f2328;
    font-size: 11px;
    font-weight: 600;
}
QProgressBar::chunk {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
        stop:0 #0969da, stop:1 #54aeff);
    border-radius: 5px;
}
QProgressBar#complete::chunk {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
        stop:0 #1a7f37, stop:1 #2da44e);
}
QProgressBar#error::chunk {
    background-color: #cf222e;
}

/* ── Tabs ─────────────────────────────────────────────── */
QTabBar::tab {
    background: transparent;
    padding: 8px 14px;
    color: #59636e;
    border-bottom: 2px solid transparent;
    font-size: 12px;
    font-weight: 500;
}
QTabBar::tab:selected { color: #0969da; border-bottom: 2px solid #0969da; font-weight: 600; }
QTabBar::tab:hover { color: #1f2328; }
QTabWidget::pane {
    border-top: 1px solid #d8dee4;
    padding-top: 6px;
}

/* ── Sliders & ScrollBars ────────────────────────────── */
QSlider::groove:horizontal {
    height: 4px;
    background: #d8dee4;
    border-radius: 2px;
}
QSlider::sub-page:horizontal {
    background: #0969da;
    border-radius: 2px;
}
QSlider::handle:horizontal {
    background: #0969da;
    border: 2px solid #ffffff;
    width: 14px;
    height: 14px;
    margin: -5px 0;
    border-radius: 7px;
}
QScrollArea { background: transparent; border: none; }
QScrollBar:vertical { background: transparent; width: 8px; margin: 2px; }
QScrollBar::handle:vertical { background: #d0d7de; border-radius: 4px; min-height: 28px; }
QScrollBar::handle:vertical:hover { background: #afb8c1; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; height: 0px; }
QScrollBar:horizontal { background: transparent; height: 8px; margin: 2px; }
QScrollBar::handle:horizontal { background: #d0d7de; border-radius: 4px; min-width: 28px; }
QScrollBar::handle:horizontal:hover { background: #afb8c1; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal,
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal { background: transparent; width: 0px; }

/* ── Status Bar ───────────────────────────────────────── */
QStatusBar {
    background-color: #f6f8fa;
    border-top: 1px solid #d0d7de;
    color: #59636e;
    font-size: 11px;
    padding: 2px 8px;
}

/* ── Tooltip ──────────────────────────────────────────── */
QToolTip {
    background-color: #ffffff;
    color: #1f2328;
    border: 1px solid #d0d7de;
    border-radius: 6px;
    padding: 5px 9px;
    font-size: 12px;
}

/* ── Splitter ─────────────────────────────────────────── */
QSplitter::handle { background: #d8dee4; }
QSplitter::handle:horizontal { width: 1px; }

/* ── SpeedGraph frame ─────────────────────────────────── */
#speed_graph_frame {
    background-color: #f6f8fa;
    border-top: 1px solid #d0d7de;
}
"""
