"""
category_panel.py - Left sidebar category tree with filters.
"""

from PyQt6.QtCore import Qt, pyqtSignal, QRectF
from PyQt6.QtGui import QFont, QColor, QPainter
from PyQt6.QtWidgets import QWidget, QLabel, QVBoxLayout, QFrame
from utils.icon_manager import icons
from resources.icons.icons import Icons

from config.constants import DownloadState
from core.queue_manager import QueueManager
from ui.themes.theme_manager import is_dark_theme


class CategoryItem(QFrame):
    def __init__(self, icon, text, count=0, active=False, filter_id=""):
        super().__init__()
        self.setFixedHeight(30)
        self.active = active
        self.hovered = False
        self.icon = icon
        self.text = text
        self.count = count
        self.filter_id = filter_id
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMouseTracking(True)
        self.update_style()

    def set_count(self, n: int) -> None:
        self.count = n
        self.update()

    def enterEvent(self, event):
        self.hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.hovered = False
        self.update()
        super().leaveEvent(event)

    def update_style(self):
        self.setStyleSheet("background: transparent; border-radius: 6px;")
        self.update()

    def paintEvent(self, event):
        dark = is_dark_theme()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        rect = QRectF(self.rect()).adjusted(8, 1, -8, -1)
        if self.active:
            bg = QColor(31, 111, 235, 48) if dark else QColor(9, 105, 218, 28)
            painter.setBrush(bg)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(rect, 6, 6)

            accent = QColor("#58a6ff") if dark else QColor("#0969da")
            painter.setBrush(accent)
            painter.drawRoundedRect(
                QRectF(rect.left(), rect.top() + 5, 3, rect.height() - 10), 1.5, 1.5
            )
        elif self.hovered:
            hover_bg = QColor(255, 255, 255, 16) if dark else QColor(15, 23, 42, 12)
            painter.setBrush(hover_bg)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(rect, 6, 6)

        if self.icon:
            icon_rect = QRectF(18, 7, 16, 16)
            self.icon.paint(painter, icon_rect.toRect())

        font = QFont("Segoe UI", 10, QFont.Weight.DemiBold if self.active else QFont.Weight.Normal)
        painter.setFont(font)
        if self.active:
            text_color = QColor("#58a6ff") if dark else QColor("#0969da")
        else:
            text_color = QColor("#e6edf3") if dark else QColor("#1f2328")
        painter.setPen(text_color)
        painter.drawText(42, 20, self.text)

        badge_font = QFont("Segoe UI", 9, QFont.Weight.Bold)
        painter.setFont(badge_font)
        if self.active:
            badge_bg = QColor(88, 166, 255, 45) if dark else QColor(9, 105, 218, 30)
            badge_fg = QColor("#58a6ff") if dark else QColor("#0969da")
        else:
            badge_bg = QColor("#21262d") if dark else QColor("#eaeef2")
            badge_fg = QColor("#8b949e") if dark else QColor("#59636e")
        painter.setBrush(badge_bg)
        painter.setPen(Qt.PenStyle.NoPen)

        badge_text = str(self.count)
        badge_width = max(20, painter.fontMetrics().horizontalAdvance(badge_text) + 12)
        badge_rect = QRectF(self.width() - badge_width - 14, 7, badge_width, 16)

        painter.drawRoundedRect(badge_rect, 8, 8)
        painter.setPen(badge_fg)
        painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, badge_text)
        painter.end()


