"""
GUI Installer & Uninstaller Wizard for Spider Manager.

Provides an Inno Setup / Fluent-inspired multi-step PyQt6 wizard for:
  - Installing / repairing Spider Manager & standalone desktop entries
  - Registering magnet:/torrent/spider protocol handlers & browser native messaging host
  - Cleanly uninstalling shortcuts, integrations, runtime files, and optional user config
"""

from __future__ import annotations

import shutil
from pathlib import Path

from PyQt6.QtCore import QThread, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QStackedWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from config.constants import APP_DESCRIPTION, APP_NAME, APP_VERSION
from core.system_installer import (
    InstallOptions,
    InstallResult,
    InstallStatus,
    SystemInstaller,
)
from resources.icons.icons import Icons
from ui.widgets.frameless_dialog import FramelessDialog
from utils.icon_manager import icons


class _InstallerWorker(QThread):
    progress = pyqtSignal(int, str, str)  # type: ignore[call-arg]
    finished_result = pyqtSignal(object)  # type: ignore[call-arg]

    def __init__(
        self,
        installer: SystemInstaller,
        action: str,
        options: InstallOptions | None = None,
        keep_user_data: bool = True,
    ):
        super().__init__()
        self._installer = installer
        self._action = action
        self._options = options
        self._keep_user_data = keep_user_data

    def run(self) -> None:
        try:

            def _cb(pct: int, title: str, detail: str) -> None:
                self.progress.emit(pct, title, detail)

            if self._action == "uninstall":
                res = self._installer.uninstall(
                    keep_user_data=self._keep_user_data,
                    progress_cb=_cb,
                )
            else:
                assert self._options is not None
                res = self._installer.install(self._options, progress_cb=_cb)
                if self._action == "modify" and res.success:
                    res.action = "modify"
            self.finished_result.emit(res)
        except Exception as exc:
            self.finished_result.emit(
                InstallResult(
                    success=False,
                    action=self._action,
                    message=str(exc),
                    errors=[str(exc)],
                )
            )


