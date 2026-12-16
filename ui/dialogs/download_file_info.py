"""
download_file_info.py - Detailed add download dialog (IDM style).
"""

import asyncio
import os
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QComboBox,
    QCheckBox,
    QFileDialog,
    QGroupBox,
    QListWidget,
    QListWidgetItem,
)

from utils.icon_manager import icons
from resources.icons.icons import Icons
from config import settings as app_settings
from utils.file_categorizer import FileCategorizer, DownloadPathManager
from ui.widgets.frameless_dialog import FramelessDialog, FramelessMessageBox


class DownloadFileInfoDialog(FramelessDialog):
    def __init__(
        self,
        parent,
        url: str,
        filename: str,
        size_bytes: int,
        category: str | None = None,
        stream_type: str = "",
        formats: list | None = None,
        duration_sec: float = 0.0,
        selected_quality: str = "",
        torrent_info: dict | None = None,
        subtitles: list | None = None,
        selected_format_id: str = "",
        embed_subtitles: bool | None = None,
    ):
        super().__init__(parent, stays_on_top=True, resizable=True)
        self.url = url
        self.size_bytes = int(size_bytes or 0)
        self.stream_type = (stream_type or "").strip()
        self.formats = list(formats or [])
        self.duration_sec = float(duration_sec or 0.0)
        self.selected_quality = (selected_quality or "").strip()
        self.selected_format_id = (selected_format_id or "").strip()
        self.subtitles = list(subtitles or [])
        self.embed_subtitles = (
            bool(embed_subtitles)
            if embed_subtitles is not None
            else bool(app_settings.get_embed_subtitles())
        )
        self.torrent_info = dict(torrent_info or {})
        self.selected_directory = ""
        self.protocol = self._detect_protocol(url)
        self.is_torrent = self._is_torrent_source(url) or self.stream_type.lower() in (
            "torrent",
            "magnet",
        )
        self.protocol_options: dict = {}

        resolved_name = (filename or "").strip()
        if self.is_torrent and url.lower().startswith("magnet:"):
            from plugins.torrent_plugin import parse_magnet_uri_basic

            basic = parse_magnet_uri_basic(url)
            if basic.get("info_hash") and not self.torrent_info.get("info_hash"):
                self.torrent_info["info_hash"] = basic["info_hash"]
            if basic.get("tr") and not self.torrent_info.get("trackers"):
                self.torrent_info["trackers"] = list(basic["tr"])
            if basic.get("dn") and not self.torrent_info.get("name"):
                self.torrent_info["name"] = basic["dn"]
            if (
                not resolved_name or resolved_name in ("torrent_download", "download")
            ) and basic.get("dn"):
                resolved_name = basic["dn"]

        if self.torrent_info.get("name") and (
            not resolved_name or resolved_name in ("torrent_download", "download")
        ):
            resolved_name = str(self.torrent_info["name"])
        if self.torrent_info.get("size") and self.size_bytes <= 0:
            self.size_bytes = int(self.torrent_info["size"])

        self.filename = resolved_name or "download"

        if category is None:
            detected_category = FileCategorizer.categorize_by_extension(self.filename)
            category_map = {
                "Programs": "Programs",
                "Documents": "Documents",
                "Compressed": "Compressed",
                "Pictures": "Pictures",
                "Video": "Video",
                "Audio": "Music",
                "Other": "General",
            }
            if self.is_torrent or self.protocol in ("magnet", "torrent"):
                self.category = "Torrents"
            else:
                self.category = category_map.get(detected_category, "General")
        else:
            self.category = category

        self.setWindowTitle("Download File Info")
        self.setMinimumWidth(580)
        self._setup_ui()
        self._load_remembered_directory()

    def _setup_ui(self):
        layout = self.body_layout
        layout.setSpacing(12)

        url_layout = QHBoxLayout()
        url_layout.addWidget(QLabel("URL:"))
        self.url_edit = QLineEdit(self.url)
        self.url_edit.setReadOnly(True)
        url_layout.addWidget(self.url_edit)
        layout.addLayout(url_layout)

        cat_layout = QHBoxLayout()
        cat_layout.addWidget(QLabel("Category:"))
        self.cat_combo = QComboBox()
        self.cat_combo.addItems(
            [
                "General",
                "Compressed",
                "Documents",
                "Music",
                "Pictures",
                "Programs",
                "Video",
                "Torrents",
            ]
        )
        self.cat_combo.setCurrentText(self.category)
        self.cat_combo.currentTextChanged.connect(self._on_category_changed)
        cat_layout.addWidget(self.cat_combo, stretch=1)

        add_cat_btn = QPushButton()
        add_cat_btn.setIcon(icons.get_icon(Icons.ADD))
        add_cat_btn.setFixedSize(24, 24)
        cat_layout.addWidget(add_cat_btn)

        # Add protocol options button for FTP or any torrent/magnet source
        if self.protocol in ("ftp", "magnet", "torrent") or self.is_torrent:
            options_btn = QPushButton()
            options_btn.setIcon(icons.get_icon(Icons.SETTINGS))
            options_btn.setFixedSize(24, 24)
            options_btn.setToolTip(
                "Torrent Options" if self.is_torrent else f"{self.protocol.upper()} Options"
            )
            options_btn.clicked.connect(self._show_protocol_options)
            cat_layout.addWidget(options_btn)

        info_side_layout = QVBoxLayout()
        self.type_icon = QLabel()
        self.type_icon.setFixedSize(48, 48)
        self._update_icon()
        info_side_layout.addWidget(self.type_icon, alignment=Qt.AlignmentFlag.AlignCenter)

        import humanize

        size_text = (
            humanize.naturalsize(self.size_bytes, binary=True) if self.size_bytes > 0 else "Unknown"
        )
        self.size_label = QLabel(size_text)
        self.size_label.setStyleSheet("font-weight: bold; color: #58a6ff;")
        info_side_layout.addWidget(self.size_label, alignment=Qt.AlignmentFlag.AlignCenter)

        cat_main_layout = QHBoxLayout()
        cat_main_layout.addLayout(cat_layout, stretch=1)
        cat_main_layout.addLayout(info_side_layout)
        layout.addLayout(cat_main_layout)

        self.quality_combo = None
        self.embed_subs_cb = None
        self.sub_lang_combo = None
        if not self.is_torrent and (
            self.stream_type or self.formats or self.subtitles or self.category == "Video"
        ):
            stream_layout = QHBoxLayout()
            stream_layout.addWidget(QLabel("Stream Quality:"))
            self.quality_combo = QComboBox()
            self.quality_combo.addItem(
                "Best Available (Auto)", {"quality": "best", "format_id": ""}
            )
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
            for fmt in self.formats[:25]:
                if isinstance(fmt, dict):
                    fid = str(fmt.get("format_id") or fmt.get("formatId") or fmt.get("itag") or "")
                    base_label = str(fmt.get("label") or fmt.get("resolution") or fid or "Stream")
                    details = []
                    ext_val = str(fmt.get("ext") or fmt.get("format") or "").strip()
                    if ext_val and ext_val.lower() not in base_label.lower():
                        details.append(ext_val.upper())
                    codec = str(fmt.get("codec") or fmt.get("vcodec") or "").strip()
                    if codec and codec != "none" and codec.lower() not in base_label.lower():
                        details.append(codec)
                    fps_val = fmt.get("fps")
                    if fps_val and f"{fps_val}fps" not in base_label.lower():
                        details.append(f"{fps_val}fps")
                    fsize = int(fmt.get("size") or fmt.get("filesize") or 0)
                    if fsize > 0:
                        details.append(humanize.naturalsize(fsize, binary=True))
                    label = f"{base_label} ({', '.join(details)})" if details else base_label
                else:
                    fid = str(getattr(fmt, "format_id", "") or "")
                    label = str(fmt)
                if fid and fid in seen_fids:
                    continue
                if fid:
                    seen_fids.add(fid)
                self.quality_combo.addItem(f"Format: {label}", {"quality": "", "format_id": fid})

            selected_by_fid = False
            if self.selected_format_id:
                for idx in range(self.quality_combo.count()):
                    data = self.quality_combo.itemData(idx) or {}
                    if str(data.get("format_id") or "") == self.selected_format_id:
                        self.quality_combo.setCurrentIndex(idx)
                        selected_by_fid = True
                        break
            if not selected_by_fid and self.selected_quality:
                for idx in range(self.quality_combo.count()):
                    data = self.quality_combo.itemData(idx) or {}
                    if data.get("quality", "").lower() == self.selected_quality.lower():
                        self.quality_combo.setCurrentIndex(idx)
                        break

            stream_layout.addWidget(self.quality_combo, stretch=1)
            badge_parts = []
            if self.stream_type:
                badge_parts.append(self.stream_type.upper())
            if self.duration_sec > 0:
                mins, secs = divmod(int(self.duration_sec), 60)
                hrs, mins = divmod(mins, 60)
                dur = f"{hrs}:{mins:02d}:{secs:02d}" if hrs else f"{mins}:{secs:02d}"
                badge_parts.append(dur)
            if badge_parts:
                stream_badge = QLabel(" • ".join(badge_parts))
                stream_badge.setStyleSheet("color: #3fb950; font-weight: bold; padding: 0 6px;")
                stream_layout.addWidget(stream_badge)
            layout.addLayout(stream_layout)

            sub_layout = QHBoxLayout()
            self.embed_subs_cb = QCheckBox("Download / embed subtitles")
            self.embed_subs_cb.setChecked(self.embed_subtitles or bool(self.subtitles))
            sub_layout.addWidget(self.embed_subs_cb)

            self.sub_lang_combo = QComboBox()
            if self.subtitles:
                self.sub_lang_combo.addItem(f"All Detected ({len(self.subtitles)})", "")
                seen_subs: set[tuple[str, str]] = set()
                for sub in self.subtitles[:30]:
                    if isinstance(sub, dict):
                        lang = str(sub.get("lang") or sub.get("srclang") or "").strip()
                        slabel = str(
                            sub.get("label") or sub.get("name") or lang or "Subtitle"
                        ).strip()
                        sfmt = str(sub.get("format") or sub.get("ext") or "vtt").strip().upper()
                        surl = str(sub.get("url") or "").strip()
                    else:
                        lang = str(sub)
                        slabel = lang
                        sfmt = "SUB"
                        surl = ""
                    key = (lang.lower(), surl)
                    if key in seen_subs:
                        continue
                    seen_subs.add(key)
                    display = (
                        f"{slabel} [{sfmt}]"
                        if lang.lower() in slabel.lower()
                        else f"{slabel} ({lang}) [{sfmt}]"
                    )
                    self.sub_lang_combo.addItem(display, lang)
            else:
                self.sub_lang_combo.addItem("Default / English (en)", "en")
                self.sub_lang_combo.addItem("All Available Languages", "all")
            sub_layout.addWidget(self.sub_lang_combo, stretch=1)
            layout.addLayout(sub_layout)

        # Torrent / Magnet details & selective file picker
        self.torrent_group = None
        self.torrent_files_list = None
        self.torrent_meta_label = None
        self.fetch_torrent_btn = None
        if self.is_torrent:
            self.torrent_group = QGroupBox("Torrent / Magnet Information")
            tg_layout = QVBoxLayout(self.torrent_group)
            tg_layout.setSpacing(6)

            top_row = QHBoxLayout()
            self.torrent_meta_label = QLabel("")
            self.torrent_meta_label.setWordWrap(True)
            self.torrent_meta_label.setStyleSheet("color: #8b949e; font-size: 11px;")
            top_row.addWidget(self.torrent_meta_label, stretch=1)

            self.fetch_torrent_btn = QPushButton("Fetch Metadata")
            self.fetch_torrent_btn.setToolTip(
                "Query trackers/DHT or .torrent file for file list & exact size"
            )
            self.fetch_torrent_btn.clicked.connect(self._on_fetch_torrent_metadata)
            top_row.addWidget(self.fetch_torrent_btn)
            tg_layout.addLayout(top_row)

            sel_row = QHBoxLayout()
            sel_row.addWidget(QLabel("Files to Download:"))
            sel_row.addStretch()
            self.select_all_files_btn = QPushButton("Select All")
            self.select_none_files_btn = QPushButton("Select None")
            self.select_all_files_btn.clicked.connect(lambda: self._set_all_torrent_files(True))
            self.select_none_files_btn.clicked.connect(lambda: self._set_all_torrent_files(False))
            sel_row.addWidget(self.select_all_files_btn)
            sel_row.addWidget(self.select_none_files_btn)
            tg_layout.addLayout(sel_row)

            self.torrent_files_list = QListWidget()
            self.torrent_files_list.setMaximumHeight(130)
            self.torrent_files_list.itemChanged.connect(self._on_torrent_file_toggled)
            tg_layout.addWidget(self.torrent_files_list)

            self._refresh_torrent_ui()
            layout.addWidget(self.torrent_group)

        save_layout = QHBoxLayout()
        save_layout.addWidget(QLabel("Save As:"))
        self.name_edit = QLineEdit(self.filename)
        save_layout.addWidget(self.name_edit, stretch=1)

        browse_btn = QPushButton()
        browse_btn.setIcon(icons.get_icon(Icons.FOLDER_OPEN))
        browse_btn.setFixedSize(30, 24)
        browse_btn.clicked.connect(self._browse)
        save_layout.addWidget(browse_btn)
        layout.addLayout(save_layout)

        self.remember_cb = QCheckBox("Remember this path for this category")
        layout.addWidget(self.remember_cb)

        self.path_display = QLabel(app_settings.get_download_directory())
        self.path_display.setObjectName("pathCard")
        self.path_display.setWordWrap(True)
        layout.addWidget(self.path_display)

        desc_layout = QHBoxLayout()
        desc_layout.addWidget(QLabel("Description:"))
        self.desc_edit = QLineEdit()
        desc_layout.addWidget(self.desc_edit)
        layout.addLayout(desc_layout)

        btn_layout = QHBoxLayout()
        self.later_btn = QPushButton("Download Later")
        self.start_btn = QPushButton("Start Download")
        self.start_btn.setObjectName("primaryButton")
        self.cancel_btn = QPushButton("Cancel")

        self.start_btn.clicked.connect(self._on_start_download)
        self.cancel_btn.clicked.connect(self.reject)
        self.later_btn.clicked.connect(lambda: self.done(2))

        btn_layout.addWidget(self.later_btn)
        btn_layout.addStretch()
        btn_layout.addWidget(self.start_btn)
        btn_layout.addWidget(self.cancel_btn)
        layout.addLayout(btn_layout)

    def _refresh_torrent_ui(self):
        if not self.torrent_group:
            return
        import humanize

        info_hash = self.torrent_info.get("info_hash") or ""
        trackers = self.torrent_info.get("trackers") or []
        files = self.torrent_info.get("files") or []

        parts = []
        parts.append("Magnet" if self.protocol == "magnet" else "Torrent")
        if info_hash:
            parts.append(f"Hash: {info_hash[:12]}…")
        if trackers:
            parts.append(f"{len(trackers)} tracker(s)")
        if files:
            parts.append(f"{len(files)} file(s)")
        else:
            parts.append("Metadata pending (click Fetch Metadata or start download)")
        self.torrent_meta_label.setText(" • ".join(parts))

        self.torrent_files_list.blockSignals(True)
        self.torrent_files_list.clear()
        if files:
            for idx, f in enumerate(files):
                fpath = f.get("path") or f"file_{idx}"
                fsize = int(f.get("size") or 0)
                fsize_txt = humanize.naturalsize(fsize, binary=True) if fsize > 0 else "Unknown"
                item = QListWidgetItem(f"{fpath}  ({fsize_txt})")
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(Qt.CheckState.Checked)
                item.setData(
                    Qt.ItemDataRole.UserRole, {"index": int(f.get("index", idx)), "size": fsize}
                )
                self.torrent_files_list.addItem(item)
            self.torrent_files_list.setVisible(True)
            self.select_all_files_btn.setVisible(True)
            self.select_none_files_btn.setVisible(True)
        else:
            self.torrent_files_list.setVisible(False)
            self.select_all_files_btn.setVisible(False)
            self.select_none_files_btn.setVisible(False)
        self.torrent_files_list.blockSignals(False)

    def _set_all_torrent_files(self, checked: bool):
        if not self.torrent_files_list:
            return
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        self.torrent_files_list.blockSignals(True)
        for i in range(self.torrent_files_list.count()):
            self.torrent_files_list.item(i).setCheckState(state)
        self.torrent_files_list.blockSignals(False)
        self._on_torrent_file_toggled()

    def _on_torrent_file_toggled(self, *_args):
        if not self.torrent_files_list or self.torrent_files_list.count() == 0:
            return
        import humanize

        selected_bytes = 0
        for i in range(self.torrent_files_list.count()):
            item = self.torrent_files_list.item(i)
            if item.checkState() == Qt.CheckState.Checked:
                meta = item.data(Qt.ItemDataRole.UserRole) or {}
                selected_bytes += int(meta.get("size") or 0)
        self.size_bytes = selected_bytes
        self.size_label.setText(
            humanize.naturalsize(selected_bytes, binary=True) if selected_bytes > 0 else "0 B"
        )

    def _on_fetch_torrent_metadata(self):
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._fetch_torrent_metadata_async())
        except RuntimeError:
            pass

    async def _fetch_torrent_metadata_async(self):
        if not self.fetch_torrent_btn:
            return
        import humanize
        from plugins.torrent_plugin import TorrentPlugin
        from plugins.plugin_base import PluginContext

        self.fetch_torrent_btn.setEnabled(False)
        self.fetch_torrent_btn.setText("Fetching…")
        self.torrent_meta_label.setText("Connecting to peers/DHT to resolve torrent metadata…")
        try:
            plugin = TorrentPlugin()
            ctx = PluginContext.from_settings()
            meta = await asyncio.wait_for(plugin.get_metadata(self.url, ctx), timeout=25.0)
            if meta and (meta.get("name") or meta.get("files")):
                self.torrent_info.update({k: v for k, v in meta.items() if v})
                if meta.get("name") and self.name_edit.text().strip() in (
                    "",
                    "torrent_download",
                    "download",
                ):
                    self.name_edit.setText(meta["name"])
                if meta.get("size"):
                    self.size_bytes = int(meta["size"])
                    self.size_label.setText(humanize.naturalsize(self.size_bytes, binary=True))
                self._refresh_torrent_ui()
            else:
                self.torrent_meta_label.setText(
                    "Metadata unavailable right now — torrent will resolve metadata automatically when started."
                )
        except Exception as exc:
            self.torrent_meta_label.setText(
                f"Metadata lookup timed out ({exc}) — will resolve during download."
            )
        finally:
            if self.fetch_torrent_btn:
                self.fetch_torrent_btn.setEnabled(True)
                self.fetch_torrent_btn.setText("Fetch Metadata")

    def _update_icon(self):
        cat = self.cat_combo.currentText()
        icon_map = {
            "Video": Icons.FILE_VIDEO,
            "Music": Icons.FILE_AUDIO,
            "Compressed": Icons.FILE_ARCHIVE,
            "Programs": Icons.SETTINGS,
            "Documents": Icons.FILE,
            "Pictures": Icons.FILE_IMAGE,
            "Torrents": Icons.FILE_ARCHIVE,
        }
        icon_enum = icon_map.get(cat, Icons.FILE)
        self.type_icon.setPixmap(icons.get_icon(icon_enum).pixmap(48, 48))

    def _browse(self):
        d = QFileDialog.getExistingDirectory(self, "Select Folder", self.path_display.text())
        if d:
            self.path_display.setText(d)
            self.selected_directory = d

    def _load_remembered_directory(self):
        """Load remembered directory for the current category, or use auto-categorized directory."""
        remembered_dir = app_settings.get_remembered_directory(self.category)
        if remembered_dir:
            self.path_display.setText(remembered_dir)
            self.selected_directory = remembered_dir
            return

        if app_settings.get_auto_categorize_enabled():
            category_to_file_category = {
                "Programs": "Programs",
                "Documents": "Documents",
                "Compressed": "Compressed",
                "General": "Other",
                "Video": "Video",
                "Music": "Audio",
                "Pictures": "Pictures",
                "Torrents": "Other",
            }
            file_category = category_to_file_category.get(self.category, "Other")

            path_manager = DownloadPathManager(app_settings.get_download_directory())
            categorized_path = str(path_manager.get_category_path(file_category))
            self.path_display.setText(categorized_path)
            self.selected_directory = categorized_path
        else:
            default_dir = app_settings.get_download_directory()
            self.path_display.setText(default_dir)
            self.selected_directory = default_dir

    def _on_category_changed(self, new_category):
        """Handle category change - load remembered directory for new category."""
        self.category = new_category

        remembered_dir = app_settings.get_remembered_directory(new_category)
        if remembered_dir:
            self.path_display.setText(remembered_dir)
            self.selected_directory = remembered_dir
        else:
            if app_settings.get_auto_categorize_enabled():
                category_to_file_category = {
                    "Programs": "Programs",
                    "Documents": "Documents",
                    "Compressed": "Compressed",
                    "General": "Other",
                    "Video": "Video",
                    "Music": "Audio",
                    "Pictures": "Pictures",
                    "Torrents": "Other",
                }
                file_category = category_to_file_category.get(new_category, "Other")

                path_manager = DownloadPathManager(app_settings.get_download_directory())
                categorized_path = str(path_manager.get_category_path(file_category))
                self.path_display.setText(categorized_path)
                self.selected_directory = categorized_path
            else:
                default_dir = app_settings.get_download_directory()
                self.path_display.setText(default_dir)
                self.selected_directory = default_dir

        self._update_icon()

    def _on_start_download(self):
        """Handle start download button - save remembered directory if checkbox is checked."""
        if self.remember_cb.isChecked():
            current_category = self.cat_combo.currentText()
            current_path = self.path_display.text()
            if current_path and os.path.exists(current_path):
                app_settings.set_remembered_directory(current_category, current_path)
        self.accept()

    def get_info(self):
        selected_quality = ""
        selected_format_id = ""
        if self.quality_combo is not None:
            data = self.quality_combo.currentData() or {}
            selected_quality = str(data.get("quality") or "")
            selected_format_id = str(data.get("format_id") or "")

        selected_files: list[int] = []
        if self.torrent_files_list is not None and self.torrent_files_list.count() > 0:
            for i in range(self.torrent_files_list.count()):
                item = self.torrent_files_list.item(i)
                if item.checkState() == Qt.CheckState.Checked:
                    meta = item.data(Qt.ItemDataRole.UserRole) or {}
                    selected_files.append(int(meta.get("index", i)))

        embed_subs = False
        subtitle_langs: list[str] = []
        if self.embed_subs_cb is not None:
            embed_subs = bool(self.embed_subs_cb.isChecked())
        if self.sub_lang_combo is not None:
            chosen_lang = str(self.sub_lang_combo.currentData() or "").strip()
            if chosen_lang:
                subtitle_langs = [chosen_lang]

        return {
            "filename": self.name_edit.text(),
            "save_path": self.path_display.text(),
            "category": self.cat_combo.currentText(),
            "description": self.desc_edit.text(),
            "protocol_options": self.protocol_options,
            "selected_quality": selected_quality,
            "selected_format_id": selected_format_id,
            "selected_files": selected_files,
            "torrent_info": dict(self.torrent_info),
            "size_bytes": self.size_bytes,
            "embed_subtitles": embed_subs,
            "subtitle_langs": subtitle_langs,
            "subtitles": list(self.subtitles),
        }

    @staticmethod
    def _is_torrent_source(url: str) -> bool:
        from core.protocol_handler import is_torrent_or_magnet_url

        return is_torrent_or_magnet_url(url)

    def _detect_protocol(self, url: str) -> str:
        """Detect the protocol from the URL."""
        if not url:
            return "http"
        from core.protocol_handler import (
            is_torrent_or_magnet_url,
            _extract_bare_magnet_uri,
            _clean_raw_source,
        )

        cleaned = _clean_raw_source(url)
        url_lower = cleaned.lower()
        if url_lower.startswith(("ftp://", "ftps://")):
            return "ftp"
        if url_lower.startswith("magnet:") or _extract_bare_magnet_uri(cleaned) is not None:
            return "magnet"
        if is_torrent_or_magnet_url(cleaned):
            return "torrent"
        if url_lower.startswith("http://"):
            return "http"
        if url_lower.startswith("https://"):
            return "https"
        return "http"

    def _show_protocol_options(self):
        """Show protocol-specific options dialog."""
        try:
            from ui.dialogs.protocol_options_dialog import ProtocolOptionsDialog

            proto = "torrent" if self.is_torrent else self.protocol
            dlg = ProtocolOptionsDialog(proto, self)
            if self.protocol_options:
                dlg.set_options(self.protocol_options)
            if dlg.exec() == ProtocolOptionsDialog.DialogCode.Accepted:
                self.protocol_options = dlg.get_options()
        except Exception as e:
            FramelessMessageBox.warning(self, "Error", f"Failed to open protocol options: {str(e)}")
