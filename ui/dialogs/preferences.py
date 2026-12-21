"""Application preferences — tabbed: General, Bandwidth & schedule, Clipboard & appearance."""

from collections.abc import Callable

from PyQt6.QtCore import QTime, Qt
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QSpinBox,
    QPushButton,
    QFileDialog,
    QTabWidget,
    QWidget,
    QFormLayout,
    QGroupBox,
    QListWidget,
    QListWidgetItem,
    QTextEdit,
    QSlider,
)
from utils.icon_manager import icons
from resources.icons.icons import Icons

from config import settings as app_settings
from utils.sound_manager import get_sound_manager
from core.download_engine import DownloadEngine
from core.queue_manager import QueueManager
from ui.widgets.frameless_dialog import FramelessDialog


def _time_from_string(hhmm: str) -> QTime:
    parts = (hhmm or "00:00").replace(".", ":").split(":")
    h = max(0, min(23, int(parts[0])))
    m = max(0, min(59, int(parts[1]) if len(parts) > 1 else 0))
    return QTime(h, m)


class PreferencesDialog(FramelessDialog):
    def __init__(
        self,
        parent,
        engine: DownloadEngine,
        queue: QueueManager,
        on_saved: Callable[[], None] | None = None,
    ):
        super().__init__(parent)
        self._engine = engine
        self._queue = queue
        self._on_saved = on_saved
        self.setWindowTitle("Preferences")
        self.setMinimumWidth(520)
        self.resize(620, 520)
        self._tabs = QTabWidget()
        self._tabs.setTabPosition(QTabWidget.TabPosition.North)
        layout = self.body_layout

        layout.addWidget(self._tabs)

        self._build_general_tab()
        self._build_file_types_tab()
        self._build_save_to_tab()
        self._build_downloads_tab()
        self._build_connection_tab()
        self._build_proxy_tab()
        self._build_site_logins_tab()
        self._build_dial_up_tab()
        self._build_sounds_tab()
        self._build_ui_tab()

        self._tabs.setTabIcon(0, icons.get_icon(Icons.SETTINGS))
        self._tabs.setTabIcon(1, icons.get_icon(Icons.FILE))
        self._tabs.setTabIcon(2, icons.get_icon(Icons.FOLDER))
        self._tabs.setTabIcon(3, icons.get_icon(Icons.DOWNLOAD))
        self._tabs.setTabIcon(4, icons.get_icon(Icons.WIFI))
        self._tabs.setTabIcon(5, icons.get_icon(Icons.PROXY))
        self._tabs.setTabIcon(6, icons.get_icon(Icons.LOCK))
        self._tabs.setTabIcon(7, icons.get_icon(Icons.GLOBE))
        self._tabs.setTabIcon(8, icons.get_icon(Icons.NOTIFICATION))
        self._tabs.setTabIcon(9, icons.get_icon(Icons.VIEW_GRID))

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        cancel = QPushButton("Cancel")
        cancel.setIcon(icons.get_icon(Icons.STOP))
        cancel.clicked.connect(self.reject)
        ok = QPushButton("Save")
        ok.setIcon(icons.get_icon(Icons.STATUS_COMPLETE))
        ok.setObjectName("primary")
        ok.clicked.connect(self._save)
        btn_row.addWidget(cancel)
        btn_row.addWidget(ok)
        layout.addLayout(btn_row)

    def _build_general_tab(self):
        w = QWidget()
        layout = QVBoxLayout(w)

        startup_group = QGroupBox("Startup & System Tray")
        startup_layout = QVBoxLayout(startup_group)

        self.launch_startup = QCheckBox("Launch Spider Manager on system startup")
        self.launch_startup.setChecked(app_settings.get_launch_on_startup())
        startup_layout.addWidget(self.launch_startup)

        self.start_minimized_tray = QCheckBox("Start minimized to system tray")
        self.start_minimized_tray.setChecked(app_settings.get_start_minimized_to_tray())
        startup_layout.addWidget(self.start_minimized_tray)

        self.tray_min = QCheckBox("Minimize to system tray")
        self.tray_min.setChecked(app_settings.get_minimize_to_tray())
        startup_layout.addWidget(self.tray_min)

        self.close_min = QCheckBox("Close to system tray (keep running in background)")
        self.close_min.setChecked(app_settings.get_close_to_tray())
        startup_layout.addWidget(self.close_min)

        layout.addWidget(startup_group)

        integration_label = QLabel("Browser & System Integration")
        integration_label.setStyleSheet("font-weight: 600; padding-bottom: 4px;")
        layout.addWidget(integration_label)

        self.auto_clipboard = QCheckBox(
            "Automatically start downloading of URLs placed to clipboard"
        )
        self.auto_clipboard.setChecked(app_settings.get_clipboard_monitor())
        layout.addWidget(self.auto_clipboard)

        capture_group = QGroupBox("Capture downloads from the following browsers:")
        capture_layout = QVBoxLayout(capture_group)

        self.browser_list = QListWidget()
        browsers = [
            "Apple Safari",
            "Google Chrome",
            "Internet Explorer",
            "Microsoft Edge",
            "Microsoft Edge Legacy",
            "Mozilla Firefox",
            "Opera",
        ]
        for browser in browsers:
            item = QListWidgetItem(browser)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked)
            self.browser_list.addItem(item)
        capture_layout.addWidget(self.browser_list)

        add_browser_btn = QPushButton("Add browser...")
        add_browser_btn.setIcon(icons.get_icon(Icons.ADD))
        capture_layout.addWidget(add_browser_btn, alignment=Qt.AlignmentFlag.AlignRight)
        layout.addWidget(capture_group)

        actions_form = QFormLayout()

        btn_keys = QPushButton("Keys...")
        btn_keys.setIcon(icons.get_icon(Icons.KEY))
        actions_form.addRow("Customize keys to prevent or force downloading:", btn_keys)

        btn_menu = QPushButton("Edit...")
        btn_menu.setIcon(icons.get_icon(Icons.OPTIONS_DOTS))
        actions_form.addRow("Customize menu items in context menu of browsers:", btn_menu)

        btn_panels = QPushButton("Edit...")
        btn_panels.setIcon(icons.get_icon(Icons.VIEW_LIST))
        actions_form.addRow("Customize Download panels in browsers:", btn_panels)

        btn_installer = QPushButton("Open Installer / Uninstaller...")
        btn_installer.setIcon(icons.get_icon(Icons.SETTINGS))
        btn_installer.clicked.connect(self._open_installer_wizard)
        actions_form.addRow("Desktop shortcuts, protocol handlers & uninstall:", btn_installer)

        layout.addLayout(actions_form)

        self._tabs.addTab(w, "General")

    def _open_installer_wizard(self):
        from ui.dialogs.installer_dialog import InstallerWizardDialog

        dlg = InstallerWizardDialog(self, mode="auto", standalone=False)
        dlg.exec()

    def _build_file_types_tab(self):
        w = QWidget()
        form = QFormLayout(w)
        self.ext_edit = QTextEdit()
        self.ext_edit.setPlainText(app_settings.get_auto_file_types())
        self.ext_edit.setPlaceholderText(
            "3GP 7Z AAC ACE AIF ARJ ASF ASPX AVI BIN GZ GZIP IMG ISO LZH M4A M4V MKV MOV MP3 MP4 MPA MPE MPEG MPG MSI MSU OGG OGV PDF RA RAR RM RMVB SEA SIT SITX TAR TAZ TGZ TS VOB WAV WMA WMV Z ZIP"
        )
        form.addRow("Automatically start downloading the following file types:", self.ext_edit)

        self.ignore_sites = QTextEdit()
        self.ignore_sites.setPlainText(app_settings.get_ignore_sites())
        form.addRow(
            "Don't start downloading automatically from the following sites:", self.ignore_sites
        )
        self._tabs.addTab(w, "File types")

    def _build_save_to_tab(self):
        w = QWidget()
        form = QFormLayout(w)

        cat_combo = QComboBox()
        cat_combo.addItems(["General", "Compressed", "Documents", "Music", "Programs", "Video"])
        form.addRow("Category:", cat_combo)

        self.path_label = QLabel(app_settings.get_download_directory())
        self.path_label.setObjectName("pathCard")
        browse = QPushButton("Browse...")
        browse.setIcon(icons.get_icon(Icons.FOLDER_OPEN))
        browse.clicked.connect(self._browse)
        form.addRow("Default download directory for 'General' category:", self.path_label)
        form.addRow("", browse)

        self.temp_path_label = QLabel(app_settings.get_temp_directory())
        self.temp_path_label.setObjectName("pathCard")
        form.addRow("Temporary directory:", self.temp_path_label)
        btn_temp_browse = QPushButton("Browse...")
        btn_temp_browse.setIcon(icons.get_icon(Icons.FOLDER_OPEN))
        form.addRow("", btn_temp_browse)

        self._tabs.addTab(w, "Save to")

    def _build_downloads_tab(self):
        w = QWidget()
        form = QFormLayout(w)

        self.show_start_diag = QCheckBox("Show start download dialog")
        self.show_start_diag.setChecked(app_settings.get_show_start_dialog())
        form.addRow(self.show_start_diag)

        self.show_compl_diag = QCheckBox("Show download complete dialog")
        self.show_compl_diag.setChecked(app_settings.get_show_complete_dialog())
        form.addRow(self.show_compl_diag)

        self.speed_limit_enabled = QCheckBox("Enable Speed Limiter")
        self.speed_limit_spin = QSpinBox()
        self.speed_limit_spin.setRange(0, 999999)
        self.speed_limit_spin.setSuffix(" KB/s")
        self.speed_limit_spin.setValue(app_settings.get_speed_limit_kb())
        form.addRow(self.speed_limit_enabled, self.speed_limit_spin)

        self.video_quality_combo = QComboBox()
        for q_val, q_label in [
            ("best", "Best Available"),
            ("2160p", "2160p (4K)"),
            ("1080p", "1080p (Full HD)"),
            ("720p", "720p (HD)"),
            ("480p", "480p"),
            ("360p", "360p"),
            ("audio", "Audio Only"),
        ]:
            self.video_quality_combo.addItem(q_label, q_val)
        cur_q = app_settings.get_preferred_video_quality()
        for i in range(self.video_quality_combo.count()):
            if self.video_quality_combo.itemData(i) == cur_q:
                self.video_quality_combo.setCurrentIndex(i)
                break
        form.addRow("Preferred video quality:", self.video_quality_combo)

        self.video_ext_combo = QComboBox()
        for ext_val in ("mp4", "mkv", "webm"):
            self.video_ext_combo.addItem(ext_val.upper(), ext_val)
        cur_ext = app_settings.get_preferred_video_ext()
        for i in range(self.video_ext_combo.count()):
            if self.video_ext_combo.itemData(i) == cur_ext:
                self.video_ext_combo.setCurrentIndex(i)
                break
        form.addRow("Preferred video format:", self.video_ext_combo)

        cookies_row = QHBoxLayout()
        self.cookies_file_edit = QLineEdit(app_settings.get_cookies_file())
        self.cookies_file_edit.setPlaceholderText(
            "Optional Netscape cookies.txt (for YouTube / age-gated sites)"
        )
        cookies_browse_btn = QPushButton("Browse...")
        cookies_browse_btn.setIcon(icons.get_icon(Icons.FOLDER_OPEN))
        cookies_browse_btn.clicked.connect(self._browse_cookies_file)
        cookies_row.addWidget(self.cookies_file_edit)
        cookies_row.addWidget(cookies_browse_btn)
        form.addRow("yt-dlp Cookies file:", cookies_row)

        self.user_cookie_edit = QLineEdit(app_settings.get_user_cookie())
        self.user_cookie_edit.setPlaceholderText(
            "Optional raw Cookie header string (e.g. SID=...; HSID=...)"
        )
        form.addRow("Browser Cookie string:", self.user_cookie_edit)

        self.embed_subtitles_check = QCheckBox("Download & embed video subtitles automatically")
        self.embed_subtitles_check.setChecked(app_settings.get_embed_subtitles())
        form.addRow(self.embed_subtitles_check)

        self.ed2k_gateway_edit = QLineEdit(app_settings.get_ed2k_web_gateway())
        self.ed2k_gateway_edit.setPlaceholderText(
            "Optional URL template (e.g. https://gateway.example/get?hash={hash}&name={name})"
        )
        form.addRow("eD2k HTTP Gateway:", self.ed2k_gateway_edit)

        self._tabs.addTab(w, "Downloads")

    def _build_connection_tab(self):
        w = QWidget()
        form = QFormLayout(w)

        self.segments_spin = QSpinBox()
        self.segments_spin.setRange(1, 32)
        self.segments_spin.setValue(app_settings.get_segment_count())
        form.addRow("Segments per file:", self.segments_spin)

        self.concurrent_spin = QSpinBox()
        self.concurrent_spin.setRange(1, 10)
        self.concurrent_spin.setValue(app_settings.get_max_concurrent())
        form.addRow("Max concurrent:", self.concurrent_spin)

        self.retry_count = QSpinBox()
        self.retry_count.setRange(0, 99)
        self.retry_count.setValue(app_settings.get_max_task_retries())
        form.addRow("Max retries on error:", self.retry_count)

        self.timeout_spin = QSpinBox()
        self.timeout_spin.setRange(5, 300)
        self.timeout_spin.setSuffix(" seconds")
        self.timeout_spin.setValue(30)
        form.addRow("Connection timeout:", self.timeout_spin)

        self.client_profile_combo = QComboBox()
        self.client_profile_combo.addItem("Auto (Match Browser / Firefox fallback)", "auto")
        self.client_profile_combo.addItem("Firefox (Latest)", "firefox")
        self.client_profile_combo.addItem("Chrome (Latest)", "chrome")
        self.client_profile_combo.addItem("Edge (Latest)", "edge")
        self.client_profile_combo.addItem("Safari (macOS)", "safari")
        self.client_profile_combo.addItem("Opera (Latest)", "opera")
        self.client_profile_combo.addItem("Raw (Disable TLS/HTTP2 emulation)", "raw")
        cur_profile = app_settings.get_client_profile()
        matched_idx = -1
        for i in range(self.client_profile_combo.count()):
            if str(self.client_profile_combo.itemData(i)).lower() == cur_profile.lower():
                matched_idx = i
                break
        if matched_idx < 0 and cur_profile:
            self.client_profile_combo.addItem(cur_profile, cur_profile)
            matched_idx = self.client_profile_combo.count() - 1
        if matched_idx >= 0:
            self.client_profile_combo.setCurrentIndex(matched_idx)
        form.addRow("TLS / HTTP2 Client Profile:", self.client_profile_combo)

        self.verify_ssl_check = QCheckBox("Verify TLS certificates (certifi)")
        self.verify_ssl_check.setChecked(app_settings.get_verify_ssl())
        form.addRow(self.verify_ssl_check)

        self.use_system_dns_check = QCheckBox("Use OS system DNS resolver")
        self.use_system_dns_check.setChecked(app_settings.get_use_system_dns())
        form.addRow(self.use_system_dns_check)

        self.zero_merge_check = QCheckBox(
            "Zero-merge direct offset writing (skip .part concatenation)"
        )
        self.zero_merge_check.setChecked(app_settings.get_zero_merge_direct())
        form.addRow(self.zero_merge_check)

        self.github_mirror_check = QCheckBox("Accelerate GitHub downloads via mirror:")
        self.github_mirror_check.setChecked(app_settings.get_github_mirror_enabled())
        self.github_mirror_edit = QLineEdit(app_settings.get_github_mirror_url())
        self.github_mirror_edit.setPlaceholderText("https://gh-proxy.com/")
        form.addRow(self.github_mirror_check, self.github_mirror_edit)

        self.hf_mirror_check = QCheckBox("Accelerate Hugging Face downloads via mirror:")
        self.hf_mirror_check.setChecked(app_settings.get_huggingface_mirror_enabled())
        self.hf_mirror_edit = QLineEdit(app_settings.get_huggingface_mirror_url())
        self.hf_mirror_edit.setPlaceholderText("https://hf-mirror.com")
        form.addRow(self.hf_mirror_check, self.hf_mirror_edit)

        self.aria2_rpc_check = QCheckBox("Enable aria2 JSON-RPC 2.0 server (Bearer auth required)")
        self.aria2_rpc_check.setChecked(app_settings.get_aria2_rpc_enabled())
        rpc_row = QHBoxLayout()
        self.aria2_port_spin = QSpinBox()
        self.aria2_port_spin.setRange(1024, 65535)
        self.aria2_port_spin.setValue(app_settings.get_aria2_rpc_port())
        self.aria2_port_spin.setPrefix("Port ")
        self.aria2_secret_edit = QLineEdit(app_settings.get_aria2_rpc_secret())
        self.aria2_secret_edit.setPlaceholderText("Required RPC secret (>=16 chars)")
        self.aria2_gen_secret_btn = QPushButton("Generate")
        self.aria2_gen_secret_btn.clicked.connect(
            lambda: self.aria2_secret_edit.setText(app_settings.generate_aria2_rpc_secret())
        )
        rpc_row.addWidget(self.aria2_port_spin)
        rpc_row.addWidget(self.aria2_secret_edit, stretch=1)
        rpc_row.addWidget(self.aria2_gen_secret_btn)
        form.addRow(self.aria2_rpc_check, rpc_row)

        self.aria2_origins_edit = QLineEdit(", ".join(app_settings.get_aria2_rpc_allowed_origins()))
        self.aria2_origins_edit.setPlaceholderText(
            "chrome-extension://<id>, moz-extension://<id> (optional)"
        )
        form.addRow("Allowed RPC CORS origins:", self.aria2_origins_edit)

        self._tabs.addTab(w, "Connection")

    def _build_proxy_tab(self):
        w = QWidget()
        form = QFormLayout(w)
        self.proxy_mode_combo = QComboBox()
        self.proxy_mode_combo.addItem("No proxy", "none")
        self.proxy_mode_combo.addItem("Use system settings", "system")
        self.proxy_mode_combo.addItem("Manual proxy configuration", "manual")
        current_mode = app_settings.get_proxy_mode()
        for i in range(self.proxy_mode_combo.count()):
            if self.proxy_mode_combo.itemData(i) == current_mode:
                self.proxy_mode_combo.setCurrentIndex(i)
                break
        form.addRow("Proxy configuration:", self.proxy_mode_combo)

        self.proxy_host_edit = QLineEdit(app_settings.get_proxy_host())
        self.proxy_host_edit.setPlaceholderText("proxy.example.com")
        form.addRow("Host:", self.proxy_host_edit)

        self.proxy_port_spin = QSpinBox()
        self.proxy_port_spin.setRange(0, 65535)
        self.proxy_port_spin.setValue(app_settings.get_proxy_port())
        form.addRow("Port:", self.proxy_port_spin)

        self.proxy_user_edit = QLineEdit(app_settings.get_proxy_user())
        form.addRow("Username (optional):", self.proxy_user_edit)

        self.proxy_password_edit = QLineEdit(app_settings.get_proxy_password())
        self.proxy_password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        form.addRow("Password (optional):", self.proxy_password_edit)

        def _toggle_manual_fields():
            manual = self.proxy_mode_combo.currentData() == "manual"
            self.proxy_host_edit.setEnabled(manual)
            self.proxy_port_spin.setEnabled(manual)
            self.proxy_user_edit.setEnabled(manual)
            self.proxy_password_edit.setEnabled(manual)

        self.proxy_mode_combo.currentIndexChanged.connect(lambda _i: _toggle_manual_fields())
        _toggle_manual_fields()

        self._tabs.addTab(w, "Proxy / Socks")

    def _build_site_logins_tab(self):
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.addWidget(QLabel("Site specific logins and passwords:"))
        logins_list = QListWidget()
        layout.addWidget(logins_list)
        btn_row = QHBoxLayout()
        btn_new = QPushButton("New")
        btn_new.setIcon(icons.get_icon(Icons.ADD))
        btn_row.addWidget(btn_new)

        btn_edit = QPushButton("Edit")
        btn_edit.setIcon(icons.get_icon(Icons.OPTIONS_DOTS))
        btn_row.addWidget(btn_edit)

        btn_delete = QPushButton("Delete")
        btn_delete.setIcon(icons.get_icon(Icons.DELETE))
        btn_row.addWidget(btn_delete)

        layout.addLayout(btn_row)
        self._tabs.addTab(w, "Site Logins")

    def _build_dial_up_tab(self):
        w = QWidget()
        form = QFormLayout(w)
        form.addRow(QCheckBox("Use Windows Dial-Up Networking"))
        self._tabs.addTab(w, "Dial Up / VPN")

    def _build_sounds_tab(self):
        w = QWidget()
        layout = QVBoxLayout(w)

        master_group = QGroupBox("Master Settings")
        master_layout = QFormLayout(master_group)

        self.sound_enabled_master = QCheckBox("Enable sound notifications")
        self.sound_enabled_master.setChecked(app_settings.get_sound_notifications_enabled())
        master_layout.addRow(self.sound_enabled_master)

        volume_layout = QHBoxLayout()
        volume_label = QLabel("Master Volume:")
        self.volume_slider = QSlider(Qt.Orientation.Horizontal)
        self.volume_slider.setRange(0, 100)
        self.volume_slider.setValue(int(app_settings.get_master_volume() * 100))
        self.volume_label = QLabel(f"{int(app_settings.get_master_volume() * 100)}%")
        self.volume_slider.valueChanged.connect(lambda v: self.volume_label.setText(f"{v}%"))
        volume_layout.addWidget(volume_label)
        volume_layout.addWidget(self.volume_slider)
        volume_layout.addWidget(self.volume_label)
        master_layout.addRow("Volume:", volume_layout)

        layout.addWidget(master_group)

        events_group = QGroupBox("Event Sounds")
        events_layout = QFormLayout(events_group)

        self.sound_checkboxes = {}
        self.sound_path_labels = {}
        self.sound_browse_buttons = {}
        self.sound_play_buttons = {}

        events = [
            ("download_complete", "Download Complete"),
            ("download_failed", "Download Failed"),
            ("queue_finished", "Queue Finished"),
        ]

        for event_key, event_name in events:
            row = QHBoxLayout()

            checkbox = QCheckBox(event_name)
            checkbox.setChecked(app_settings.get_sound_enabled(event_key))
            self.sound_checkboxes[event_key] = checkbox
            row.addWidget(checkbox)

            path_label = QLabel(app_settings.get_sound_path(event_key))
            path_label.setVisible(False)
            self.sound_path_labels[event_key] = path_label
            row.addWidget(path_label)

            browse_btn = QPushButton("Browse...")
            browse_btn.setIcon(icons.get_icon(Icons.FOLDER_OPEN))
            browse_btn.clicked.connect(lambda checked, k=event_key: self._browse_sound(k))
            self.sound_browse_buttons[event_key] = browse_btn
            row.addWidget(browse_btn)

            play_btn = QPushButton("Play")
            play_btn.setIcon(icons.get_icon(Icons.PLAY))
            play_btn.clicked.connect(lambda checked, k=event_key: self._play_sound(k))
            self.sound_play_buttons[event_key] = play_btn
            row.addWidget(play_btn)

            events_layout.addRow(row)

        layout.addWidget(events_group)
        layout.addStretch()

        self._tabs.addTab(w, "Sounds")

    def _browse_sound(self, event_key: str):
        """Open file dialog to select sound file for an event."""
        file_dialog = QFileDialog(self)
        file_dialog.setFileMode(QFileDialog.FileMode.ExistingFile)
        file_dialog.setNameFilter("Sound Files (*.wav *.mp3 *.ogg *.flac);;All Files (*)")

        if file_dialog.exec():
            selected_files = file_dialog.selectedFiles()
            if selected_files:
                sound_path = selected_files[0]
                self.sound_path_labels[event_key].setText(sound_path)

    def _play_sound(self, event_key: str):
        """Preview the sound for an event."""
        sound_path = self.sound_path_labels[event_key].text()
        if sound_path:
            sound_manager = get_sound_manager()
            sound_manager.play_preview(sound_path)
        else:
            sound_path = app_settings.get_sound_path(event_key)
            if sound_path:
                sound_manager = get_sound_manager()
                sound_manager.play_preview(sound_path)

    def _build_ui_tab(self):
        w = QWidget()
        form = QFormLayout(w)

        self.theme_combo = QComboBox()
        self.theme_combo.addItem("Dark", "dark")
        self.theme_combo.addItem("Light", "light")
        idx = 0 if app_settings.get_ui_theme() == "dark" else 1
        self.theme_combo.setCurrentIndex(idx)
        form.addRow("Interface Theme:", self.theme_combo)

        self._tabs.addTab(w, "Appearance")

    def _browse(self):
        d = QFileDialog.getExistingDirectory(self, "Download folder", self.path_label.text())
        if d:
            self.path_label.setText(d)

    def _browse_cookies_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Select Netscape cookies.txt file",
            self.cookies_file_edit.text() or app_settings.get_download_directory(),
            "Cookies Files (*.txt);;All Files (*)",
        )
        if path:
            self.cookies_file_edit.setText(path)

    def _save(self):
        from core.system_installer import sync_startup_registration

        launch_enabled = self.launch_startup.isChecked()
        start_min = self.start_minimized_tray.isChecked()
        app_settings.set_launch_on_startup(launch_enabled)
        app_settings.set_start_minimized_to_tray(start_min)
        app_settings.set_minimize_to_tray(self.tray_min.isChecked())
        app_settings.set_close_to_tray(self.close_min.isChecked())
        sync_startup_registration(launch_enabled, start_minimized=start_min)
        app_settings.set_clipboard_monitor(self.auto_clipboard.isChecked())

        app_settings.set_auto_file_types(self.ext_edit.toPlainText())
        app_settings.set_ignore_sites(self.ignore_sites.toPlainText())

        app_settings.set_download_directory(self.path_label.text())
        app_settings.set_temp_directory(self.temp_path_label.text())

        app_settings.set_show_start_dialog(self.show_start_diag.isChecked())
        app_settings.set_show_complete_dialog(self.show_compl_diag.isChecked())

        speed_kb = self.speed_limit_spin.value()
        app_settings.set_speed_limit_kb(speed_kb)

        q_data = self.video_quality_combo.currentData()
        app_settings.set_preferred_video_quality(q_data if isinstance(q_data, str) else "best")
        ext_data = self.video_ext_combo.currentData()
        app_settings.set_preferred_video_ext(ext_data if isinstance(ext_data, str) else "mp4")
        app_settings.set_cookies_file(self.cookies_file_edit.text().strip())
        app_settings.set_user_cookie(self.user_cookie_edit.text().strip())
        app_settings.set_embed_subtitles(self.embed_subtitles_check.isChecked())
        app_settings.set_ed2k_web_gateway(self.ed2k_gateway_edit.text().strip())

        app_settings.set_segment_count(self.segments_spin.value())
        app_settings.set_max_concurrent(self.concurrent_spin.value())
        app_settings.set_max_task_retries(self.retry_count.value())
        prof_data = self.client_profile_combo.currentData()
        app_settings.set_client_profile(prof_data if isinstance(prof_data, str) else "auto")
        app_settings.set_verify_ssl(self.verify_ssl_check.isChecked())
        app_settings.set_use_system_dns(self.use_system_dns_check.isChecked())
        app_settings.set_zero_merge_direct(self.zero_merge_check.isChecked())
        app_settings.set_github_mirror_enabled(self.github_mirror_check.isChecked())
        app_settings.set_github_mirror_url(self.github_mirror_edit.text().strip())
        app_settings.set_huggingface_mirror_enabled(self.hf_mirror_check.isChecked())
        app_settings.set_huggingface_mirror_url(self.hf_mirror_edit.text().strip())
        rpc_enabled = self.aria2_rpc_check.isChecked()
        rpc_secret = self.aria2_secret_edit.text().strip()
        if rpc_enabled:
            from core.aria2_rpc import is_strong_rpc_secret

            if not is_strong_rpc_secret(rpc_secret):
                rpc_secret = app_settings.generate_aria2_rpc_secret()
                self.aria2_secret_edit.setText(rpc_secret)
        app_settings.set_aria2_rpc_enabled(rpc_enabled)
        app_settings.set_aria2_rpc_port(self.aria2_port_spin.value())
        app_settings.set_aria2_rpc_secret(rpc_secret)
        app_settings.set_aria2_rpc_allowed_origins(self.aria2_origins_edit.text().strip())

        proxy_mode = self.proxy_mode_combo.currentData()
        app_settings.set_proxy_mode(proxy_mode if isinstance(proxy_mode, str) else "none")
        app_settings.set_proxy_host(self.proxy_host_edit.text().strip())
        app_settings.set_proxy_port(self.proxy_port_spin.value())
        app_settings.set_proxy_user(self.proxy_user_edit.text().strip())
        app_settings.set_proxy_password(self.proxy_password_edit.text())

        theme_data = self.theme_combo.currentData(Qt.ItemDataRole.UserRole)
        app_settings.set_ui_theme(theme_data if isinstance(theme_data, str) else "dark")

        app_settings.set_sound_notifications_enabled(self.sound_enabled_master.isChecked())
        app_settings.set_master_volume(self.volume_slider.value() / 100.0)

        for event_key in ["download_complete", "download_failed", "queue_finished"]:
            app_settings.set_sound_enabled(event_key, self.sound_checkboxes[event_key].isChecked())
            app_settings.set_sound_path(event_key, self.sound_path_labels[event_key].text())

        sound_manager = get_sound_manager()
        sound_manager.set_volume(self.volume_slider.value() / 100.0)
        for event_key in ["download_complete", "download_failed", "queue_finished"]:
            sound_manager.set_event_enabled(event_key, self.sound_checkboxes[event_key].isChecked())
            if self.sound_path_labels[event_key].text():
                sound_manager.set_sound_path(event_key, self.sound_path_labels[event_key].text())

        self._engine.segments = app_settings.get_segment_count()
        self._queue.set_max_concurrent(app_settings.get_max_concurrent())
        self._engine.speed_limiter.set_limit_bps(app_settings.get_speed_limit_kb() * 1024)

        if self._on_saved:
            self._on_saved()

        self.accept()
