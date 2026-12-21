"""Add single download: probe URL, streaming video, or torrent/magnet and enqueue."""

from pathlib import Path

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (
    QCheckBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QFileDialog,
    QComboBox,
    QListWidget,
    QListWidgetItem,
    QWidget,
)
from utils.icon_manager import icons
from resources.icons.icons import Icons

from qasync import asyncSlot, asyncWrap

from config import settings as app_settings
from core.download_engine import DownloadEngine
from core.protocol_handler import UnsupportedProtocolError, is_torrent_or_magnet_url, normalize_url
from core.queue_manager import QueueManager
from plugins.ed2k_plugin import is_ed2k_url, parse_ed2k_uri
from ui.download_bridge import DownloadBridge
from ui.widgets.frameless_dialog import FramelessDialog, FramelessMessageBox
from utils.file_utils import sanitize_filename
from utils.logger import get_logger
from utils.mime_detector import category_from_metadata
from utils.url_parser import extract_filename

log = get_logger(__name__)


class AddDownloadDialog(FramelessDialog):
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
        self._torrent_meta: dict = {}
        self._torrent_options: dict = {}
        self._ftp_options: dict = {}
        self.added_task = None
        self._detect_timer = QTimer(self)
        self._detect_timer.setSingleShot(True)
        self._detect_timer.setInterval(650)
        self._detect_timer.timeout.connect(self._on_detect_clicked)
        self.setWindowTitle("Add download")
        self.setMinimumWidth(560)
        self._build()
        if self._initial_url:
            self._detect_timer.start(150)

    def done(self, result: int):
        self._detect_timer.stop()
        super().done(result)

    def closeEvent(self, event):
        self._detect_timer.stop()
        super().closeEvent(event)

    def _build(self):
        layout = self.body_layout
        layout.addWidget(QLabel("URL / Magnet / eD2k / FTP / .torrent File"))
        url_row = QHBoxLayout()
        self.url_edit = QLineEdit()
        self.url_edit.setPlaceholderText(
            "https://…, ftp://…, ed2k://|file|…, magnet:?xt=urn:btih:…, or .torrent"
        )
        if self._initial_url:
            self.url_edit.setText(self._initial_url)
        self.url_edit.textChanged.connect(self._on_url_changed)
        self.detect_btn = QPushButton("Detect")
        self.detect_btn.setToolTip(
            "Detect streaming video, manifest, eD2k/FTP, torrent/magnet metadata, or file info"
        )
        self.detect_btn.clicked.connect(self._on_detect_clicked)
        self.open_torrent_btn = QPushButton("Open .torrent")
        self.open_torrent_btn.setToolTip("Select a local .torrent file")
        self.open_torrent_btn.clicked.connect(self._browse_torrent_file)
        url_row.addWidget(self.url_edit, stretch=1)
        url_row.addWidget(self.detect_btn)
        url_row.addWidget(self.open_torrent_btn)
        layout.addLayout(url_row)

        self.stream_status_label = QLabel("")
        self.stream_status_label.setWordWrap(True)
        self.stream_status_label.setStyleSheet("color: #8b949e; font-size: 11px;")
        self.stream_status_label.setVisible(False)
        layout.addWidget(self.stream_status_label)

        self.ftp_options_btn = QPushButton("FTP / FTPS Credentials & Options…")
        self.ftp_options_btn.clicked.connect(self._open_ftp_options)
        self.ftp_options_btn.setVisible(False)
        layout.addWidget(self.ftp_options_btn)

        self.quality_label = QLabel("Stream Quality / Format")
        self.quality_combo = QComboBox()
        self._populate_default_qualities()
        self.quality_label.setVisible(False)
        self.quality_combo.setVisible(False)
        layout.addWidget(self.quality_label)
        layout.addWidget(self.quality_combo)

        self.video_opts_widget = QWidget()
        vopts_row = QHBoxLayout(self.video_opts_widget)
        vopts_row.setContentsMargins(0, 2, 0, 2)
        vopts_row.addWidget(QLabel("Clip start:"))
        self.clip_start_edit = QLineEdit()
        self.clip_start_edit.setPlaceholderText("e.g. 00:01:30")
        self.clip_start_edit.setMaximumWidth(105)
        vopts_row.addWidget(self.clip_start_edit)
        vopts_row.addWidget(QLabel("End:"))
        self.clip_end_edit = QLineEdit()
        self.clip_end_edit.setPlaceholderText("e.g. 00:03:00")
        self.clip_end_edit.setMaximumWidth(105)
        vopts_row.addWidget(self.clip_end_edit)
        self.embed_subs_check = QCheckBox("Download & embed subtitles")
        self.embed_subs_check.setChecked(app_settings.get_embed_subtitles())
        vopts_row.addWidget(self.embed_subs_check)
        self.sub_lang_combo = QComboBox()
        self.sub_lang_combo.setMaximumWidth(155)
        self._populate_subtitles([])
        vopts_row.addWidget(self.sub_lang_combo)
        vopts_row.addStretch()
        self.video_opts_widget.setVisible(False)
        layout.addWidget(self.video_opts_widget)

        self.playlist_label = QLabel("Playlist Items (checked items will be added)")
        self.playlist_label.setVisible(False)
        layout.addWidget(self.playlist_label)
        self.playlist_items_list = QListWidget()
        self.playlist_items_list.setMaximumHeight(130)
        self.playlist_items_list.setVisible(False)
        layout.addWidget(self.playlist_items_list)

        # Torrent / Magnet controls (hidden unless torrent/magnet entered)
        torrent_hdr = QHBoxLayout()
        self.torrent_files_label = QLabel("Torrent Files")
        self.torrent_options_btn = QPushButton("Torrent Options…")
        self.torrent_options_btn.clicked.connect(self._open_torrent_options)
        torrent_hdr.addWidget(self.torrent_files_label)
        torrent_hdr.addStretch()
        torrent_hdr.addWidget(self.torrent_options_btn)
        self.torrent_files_label.setVisible(False)
        self.torrent_options_btn.setVisible(False)
        layout.addLayout(torrent_hdr)

        self.torrent_files_list = QListWidget()
        self.torrent_files_list.setMaximumHeight(120)
        self.torrent_files_list.setVisible(False)
        layout.addWidget(self.torrent_files_list)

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

    @staticmethod
    def _is_torrent_url(url: str) -> bool:
        return is_torrent_or_magnet_url(url)

    def _browse_torrent_file(self):
        fpath, _ = QFileDialog.getOpenFileName(
            self,
            "Select .torrent file",
            app_settings.get_download_directory(),
            "Torrent Files (*.torrent);;All Files (*)",
        )
        if fpath:
            self.url_edit.setText(fpath)
            self._detect_timer.start(50)

    def _open_torrent_options(self):
        from ui.dialogs.protocol_options_dialog import ProtocolOptionsDialog

        dlg = ProtocolOptionsDialog("torrent", self)
        if self._torrent_options:
            dlg.set_options(self._torrent_options)
        if dlg.exec() == ProtocolOptionsDialog.DialogCode.Accepted:
            self._torrent_options = dlg.get_options()

    def _open_ftp_options(self):
        from ui.dialogs.protocol_options_dialog import ProtocolOptionsDialog

        dlg = ProtocolOptionsDialog("ftp", self)
        if self._ftp_options:
            dlg.set_options(self._ftp_options)
        if dlg.exec() == ProtocolOptionsDialog.DialogCode.Accepted:
            self._ftp_options = dlg.get_options()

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
            if isinstance(fmt, dict):
                fid = str(fmt.get("format_id") or fmt.get("formatId") or "")
                label = str(fmt.get("label") or fmt.get("resolution") or fid)
            else:
                fid = str(getattr(fmt, "format_id", "") or "")
                label = str(fmt)
            if not fid or fid in seen_fids:
                continue
            seen_fids.add(fid)
            self.quality_combo.addItem(f"Format: {label}", {"quality": "", "format_id": fid})

    def _populate_subtitles(self, subtitles=None):
        self.sub_lang_combo.clear()
        self.sub_lang_combo.addItem("Subtitles: Default", "")
        self.sub_lang_combo.addItem("All Available", "all")
        seen: set[str] = set()
        if isinstance(subtitles, dict):
            for lang in sorted(subtitles.keys()):
                key = str(lang).strip()
                if not key or key in seen:
                    continue
                seen.add(key)
                self.sub_lang_combo.addItem(f"Lang: {key}", key)
        elif isinstance(subtitles, list):
            for sub in subtitles[:30]:
                if isinstance(sub, dict):
                    lang = str(sub.get("lang") or "").strip()
                    label = str(sub.get("label") or lang).strip()
                else:
                    lang = str(sub).strip()
                    label = lang
                if not lang or lang in seen:
                    continue
                seen.add(lang)
                self.sub_lang_combo.addItem(f"{label} ({lang})" if label != lang else lang, lang)

    def _on_url_changed(self, text: str):
        self._probed_result = None
        self._torrent_meta = {}
        self.playlist_items_list.clear()
        self.playlist_label.setVisible(False)
        self.playlist_items_list.setVisible(False)
        cleaned = (text or "").strip()
        low = cleaned.lower()
        if self._is_torrent_url(cleaned):
            self.quality_label.setVisible(False)
            self.quality_combo.setVisible(False)
            self.video_opts_widget.setVisible(False)
            self.ftp_options_btn.setVisible(False)
            self.torrent_options_btn.setVisible(True)
            self._detect_timer.start()
        elif low.startswith(("ftp://", "ftps://")):
            self.quality_label.setVisible(False)
            self.quality_combo.setVisible(False)
            self.video_opts_widget.setVisible(False)
            self.torrent_files_label.setVisible(False)
            self.torrent_options_btn.setVisible(False)
            self.torrent_files_list.setVisible(False)
            self.ftp_options_btn.setVisible(True)
            self._detect_timer.start()
        elif is_ed2k_url(cleaned):
            self.quality_label.setVisible(False)
            self.quality_combo.setVisible(False)
            self.video_opts_widget.setVisible(False)
            self.ftp_options_btn.setVisible(False)
            self.torrent_files_label.setVisible(False)
            self.torrent_options_btn.setVisible(False)
            self.torrent_files_list.setVisible(False)
            self._detect_timer.start()
        elif low.startswith(("http://", "https://")) and len(cleaned) > 10:
            self.ftp_options_btn.setVisible(False)
            self.torrent_files_label.setVisible(False)
            self.torrent_options_btn.setVisible(False)
            self.torrent_files_list.setVisible(False)
            self._detect_timer.start()
        else:
            self._detect_timer.stop()
            self.stream_status_label.setVisible(False)
            self.quality_label.setVisible(False)
            self.quality_combo.setVisible(False)
            self.video_opts_widget.setVisible(False)
            self.ftp_options_btn.setVisible(False)
            self.torrent_files_label.setVisible(False)
            self.torrent_options_btn.setVisible(False)
            self.torrent_files_list.setVisible(False)

    @asyncSlot()
    async def _on_detect_clicked(self):
        await self._do_detect()

    async def _do_detect(self):
        raw = self.url_edit.text().strip()
        if not raw:
            return
        try:
            url = normalize_url(raw)
        except Exception:
            return

        # ── Torrent / Magnet detection ──
        if self._is_torrent_url(url):
            log.debug("[AddDownload] detect: torrent/magnet url=%r", url)
            import asyncio as _asyncio
            import humanize
            from plugins.torrent_plugin import TorrentPlugin, parse_magnet_uri_basic
            from plugins.plugin_base import PluginContext

            self.quality_label.setVisible(False)
            self.quality_combo.setVisible(False)
            self.torrent_options_btn.setVisible(True)

            is_magnet = url.lower().startswith("magnet:")
            log.debug("[AddDownload] detect: is_magnet=%s", is_magnet)
            if is_magnet:
                basic = parse_magnet_uri_basic(url)
                log.debug(
                    "[AddDownload] magnet parsed: dn=%r info_hash=%r trackers=%d",
                    basic.get("dn"),
                    basic.get("info_hash"),
                    len(basic.get("tr") or []),
                )
                self._torrent_meta = {
                    "name": basic.get("dn") or "",
                    "info_hash": basic.get("info_hash") or "",
                    "trackers": list(basic.get("tr") or []),
                    "files": [],
                    "size": 0,
                }
                if basic.get("dn") and not self.name_edit.text().strip():
                    self.name_edit.setText(basic["dn"])
                parts = ["Magnet link detected"]
                if basic.get("info_hash"):
                    parts.append(f"Hash: {basic['info_hash'][:12]}…")
                if basic.get("tr"):
                    parts.append(f"{len(basic['tr'])} tracker(s)")
                self.stream_status_label.setStyleSheet("color: #3fb950; font-size: 11px;")
                self.stream_status_label.setText(" • ".join(parts) + " — resolving peer metadata…")
                self.stream_status_label.setVisible(True)
            else:
                self.stream_status_label.setStyleSheet("color: #58a6ff; font-size: 11px;")
                self.stream_status_label.setText("Reading .torrent metadata…")
                self.stream_status_label.setVisible(True)

            self.detect_btn.setEnabled(False)
            try:
                plugin = TorrentPlugin()
                ctx = PluginContext.from_settings()
                timeout = 12.0 if not is_magnet else 10.0
                meta = await _asyncio.wait_for(plugin.get_metadata(url, ctx), timeout=timeout)
                log.debug(
                    "[AddDownload] torrent metadata result: %s",
                    {
                        k: (len(v) if isinstance(v, list) else v)
                        for k, v in (meta or {}).items()
                        if k != "files"
                    }
                    | {"files": len((meta or {}).get("files") or [])},
                )
                if meta and (meta.get("name") or meta.get("files")):
                    self._torrent_meta = meta
                    if meta.get("name") and not self.name_edit.text().strip():
                        self.name_edit.setText(meta["name"])
                    files = meta.get("files") or []
                    self.torrent_files_list.clear()
                    if files:
                        for idx, f in enumerate(files):
                            sz = int(f.get("size") or 0)
                            sz_txt = humanize.naturalsize(sz, binary=True) if sz > 0 else "Unknown"
                            it = QListWidgetItem(f"{f.get('path', f'file_{idx}')}  ({sz_txt})")
                            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                            it.setCheckState(Qt.CheckState.Checked)
                            it.setData(Qt.ItemDataRole.UserRole, int(f.get("index", idx)))
                            self.torrent_files_list.addItem(it)
                        self.torrent_files_label.setVisible(True)
                        self.torrent_files_list.setVisible(True)

                    parts = ["Torrent resolved"]
                    if meta.get("name"):
                        parts.append(meta["name"])
                    if meta.get("size"):
                        parts.append(humanize.naturalsize(meta["size"], binary=True))
                    if files:
                        parts.append(f"{len(files)} file(s)")
                    self.stream_status_label.setStyleSheet("color: #3fb950; font-size: 11px;")
                    self.stream_status_label.setText(" • ".join(parts))
                elif is_magnet:
                    self.stream_status_label.setStyleSheet("color: #3fb950; font-size: 11px;")
                    msg = ["Magnet ready"]
                    if self._torrent_meta.get("info_hash"):
                        msg.append(f"Hash: {self._torrent_meta['info_hash'][:12]}…")
                    if self._torrent_meta.get("trackers"):
                        msg.append(f"{len(self._torrent_meta['trackers'])} tracker(s)")
                    msg.append("Full metadata will resolve on download")
                    self.stream_status_label.setText(" • ".join(msg))
            except Exception as exc:
                log.debug("[AddDownload] torrent metadata probe failed: %s", exc)
                self.stream_status_label.setStyleSheet("color: #d29922; font-size: 11px;")
                self.stream_status_label.setText(
                    "Torrent/magnet queued mode ready — metadata will resolve from peers on start."
                )
            finally:
                self.detect_btn.setEnabled(True)
            return

        if is_ed2k_url(url):
            import humanize

            try:
                ed2k_meta = parse_ed2k_uri(url)
                if ed2k_meta.get("filename") and not self.name_edit.text().strip():
                    self.name_edit.setText(ed2k_meta["filename"])
                sz = int(ed2k_meta.get("size") or 0)
                sz_txt = humanize.naturalsize(sz, binary=True) if sz > 0 else "Unknown size"
                src_parts = []
                if ed2k_meta.get("web_sources"):
                    src_parts.append(f"{len(ed2k_meta['web_sources'])} HTTP source(s)")
                if ed2k_meta.get("peer_sources"):
                    src_parts.append(f"{len(ed2k_meta['peer_sources'])} peer(s)")
                self.stream_status_label.setStyleSheet("color: #3fb950; font-size: 11px;")
                self.stream_status_label.setText(
                    f"eD2k detected • {ed2k_meta['filename']} • {sz_txt} • MD4 {ed2k_meta['md4_hash'][:12]}…"
                    + (f" • {', '.join(src_parts)}" if src_parts else "")
                )
            except Exception as exc:
                self.stream_status_label.setStyleSheet("color: #f85149; font-size: 11px;")
                self.stream_status_label.setText(f"Invalid eD2k link: {exc}")
            self.stream_status_label.setVisible(True)
            return

        if url.lower().startswith(("ftp://", "ftps://")):
            self.stream_status_label.setStyleSheet("color: #58a6ff; font-size: 11px;")
            self.stream_status_label.setText(
                "FTP/FTPS download detected (configure credentials via FTP Options if needed)."
            )
            self.stream_status_label.setVisible(True)
            return

        # ── Streaming video detection ──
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
            self.video_opts_widget.setVisible(False)
            self.stream_status_label.setVisible(False)
            return

        self.detect_btn.setEnabled(False)
        self.stream_status_label.setStyleSheet("color: #58a6ff; font-size: 11px;")
        self.stream_status_label.setText("Detecting streaming video formats…")
        self.stream_status_label.setVisible(True)
        self.quality_label.setVisible(True)
        self.quality_combo.setVisible(True)
        self.video_opts_widget.setVisible(True)

        try:
            ctx = PluginContext.from_settings()
            result = await _asyncio.wait_for(yt_plugin.process(url, ctx), timeout=15.0)
            self._probed_result = result
            if result.filename and not self.name_edit.text().strip():
                self.name_edit.setText(result.filename)

            self.playlist_items_list.clear()
            if getattr(result, "is_playlist", False) and getattr(result, "playlist_items", None):
                for idx, item_res in enumerate(result.playlist_items):
                    label = item_res.title or item_res.filename or f"Item {idx + 1}"
                    it = QListWidgetItem(label)
                    it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                    it.setCheckState(Qt.CheckState.Checked)
                    it.setData(Qt.ItemDataRole.UserRole, item_res)
                    self.playlist_items_list.addItem(it)
                self.playlist_label.setVisible(True)
                self.playlist_items_list.setVisible(True)
            else:
                self.playlist_label.setVisible(False)
                self.playlist_items_list.setVisible(False)

            self._populate_default_qualities(result.all_formats)
            self._populate_subtitles(getattr(result, "subtitles", None))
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
            if getattr(result, "subtitles", None):
                parts.append(f"{len(result.subtitles)} subtitle(s)")
            if getattr(result, "is_playlist", False) and getattr(result, "playlist_items", None):
                parts.append(f"{len(result.playlist_items)} playlist item(s)")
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

    @asyncSlot()
    async def _on_add_clicked(self):
        await self._do_add()

    async def _do_add(self):
        raw = self.url_edit.text().strip()
        try:
            url = normalize_url(raw)
        except UnsupportedProtocolError as e:
            await asyncWrap(FramelessMessageBox.warning, self, "Unsupported URL", str(e))
            return
        except ValueError as e:
            await asyncWrap(FramelessMessageBox.warning, self, "Invalid URL", str(e))
            return

        save_path = self.path_edit.text().strip() or app_settings.get_download_directory()
        Path(save_path).mkdir(parents=True, exist_ok=True)

        # Detect magnet/torrent URLs and local .torrent files
        url_lower = url.lower()
        is_magnet = url_lower.startswith("magnet:")
        is_torrent = self._is_torrent_url(url)
        log.debug(
            "[AddDownload] add: url=%r is_magnet=%s is_torrent=%s", url, is_magnet, is_torrent
        )

        if is_magnet or is_torrent:
            from plugins.torrent_plugin import TorrentPlugin, parse_magnet_uri_basic
            from plugins.plugin_base import PluginContext
            import asyncio as _asyncio

            meta = dict(self._torrent_meta or {})
            log.debug("[AddDownload] cached torrent_meta keys=%s", sorted(meta.keys()))
            if is_magnet and not meta.get("info_hash"):
                basic = parse_magnet_uri_basic(url)
                meta.setdefault("name", basic.get("dn", ""))
                meta.setdefault("info_hash", basic.get("info_hash", ""))
                meta.setdefault("trackers", basic.get("tr", []))
            elif not is_magnet and not meta.get("files"):
                try:
                    plugin = TorrentPlugin()
                    ctx = PluginContext.from_settings()
                    meta = await _asyncio.wait_for(plugin.get_metadata(url, ctx), timeout=10.0)
                    log.debug(
                        "[AddDownload] fetched torrent metadata: name=%r files=%d",
                        meta.get("name"),
                        len(meta.get("files") or []),
                    )
                except Exception as exc:
                    log.debug("[AddDownload] torrent metadata fetch failed: %s", exc)

            extracted = extract_filename(url)
            if extracted.lower().endswith(".torrent") and len(extracted) > 8:
                extracted = extracted[:-8]
            default_name = (
                meta.get("name")
                or (f"magnet_{meta['info_hash'][:12]}" if meta.get("info_hash") else "")
                or (extracted if extracted and extracted != "download" else "torrent_download")
            )
            raw_name = self.name_edit.text().strip() or default_name or "torrent_download"
            name = sanitize_filename(Path(raw_name).name)

            task = self._queue.create_task(
                url=url,
                filename=name,
                save_path=save_path,
                category="Torrents",
            )
            task.download_mode = "torrent"
            task.total_size = int(meta.get("size") or 0)
            task.torrent_info_hash = str(meta.get("info_hash") or "")
            task.torrent_trackers = list(meta.get("trackers") or [])
            task.torrent_files = list(meta.get("files") or [])

            if self.torrent_files_list.count() > 0:
                sel = []
                for i in range(self.torrent_files_list.count()):
                    it = self.torrent_files_list.item(i)
                    if it.checkState() == Qt.CheckState.Checked:
                        sel.append(int(it.data(Qt.ItemDataRole.UserRole)))
                task.torrent_selected_files = sel
                log.debug("[AddDownload] torrent_selected_files=%s", sel)

            if self._torrent_options:
                task.headers["torrent_options"] = dict(self._torrent_options)
                log.debug("[AddDownload] torrent_options=%s", self._torrent_options)

            def _pc(t):
                self._bridge.task_progress.emit(t.id)

            def _sc(_t):
                self._bridge.tasks_changed.emit()
                self._bridge.stats_changed.emit()

            task.progress_callback = _pc
            task.state_callback = _sc

            self.added_task = task
            await self._queue.add(task)
            self._bridge.tasks_changed.emit()
            self._bridge.stats_changed.emit()
            self.accept()
            return

        # Handle playlist items if user checked specific entries
        if self.playlist_items_list.count() > 0:
            selected_items = []
            for i in range(self.playlist_items_list.count()):
                it = self.playlist_items_list.item(i)
                if it.checkState() == Qt.CheckState.Checked:
                    selected_items.append(it.data(Qt.ItemDataRole.UserRole))
            if selected_items:
                self.ok_btn.setEnabled(False)
                qdata = self.quality_combo.currentData() or {}
                chosen_q = str(qdata.get("quality") or "")
                chosen_fid = str(qdata.get("format_id") or "")
                clip_s = self.clip_start_edit.text().strip()
                clip_e = self.clip_end_edit.text().strip()
                want_subs = self.embed_subs_check.isChecked()
                chosen_sub_lang = str(self.sub_lang_combo.currentData() or "").strip()
                for entry_res in selected_items:
                    item_url = getattr(entry_res, "source_url", "") or getattr(entry_res, "url", "")
                    if not item_url:
                        continue
                    item_name = sanitize_filename(
                        getattr(entry_res, "filename", "")
                        or getattr(entry_res, "title", "")
                        or "video"
                    )
                    task = self._queue.create_task(
                        url=item_url,
                        filename=item_name,
                        save_path=save_path,
                        category="Video",
                    )
                    task.download_mode = "ytdlp"
                    task.preferred_quality = chosen_q
                    task.selected_format_id = chosen_fid
                    task.clip_start = clip_s
                    task.clip_end = clip_e
                    task.embed_subtitles = want_subs
                    if chosen_sub_lang:
                        task.subtitle_langs = chosen_sub_lang
                    task.source_url = item_url
                    task.progress_callback = lambda t: self._bridge.task_progress.emit(t.id)
                    task.state_callback = lambda _t: (
                        self._bridge.tasks_changed.emit(),
                        self._bridge.stats_changed.emit(),
                    )
                    self.added_task = task
                    await self._queue.add(task)
                self._bridge.tasks_changed.emit()
                self._bridge.stats_changed.emit()
                self.ok_btn.setEnabled(True)
                self.accept()
                return

        # Handle FTP / eD2k directly without HTTP yt-dlp matching
        if is_ed2k_url(url) or url_lower.startswith(("ftp://", "ftps://")):
            self.ok_btn.setEnabled(False)
            try:
                meta = await self._engine.probe(url)
            except Exception as e:
                await asyncWrap(FramelessMessageBox.warning, self, "Probe failed", str(e))
                self.ok_btn.setEnabled(True)
                return

            raw_name = self.name_edit.text().strip() or meta.get("filename") or "download"
            name = sanitize_filename(Path(raw_name).name)
            task = self._queue.create_task(
                url=meta["url"],
                filename=name,
                save_path=save_path,
                category=category_from_metadata(name, meta.get("content_type")),
            )
            task.download_mode = "ed2k" if is_ed2k_url(url) else "ftp"
            if self._ftp_options:
                task.ftp_options = dict(self._ftp_options)
            task.total_size = int(meta.get("size") or 0)
            task.accepts_ranges = bool(meta.get("accepts_ranges", True))
            task.progress_callback = lambda t: self._bridge.task_progress.emit(t.id)
            task.state_callback = lambda _t: (
                self._bridge.tasks_changed.emit(),
                self._bridge.stats_changed.emit(),
            )
            self.added_task = task
            await self._queue.add(task)
            self._bridge.tasks_changed.emit()
            self._bridge.stats_changed.emit()
            self.ok_btn.setEnabled(True)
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
                        await asyncWrap(
                            FramelessMessageBox.warning,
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
            chosen_q = str(qdata.get("quality") or "")
            chosen_fid = str(qdata.get("format_id") or "")
            task.preferred_quality = chosen_q
            task.selected_format_id = chosen_fid
            task.clip_start = self.clip_start_edit.text().strip()
            task.clip_end = self.clip_end_edit.text().strip()
            task.embed_subtitles = self.embed_subs_check.isChecked()
            chosen_sub_lang = str(self.sub_lang_combo.currentData() or "").strip()
            if chosen_sub_lang:
                task.subtitle_langs = chosen_sub_lang
            task.source_url = url
            if result is not None:
                task.stream_manifest_url = result.stream_manifest_url or ""
                task.stream_type = result.stream_type or ""
                task.stream_duration_sec = float(result.duration_sec or 0.0)
                task.is_live = bool(result.is_live)
                task.source_user_agent = result.source_user_agent or ""
                raw_subs = getattr(result, "subtitles", None)
                if isinstance(raw_subs, dict):
                    task.subtitles = [
                        {"lang": str(k), "url": str(v), "label": str(k)}
                        for k, v in raw_subs.items()
                        if v
                    ]
                elif isinstance(raw_subs, list):
                    task.subtitles = list(raw_subs)
                # Only reuse pre-extracted direct CDN URLs directly if user kept default selection
                if (
                    not result.is_live
                    and not chosen_fid
                    and not task.clip_start
                    and not task.clip_end
                    and not task.embed_subtitles
                    and (not chosen_q or chosen_q == app_settings.get_preferred_video_quality())
                    and result.url
                    and result.url.startswith(("http://", "https://"))
                    and not YtDlpPlugin.is_youtube_url(result.url)
                ):
                    task.url = result.url
                    task.secondary_url = result.secondary_url or ""
                    task.headers = dict(result.headers or {})
                    task.secondary_headers = dict(result.secondary_headers or {})
                    task.stream_expires_at = float(result.stream_expires_at or 0.0)

            if task.is_live or task.clip_start or task.clip_end or task.embed_subtitles:
                task.download_mode = "ytdlp"
            elif YtDlpPlugin.is_youtube_url(url) or task.secondary_url:
                task.download_mode = "ytdlp_split"
            else:
                task.download_mode = "ytdlp"
            task.total_size = probed_size

            def _pc(t):
                self._bridge.task_progress.emit(t.id)

            def _sc(_t):
                self._bridge.tasks_changed.emit()
                self._bridge.stats_changed.emit()

            task.progress_callback = _pc
            task.state_callback = _sc

            self.added_task = task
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
            await asyncWrap(FramelessMessageBox.warning, self, "Probe failed", str(e))
            self.ok_btn.setEnabled(True)
            return

        ctype = (meta.get("content_type") or "").lower()
        is_manifest_mime = any(
            m in ctype for m in ("mpegurl", "dash+xml", "f4m+xml", "ms-sstr+xml")
        )
        raw_name = self.name_edit.text().strip() or meta["filename"] or "download"
        name = sanitize_filename(Path(raw_name).name)
        is_probed_torrent = (
            bool(meta.get("is_torrent"))
            or "bittorrent" in ctype
            or (meta.get("filename") or "").lower().endswith(".torrent")
        )

        task = self._queue.create_task(
            url=meta["url"],
            filename=name,
            save_path=save_path,
            category=(
                "Torrents"
                if is_probed_torrent
                else (
                    "Video"
                    if is_manifest_mime
                    else category_from_metadata(name, meta.get("content_type"))
                )
            ),
        )
        if is_probed_torrent:
            task.download_mode = "torrent"
        elif "mpegurl" in ctype:
            task.download_mode = "stream_hls"
            task.stream_type = "hls"
            task.stream_manifest_url = meta["url"]
        elif "dash+xml" in ctype:
            task.download_mode = "stream_dash"
            task.stream_type = "dash"
            task.stream_manifest_url = meta["url"]
        task.total_size = int(meta.get("size") or 0)
        task.accepts_ranges = bool(meta.get("accepts_ranges", True))
        if meta.get("original_url"):
            task.original_url = meta["original_url"]

        def _pc(t):
            self._bridge.task_progress.emit(t.id)

        def _sc(_t):
            self._bridge.tasks_changed.emit()
            self._bridge.stats_changed.emit()

        task.progress_callback = _pc
        task.state_callback = _sc

        self.added_task = task
        await self._queue.add(task)
        self._bridge.tasks_changed.emit()
        self._bridge.stats_changed.emit()
        self.ok_btn.setEnabled(True)
        self.accept()
