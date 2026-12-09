"""
properties_window.py - Modern frameless download properties dialog.
"""

import asyncio
import time
import humanize
from PyQt6.QtCore import Qt, pyqtSlot
from PyQt6.QtWidgets import (
    QDialog,
    QFormLayout,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QGroupBox,
    QGridLayout,
    QTabWidget,
    QWidget,
)
from utils.icon_manager import icons
from resources.icons.icons import Icons
from core.download_engine import DownloadState, DownloadTask
from ui.widgets.frameless_dialog import FramelessDialog


class PropertiesWindow(FramelessDialog):
    """Modern frameless download properties dialog."""

    def __init__(self, parent, task: DownloadTask, queue=None):
        super().__init__(parent, resizable=True)
        self.task = task
        self._queue = queue
        self.setWindowTitle("Download Properties")
        self.setMinimumSize(520, 460)
        self.setModal(True)
        self.resize(560, 520)

        self._setup_ui()

    def _make_value_label(
        self, text: str, extra_style: str = "", selectable: bool = False
    ) -> QLabel:
        lbl = QLabel(text)
        lbl.setObjectName("propValueLabel")
        lbl.setWordWrap(True)
        if extra_style:
            lbl.setStyleSheet(extra_style)
        if selectable:
            lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        return lbl

    def _setup_ui(self):
        layout = self.body_layout
        layout.setSpacing(10)

        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)

        general_tab = QWidget()
        general_layout = QVBoxLayout(general_tab)
        general_layout.setContentsMargins(10, 10, 10, 10)
        general_layout.setSpacing(10)

        file_group = QGroupBox("File Information")
        file_layout = QGridLayout()
        file_layout.setSpacing(8)
        file_layout.setContentsMargins(10, 16, 10, 10)

        file_layout.addWidget(QLabel("Filename:"), 0, 0)
        self.filename_label = self._make_value_label(self.task.filename, "font-weight: 600;")
        file_layout.addWidget(self.filename_label, 0, 1)

        file_layout.addWidget(QLabel("URL:"), 1, 0)
        self.url_label = self._make_value_label(self.task.url, "color: #58a6ff;", selectable=True)
        file_layout.addWidget(self.url_label, 1, 1)

        file_layout.addWidget(QLabel("Save location:"), 2, 0)
        save_path = getattr(self.task, "save_path", "Unknown")
        self.save_path_label = self._make_value_label(save_path, selectable=True)
        file_layout.addWidget(self.save_path_label, 2, 1)
        file_layout.setColumnStretch(1, 1)

        file_group.setLayout(file_layout)
        general_layout.addWidget(file_group)
        general_layout.addStretch()

        progress_tab = QWidget()
        progress_layout = QVBoxLayout(progress_tab)
        progress_layout.setContentsMargins(10, 10, 10, 10)
        progress_layout.setSpacing(10)

        progress_group = QGroupBox("Download Progress")
        progress_info_layout = QGridLayout()
        progress_info_layout.setSpacing(8)
        progress_info_layout.setContentsMargins(10, 16, 10, 10)

        progress_info_layout.addWidget(QLabel("File size:"), 0, 0)
        size_text = (
            humanize.naturalsize(self.task.total_size, binary=True)
            if self.task.total_size > 0
            else "Unknown"
        )
        self.size_label = self._make_value_label(size_text, "font-weight: 600;")
        progress_info_layout.addWidget(self.size_label, 0, 1)

        progress_info_layout.addWidget(QLabel("Downloaded:"), 1, 0)
        downloaded_text = humanize.naturalsize(self.task.downloaded, binary=True)
        self.downloaded_label = self._make_value_label(
            downloaded_text, "font-weight: 600; color: #3fb950;"
        )
        progress_info_layout.addWidget(self.downloaded_label, 1, 1)

        progress_info_layout.addWidget(QLabel("Progress:"), 2, 0)
        progress_text = f"{self.task.progress:.2f}%"
        self.progress_label = self._make_value_label(
            progress_text, "font-weight: 600; color: #58a6ff;"
        )
        progress_info_layout.addWidget(self.progress_label, 2, 1)

        progress_info_layout.addWidget(QLabel("State:"), 3, 0)
        state_value = (
            self.task.state.value if hasattr(self.task.state, "value") else str(self.task.state)
        )
        state_text = state_value.replace("_", " ").title()
        state_color = "#f85149" if state_value in ["ERROR", "CANCELLED"] else "#3fb950"
        self.state_label = self._make_value_label(
            state_text, f"font-weight: 600; color: {state_color};"
        )
        progress_info_layout.addWidget(self.state_label, 3, 1)
        progress_info_layout.setColumnStretch(1, 1)

        progress_group.setLayout(progress_info_layout)
        progress_layout.addWidget(progress_group)

        speed_group = QGroupBox("Speed Information")
        speed_layout = QGridLayout()
        speed_layout.setSpacing(8)
        speed_layout.setContentsMargins(10, 16, 10, 10)

        speed_layout.addWidget(QLabel("Current speed:"), 0, 0)
        speed_text = (
            humanize.naturalsize(self.task.speed, binary=True) + "/s"
            if self.task.speed > 0
            else "0 B/s"
        )
        self.speed_label = self._make_value_label(speed_text, "font-weight: 600; color: #58a6ff;")
        speed_layout.addWidget(self.speed_label, 0, 1)

        speed_layout.addWidget(QLabel("Average speed:"), 1, 0)
        avg_speed = self._calculate_average_speed()
        avg_speed_text = (
            humanize.naturalsize(avg_speed, binary=True) + "/s" if avg_speed > 0 else "0 B/s"
        )
        self.avg_speed_label = self._make_value_label(avg_speed_text)
        speed_layout.addWidget(self.avg_speed_label, 1, 1)

        speed_layout.addWidget(QLabel("Time remaining:"), 2, 0)
        eta_text = self._format_eta(self.task.eta)
        self.eta_label = self._make_value_label(eta_text, "font-weight: 600;")
        speed_layout.addWidget(self.eta_label, 2, 1)
        speed_layout.setColumnStretch(1, 1)

        speed_group.setLayout(speed_layout)
        progress_layout.addWidget(speed_group)
        progress_layout.addStretch()

        time_tab = QWidget()
        time_layout = QVBoxLayout(time_tab)
        time_layout.setContentsMargins(10, 10, 10, 10)
        time_layout.setSpacing(10)

        time_group = QGroupBox("Time Information")
        time_info_layout = QGridLayout()
        time_info_layout.setSpacing(8)
        time_info_layout.setContentsMargins(10, 16, 10, 10)

        time_info_layout.addWidget(QLabel("Added to queue:"), 0, 0)
        created_text = (
            time.strftime(
                "%Y-%m-%d %H:%M:%S", time.localtime(getattr(self.task, "created_at", time.time()))
            )
            if hasattr(self.task, "created_at")
            else "Unknown"
        )
        self.created_label = self._make_value_label(created_text)
        time_info_layout.addWidget(self.created_label, 0, 1)

        time_info_layout.addWidget(QLabel("Download started:"), 1, 0)
        started_text = (
            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.task.started_at))
            if self.task.started_at
            else "Not started"
        )
        self.started_label = self._make_value_label(started_text)
        time_info_layout.addWidget(self.started_label, 1, 1)

        time_info_layout.addWidget(QLabel("Completed:"), 2, 0)
        completed_text = (
            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.task.completed_at))
            if self.task.completed_at
            else "Not completed"
        )
        self.completed_label = self._make_value_label(completed_text)
        time_info_layout.addWidget(self.completed_label, 2, 1)

        time_info_layout.addWidget(QLabel("Duration:"), 3, 0)
        duration_text = self._calculate_duration()
        self.duration_label = self._make_value_label(duration_text, "font-weight: 600;")
        time_info_layout.addWidget(self.duration_label, 3, 1)
        time_info_layout.setColumnStretch(1, 1)

        time_group.setLayout(time_info_layout)
        time_layout.addWidget(time_group)
        time_layout.addStretch()

        technical_tab = QWidget()
        technical_layout = QVBoxLayout(technical_tab)
        technical_layout.setContentsMargins(10, 10, 10, 10)
        technical_layout.setSpacing(10)

        technical_group = QGroupBox("Technical Details")
        technical_info_layout = QGridLayout()
        technical_info_layout.setSpacing(8)
        technical_info_layout.setContentsMargins(10, 16, 10, 10)

        technical_info_layout.addWidget(QLabel("Task ID:"), 0, 0)
        self.id_label = self._make_value_label(
            self.task.id, "font-family: monospace;", selectable=True
        )
        technical_info_layout.addWidget(self.id_label, 0, 1)

        technical_info_layout.addWidget(QLabel("Category:"), 1, 0)
        category_text = getattr(self.task, "category", "Uncategorized")
        self.category_label = self._make_value_label(category_text)
        technical_info_layout.addWidget(self.category_label, 1, 1)

        technical_info_layout.addWidget(QLabel("Segments:"), 2, 0)
        segments_count = len(getattr(self.task, "segments", []))
        self.segments_label = self._make_value_label(str(segments_count))
        technical_info_layout.addWidget(self.segments_label, 2, 1)

        technical_info_layout.addWidget(QLabel("Resume support:"), 3, 0)
        resume_text = "Yes" if getattr(self.task, "supports_resume", True) else "No"
        resume_color = "#3fb950" if resume_text == "Yes" else "#f85149"
        self.resume_label = self._make_value_label(
            resume_text, f"font-weight: 600; color: {resume_color};"
        )
        technical_info_layout.addWidget(self.resume_label, 3, 1)

        if getattr(self.task, "download_mode", "") == "torrent":
            ih = getattr(self.task, "torrent_info_hash", "") or "Pending"
            seeds = int(getattr(self.task, "torrent_seeds", 0) or 0)
            peers = int(getattr(self.task, "torrent_peers", 0) or 0)
            ratio = float(getattr(self.task, "torrent_ratio", 0.0) or 0.0)
            up = int(getattr(self.task, "torrent_uploaded", 0) or 0)
            tfiles = len(getattr(self.task, "torrent_files", []) or [])
            ttrackers = len(getattr(self.task, "torrent_trackers", []) or [])
            technical_info_layout.addWidget(QLabel("Info Hash:"), 4, 0)
            ih_lbl = self._make_value_label(ih, "font-family: monospace;", selectable=True)
            technical_info_layout.addWidget(ih_lbl, 4, 1)
            technical_info_layout.addWidget(QLabel("Swarm:"), 5, 0)
            technical_info_layout.addWidget(
                self._make_value_label(
                    f"Seeds: {seeds} • Peers: {peers} • Ratio: {ratio:.2f} • Uploaded: {humanize.naturalsize(up, binary=True)}"
                ),
                5,
                1,
            )
            technical_info_layout.addWidget(QLabel("Torrent Contents:"), 6, 0)
            technical_info_layout.addWidget(
                self._make_value_label(f"{tfiles} file(s) • {ttrackers} tracker(s)"),
                6,
                1,
            )
        technical_info_layout.setColumnStretch(1, 1)

        technical_group.setLayout(technical_info_layout)
        technical_layout.addWidget(technical_group)
        technical_layout.addStretch()

        self.tabs.addTab(general_tab, "General")
        self.tabs.addTab(progress_tab, "Progress")
        self.tabs.addTab(time_tab, "Time")
        self.tabs.addTab(technical_tab, "Technical")

        button_layout = QHBoxLayout()
        button_layout.setContentsMargins(0, 6, 0, 0)

        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.setIcon(icons.get_icon(Icons.DOWNLOAD))
        self.refresh_btn.clicked.connect(self._refresh_data)
        button_layout.addWidget(self.refresh_btn)

        self.edit_conn_btn = QPushButton("Edit URL / Headers…")
        self.edit_conn_btn.setIcon(icons.get_icon(Icons.OPTIONS_DOTS))
        self.edit_conn_btn.setEnabled(getattr(self.task, "state", "") != DownloadState.COMPLETED)
        self.edit_conn_btn.clicked.connect(self._open_edit_connection_dialog)
        button_layout.addWidget(self.edit_conn_btn)

        button_layout.addStretch()

        self.close_btn = QPushButton("Close")
        self.close_btn.setObjectName("primary")
        self.close_btn.setDefault(True)
        self.close_btn.clicked.connect(self.accept)
        button_layout.addWidget(self.close_btn)

        layout.addLayout(button_layout)

    def _open_edit_connection_dialog(self):
        dlg = FramelessDialog(self, resizable=True)
        dlg.setWindowTitle("Edit URL & Headers (Keep Downloaded Progress)")
        dlg.setMinimumWidth(520)
        form = QFormLayout()

        url_edit = QLineEdit(self.task.url)
        ref_edit = QLineEdit(getattr(self.task, "referrer", "") or "")
        hdrs_edit = QPlainTextEdit()
        hdrs_edit.setMaximumHeight(140)
        hdrs_edit.setPlaceholderText("Key: Value (one header per line)")
        existing_lines = [
            f"{k}: {v}"
            for k, v in (getattr(self.task, "headers", None) or {}).items()
            if isinstance(v, (str, int, float))
        ]
        hdrs_edit.setPlainText("\n".join(existing_lines))

        form.addRow("Download URL:", url_edit)
        form.addRow("Referrer:", ref_edit)
        form.addRow("HTTP Headers:", hdrs_edit)
        dlg.body_layout.addLayout(form)

        row = QHBoxLayout()
        row.addStretch()
        cancel_b = QPushButton("Cancel")
        cancel_b.clicked.connect(dlg.reject)
        save_b = QPushButton("Apply (Preserve .part files)")
        save_b.setObjectName("primary")
        save_b.clicked.connect(dlg.accept)
        row.addWidget(cancel_b)
        row.addWidget(save_b)
        dlg.body_layout.addLayout(row)

        if dlg.exec() == QDialog.DialogCode.Accepted:
            new_url = url_edit.text().strip()
            new_ref = ref_edit.text().strip()
            new_hdrs: dict[str, str] = {}
            for line in hdrs_edit.toPlainText().splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    if k.strip():
                        new_hdrs[k.strip()] = v.strip()
            # Keep non-string structured options such as torrent_options / ftp
            for k, v in (getattr(self.task, "headers", None) or {}).items():
                if not isinstance(v, (str, int, float)):
                    new_hdrs[k] = v

            if self._queue is not None:
                asyncio.ensure_future(
                    self._queue.update_task_connection(
                        self.task.id,
                        url=new_url,
                        headers=new_hdrs,
                        referrer=new_ref,
                        reset_segments=False,
                    )
                )
            else:
                if new_url:
                    self.task.url = new_url
                self.task.headers = new_hdrs
                self.task.referrer = new_ref

            self.url_label.setText(new_url or self.task.url)
            self._refresh_data()

    def _calculate_average_speed(self) -> float:
        if not self.task.started_at or self.task.downloaded == 0:
            return 0.0
        elapsed_time = time.time() - self.task.started_at
        if elapsed_time <= 0:
            return 0.0
        return self.task.downloaded / elapsed_time

    def _format_eta(self, seconds: int) -> str:
        if seconds <= 0:
            return "Unknown"
        if seconds < 60:
            return f"{seconds}s"
        m, s = divmod(seconds, 60)
        if m < 60:
            return f"{m}m {s}s"
        h, m = divmod(m, 60)
        if h < 24:
            return f"{h}h {m}m"
        d, h = divmod(h, 24)
        return f"{d}d {h}h"

    def _calculate_duration(self) -> str:
        if not self.task.started_at:
            return "Not started"
        state_val = (
            self.task.state.value if hasattr(self.task.state, "value") else str(self.task.state)
        )
        if self.task.completed_at:
            duration = self.task.completed_at - self.task.started_at
        elif state_val in ["DOWNLOADING", "PAUSED"]:
            duration = time.time() - self.task.started_at
        else:
            return "N/A"
        if duration <= 0:
            return "0s"
        if duration < 60:
            return f"{int(duration)}s"
        m, s = divmod(int(duration), 60)
        if m < 60:
            return f"{m}m {s}s"
        h, m = divmod(m, 60)
        if h < 24:
            return f"{h}h {m}m"
        d, h = divmod(h, 24)
        return f"{d}d {h}h"

    @pyqtSlot()
    def _refresh_data(self):
        size_text = (
            humanize.naturalsize(self.task.total_size, binary=True)
            if self.task.total_size > 0
            else "Unknown"
        )
        self.size_label.setText(size_text)

        downloaded_text = humanize.naturalsize(self.task.downloaded, binary=True)
        self.downloaded_label.setText(downloaded_text)

        self.progress_label.setText(f"{self.task.progress:.2f}%")

        state_value = (
            self.task.state.value if hasattr(self.task.state, "value") else str(self.task.state)
        )
        state_text = state_value.replace("_", " ").title()
        self.state_label.setText(state_text)
        state_color = "#f85149" if state_value in ["ERROR", "CANCELLED"] else "#3fb950"
        self.state_label.setStyleSheet(f"font-weight: 600; color: {state_color};")

        speed_text = (
            humanize.naturalsize(self.task.speed, binary=True) + "/s"
            if self.task.speed > 0
            else "0 B/s"
        )
        self.speed_label.setText(speed_text)

        avg_speed = self._calculate_average_speed()
        avg_speed_text = (
            humanize.naturalsize(avg_speed, binary=True) + "/s" if avg_speed > 0 else "0 B/s"
        )
        self.avg_speed_label.setText(avg_speed_text)

        self.eta_label.setText(self._format_eta(self.task.eta))
        self.duration_label.setText(self._calculate_duration())