class InstallerWizardDialog(FramelessDialog):
    """Multi-step GUI Setup & Uninstall wizard for Spider Manager."""

    PAGE_WELCOME = 0
    PAGE_INSTALL_OPTS = 1
    PAGE_UNINSTALL_OPTS = 2
    PAGE_PROGRESS = 3
    PAGE_FINISH = 4

    def __init__(
        self,
        parent=None,
        *,
        mode: str = "auto",  # auto | install | modify | uninstall
        installer: SystemInstaller | None = None,
        standalone: bool = False,
    ):
        super().__init__(parent)
        self._installer = installer or SystemInstaller()
        self._initial_mode = mode
        self._standalone = standalone
        self._status: InstallStatus = self._installer.detect_status()
        self._worker: _InstallerWorker | None = None
        self._last_result: InstallResult | None = None
        self.launch_requested: bool = False

        title_text = (
            f"Uninstall {APP_NAME}" if mode == "uninstall" else f"{APP_NAME} Setup & Integration"
        )
        self.setWindowTitle(title_text)
        self.setMinimumSize(620, 500)
        self.resize(680, 540)

        self._build_ui()
        self._apply_initial_mode()

    def _build_ui(self) -> None:
        layout = self.body_layout

        # Wizard header banner
        banner = QFrame()
        banner.setObjectName("cardPanel")
        banner_layout = QHBoxLayout(banner)
        banner_layout.setContentsMargins(14, 12, 14, 12)
        banner_layout.setSpacing(12)

        logo = QLabel()
        logo.setFixedSize(40, 40)
        logo.setPixmap(icons.get_icon(Icons.SPIDER_LOGO).pixmap(40, 40))
        banner_layout.addWidget(logo)

        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        self.header_title = QLabel(f"{APP_NAME} Setup Wizard")
        self.header_title.setStyleSheet("font-size: 15px; font-weight: 700; color: #e6edf3;")
        self.header_subtitle = QLabel(
            f"v{APP_VERSION} · Nuitka / Inno Setup & Cross-Platform System Integration"
        )
        self.header_subtitle.setStyleSheet("font-size: 12px; color: #8b949e;")
        title_col.addWidget(self.header_title)
        title_col.addWidget(self.header_subtitle)
        banner_layout.addLayout(title_col, stretch=1)
        layout.addWidget(banner)

        # Stacked wizard pages
        self.stack = QStackedWidget()
        layout.addWidget(self.stack, stretch=1)

        self.stack.addWidget(self._build_welcome_page())
        self.stack.addWidget(self._build_install_options_page())
        self.stack.addWidget(self._build_uninstall_options_page())
        self.stack.addWidget(self._build_progress_page())
        self.stack.addWidget(self._build_finish_page())

        # Footer navigation row
        nav = QHBoxLayout()
        nav.setSpacing(8)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.clicked.connect(self.reject)
        nav.addWidget(self.cancel_btn)
        nav.addStretch()

        self.back_btn = QPushButton("Back")
        self.back_btn.clicked.connect(self._on_back)
        nav.addWidget(self.back_btn)

        self.next_btn = QPushButton("Next")
        self.next_btn.setObjectName("primary")
        self.next_btn.clicked.connect(self._on_next)
        nav.addWidget(self.next_btn)

        layout.addLayout(nav)

    # ------------------------------------------------------------------ #
    # Wizard Pages
    # ------------------------------------------------------------------ #

    def _build_welcome_page(self) -> QWidget:
        page = QWidget()
        vbox = QVBoxLayout(page)
        vbox.setSpacing(12)

        intro = QLabel(
            f"Welcome to the {APP_NAME} Setup & System Integration Wizard.\n"
            "Configure desktop shortcuts, magnet:/torrent associations, browser native "
            "messaging, or cleanly uninstall Spider Manager from your system."
        )
        intro.setWordWrap(True)
        intro.setStyleSheet("color: #c9d1d9; line-height: 1.4;")
        vbox.addWidget(intro)

        self.status_card = QFrame()
        self.status_card.setObjectName("cardPanel")
        sc_layout = QVBoxLayout(self.status_card)
        sc_layout.setContentsMargins(12, 10, 12, 10)
        sc_layout.setSpacing(4)
        self.status_headline = QLabel()
        self.status_headline.setStyleSheet("font-weight: 600; font-size: 13px;")
        self.status_details = QLabel()
        self.status_details.setWordWrap(True)
        self.status_details.setStyleSheet("color: #8b949e; font-size: 12px;")
        sc_layout.addWidget(self.status_headline)
        sc_layout.addWidget(self.status_details)
        vbox.addWidget(self.status_card)

        action_label = QLabel("Choose an action:")
        action_label.setStyleSheet("font-weight: 600; margin-top: 4px;")
        vbox.addWidget(action_label)

        self.mode_group = QButtonGroup(self)

        self.radio_install = QRadioButton("Install or Repair Spider Manager (recommended)")
        self.radio_install.setToolTip(
            "Install standalone runtime/launcher, desktop entries, protocols, and browser host"
        )
        self.radio_modify = QRadioButton("Modify System Integrations & Browser Bridge")
        self.radio_uninstall = QRadioButton("Uninstall Spider Manager from this computer")

        for idx, rb in enumerate((self.radio_install, self.radio_modify, self.radio_uninstall)):
            self.mode_group.addButton(rb, idx)
            vbox.addWidget(rb)

        vbox.addStretch()
        self._refresh_status_card()
        return page

    def _build_install_options_page(self) -> QWidget:
        page = QWidget()
        vbox = QVBoxLayout(page)
        vbox.setSpacing(10)

        dir_label = QLabel("Destination Folder:")
        dir_label.setStyleSheet("font-weight: 600;")
        vbox.addWidget(dir_label)

        dir_row = QHBoxLayout()
        self.install_dir_edit = QLineEdit(
            self._status.install_dir or str(self._installer.default_install_dir())
        )
        self.install_dir_edit.textChanged.connect(self._update_space_hint)
        browse_btn = QPushButton("Browse...")
        browse_btn.setIcon(icons.get_icon(Icons.FOLDER_OPEN))
        browse_btn.clicked.connect(self._browse_install_dir)
        dir_row.addWidget(self.install_dir_edit, stretch=1)
        dir_row.addWidget(browse_btn)
        vbox.addLayout(dir_row)

        self.space_hint = QLabel()
        self.space_hint.setStyleSheet("color: #8b949e; font-size: 11px;")
        vbox.addWidget(self.space_hint)
        self._update_space_hint()

        comp_label = QLabel("Components & Integration Tasks:")
        comp_label.setStyleSheet("font-weight: 600; margin-top: 6px;")
        vbox.addWidget(comp_label)

        self.chk_menu = QCheckBox(
            "Create Application / Start Menu entry (includes Uninstall shortcut)"
        )
        self.chk_menu.setChecked(True)
        self.chk_desktop = QCheckBox("Create Desktop shortcut")
        self.chk_desktop.setChecked(True)
        self.chk_protocols = QCheckBox(
            "Register magnet: URI and .torrent / .spider file associations"
        )
        self.chk_protocols.setChecked(True)
        self.chk_browser_host = QCheckBox(
            "Install Browser Extension Native Messaging Host (Chrome, Edge, Brave, Firefox)"
        )
        self.chk_browser_host.setChecked(True)
        self.chk_path = QCheckBox("Add 'spider-manager' command to user PATH")
        self.chk_path.setChecked(True)
        self.chk_autostart = QCheckBox("Launch Spider Manager automatically on system login")
        self.chk_autostart.setChecked(self._status.autostart)
        self.chk_start_minimized = QCheckBox("Start minimized to system tray")
        self.chk_start_minimized.setChecked(self._status.start_minimized)
        self.chk_start_minimized.setEnabled(self.chk_autostart.isChecked())
        self.chk_autostart.toggled.connect(self.chk_start_minimized.setEnabled)
        self.chk_copy_runtime = QCheckBox(
            "Install persistent executable / AppImage copy into destination folder"
        )
        self.chk_copy_runtime.setChecked(True)

        for chk in (
            self.chk_menu,
            self.chk_desktop,
            self.chk_protocols,
            self.chk_browser_host,
            self.chk_path,
            self.chk_autostart,
            self.chk_start_minimized,
            self.chk_copy_runtime,
        ):
            vbox.addWidget(chk)

        vbox.addStretch()
        return page

    def _build_uninstall_options_page(self) -> QWidget:
        page = QWidget()
        vbox = QVBoxLayout(page)
        vbox.setSpacing(10)

        warn = QLabel(f"The following {APP_NAME} components will be uninstalled and cleaned up:")
        warn.setWordWrap(True)
        warn.setStyleSheet("font-weight: 600; color: #f78166;")
        vbox.addWidget(warn)

        target_dir = self._status.install_dir or str(self._installer.default_install_dir())
        self.uninstall_summary = QTextEdit()
        self.uninstall_summary.setReadOnly(True)
        self.uninstall_summary.setMaximumHeight(165)
        self.uninstall_summary.setPlainText(
            "\n".join(
                [
                    f"• Application files & launchers in: {target_dir}",
                    "• Desktop shortcut and Application / Start Menu entries",
                    "• Registered magnet: protocol & .torrent / .spider associations",
                    "• Browser Native Messaging Host manifests (Chrome, Edge, Brave, Firefox)",
                    "• User PATH launcher and system login autostart entry",
                ]
            )
        )
        vbox.addWidget(self.uninstall_summary)

        self.chk_keep_user_data = QCheckBox(
            "Keep my preferences, saved download queue, and history (recommended)"
        )
        self.chk_keep_user_data.setChecked(True)
        vbox.addWidget(self.chk_keep_user_data)

        note = QLabel(
            "Note: Files you already downloaded in your Downloads folder are never deleted."
        )
        note.setStyleSheet("color: #8b949e; font-size: 11px;")
        vbox.addWidget(note)
        vbox.addStretch()
        return page

    def _build_progress_page(self) -> QWidget:
        page = QWidget()
        vbox = QVBoxLayout(page)
        vbox.setSpacing(10)

        self.progress_step_label = QLabel("Starting...")
        self.progress_step_label.setStyleSheet("font-weight: 600; font-size: 13px;")
        vbox.addWidget(self.progress_step_label)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        vbox.addWidget(self.progress_bar)

        self.progress_log = QTextEdit()
        self.progress_log.setReadOnly(True)
        self.progress_log.setStyleSheet(
            "font-family: monospace; font-size: 11px; background: #0d1117; color: #c9d1d9;"
        )
        vbox.addWidget(self.progress_log, stretch=1)
        return page

    def _build_finish_page(self) -> QWidget:
        page = QWidget()
        vbox = QVBoxLayout(page)
        vbox.setSpacing(10)

        self.finish_title = QLabel("Setup Complete")
        self.finish_title.setStyleSheet("font-size: 15px; font-weight: 700; color: #3fb950;")
        vbox.addWidget(self.finish_title)

        self.finish_details = QTextEdit()
        self.finish_details.setReadOnly(True)
        vbox.addWidget(self.finish_details, stretch=1)

        extra_row = QHBoxLayout()
        self.open_dir_btn = QPushButton("Open Install Folder")
        self.open_dir_btn.setIcon(icons.get_icon(Icons.FOLDER_OPEN))
        self.open_dir_btn.clicked.connect(self._open_install_folder)
        extra_row.addWidget(self.open_dir_btn)

        self.launch_app_btn = QPushButton(f"Launch {APP_NAME}")
        self.launch_app_btn.setIcon(icons.get_icon(Icons.PLAY))
        self.launch_app_btn.clicked.connect(self._on_launch_clicked)
        self.launch_app_btn.setVisible(self._standalone)
        extra_row.addWidget(self.launch_app_btn)
        extra_row.addStretch()
        vbox.addLayout(extra_row)
        return page

    # ------------------------------------------------------------------ #
    # State & Navigation
    # ------------------------------------------------------------------ #

    def _refresh_status_card(self) -> None:
        self._status = self._installer.detect_status()
        if self._status.installed:
            self.status_headline.setText(
                f"Installed: {APP_NAME} v{self._status.version} ({self._status.install_mode})"
            )
            self.status_headline.setStyleSheet("font-weight: 600; font-size: 13px; color: #3fb950;")
            active = []
            if self._status.menu_entry:
                active.append("Menu entry")
            if self._status.desktop_shortcut:
                active.append("Desktop shortcut")
            if self._status.protocol_handlers:
                active.append("Magnet/Torrent")
            if self._status.browser_host:
                active.append("Browser Host")
            if self._status.path_launcher:
                active.append("CLI PATH")
            if self._status.autostart:
                active.append("Autostart")
            badge_str = ", ".join(active) if active else "No active desktop hooks"
            self.status_details.setText(
                f"Location: {self._status.install_dir}\nActive integrations: {badge_str}"
            )
        else:
            self.status_headline.setText(
                f"Not Installed (running in {self._installer._detect_runtime_mode()} mode)"
            )
            self.status_headline.setStyleSheet("font-weight: 600; font-size: 13px; color: #58a6ff;")
            self.status_details.setText(
                f"Default destination: {self._installer.default_install_dir()}\n{APP_DESCRIPTION}"
            )

    def _apply_initial_mode(self) -> None:
        if self._initial_mode == "uninstall":
            self.radio_uninstall.setChecked(True)
            self._go_to_page(self.PAGE_UNINSTALL_OPTS)
        elif self._initial_mode == "modify":
            self.radio_modify.setChecked(True)
            self._go_to_page(self.PAGE_INSTALL_OPTS)
        elif self._initial_mode == "install":
            self.radio_install.setChecked(True)
            self._go_to_page(self.PAGE_INSTALL_OPTS)
        else:
            if self._status.installed:
                self.radio_modify.setChecked(True)
            else:
                self.radio_install.setChecked(True)
            self._go_to_page(self.PAGE_WELCOME)

    def _selected_action(self) -> str:
        if self.radio_uninstall.isChecked():
            return "uninstall"
        if self.radio_modify.isChecked():
            return "modify"
        return "install"

    def _go_to_page(self, index: int) -> None:
        self.stack.setCurrentIndex(index)
        if index == self.PAGE_WELCOME:
            self._refresh_status_card()
            self.header_title.setText(f"{APP_NAME} Setup Wizard")
            self.back_btn.setEnabled(False)
            self.next_btn.setEnabled(True)
            self.next_btn.setText("Next")
            self.cancel_btn.setEnabled(True)
        elif index == self.PAGE_INSTALL_OPTS:
            action = self._selected_action()
            self.header_title.setText(
                "Modify Integrations" if action == "modify" else f"Install {APP_NAME}"
            )
            self.back_btn.setEnabled(True)
            self.next_btn.setEnabled(True)
            self.next_btn.setText("Install" if action == "install" else "Apply Changes")
            self.cancel_btn.setEnabled(True)
        elif index == self.PAGE_UNINSTALL_OPTS:
            self.header_title.setText(f"Uninstall {APP_NAME}")
            self.back_btn.setEnabled(True)
            self.next_btn.setEnabled(True)
            self.next_btn.setText("Uninstall Now")
            self.cancel_btn.setEnabled(True)
        elif index == self.PAGE_PROGRESS:
            self.header_title.setText("Applying Changes...")
            self.back_btn.setEnabled(False)
            self.next_btn.setEnabled(False)
            self.cancel_btn.setEnabled(False)
        elif index == self.PAGE_FINISH:
            self.back_btn.setEnabled(False)
            self.next_btn.setEnabled(True)
            self.next_btn.setText("Finish")
            self.cancel_btn.setVisible(False)

    def _on_back(self) -> None:
        self._go_to_page(self.PAGE_WELCOME)

    def _on_next(self) -> None:
        idx = self.stack.currentIndex()
        if idx == self.PAGE_WELCOME:
            if self._selected_action() == "uninstall":
                self._go_to_page(self.PAGE_UNINSTALL_OPTS)
            else:
                self._go_to_page(self.PAGE_INSTALL_OPTS)
            return

        if idx == self.PAGE_INSTALL_OPTS:
            self._start_install(action=self._selected_action())
            return

        if idx == self.PAGE_UNINSTALL_OPTS:
            self._start_uninstall()
            return

        if idx == self.PAGE_FINISH:
            self.accept()

    def _browse_install_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self,
            "Select Installation Directory",
            self.install_dir_edit.text().strip() or str(self._installer.default_install_dir()),
        )
        if chosen:
            self.install_dir_edit.setText(chosen)

    def _update_space_hint(self) -> None:
        raw = self.install_dir_edit.text().strip()
        if not raw:
            self.space_hint.setText("")
            return
        probe = Path(raw).expanduser()
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        try:
            usage = shutil.disk_usage(probe)
            gb = usage.free / (1024**3)
            self.space_hint.setText(f"Available disk space: {gb:.1f} GB")
        except Exception:
            self.space_hint.setText("")

    def _build_install_options(self) -> InstallOptions:
        return InstallOptions(
            install_dir=Path(
                self.install_dir_edit.text().strip() or str(self._installer.default_install_dir())
            ),
            create_desktop_shortcut=self.chk_desktop.isChecked(),
            create_menu_entry=self.chk_menu.isChecked(),
            register_protocols=self.chk_protocols.isChecked(),
            install_browser_host=self.chk_browser_host.isChecked(),
            add_to_path=self.chk_path.isChecked(),
            autostart=self.chk_autostart.isChecked(),
            start_minimized=self.chk_start_minimized.isChecked(),
            copy_runtime_files=self.chk_copy_runtime.isChecked(),
        )

    def _start_install(self, *, action: str = "install") -> None:
        self._go_to_page(self.PAGE_PROGRESS)
        self.progress_bar.setValue(0)
        self.progress_log.clear()
        opts = self._build_install_options()
        self._worker = _InstallerWorker(self._installer, action, options=opts)
        self._worker.progress.connect(self._on_worker_progress)
        self._worker.finished_result.connect(self._on_worker_finished)
        self._worker.start()

    def _start_uninstall(self) -> None:
        self._go_to_page(self.PAGE_PROGRESS)
        self.progress_bar.setValue(0)
        self.progress_log.clear()
        self._worker = _InstallerWorker(
            self._installer,
            "uninstall",
            keep_user_data=self.chk_keep_user_data.isChecked(),
        )
        self._worker.progress.connect(self._on_worker_progress)
        self._worker.finished_result.connect(self._on_worker_finished)
        self._worker.start()

    def _on_worker_progress(self, pct: int, title: str, detail: str) -> None:
        self.progress_bar.setValue(pct)
        self.progress_step_label.setText(title)
        line = f"[{pct:3d}%] {title}" + (f" — {detail}" if detail else "")
        self.progress_log.append(line)

    def _on_worker_finished(self, result: InstallResult) -> None:
        self._last_result = result
        self._go_to_page(self.PAGE_FINISH)

        if result.success:
            from config import settings as app_settings

            if result.action == "uninstall":
                app_settings.set_launch_on_startup(False)
                app_settings.set_start_minimized_to_tray(False)
            else:
                launch_on = self.chk_autostart.isChecked()
                app_settings.set_launch_on_startup(launch_on)
                app_settings.set_start_minimized_to_tray(
                    launch_on and self.chk_start_minimized.isChecked()
                )
            self.header_title.setText("Completed Successfully")
            self.finish_title.setText(result.message)
            self.finish_title.setStyleSheet("font-size: 15px; font-weight: 700; color: #3fb950;")
        else:
            self.header_title.setText("Completed with Errors")
            self.finish_title.setText(result.message or "Operation encountered errors")
            self.finish_title.setStyleSheet("font-size: 15px; font-weight: 700; color: #ff5f57;")

        lines = list(result.actions_taken)
        if result.errors:
            lines.append("\nWarnings / Errors:")
            lines.extend(f"  ! {e}" for e in result.errors)
        self.finish_details.setPlainText("\n".join(lines))

        is_uninst = result.action == "uninstall"
        self.open_dir_btn.setVisible(not is_uninst and bool(result.install_dir))
        self.launch_app_btn.setVisible(self._standalone and not is_uninst and result.success)

    def _open_install_folder(self) -> None:
        if self._last_result and self._last_result.install_dir:
            QDesktopServices.openUrl(QUrl.fromLocalFile(self._last_result.install_dir))

    def _on_launch_clicked(self) -> None:
        self.launch_requested = True
        self.accept()
