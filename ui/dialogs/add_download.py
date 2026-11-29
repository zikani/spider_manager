"""Add single download: probe URL and enqueue."""

from pathlib import Path

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (
    QDialog,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QFileDialog,
    QMessageBox,
    QComboBox,
)
from utils.icon_manager import icons
from resources.icons.icons import Icons

from qasync import asyncSlot

from config import settings as app_settings
from core.download_engine import DownloadEngine
from core.protocol_handler import UnsupportedProtocolError, normalize_url
from core.queue_manager import QueueManager
from ui.download_bridge import DownloadBridge
from utils.file_utils import sanitize_filename
from utils.mime_detector import category_from_metadata


class AddDownloadDialog(QDialog):
    def __init__(
        self,
        parent,
        engine: DownloadEngine,
        queue: QueueManager,
        bridge: DownloadBridge,
        initial_url: str = "",
    ):
        super().__init__(parent)
        self._engine = engine
        self._queue = queue
        self._bridge = bridge
        self._initial_url = (initial_url or "").strip()
        self._probed_result = None
        self._detect_timer = QTimer(self)
        self._detect_timer.setSingleShot(True)
        self._detect_timer.setInterval(650)
        self._detect_timer.timeout.connect(self._on_detect_clicked)
        self.setWindowTitle("Add download")
        self.setMinimumWidth(520)
        self._build()
        if self._initial_url:
            self._detect_timer.start(150)

    def _build(self):
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("URL"))
        url_row = QHBoxLayout()
        self.url_edit = QLineEdit()
        self.url_edit.setPlaceholderText("https://…")
        if self._initial_url:
            self.url_edit.setText(self._initial_url)
        self.url_edit.textChanged.connect(self._on_url_changed)
        self.detect_btn = QPushButton("Detect")
        self.detect_btn.setToolTip("Detect streaming video, manifest, or file info")
        self.detect_btn.clicked.connect(self._on_detect_clicked)
        url_row.addWidget(self.url_edit, stretch=1)
        url_row.addWidget(self.detect_btn)
        layout.addLayout(url_row)

        self.stream_status_label = QLabel("")
        self.stream_status_label.setWordWrap(True)
        self.stream_status_label.setStyleSheet("color: #8b949e; font-size: 11px;")
        self.stream_status_label.setVisible(False)
        layout.addWidget(self.stream_status_label)

        self.quality_label = QLabel("Stream Quality / Format")
        self.quality_combo = QComboBox()
        self._populate_default_qualities()
        self.quality_label.setVisible(False)
        self.quality_combo.setVisible(False)
        layout.addWidget(self.quality_label)
        layout.addWidget(self.quality_combo)

        layout.addWidget(QLabel("Save to"))
        path_row = QHBoxLayout()
        self.path_edit = QLineEdit()
        self.path_edit.setText(app_settings.get_download_directory())
        browse = QPushButton("Browse…")
        browse.setIcon(icons.get_icon(Icons.FOLDER_OPEN))
        browse.clicked.connect(self._browse)
        path_row.addWidget(self.path_edit)
        path_row.addWidget(browse)
        layout.addLayout(path_row)

        layout.addWidget(QLabel("Filename (optional)"))
        self.name_edit = QLineEdit()
        layout.addWidget(self.name_edit)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        cancel = QPushButton("Cancel")
        cancel.setIcon(icons.get_icon(Icons.STOP))
        cancel.clicked.connect(self.reject)
        self.ok_btn = QPushButton("Add")
        self.ok_btn.setIcon(icons.get_icon(Icons.ADD))
        self.ok_btn.setObjectName("primary")
        self.ok_btn.clicked.connect(self._on_add_clicked)
        btn_row.addWidget(cancel)
        btn_row.addWidget(self.ok_btn)
        layout.addLayout(btn_row)

    def _populate_default_qualities(self, formats: list | None = None):
        self.quality_combo.clear()
        self.quality_combo.addItem("Best Available (Auto)", {"quality": "best", "format_id": ""})
        for q_label, q_val in [
            ("2160p (4K)", "2160p"),
            ("1080p (Full HD)", "1080p"),
            ("720p (HD)", "720p"),
            ("480p (SD)", "480p"),
            ("360p", "360p"),
            ("Audio Only", "audio"),
        ]:
            self.quality_combo.addItem(q_label, {"quality": q_val, "format_id": ""})
        seen_fids: set[str] = set()
        for fmt in (formats or [])[:25]:
            fid = str(getattr(fmt, "format_id", "") or "")
            if not fid or fid in seen_fids:
                continue
            seen_fids.add(fid)
            self.quality_combo.addItem(f"Format: {fmt}", {"quality": "", "format_id": fid})

    def _on_url_changed(self, text: str):
        self._probed_result = None
        cleaned = (text or "").strip()
        if cleaned.startswith(("http://", "https://")) and len(cleaned) > 10:
            self._detect_timer.start()
        else:
            self._detect_timer.stop()
            self.stream_status_label.setVisible(False)
            self.quality_label.setVisible(False)
            self.quality_combo.setVisible(False)

    def _on_detect_clicked(self):
        self._do_detect()

    @asyncSlot()
    async def _do_detect(self):
        raw = self.url_edit.text().strip()
        if not raw:
            return
        try:
            url = normalize_url(raw)
        except Exception:
            return

        from plugins.yt_dlp_plugin import YtDlpPlugin
        from plugins.browser_extension import ExtensionIPCHandler
        from plugins.plugin_base import PluginContext
        import asyncio as _asyncio

        yt_plugin = YtDlpPlugin()
        is_yt = YtDlpPlugin.is_youtube_url(url)
        is_stream = YtDlpPlugin.is_streaming_url(url) or ExtensionIPCHandler.is_streaming_url(url)
        can_yt = yt_plugin.can_handle(url)

        if not (is_yt or is_stream or can_yt):
            self.quality_label.setVisible(False)
            self.quality_combo.setVisible(False)
            self.stream_status_label.setVisible(False)
            return

        self.detect_btn.setEnabled(False)
        self.stream_status_label.setStyleSheet("color: #58a6ff; font-size: 11px;")
        self.stream_status_label.setText("Detecting streaming video formats…")
        self.stream_status_label.setVisible(True)
        self.quality_label.setVisible(True)
        self.quality_combo.setVisible(True)

        try:
            ctx = PluginContext.from_settings()
            result = await _asyncio.wait_for(yt_plugin.process(url, ctx), timeout=15.0)
            self._probed_result = result
            if result.filename and not self.name_edit.text().strip():
                self.name_edit.setText(result.filename)

            self._populate_default_qualities(result.all_formats)
            kind = (result.stream_type or ("YouTube" if is_yt else "Video")).upper()
            parts = [f"Detected {kind} stream"]
            if result.title:
                parts.append(result.title)
            if result.duration_sec > 0:
                mins, secs = divmod(int(result.duration_sec), 60)
                hrs, mins = divmod(mins, 60)
                parts.append(f"{hrs}:{mins:02d}:{secs:02d}" if hrs else f"{mins}:{secs:02d}")
            if result.all_formats:
                parts.append(f"{len(result.all_formats)} format(s)")
            self.stream_status_label.setStyleSheet("color: #3fb950; font-size: 11px;")
            self.stream_status_label.setText(" • ".join(parts))
        except Exception as exc:
            err_str = str(exc)
            self.stream_status_label.setStyleSheet("color: #d29922; font-size: 11px;")
            if "sign in to confirm" in err_str.lower() or "not a bot" in err_str.lower():
                self.stream_status_label.setText(
                    "YouTube verification required (configure cookies.txt or proxy in Preferences)."
                )
            else:
                self.stream_status_label.setText(
                    "Streaming URL detected — will resolve formats via yt-dlp/ffmpeg during download."
                )
        finally:
            self.detect_btn.setEnabled(True)

    def _browse(self):
        d = QFileDialog.getExistingDirectory(self, "Download folder", self.path_edit.text())
        if d:
            self.path_edit.setText(d)

    def _on_add_clicked(self):
        self._do_add()

    @asyncSlot()
    async def _do_add(self):
        raw = self.url_edit.text().strip()
        try:
            url = normalize_url(raw)
        except UnsupportedProtocolError as e:
            QMessageBox.warning(self, "Unsupported URL", str(e))
            return
        except ValueError as e:
            QMessageBox.warning(self, "Invalid URL", str(e))
            return

        save_path = self.path_edit.text().strip() or app_settings.get_download_directory()
        Path(save_path).mkdir(parents=True, exist_ok=True)

        # Detect magnet/torrent URLs and handle them specially
        url_lower = url.lower()
        is_magnet = url_lower.startswith("magnet:")
        is_torrent = url_lower.startswith("torrent:") or url_lower.endswith(".torrent")

        if is_magnet or is_torrent:
            raw_name = self.name_edit.text().strip() or "torrent_download"
            name = sanitize_filename(Path(raw_name).name)

            task = self._queue.create_task(
                url=url,
                filename=name,
                save_path=save_path,
                category="Torrents",
            )
            task.download_mode = "torrent"
            task.total_size = 0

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
            self.accept()
            return

        # Detect YouTube and streaming video URLs and route to yt-dlp / streaming
        from plugins.yt_dlp_plugin import YtDlpPlugin
        from plugins.browser_extension import ExtensionIPCHandler
        from plugins.plugin_base import PluginContext

        yt_plugin = YtDlpPlugin()
        is_video_or_stream = (
            YtDlpPlugin.is_youtube_url(url)
            or YtDlpPlugin.is_streaming_url(url)
            or ExtensionIPCHandler.is_streaming_url(url)
            or yt_plugin.can_handle(url)
        )

        if is_video_or_stream:
            import asyncio as _asyncio
            self.ok_btn.setEnabled(False)
            probed_name = "video_download"
            probed_size = 0
            result = self._probed_result
            if result is None:
                try:
                    ctx = PluginContext.from_settings()
                    result = await _asyncio.wait_for(yt_plugin.process(url, ctx), timeout=15.0)
                except Exception as e:
                    err_msg = str(e)
                    if "sign in to confirm" in err_msg.lower() or "not a bot" in err_msg.lower():
                        QMessageBox.warning(
                            self,
                            "YouTube Verification Required",
                            f"{err_msg}\n\n"
                            "Tip: Configure a Netscape cookies.txt file (or proxy) in Preferences -> Downloads / Proxy.",
                        )
                        self.ok_btn.setEnabled(True)
                        return

            if result is not None:
                if result.filename:
                    probed_name = result.filename
                if result.size and result.size > 0:
                    probed_size = int(result.size)

            raw_name = self.name_edit.text().strip() or probed_name
            name = sanitize_filename(Path(raw_name).name)

            task = self._queue.create_task(
                url=url,
                filename=name,
                save_path=save_path,
                category="Video",
            )
            qdata = self.quality_combo.currentData() or {}
            task.preferred_quality = str(qdata.get("quality") or "")
            task.selected_format_id = str(qdata.get("format_id") or "")
            if result is not None:
                task.stream_manifest_url = result.stream_manifest_url or ""
                task.stream_type = result.stream_type or ""
                task.stream_duration_sec = float(result.duration_sec or 0.0)
                task.is_live = bool(result.is_live)
            task.download_mode = "ytdlp"
            task.total_size = probed_size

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
            self.ok_btn.setEnabled(True)
            self.accept()
            return

        # For direct HTTP/HTTPS URLs, probe as usual (if server returns video/audio or manifest MIME, switch to video/stream)
        self.ok_btn.setEnabled(False)
        try:
            meta = await self._engine.probe(url)
        except Exception as e:
            QMessageBox.warning(self, "Probe failed", str(e))
            self.ok_btn.setEnabled(True)
            return

        ctype = (meta.get("content_type") or "").lower()
        is_manifest_mime = any(
            m in ctype for m in ("mpegurl", "dash+xml", "f4m+xml", "ms-sstr+xml")
        )
        raw_name = self.name_edit.text().strip() or meta["filename"] or "download"
        name = sanitize_filename(Path(raw_name).name)

        task = self._queue.create_task(
            url=meta["url"],
            filename=name,
            save_path=save_path,
            category="Video" if is_manifest_mime else category_from_metadata(name, meta.get("content_type")),
        )
        if "mpegurl" in ctype:
            task.download_mode = "stream_hls"
            task.stream_type = "hls"
            task.stream_manifest_url = meta["url"]
        elif "dash+xml" in ctype:
            task.download_mode = "stream_dash"
            task.stream_type = "dash"
            task.stream_manifest_url = meta["url"]
        task.total_size = int(meta.get("size") or 0)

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
        self.ok_btn.setEnabled(True)
        self.accept()