class CategoryPanel(QWidget):
    filter_changed = pyqtSignal(str)  # type: ignore[call-arg]

    def __init__(self, queue: QueueManager):
        super().__init__()
        self._queue = queue
        self.setObjectName("sidebar")
        self.setFixedWidth(200)
        self.setAutoFillBackground(True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 8, 0, 8)
        layout.setSpacing(2)

        self._section_labels: list[QLabel] = []
        self._dividers: list[QFrame] = []

        def add_section(text):
            label = QLabel(text)
            label.setObjectName("section_header")
            self._section_labels.append(label)
            layout.addWidget(label)

        add_section("CATEGORIES")
        self.all_dl = CategoryItem(
            icons.get_icon(Icons.VIEW_LIST), "All Downloads", 0, active=True, filter_id="all"
        )
        self._wire_item(self.all_dl)
        layout.addWidget(self.all_dl)

        self.item_downloading = CategoryItem(
            icons.get_icon(Icons.PLAY), "Downloading", 0, filter_id="downloading"
        )
        self.item_paused = CategoryItem(
            icons.get_icon(Icons.PAUSE), "Paused", 0, filter_id="paused"
        )
        self.item_completed = CategoryItem(
            icons.get_icon(Icons.STATUS_COMPLETE), "Completed", 0, filter_id="completed"
        )
        self.item_failed = CategoryItem(
            icons.get_icon(Icons.STATUS_ERROR), "Failed", 0, filter_id="failed"
        )
        self.category_items = [
            self.all_dl,
            self.item_downloading,
            self.item_paused,
            self.item_completed,
            self.item_failed,
        ]
        for it in self.category_items[1:]:
            self._wire_item(it)
            layout.addWidget(it)

        div = QFrame()
        div.setFrameShape(QFrame.Shape.HLine)
        div.setFrameShadow(QFrame.Shadow.Plain)
        self._dividers.append(div)
        layout.addWidget(div)

        add_section("FILE TYPE")
        type_specs = [
            (icons.get_icon(Icons.FILE_VIDEO), "Video", "Video"),
            (icons.get_icon(Icons.FILE_AUDIO), "Audio", "Audio"),
            (icons.get_icon(Icons.FILE), "Documents", "Document"),
            (icons.get_icon(Icons.FILE_ARCHIVE), "Archives", "Archive"),
            (icons.get_icon(Icons.SETTINGS), "Programs", "Program"),
            (icons.get_icon(Icons.LINK), "Torrents", "Torrents"),
        ]
        self.type_items: list[CategoryItem] = []
        for icon, label, cat in type_specs:
            it = CategoryItem(icon, label, 0, filter_id=f"cat:{cat}")
            self._wire_item(it)
            self.type_items.append(it)
            layout.addWidget(it)

        div2 = QFrame()
        div2.setFrameShape(QFrame.Shape.HLine)
        div2.setFrameShadow(QFrame.Shadow.Plain)
        self._dividers.append(div2)
        layout.addWidget(div2)

        add_section("SCHEDULER")
        self.sched = CategoryItem(icons.get_icon(Icons.SCHEDULER), "Scheduled", 0, filter_id="all")
        self._wire_item(self.sched)
        layout.addWidget(self.sched)

        self.speed_box = QWidget()
        self.speed_box.setObjectName("speedBox")
        speed_layout = QVBoxLayout(self.speed_box)
        speed_layout.setContentsMargins(14, 12, 14, 12)
        speed_layout.setSpacing(2)

        self._speed_label = QLabel("TOTAL SPEED")
        self.speed_value = QLabel("0.00")
        self._speed_unit = QLabel("MB/s download")

        speed_layout.addWidget(self._speed_label)
        speed_layout.addWidget(self.speed_value)
        speed_layout.addWidget(self._speed_unit)
        layout.addWidget(self.speed_box)

        layout.addStretch()
        self.apply_theme()

    def apply_theme(self) -> None:
        dark = is_dark_theme()
        bg = "#161b22" if dark else "#f6f8fa"
        div_col = "#262c36" if dark else "#d8dee4"
        muted = "#8b949e" if dark else "#59636e"
        accent = "#58a6ff" if dark else "#0969da"
        card_bg = "#0d1117" if dark else "#ffffff"
        card_border = "#282f39" if dark else "#d8dee4"

        pal = self.palette()
        pal.setColor(self.backgroundRole(), QColor(bg))
        self.setPalette(pal)

        for lbl in self._section_labels:
            lbl.setStyleSheet(
                f"color: {muted}; font-size: 10px; font-weight: 700; "
                "letter-spacing: 0.8px; padding: 10px 16px 4px; background: transparent;"
            )
        for d in self._dividers:
            d.setStyleSheet(
                f"background-color: {div_col}; margin: 6px 14px; height: 1px; border: none;"
            )

        self.speed_box.setStyleSheet(
            f"#speedBox {{ background-color: {card_bg}; border: 1px solid {card_border}; "
            f"border-radius: 8px; margin: 8px 12px; }}"
        )
        self._speed_label.setStyleSheet(
            f"color: {muted}; font-size: 10px; font-weight: 700; letter-spacing: 0.6px; background: transparent;"
        )
        self.speed_value.setStyleSheet(
            f"color: {accent}; font-size: 20px; font-weight: 700; background: transparent;"
        )
        self._speed_unit.setStyleSheet(f"color: {muted}; font-size: 11px; background: transparent;")

        for it in self.category_items + self.type_items + [self.sched]:
            it.update()

    def _wire_item(self, item: CategoryItem):
        def handler(_e, it=item):
            self._set_active(it)
            self.filter_changed.emit(it.filter_id)

        item.mousePressEvent = handler  # type: ignore[method-assign]

    def _set_active(self, item: CategoryItem):
        for it in self.category_items + self.type_items + [self.sched]:
            it.active = it is item
            it.update_style()
        self.update()

    def update_counts(self) -> None:
        tasks = self._queue.tasks_snapshot()
        n_all = len(tasks)
        n_dl = sum(
            1 for t in tasks if t.state in (DownloadState.DOWNLOADING, DownloadState.MERGING)
        )
        n_ps = sum(1 for t in tasks if t.state == DownloadState.PAUSED)
        n_ok = sum(1 for t in tasks if t.state == DownloadState.COMPLETED)
        n_fail = sum(1 for t in tasks if t.state in (DownloadState.ERROR, DownloadState.CANCELLED))

        self.all_dl.set_count(n_all)
        self.item_downloading.set_count(n_dl)
        self.item_paused.set_count(n_ps)
        self.item_completed.set_count(n_ok)
        self.item_failed.set_count(n_fail)

        by_cat: dict[str, int] = {}
        for t in tasks:
            by_cat[t.category] = by_cat.get(t.category, 0) + 1
        for it in self.type_items:
            key = it.filter_id[4:] if it.filter_id.startswith("cat:") else ""
            it.set_count(by_cat.get(key, 0))

        self.sched.set_count(0)

    def set_total_speed_mbps(self, mbps: float) -> None:
        self.speed_value.setText(f"{mbps:.2f}")
