"""Add multiple downloads from a list of URLs."""

from pathlib import Path

from PyQt6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QTextEdit,
    QPushButton,
    QLineEdit,
    QFileDialog,
)

from qasync import asyncSlot, asyncWrap

from config import settings as app_settings
from config.constants import category_for_filename
from core.download_engine import DownloadEngine
from core.protocol_handler import UnsupportedProtocolError, is_torrent_or_magnet_url, normalize_url
from core.queue_manager import QueueManager
from ui.download_bridge import DownloadBridge
from ui.widgets.frameless_dialog import FramelessDialog, FramelessMessageBox
from utils.file_utils import sanitize_filename
from utils.url_parser import extract_filename


class BatchDownloadDialog(FramelessDialog):
    def __init__(
        self,
        parent,
        engine: DownloadEngine,
        queue: QueueManager,
        bridge: DownloadBridge,
    ):
        super().__init__(parent)
        self._engine = engine
        self._queue = queue
        self._bridge = bridge
        self.setWindowTitle("Batch download")
        self.resize(540, 400)
        self._build()

    def _build(self):
        layout = self.body_layout
        layout.addWidget(QLabel("One URL per line"))
        self.urls_edit = QTextEdit()
        layout.addWidget(self.urls_edit, stretch=1)

        layout.addWidget(QLabel("Save to"))
        row = QHBoxLayout()
        self.path_edit = QLineEdit()
        self.path_edit.setText(app_settings.get_download_directory())
        b = QPushButton("Browse…")
        b.clicked.connect(self._browse)
        row.addWidget(self.path_edit)
        row.addWidget(b)
        layout.addLayout(row)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        self.add_btn = QPushButton("Add all")
        self.add_btn.setObjectName("primary")
        self.add_btn.clicked.connect(self._on_add)
        btn_row.addWidget(cancel)
        btn_row.addWidget(self.add_btn)
        layout.addLayout(btn_row)

    def _browse(self):
        d = QFileDialog.getExistingDirectory(self, "Download folder", self.path_edit.text())
        if d:
            self.path_edit.setText(d)

    def set_urls(self, urls: list[str]) -> None:
        cleaned = [str(u).strip() for u in (urls or []) if str(u).strip()]
        self.urls_edit.setPlainText("\n".join(cleaned))

    def _on_add(self):
        self._do_add()

    @asyncSlot()
    async def _do_add(self):
        lines = [ln.strip() for ln in self.urls_edit.toPlainText().splitlines() if ln.strip()]
        if not lines:
            await asyncWrap(FramelessMessageBox.information, self, "Batch", "No URLs entered.")
            return

        save_path = self.path_edit.text().strip() or app_settings.get_download_directory()
        Path(save_path).mkdir(parents=True, exist_ok=True)

        from plugins.torrent_plugin import parse_magnet_uri_basic
        from plugins.yt_dlp_plugin import YtDlpPlugin
        from plugins.browser_extension import ExtensionIPCHandler

        yt_plugin = YtDlpPlugin()

        self.add_btn.setEnabled(False)
        errors: list[str] = []
        for raw in lines:
            try:
                url = normalize_url(raw)
            except (UnsupportedProtocolError, ValueError) as e:
                errors.append(f"{raw[:48]}… — {e}")
                continue

            url_lower = url.lower()
            is_magnet = url_lower.startswith("magnet:")
            is_torrent = is_torrent_or_magnet_url(url)
            is_video_or_stream = (
                YtDlpPlugin.is_youtube_url(url)
                or YtDlpPlugin.is_streaming_url(url)
                or ExtensionIPCHandler.is_streaming_url(url)
                or yt_plugin.can_handle(url)
            )

            if is_magnet or is_torrent:
                t_name = "torrent_download"
                info_hash = ""
                trackers = []
                if is_magnet:
                    basic = parse_magnet_uri_basic(url)
                    info_hash = basic.get("info_hash", "")
                    trackers = list(basic.get("tr", []))
                    t_name = basic.get("dn") or (
                        f"magnet_{info_hash[:12]}" if info_hash else "torrent_download"
                    )
                else:
                    extracted = extract_filename(url)
                    if extracted.lower().endswith(".torrent") and len(extracted) > 8:
                        extracted = extracted[:-8]
                    if extracted and extracted != "download":
                        t_name = extracted
                task = self._queue.create_task(
                    url=url,
                    filename=sanitize_filename(t_name),
                    save_path=save_path,
                    category="Torrents",
                )
                task.download_mode = "torrent"
                task.torrent_info_hash = info_hash
                task.torrent_trackers = trackers
                task.total_size = 0
            elif is_video_or_stream:
                task = self._queue.create_task(
                    url=url,
                    filename="video_download",
                    save_path=save_path,
                    category="Video",
                )
                task.download_mode = "ytdlp"
                task.total_size = 0
            else:
                try:
                    meta = await self._engine.probe(url)
                except Exception as e:
                    errors.append(f"{url[:48]}… — {e}")
                    continue
                ctype = (meta.get("content_type") or "").lower()
                name = meta["filename"] or "download"
                name = Path(name).name or "download"
                is_probed_torrent = (
                    bool(meta.get("is_torrent"))
                    or "bittorrent" in ctype
                    or name.lower().endswith(".torrent")
                )
                task = self._queue.create_task(
                    url=meta["url"],
                    filename=name,
                    save_path=save_path,
                    category="Torrents" if is_probed_torrent else category_for_filename(name),
                )
                if is_probed_torrent:
                    task.download_mode = "torrent"
                task.total_size = int(meta.get("size") or 0)
                task.accepts_ranges = bool(meta.get("accepts_ranges", True))

            def _pc(t):
                self._bridge.task_progress.emit(t.id)

            def _sc(_t):
                self._bridge.tasks_changed.emit()
                self._bridge.stats_changed.emit()

            task.progress_callback = _pc
            task.state_callback = _sc
            await self._queue.add(task)

        self._bridge.tasks_changed.emit()
        self._bridge.stats_changed.emit()
        self.add_btn.setEnabled(True)
        if errors:
            await asyncWrap(
                FramelessMessageBox.warning,
                self,
                "Batch complete with errors",
                "\n".join(errors[:12]) + ("\n…" if len(errors) > 12 else ""),
            )
        self.accept()
