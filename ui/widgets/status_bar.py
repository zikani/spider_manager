"""
status_bar.py - Speed, active count, disk space.
"""

from datetime import datetime

import humanize
import psutil
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QStatusBar, QLabel, QWidget, QHBoxLayout

from ui.themes.theme_manager import is_dark_theme


class DownloadStatusBar(QStatusBar):
    def __init__(self):
        super().__init__()
        self.setAutoFillBackground(True)
        self._muted_labels: list[QLabel] = []

        self._dl_label = QLabel("0 downloading")
        self._ps_label = QLabel("0 paused")
        self._ok_label = QLabel("0 completed")

        self.addWidget(self._make_indicator("#58a6ff", self._dl_label))
        self.addWidget(self._make_indicator("#d29922", self._ps_label))
        self.addWidget(self._make_indicator("#3fb950", self._ok_label))

        right_widget = QWidget()
        right_widget.setStyleSheet("background: transparent;")
        right_layout = QHBoxLayout(right_widget)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(16)

        self.speed_label = QLabel("↓ 0 B/s")
        self.disk_label = QLabel("")
        self.time_label = QLabel("")
        self._muted_labels.extend([self.speed_label, self.disk_label, self.time_label])

        right_layout.addWidget(self.speed_label)
        right_layout.addWidget(self.disk_label)
        right_layout.addWidget(self.time_label)
        self.addPermanentWidget(right_widget)

        self.apply_theme()

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._update_time_disk)
        self.timer.start(1000)
        self._update_time_disk()

    def _make_indicator(self, color, text_label: QLabel):
        widget = QWidget()
        widget.setStyleSheet("background: transparent;")
        layout = QHBoxLayout(widget)
        layout.setContentsMargins(4, 0, 8, 0)
        layout.setSpacing(6)
        dot = QWidget()
        dot.setFixedSize(7, 7)
        dot.setStyleSheet(f"background: {color}; border-radius: 3px;")
        self._muted_labels.append(text_label)
        layout.addWidget(dot)
        layout.addWidget(text_label)
        return widget

    def apply_theme(self) -> None:
        muted = "#8b949e" if is_dark_theme() else "#59636e"
        for lbl in self._muted_labels:
            lbl.setStyleSheet(f"color: {muted}; background: transparent;")

    def update_stats(self, stats: dict, download_path: str | None = None) -> None:
        self._dl_label.setText(f"{stats.get('active', 0)} downloading")
        self._ps_label.setText(f"{stats.get('paused', 0)} paused")
        self._ok_label.setText(f"{stats.get('completed', 0)} completed")
        spd = float(stats.get("total_speed", 0) or 0)
        self.speed_label.setText(
            f"↓ {humanize.naturalsize(spd, binary=True)}/s"
            if spd > 0
            else "↓ 0 B/s"
        )
        self._download_path = download_path

    def _update_time_disk(self):
        self.time_label.setText(datetime.now().strftime("%H:%M:%S"))
        path = getattr(self, "_download_path", None) or ""
        try:
            if path:
                usage = psutil.disk_usage(path)
            else:
                usage = psutil.disk_usage("/")
            self.disk_label.setText(
                f"💾 Disk free: {humanize.naturalsize(usage.free, binary=True)}"
            )
        except Exception:
            self.disk_label.setText("💾 Disk: —")
