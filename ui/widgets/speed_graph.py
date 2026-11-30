"""
speed_graph.py - Real-time speed chart (QWidget with custom paint).
"""

from collections import deque

from PyQt6.QtCore import Qt, QPointF
from PyQt6.QtGui import QPainter, QColor, QPen, QBrush, QLinearGradient, QPolygonF
from PyQt6.QtWidgets import QWidget

from ui.themes.theme_manager import is_dark_theme


class SpeedGraph(QWidget):
    def __init__(self):
        super().__init__()
        self.setObjectName("speed_graph_frame")
        self.setFixedHeight(92)
        self.setAutoFillBackground(True)

        self.data = deque(maxlen=60)
        for _ in range(60):
            self.data.append(0.0)
        self.peak = 0.0
        self.apply_theme()

    def apply_theme(self) -> None:
        dark = is_dark_theme()
        pal = self.palette()
        pal.setColor(self.backgroundRole(), QColor("#161b22" if dark else "#f6f8fa"))
        self.setPalette(pal)
        self.update()

    def add_sample_mbps(self, speed_bps: float) -> None:
        mbps = speed_bps / (1024 * 1024) if speed_bps > 0 else 0.0
        self.data.append(mbps)
        if mbps > self.peak:
            self.peak = mbps
        self.update()

    def paintEvent(self, event):
        dark = is_dark_theme()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w = self.width()
        h = self.height()

        bg_outer = QColor("#161b22" if dark else "#f6f8fa")
        bg_inner = QColor("#0d1117" if dark else "#ffffff")
        border_col = QColor("#282f39" if dark else "#d8dee4")
        grid_col = QColor("#21262d" if dark else "#eaeef2")
        muted_col = QColor("#8b949e" if dark else "#59636e")
        accent = QColor("#58a6ff" if dark else "#0969da")

        painter.fillRect(self.rect(), bg_outer)

        painter.setPen(muted_col)
        painter.drawText(10, 16, "↓ Download Speed (last 60s)")
        peak_text = f"Peak: {self.peak:.1f} MB/s"
        painter.drawText(w - painter.fontMetrics().horizontalAdvance(peak_text) - 10, 16, peak_text)

        graph_left = 10
        graph_top = 24
        graph_width = max(10, w - 20)
        graph_height = max(10, h - 32)

        painter.setPen(QPen(border_col, 1))
        painter.setBrush(bg_inner)
        painter.drawRoundedRect(graph_left, graph_top, graph_width, graph_height, 6, 6)

        pen = QPen(grid_col, 0.75)
        painter.setPen(pen)
        for frac in [0.25, 0.5, 0.75]:
            y = graph_top + graph_height * (1 - frac)
            painter.drawLine(graph_left + 1, int(y), graph_left + graph_width - 1, int(y))

        max_val = max(max(self.data), 0.01) if self.data else 0.01
        points = []
        n = len(self.data)
        for i, val in enumerate(self.data):
            x = graph_left + (i / max(n - 1, 1)) * graph_width
            y = graph_top + graph_height - (val / max_val) * (graph_height - 4) - 2
            points.append(QPointF(x, y))

        gradient = QLinearGradient(0, graph_top, 0, graph_top + graph_height)
        gradient.setColorAt(0, QColor(accent.red(), accent.green(), accent.blue(), 72))
        gradient.setColorAt(1, QColor(accent.red(), accent.green(), accent.blue(), 0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(gradient))

        poly = [QPointF(graph_left, graph_top + graph_height)]
        poly.extend(points)
        poly.append(QPointF(graph_left + graph_width, graph_top + graph_height))
        painter.drawPolygon(QPolygonF(poly))

        pen = QPen(accent, 1.8)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        for i in range(len(points) - 1):
            painter.drawLine(points[i], points[i + 1])

        painter.end()
