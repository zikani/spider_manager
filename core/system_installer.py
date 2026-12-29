"""
Cross-platform System Installer, Uninstaller & Desktop Integration Engine.

Implements Ghost-Downloader-3 style native installation, protocol registration,
browser native messaging setup, and clean uninstallation across Windows, macOS,
and Linux (including persistent AppImage/binary .desktop integration).
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from config.constants import APP_NAME, APP_VERSION, APP_DESCRIPTION
from utils.logger import get_logger

log = get_logger(__name__)

ProgressCallback = Callable[[int, str, str], None]

DESKTOP_ID = "spider-manager.desktop"
HOST_NAME = "com.spidermanager.bridge"
APP_IDENTIFIER = "com.spidermanager.app"


def _default_chrome_origins() -> list[str]:
    return [
        "chrome-extension://lbampahbmaohjdjblbligfadnlcnpamk/",
        "chrome-extension://hbplanmncgfdccnogmhkckfoffnjfjje/",
        "chrome-extension://cmcnkkdahkeilbaacamplefpmmfekddh/",
        "chrome-extension://eikhgepojebokcbcjgdecjgagekgjage/",
        "chrome-extension://hlodigcdclpkhahckihhggoogofljjif/",
    ]


def _default_firefox_extensions() -> list[str]:
    return [
        "spidermanager@spidermanager.app",
        "{e7f4a21c-6c9f-4e43-8a74-5e2e033c7c88}",
    ]


@dataclass
class InstallOptions:
    install_dir: Path
    create_desktop_shortcut: bool = True
    create_menu_entry: bool = True
    register_protocols: bool = True
    install_browser_host: bool = True
    add_to_path: bool = True
    autostart: bool = False
    start_minimized: bool = False
    copy_runtime_files: bool = True


@dataclass
class InstallStatus:
    installed: bool = False
    version: str = APP_VERSION
    install_dir: str = ""
    install_mode: str = "not_installed"  # standalone | appimage | source | not_installed
    menu_entry: bool = False
    desktop_shortcut: bool = False
    protocol_handlers: bool = False
    browser_host: bool = False
    path_launcher: bool = False
    autostart: bool = False
    start_minimized: bool = False
    manifest_path: str = ""


@dataclass
class InstallResult:
    success: bool
    action: str  # install | modify | uninstall
    message: str
    install_dir: str = ""
    actions_taken: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


class SystemInstaller:
    """Handles GUI/CLI install, integration repair, and clean uninstall."""

    def __init__(
        self,
        *,
        platform_name: str | None = None,
        home_dir: Path | None = None,
        source_root: Path | None = None,
        executable_path: Path | None = None,
        dry_run: bool = False,
    ):
        self.platform_name = (platform_name or platform.system()).lower()
        self.home_dir = Path(home_dir) if home_dir else Path.home()
        if source_root is not None:
            self.source_root = Path(source_root)
        elif getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
            self.source_root = Path(sys._MEIPASS)
        else:
            self.source_root = Path(__file__).resolve().parent.parent

        self.executable_path = Path(executable_path) if executable_path else Path(sys.executable)
        self.dry_run = dry_run
        self._state_dir = self.home_dir / ".spider_manager"
        self._manifest_path = self._state_dir / "install_manifest.json"

    def default_install_dir(self) -> Path:
        if self.platform_name == "windows":
            local_app_data = os.environ.get("LOCALAPPDATA")
            base = Path(local_app_data) if local_app_data else (self.home_dir / "AppData" / "Local")
            return base / "Programs" / "Spider Manager"
        if self.platform_name == "darwin":
            return self.home_dir / "Applications" / "Spider Manager.app"
        return self.home_dir / ".local" / "opt" / "spider-manager"

    def is_appimage(self) -> bool:
        return bool(os.environ.get("APPIMAGE"))

    def is_frozen_binary(self) -> bool:
        return bool(getattr(sys, "frozen", False) or "__compiled__" in globals())

    def _detect_runtime_mode(self) -> str:
        if self.is_appimage():
            return "appimage"
        if self.is_frozen_binary():
            return "standalone"
        return "source"

    def _emit(self, cb: ProgressCallback | None, pct: int, title: str, detail: str = "") -> None:
        if cb is not None:
            cb(max(0, min(100, pct)), title, detail)

    def _read_manifest(self) -> dict:
        if self._manifest_path.is_file():
            try:
                return json.loads(self._manifest_path.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {}

    def _write_manifest(self, data: dict) -> None:
        self._state_dir.mkdir(parents=True, exist_ok=True)
        self._manifest_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    # ------------------------------------------------------------------ #
    # Path helpers per OS
    # ------------------------------------------------------------------ #

    def _linux_desktop_path(self) -> Path:
        xdg_data = os.environ.get("XDG_DATA_HOME")
        base = (
            Path(xdg_data)
            if xdg_data and self.home_dir == Path.home()
            else (self.home_dir / ".local" / "share")
        )
        return base / "applications" / DESKTOP_ID

    def _linux_uninstall_desktop_path(self) -> Path:
        return self._linux_desktop_path().with_name("spider-manager-uninstall.desktop")

    def _desktop_shortcut_path(self) -> Path:
        desktop = self.home_dir / "Desktop"
        if self.platform_name == "windows":
            return desktop / "Spider Manager.lnk"
        if self.platform_name == "darwin":
            return desktop / "Spider Manager.app"
        return desktop / DESKTOP_ID

    def _linux_icon_paths(self) -> tuple[Path, Path]:
        xdg_data = os.environ.get("XDG_DATA_HOME")
        base = (
            Path(xdg_data)
            if xdg_data and self.home_dir == Path.home()
            else (self.home_dir / ".local" / "share")
        )
        svg_dest = base / "icons" / "hicolor" / "scalable" / "apps" / "spider-manager.svg"
        png_dest = base / "icons" / "hicolor" / "256x256" / "apps" / "spider-manager.png"
        return svg_dest, png_dest

    def _linux_autostart_path(self) -> Path:
        xdg_cfg = os.environ.get("XDG_CONFIG_HOME")
        base = (
            Path(xdg_cfg)
            if xdg_cfg and self.home_dir == Path.home()
            else (self.home_dir / ".config")
        )
        return base / "autostart" / DESKTOP_ID

    def _posix_bin_dir(self) -> Path:
        return self.home_dir / ".local" / "bin"

    def _browser_manifest_paths(self) -> list[tuple[str, Path]]:
        if self.platform_name == "windows":
            app_data = os.environ.get("LOCALAPPDATA")
            base = (
                Path(app_data)
                if app_data and self.home_dir == Path.home()
                else (self.home_dir / "AppData" / "Local")
            )
            return [
                ("chrome", base / "SpiderManager" / "NativeMessaging" / f"{HOST_NAME}.chrome.json"),
                (
                    "firefox",
                    base / "SpiderManager" / "NativeMessaging" / f"{HOST_NAME}.firefox.json",
                ),
            ]
        if self.platform_name == "darwin":
            support = self.home_dir / "Library" / "Application Support"
            return [
                (
                    "chrome",
                    support / "Google" / "Chrome" / "NativeMessagingHosts" / f"{HOST_NAME}.json",
                ),
                ("chromium", support / "Chromium" / "NativeMessagingHosts" / f"{HOST_NAME}.json"),
                ("edge", support / "Microsoft Edge" / "NativeMessagingHosts" / f"{HOST_NAME}.json"),
                ("firefox", support / "Mozilla" / "NativeMessagingHosts" / f"{HOST_NAME}.json"),
            ]
        return [
            (
                "chrome",
                self.home_dir
                / ".config"
                / "google-chrome"
                / "NativeMessagingHosts"
                / f"{HOST_NAME}.json",
            ),
            (
                "chromium",
                self.home_dir
                / ".config"
                / "chromium"
                / "NativeMessagingHosts"
                / f"{HOST_NAME}.json",
            ),
            (
                "brave",
                self.home_dir
                / ".config"
                / "BraveSoftware"
                / "Brave-Browser"
                / "NativeMessagingHosts"
                / f"{HOST_NAME}.json",
            ),
            (
                "edge",
                self.home_dir
                / ".config"
                / "microsoft-edge"
                / "NativeMessagingHosts"
                / f"{HOST_NAME}.json",
            ),
            (
                "firefox",
                self.home_dir / ".mozilla" / "native-messaging-hosts" / f"{HOST_NAME}.json",
            ),
        ]

    def _windows_start_menu_dir(self) -> Path:
        app_data = os.environ.get("APPDATA")
        base = (
            Path(app_data)
            if app_data and self.home_dir == Path.home()
            else (self.home_dir / "AppData" / "Roaming")
        )
        return base / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Spider Manager"

    def _mac_launch_agent_path(self) -> Path:
        return self.home_dir / "Library" / "LaunchAgents" / f"{APP_IDENTIFIER}.plist"

    # ------------------------------------------------------------------ #
    # Status detection
    # ------------------------------------------------------------------ #

    def detect_status(self) -> InstallStatus:
        manifest = self._read_manifest()
        install_dir_str = manifest.get("install_dir", "")
        default_dir = self.default_install_dir()
        if not install_dir_str and default_dir.exists():
            install_dir_str = str(default_dir)

        start_minimized_flag = bool(manifest.get("start_minimized"))
        if self.platform_name == "linux":
            menu_exists = self._linux_desktop_path().is_file()
            desktop_exists = self._desktop_shortcut_path().is_file()
            path_exists = (self._posix_bin_dir() / "spider-manager").exists()
            auto_path = self._linux_autostart_path()
            autostart_exists = auto_path.is_file()
            if autostart_exists and not start_minimized_flag:
                try:
                    start_minimized_flag = "--minimized" in auto_path.read_text(encoding="utf-8")
                except OSError:
                    pass
        elif self.platform_name == "darwin":
            app_dir = Path(install_dir_str) if install_dir_str else default_dir
            menu_exists = (app_dir / "Contents" / "Info.plist").is_file()
            desktop_exists = self._desktop_shortcut_path().exists()
            path_exists = (self._posix_bin_dir() / "spider-manager").exists()
            auto_plist = self._mac_launch_agent_path()
            autostart_exists = auto_plist.is_file()
            if autostart_exists and not start_minimized_flag:
                try:
                    start_minimized_flag = "--minimized" in auto_plist.read_text(encoding="utf-8")
                except OSError:
                    pass
        else:
            sm_dir = self._windows_start_menu_dir()
            menu_exists = (sm_dir / "Spider Manager.lnk").is_file()
            desktop_exists = self._desktop_shortcut_path().is_file()
            path_exists = bool(manifest.get("add_to_path"))
            autostart_exists = bool(manifest.get("autostart")) or self._win_has_autostart()

        browser_host = any(p.is_file() for _, p in self._browser_manifest_paths())
        protocols = bool(manifest.get("register_protocols", menu_exists))
        installed = (
            bool(manifest)
            or menu_exists
            or (bool(install_dir_str) and Path(install_dir_str).exists())
        )

        return InstallStatus(
            installed=installed,
            version=str(manifest.get("version") or APP_VERSION),
            install_dir=install_dir_str,
            install_mode=str(
                manifest.get("runtime_mode")
                or ("not_installed" if not installed else self._detect_runtime_mode())
            ),
            menu_entry=menu_exists,
            desktop_shortcut=desktop_exists,
            protocol_handlers=protocols,
            browser_host=browser_host,
            path_launcher=path_exists,
            autostart=autostart_exists,
            start_minimized=start_minimized_flag,
            manifest_path=str(self._manifest_path) if self._manifest_path.is_file() else "",
        )

    # ------------------------------------------------------------------ #
    # Installation
    # ------------------------------------------------------------------ #

    def install(
        self,
        options: InstallOptions,
        progress_cb: ProgressCallback | None = None,
    ) -> InstallResult:
        actions: list[str] = []
        errors: list[str] = []
        created_files: list[str] = []
        created_dirs: list[str] = []

        install_dir = Path(options.install_dir).expanduser().resolve()
        runtime_mode = self._detect_runtime_mode()

        self._emit(progress_cb, 5, "Preparing installation", f"Target directory: {install_dir}")
        install_dir.mkdir(parents=True, exist_ok=True)
        created_dirs.append(str(install_dir))

        # Step 1: Copy / generate runtime launcher & icon assets
        self._emit(
            progress_cb, 20, "Installing application runtime", "Setting up executable and icons..."
        )
        try:
            exec_cmd, host_cmd, uninstall_cmd, runtime_artifacts = (
                self._install_runtime_and_launchers(
                    install_dir, copy_runtime=options.copy_runtime_files
                )
            )
            created_files.extend(runtime_artifacts)
            actions.append(f"Installed launcher & assets to {install_dir}")
        except Exception as exc:
            errors.append(f"Runtime installation failed: {exc}")
            return InstallResult(
                success=False,
                action="install",
                message=str(exc),
                install_dir=str(install_dir),
                actions_taken=actions,
                errors=errors,
            )

        # Step 2: Desktop & Menu shortcuts
        self._emit(
            progress_cb,
            40,
            "Configuring desktop & menu shortcuts",
            "Writing application entries...",
        )
        try:
            shortcut_files = self._install_shortcuts(
                install_dir=install_dir,
                exec_cmd=exec_cmd,
                uninstall_cmd=uninstall_cmd,
                create_menu=options.create_menu_entry,
                create_desktop=options.create_desktop_shortcut,
            )
            created_files.extend(shortcut_files)
            if shortcut_files:
                actions.append(f"Created {len(shortcut_files)} shortcut/menu entry(s)")
        except Exception as exc:
            errors.append(f"Shortcut setup warning: {exc}")

        # Step 3: URL Protocol & file associations
        self._emit(
            progress_cb,
            60,
            "Registering magnet: & .torrent handlers",
            "Configuring MIME & protocol associations...",
        )
        if options.register_protocols:
            try:
                proto_actions = self._register_protocols(install_dir, exec_cmd)
                actions.extend(proto_actions)
            except Exception as exc:
                errors.append(f"Protocol registration warning: {exc}")

        # Step 4: Browser Extension Native Messaging Host
        self._emit(
            progress_cb,
            75,
            "Installing browser integration bridge",
            "Writing NativeMessagingHosts manifests...",
        )
        if options.install_browser_host:
            try:
                host_files = self._install_browser_host(host_cmd)
                created_files.extend(host_files)
                actions.append(
                    f"Installed browser native messaging host ({len(host_files)} targets)"
                )
            except Exception as exc:
                errors.append(f"Browser host setup warning: {exc}")

        # Step 5: PATH launcher & Autostart
        self._emit(
            progress_cb,
            90,
            "Finalizing PATH & startup integration",
            "Applying environment settings...",
        )
        if options.add_to_path:
            try:
                path_files = self._install_path_launcher(install_dir, exec_cmd)
                created_files.extend(path_files)
                actions.append("Added spider-manager CLI command to PATH")
            except Exception as exc:
                errors.append(f"PATH integration warning: {exc}")

        if options.autostart:
            try:
                auto_files = self._install_autostart(
                    install_dir, exec_cmd, start_minimized=options.start_minimized
                )
                created_files.extend(auto_files)
                actions.append("Enabled automatic launch on system startup")
            except Exception as exc:
                errors.append(f"Autostart setup warning: {exc}")
        else:
            self._remove_autostart()

        # Persist manifest for deterministic clean uninstall
        manifest = {
            "app_name": APP_NAME,
            "version": APP_VERSION,
            "installed_at": time.time(),
            "platform": self.platform_name,
            "runtime_mode": runtime_mode,
            "install_dir": str(install_dir),
            "exec_cmd": exec_cmd,
            "host_cmd": host_cmd,
            "uninstall_cmd": uninstall_cmd,
            "create_desktop_shortcut": options.create_desktop_shortcut,
            "create_menu_entry": options.create_menu_entry,
            "register_protocols": options.register_protocols,
            "install_browser_host": options.install_browser_host,
            "add_to_path": options.add_to_path,
            "autostart": options.autostart,
            "start_minimized": options.start_minimized,
            "created_files": sorted(set(created_files)),
            "created_dirs": sorted(set(created_dirs)),
        }
        self._write_manifest(manifest)
        actions.append(f"Saved installation manifest: {self._manifest_path}")

        self._emit(
            progress_cb, 100, "Installation complete", f"{APP_NAME} v{APP_VERSION} is ready."
        )
        return InstallResult(
            success=True,
            action="install",
            message=f"{APP_NAME} v{APP_VERSION} installed to {install_dir}",
            install_dir=str(install_dir),
            actions_taken=actions,
            errors=errors,
        )

    def _copy_icon_assets(self, install_dir: Path) -> tuple[Path | None, Path | None]:
        res_dst = install_dir / "resources" / "icons" / "brand"
        res_dst.mkdir(parents=True, exist_ok=True)
        svg_src = self.source_root / "resources" / "icons" / "brand" / "spider_logo.svg"
        ico_src = self.source_root / "resources" / "icons" / "brand" / "spider_logo.ico"
        svg_out: Path | None = None
        ico_out: Path | None = None
        if svg_src.is_file():
            svg_out = res_dst / "spider_logo.svg"
            shutil.copy2(svg_src, svg_out)
        if ico_src.is_file():
            ico_out = res_dst / "spider_logo.ico"
            shutil.copy2(ico_src, ico_out)

        if self.platform_name == "linux" and svg_out and svg_out.is_file():
            svg_icon, _png_icon = self._linux_icon_paths()
            svg_icon.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(svg_out, svg_icon)
        return svg_out, ico_out

    def _install_runtime_and_launchers(
        self, install_dir: Path, *, copy_runtime: bool
    ) -> tuple[str, str, str, list[str]]:
        created: list[str] = []
        svg_out, ico_out = self._copy_icon_assets(install_dir)
        if svg_out:
            created.append(str(svg_out))
            if self.platform_name == "linux":
                created.append(str(self._linux_icon_paths()[0]))
        if ico_out:
            created.append(str(ico_out))

        appimage_path = os.environ.get("APPIMAGE", "")

        if self.platform_name == "windows":
            launcher_bat = install_dir / "SpiderManager.cmd"
            host_bat = install_dir / "host_wrapper.bat"
            uninstall_bat = install_dir / "Uninstall.cmd"

            if self.is_frozen_binary() and self.executable_path.is_file():
                target_exe = install_dir / self.executable_path.name
                if copy_runtime and self.executable_path.parent.resolve() != install_dir:
                    shutil.copy2(self.executable_path, target_exe)
                    created.append(str(target_exe))
                exec_cmd = f'"{target_exe}"'
                uninstall_cmd = f'"{target_exe}" --uninstall'
                host_script = f'@echo off\r\n"{target_exe}" --native-host %*\r\n'
            else:
                main_py = self.source_root / "main.py"
                py_exe = str(self.executable_path)
                launcher_bat.write_text(
                    f'@echo off\r\ncd /d "{self.source_root}"\r\n"{py_exe}" "{main_py}" %*\r\n',
                    encoding="utf-8",
                )
                uninstall_bat.write_text(
                    f'@echo off\r\ncd /d "{self.source_root}"\r\n"{py_exe}" "{main_py}" --uninstall %*\r\n',
                    encoding="utf-8",
                )
                created.extend([str(launcher_bat), str(uninstall_bat)])
                exec_cmd = f'"{launcher_bat}"'
                uninstall_cmd = f'"{uninstall_bat}"'
                host_script = (
                    f'@echo off\r\ncd /d "{self.source_root}"\r\n'
                    f'"{py_exe}" -m plugins.browser_extension %*\r\n'
                )

            host_bat.write_text(host_script, encoding="utf-8")
            created.append(str(host_bat))
            return exec_cmd, str(host_bat), uninstall_cmd, created

        # POSIX (Linux / macOS)
        if self.platform_name == "darwin":
            mac_dir = install_dir / "Contents" / "MacOS"
            res_dir = install_dir / "Contents" / "Resources"
            mac_dir.mkdir(parents=True, exist_ok=True)
            res_dir.mkdir(parents=True, exist_ok=True)
            bin_path = mac_dir / "SpiderManager"
            host_path = mac_dir / "spider-manager-host"
            uninstall_path = mac_dir / "SpiderManagerUninstall"
            plist_path = install_dir / "Contents" / "Info.plist"
            plist_path.write_text(self._render_macos_info_plist(), encoding="utf-8")
            created.append(str(plist_path))
        else:
            bin_path = install_dir / "spider-manager"
            host_path = install_dir / "spider-manager-host"
            uninstall_path = install_dir / "spider-manager-uninstall"

        if appimage_path and Path(appimage_path).is_file():
            dst_appimage = install_dir / "SpiderManager.AppImage"
            if copy_runtime and Path(appimage_path).resolve() != dst_appimage.resolve():
                shutil.copy2(appimage_path, dst_appimage)
                dst_appimage.chmod(
                    dst_appimage.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
                )
                created.append(str(dst_appimage))
            launch_target = str(dst_appimage) if dst_appimage.exists() else appimage_path
            bin_path.write_text(
                f'#!/usr/bin/env sh\nexec "{launch_target}" "$@"\n', encoding="utf-8"
            )
            host_path.write_text(
                f'#!/usr/bin/env sh\nexec "{launch_target}" --native-host "$@"\n', encoding="utf-8"
            )
            uninstall_path.write_text(
                f'#!/usr/bin/env sh\nexec "{launch_target}" --uninstall "$@"\n', encoding="utf-8"
            )
        elif self.is_frozen_binary() and self.executable_path.is_file():
            dst_bin = install_dir / self.executable_path.name
            if copy_runtime and self.executable_path.resolve() != dst_bin.resolve():
                shutil.copy2(self.executable_path, dst_bin)
                dst_bin.chmod(dst_bin.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
                created.append(str(dst_bin))
            target_exec = str(dst_bin if dst_bin.exists() else self.executable_path)
            bin_path.write_text(f'#!/usr/bin/env sh\nexec "{target_exec}" "$@"\n', encoding="utf-8")
            host_path.write_text(
                f'#!/usr/bin/env sh\nexec "{target_exec}" --native-host "$@"\n', encoding="utf-8"
            )
            uninstall_path.write_text(
                f'#!/usr/bin/env sh\nexec "{target_exec}" --uninstall "$@"\n', encoding="utf-8"
            )
        else:
            main_py = self.source_root / "main.py"
            py_exe = str(self.executable_path)
            bin_path.write_text(
                f'#!/usr/bin/env sh\ncd "{self.source_root}"\nexec "{py_exe}" "{main_py}" "$@"\n',
                encoding="utf-8",
            )
            host_path.write_text(
                f'#!/usr/bin/env sh\ncd "{self.source_root}"\nPYTHONPATH="{self.source_root}" exec "{py_exe}" -m plugins.browser_extension "$@"\n',
                encoding="utf-8",
            )
            uninstall_path.write_text(
                f'#!/usr/bin/env sh\ncd "{self.source_root}"\nexec "{py_exe}" "{main_py}" --uninstall "$@"\n',
                encoding="utf-8",
            )

        for p in (bin_path, host_path, uninstall_path):
            p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            created.append(str(p))

        return str(bin_path), str(host_path), str(uninstall_path), created

    def _render_linux_desktop(
        self,
        *,
        name: str,
        exec_line: str,
        icon_name: str,
        comment: str,
        mime_types: str = "",
        no_display: bool = False,
    ) -> str:
        lines = [
            "[Desktop Entry]",
            "Type=Application",
            f"Name={name}",
            f"Comment={comment}",
            f"Exec={exec_line}",
            f"Icon={icon_name}",
            "Terminal=false",
            "Categories=Network;FileTransfer;Qt;",
            "StartupWMClass=SpiderManager",
            "StartupNotify=true",
        ]
        if mime_types:
            lines.append(f"MimeType={mime_types}")
        if no_display:
            lines.append("NoDisplay=true")
        return "\n".join(lines) + "\n"

    def _render_macos_info_plist(self) -> str:
        return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleName</key>
    <string>{APP_NAME}</string>
    <key>CFBundleDisplayName</key>
    <string>{APP_NAME}</string>
    <key>CFBundleIdentifier</key>
    <string>{APP_IDENTIFIER}</string>
    <key>CFBundleVersion</key>
    <string>{APP_VERSION}</string>
    <key>CFBundleShortVersionString</key>
    <string>{APP_VERSION}</string>
    <key>CFBundleExecutable</key>
    <string>SpiderManager</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>NSHighResolutionCapable</key>
    <true/>
    <key>CFBundleURLTypes</key>
    <array>
        <dict>
            <key>CFBundleURLName</key>
            <string>Magnet URI</string>
            <key>CFBundleURLSchemes</key>
            <array>
                <string>magnet</string>
            </array>
        </dict>
    </array>
</dict>
</plist>
"""

    def _install_shortcuts(
        self,
        *,
        install_dir: Path,
        exec_cmd: str,
        uninstall_cmd: str,
        create_menu: bool,
        create_desktop: bool,
    ) -> list[str]:
        created: list[str] = []
        if self.platform_name == "linux":
            svg_icon, _ = self._linux_icon_paths()
            icon_val = str(svg_icon) if svg_icon.is_file() else "spider-manager"
            mime = "x-scheme-handler/magnet;application/x-bittorrent;application/x-spider-download;"
            content = self._render_linux_desktop(
                name=APP_NAME,
                exec_line=f'"{exec_cmd}" %u',
                icon_name=icon_val,
                comment=APP_DESCRIPTION,
                mime_types=mime,
            )
            if create_menu:
                app_desktop = self._linux_desktop_path()
                app_desktop.parent.mkdir(parents=True, exist_ok=True)
                app_desktop.write_text(content, encoding="utf-8")
                app_desktop.chmod(0o755)
                created.append(str(app_desktop))

                uninst_desktop = self._linux_uninstall_desktop_path()
                uninst_desktop.write_text(
                    self._render_linux_desktop(
                        name=f"Uninstall {APP_NAME}",
                        exec_line=f'"{uninstall_cmd}"',
                        icon_name=icon_val,
                        comment=f"Uninstall {APP_NAME} and remove desktop integrations",
                    ),
                    encoding="utf-8",
                )
                uninst_desktop.chmod(0o755)
                created.append(str(uninst_desktop))

            if create_desktop:
                desk_file = self._desktop_shortcut_path()
                desk_file.parent.mkdir(parents=True, exist_ok=True)
                desk_file.write_text(content, encoding="utf-8")
                desk_file.chmod(0o755)
                created.append(str(desk_file))

            if not self.dry_run and shutil.which("update-desktop-database"):
                subprocess.run(
                    ["update-desktop-database", str(self._linux_desktop_path().parent)],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            return created

        if self.platform_name == "darwin":
            if create_desktop:
                desk = self._desktop_shortcut_path()
                desk.parent.mkdir(parents=True, exist_ok=True)
                if desk.is_symlink() or desk.exists():
                    if desk.is_symlink():
                        desk.unlink()
                if not desk.exists():
                    try:
                        desk.symlink_to(install_dir)
                    except OSError:
                        desk.mkdir(parents=True, exist_ok=True)
                created.append(str(desk))
            return created

        # Windows shortcuts (.lnk) via PowerShell WScript.Shell
        ico_path = install_dir / "resources" / "icons" / "brand" / "spider_logo.ico"
        targets: list[tuple[Path, str, str]] = []
        if create_menu:
            sm_dir = self._windows_start_menu_dir()
            sm_dir.mkdir(parents=True, exist_ok=True)
            targets.append((sm_dir / "Spider Manager.lnk", exec_cmd, ""))
            targets.append((sm_dir / "Uninstall Spider Manager.lnk", uninstall_cmd, ""))
        if create_desktop:
            targets.append((self._desktop_shortcut_path(), exec_cmd, ""))

        for lnk_path, target, args in targets:
            created.append(str(lnk_path))
            if not self.dry_run:
                self._win_create_shortcut(
                    lnk_path, target.strip('"'), args, str(install_dir), str(ico_path)
                )
        return created

    def _win_create_shortcut(
        self, lnk_path: Path, target_path: str, arguments: str, working_dir: str, icon_path: str
    ) -> None:
        ps = (
            "$s=(New-Object -COM WScript.Shell).CreateShortcut('{lnk}');"
            "$s.TargetPath='{tgt}';"
            "$s.Arguments='{args}';"
            "$s.WorkingDirectory='{wd}';"
            "$s.IconLocation='{ico}';"
            "$s.Save()"
        ).format(
            lnk=str(lnk_path).replace("'", "''"),
            tgt=target_path.replace("'", "''"),
            args=arguments.replace("'", "''"),
            wd=working_dir.replace("'", "''"),
            ico=icon_path.replace("'", "''"),
        )
        subprocess.run(["powershell", "-NoProfile", "-Command", ps], check=False)

    def _register_protocols(self, install_dir: Path, exec_cmd: str) -> list[str]:
        actions: list[str] = []
        if self.platform_name == "linux":
            if not self.dry_run and shutil.which("xdg-mime"):
                for mime in ("x-scheme-handler/magnet", "application/x-bittorrent"):
                    subprocess.run(
                        ["xdg-mime", "default", DESKTOP_ID, mime],
                        check=False,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
            actions.append("Registered magnet: and .torrent MIME handlers via xdg-mime")
            return actions

        if self.platform_name == "windows" and not self.dry_run:
            try:
                import winreg  # type: ignore[import-not-found]

                with winreg.CreateKey(  # type: ignore[attr-defined]
                    winreg.HKEY_CURRENT_USER,  # type: ignore[attr-defined]
                    r"Software\SpiderManager",
                ) as k:
                    winreg.SetValueEx(  # type: ignore[attr-defined]
                        k, "InstallLocation", 0, winreg.REG_SZ, str(install_dir)  # type: ignore[attr-defined]
                    )
                    winreg.SetValueEx(  # type: ignore[attr-defined]
                        k, "DisplayVersion", 0, winreg.REG_SZ, APP_VERSION  # type: ignore[attr-defined]
                    )

                uninst_key = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\SpiderManager"
                with winreg.CreateKey(  # type: ignore[attr-defined]
                    winreg.HKEY_CURRENT_USER, uninst_key  # type: ignore[attr-defined]
                ) as k:
                    reg_sz = winreg.REG_SZ  # type: ignore[attr-defined]
                    winreg.SetValueEx(k, "DisplayName", 0, reg_sz, APP_NAME)  # type: ignore[attr-defined]
                    winreg.SetValueEx(k, "DisplayVersion", 0, reg_sz, APP_VERSION)  # type: ignore[attr-defined]
                    winreg.SetValueEx(k, "Publisher", 0, reg_sz, "Spider Manager Team")  # type: ignore[attr-defined]
                    winreg.SetValueEx(k, "InstallLocation", 0, reg_sz, str(install_dir))  # type: ignore[attr-defined]
                    winreg.SetValueEx(  # type: ignore[attr-defined]
                        k,
                        "DisplayIcon",
                        0,
                        reg_sz,
                        str(install_dir / "resources" / "icons" / "brand" / "spider_logo.ico"),
                    )
                    winreg.SetValueEx(  # type: ignore[attr-defined]
                        k, "UninstallString", 0, reg_sz, f"{exec_cmd} --uninstall"
                    )
                    winreg.SetValueEx(  # type: ignore[attr-defined]
                        k, "ModifyPath", 0, reg_sz, f"{exec_cmd} --install"
                    )

                for subkey, desc in (
                    (r"Software\Classes\magnet", "URL:Magnet Protocol"),
                    (r"Software\Classes\.torrent", ""),
                    (r"Software\Classes\.spider", ""),
                    (r"Software\Classes\SpiderManager.Assoc", "Spider Manager Download"),
                ):
                    with winreg.CreateKey(  # type: ignore[attr-defined]
                        winreg.HKEY_CURRENT_USER, subkey  # type: ignore[attr-defined]
                    ) as k:
                        if subkey.endswith(("magnet", "Assoc")):
                            winreg.SetValueEx(k, "", 0, reg_sz, desc)  # type: ignore[attr-defined]
                            if subkey.endswith("magnet"):
                                winreg.SetValueEx(  # type: ignore[attr-defined]
                                    k, "URL Protocol", 0, reg_sz, ""
                                )
                        else:
                            winreg.SetValueEx(  # type: ignore[attr-defined]
                                k, "", 0, reg_sz, "SpiderManager.Assoc"
                            )
                for cmd_key in (
                    r"Software\Classes\magnet\shell\open\command",
                    r"Software\Classes\SpiderManager.Assoc\shell\open\command",
                ):
                    with winreg.CreateKey(  # type: ignore[attr-defined]
                        winreg.HKEY_CURRENT_USER, cmd_key  # type: ignore[attr-defined]
                    ) as k:
                        winreg.SetValueEx(k, "", 0, reg_sz, f'{exec_cmd} "%1"')  # type: ignore[attr-defined]
            except Exception as exc:
                raise RuntimeError(f"Windows registry error: {exc}") from exc
            actions.append(
                "Registered HKCU Uninstall entry, magnet: protocol, and .torrent/.spider associations"
            )
            return actions

        actions.append("Configured protocol handler metadata")
        return actions

    def _install_browser_host(self, host_cmd: str) -> list[str]:
        created: list[str] = []
        chrome_origins = _default_chrome_origins()
        repo_manifest = self.source_root / f"{HOST_NAME}.json"
        if repo_manifest.is_file():
            try:
                loaded = json.loads(repo_manifest.read_text(encoding="utf-8"))
                if isinstance(loaded.get("allowed_origins"), list) and loaded["allowed_origins"]:
                    chrome_origins = loaded["allowed_origins"]
            except Exception:
                pass

        for browser_name, manifest_path in self._browser_manifest_paths():
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            payload: dict = {
                "name": HOST_NAME,
                "description": "Spider Manager Native Messaging Host",
                "path": host_cmd,
                "type": "stdio",
            }
            if browser_name == "firefox":
                payload["allowed_extensions"] = _default_firefox_extensions()
            else:
                payload["allowed_origins"] = chrome_origins
            manifest_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            created.append(str(manifest_path))

            if self.platform_name == "windows" and not self.dry_run:
                try:
                    import winreg  # type: ignore

                    reg_paths = (
                        [rf"Software\Mozilla\NativeMessagingHosts\{HOST_NAME}"]
                        if browser_name == "firefox"
                        else [
                            rf"Software\Google\Chrome\NativeMessagingHosts\{HOST_NAME}",
                            rf"Software\Microsoft\Edge\NativeMessagingHosts\{HOST_NAME}",
                            rf"Software\Chromium\NativeMessagingHosts\{HOST_NAME}",
                        ]
                    )
                    for rp in reg_paths:
                        with winreg.CreateKey(  # type: ignore[attr-defined]
                            winreg.HKEY_CURRENT_USER, rp  # type: ignore[attr-defined]
                        ) as k:
                            winreg.SetValueEx(  # type: ignore[attr-defined]
                                k,
                                "",
                                0,
                                winreg.REG_SZ,  # type: ignore[attr-defined]
                                str(manifest_path),
                            )
                except Exception as exc:
                    log.debug("Windows native messaging registry write failed: %s", exc)
        return created

    def _install_path_launcher(self, install_dir: Path, exec_cmd: str) -> list[str]:
        created: list[str] = []
        if self.platform_name in ("linux", "darwin"):
            bin_dir = self._posix_bin_dir()
            bin_dir.mkdir(parents=True, exist_ok=True)
            link_path = bin_dir / "spider-manager"
            if link_path.is_symlink() or link_path.exists():
                link_path.unlink()
            try:
                link_path.symlink_to(exec_cmd)
            except OSError:
                link_path.write_text(
                    f'#!/usr/bin/env sh\nexec "{exec_cmd}" "$@"\n',
                    encoding="utf-8",
                )
                link_path.chmod(
                    link_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
                )
            created.append(str(link_path))
        elif self.platform_name == "windows" and not self.dry_run:
            try:
                import winreg  # type: ignore[import-not-found]

                with winreg.OpenKey(  # type: ignore[attr-defined]
                    winreg.HKEY_CURRENT_USER,  # type: ignore[attr-defined]
                    "Environment",
                    0,
                    winreg.KEY_ALL_ACCESS,  # type: ignore[attr-defined]
                ) as k:
                    try:
                        cur, _ = winreg.QueryValueEx(k, "Path")  # type: ignore[attr-defined]
                    except FileNotFoundError:
                        cur = ""
                    parts = [p for p in cur.split(";") if p]
                    target = str(install_dir)
                    if target.lower() not in [p.lower() for p in parts]:
                        parts.append(target)
                        winreg.SetValueEx(  # type: ignore[attr-defined]
                            k,
                            "Path",
                            0,
                            winreg.REG_EXPAND_SZ,  # type: ignore[attr-defined]
                            ";".join(parts),
                        )
            except Exception as exc:
                log.debug("Windows PATH update failed: %s", exc)
        return created

    def _win_has_autostart(self) -> bool:
        if self.platform_name != "windows" or self.dry_run:
            return False
        try:
            import winreg  # type: ignore[import-not-found]

            with winreg.OpenKey(  # type: ignore[attr-defined]
                winreg.HKEY_CURRENT_USER,  # type: ignore[attr-defined]
                r"Software\Microsoft\Windows\CurrentVersion\Run",
                0,
                winreg.KEY_READ,  # type: ignore[attr-defined]
            ) as k:
                winreg.QueryValueEx(k, "SpiderManager")  # type: ignore[attr-defined]
                return True
        except Exception:
            return False

    def _resolve_startup_launch_command(self) -> tuple[Path, str, list[str]]:
        """Resolve executable/command and optional extra args for OS login startup."""
        manifest = self._read_manifest()
        install_dir_str = str(manifest.get("install_dir") or "")
        exec_cmd = str(manifest.get("exec_cmd") or "")
        if exec_cmd and Path(exec_cmd).exists():
            return Path(install_dir_str or Path(exec_cmd).parent), exec_cmd, []

        if getattr(sys, "frozen", False):
            exe = str(self.executable_path)
            return self.executable_path.parent, exe, []

        if self.platform_name == "windows":
            pythonw = self.executable_path.with_name("pythonw.exe")
            py_exe = str(pythonw if pythonw.is_file() else self.executable_path)
        else:
            py_exe = str(self.executable_path)
        main_script = str((self.source_root / "main.py").resolve())
        return self.source_root, py_exe, [main_script]

    def sync_startup_entry(self, enabled: bool, *, start_minimized: bool = False) -> bool:
        """Register or remove OS-level login autostart (used by Preferences)."""
        manifest = self._read_manifest()
        if enabled:
            install_dir, exec_cmd, extra_args = self._resolve_startup_launch_command()
            self._install_autostart(
                install_dir,
                exec_cmd,
                extra_args=extra_args,
                start_minimized=start_minimized,
            )
            if manifest:
                manifest["autostart"] = True
                manifest["start_minimized"] = bool(start_minimized)
                try:
                    self._write_manifest(manifest)
                except OSError:
                    pass
            return True

        self._remove_autostart()
        if manifest:
            manifest["autostart"] = False
            manifest["start_minimized"] = bool(start_minimized)
            try:
                self._write_manifest(manifest)
            except OSError:
                pass
        return True

    def _install_autostart(
        self,
        install_dir: Path,
        exec_cmd: str,
        *,
        extra_args: list[str] | None = None,
        start_minimized: bool = False,
    ) -> list[str]:
        created: list[str] = []
        args = [str(a) for a in (extra_args or []) if a]
        if start_minimized:
            args.append("--minimized")

        if self.platform_name == "linux":
            auto_file = self._linux_autostart_path()
            auto_file.parent.mkdir(parents=True, exist_ok=True)
            svg_icon, _ = self._linux_icon_paths()
            quoted_args = " ".join(f'"{a}"' if " " in a else a for a in args)
            exec_line = f'"{exec_cmd}" {quoted_args}'.strip()
            auto_file.write_text(
                self._render_linux_desktop(
                    name=APP_NAME,
                    exec_line=exec_line,
                    icon_name=str(svg_icon) if svg_icon.is_file() else "spider-manager",
                    comment=APP_DESCRIPTION,
                ),
                encoding="utf-8",
            )
            created.append(str(auto_file))
        elif self.platform_name == "darwin":
            plist = self._mac_launch_agent_path()
            plist.parent.mkdir(parents=True, exist_ok=True)
            prog_items = "\n".join(f"        <string>{item}</string>" for item in [exec_cmd, *args])
            plist.write_text(
                f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{APP_IDENTIFIER}</string>
    <key>ProgramArguments</key>
    <array>
{prog_items}
    </array>
    <key>RunAtLoad</key>
    <true/>
</dict>
</plist>
""",
                encoding="utf-8",
            )
            created.append(str(plist))
        elif self.platform_name == "windows" and not self.dry_run:
            import winreg  # type: ignore[import-not-found]

            quoted_parts = [f'"{exec_cmd}"'] + [f'"{a}"' if " " in a else a for a in args]
            win_cmd = " ".join(quoted_parts)
            with winreg.CreateKey(  # type: ignore[attr-defined]
                winreg.HKEY_CURRENT_USER,  # type: ignore[attr-defined]
                r"Software\Microsoft\Windows\CurrentVersion\Run",
            ) as k:
                winreg.SetValueEx(  # type: ignore[attr-defined]
                    k, "SpiderManager", 0, winreg.REG_SZ, win_cmd  # type: ignore[attr-defined]
                )
        return created

    def _remove_autostart(self) -> list[str]:
        removed: list[str] = []
        if self.platform_name == "linux":
            p = self._linux_autostart_path()
            if p.exists():
                p.unlink()
                removed.append(str(p))
        elif self.platform_name == "darwin":
            p = self._mac_launch_agent_path()
            if p.exists():
                p.unlink()
                removed.append(str(p))
        elif self.platform_name == "windows" and not self.dry_run:
            try:
                import winreg  # type: ignore[import-not-found]

                with winreg.OpenKey(  # type: ignore[attr-defined]
                    winreg.HKEY_CURRENT_USER,  # type: ignore[attr-defined]
                    r"Software\Microsoft\Windows\CurrentVersion\Run",
                    0,
                    winreg.KEY_ALL_ACCESS,  # type: ignore[attr-defined]
                ) as k:
                    winreg.DeleteValue(k, "SpiderManager")  # type: ignore[attr-defined]
                    removed.append("HKCU\\...\\Run\\SpiderManager")
            except Exception:
                pass
        return removed

    # ------------------------------------------------------------------ #
    # Uninstallation
    # ------------------------------------------------------------------ #

    def uninstall(
        self,
        *,
        keep_user_data: bool = True,
        progress_cb: ProgressCallback | None = None,
    ) -> InstallResult:
        actions: list[str] = []
        errors: list[str] = []
        manifest = self._read_manifest()
        install_dir_str = manifest.get("install_dir") or str(self.default_install_dir())
        install_dir = Path(install_dir_str)

        self._emit(
            progress_cb,
            15,
            "Removing shortcuts and desktop entries",
            "Cleaning menus and desktop...",
        )
        candidates = [
            self._linux_desktop_path(),
            self._linux_uninstall_desktop_path(),
            self._desktop_shortcut_path(),
            self._linux_autostart_path(),
            self._mac_launch_agent_path(),
            self._posix_bin_dir() / "spider-manager",
            self._linux_icon_paths()[0],
            self._linux_icon_paths()[1],
        ]
        for _, mpath in self._browser_manifest_paths():
            candidates.append(mpath)
        for fstr in manifest.get("created_files", []):
            candidates.append(Path(fstr))

        seen: set[str] = set()
        for p in candidates:
            s = str(p)
            if s in seen:
                continue
            seen.add(s)
            try:
                if p.is_symlink() or p.is_file():
                    p.unlink()
                    actions.append(f"Removed {p}")
            except Exception as exc:
                errors.append(f"Could not remove {p}: {exc}")

        if self.platform_name == "windows":
            sm_dir = self._windows_start_menu_dir()
            if sm_dir.exists():
                shutil.rmtree(sm_dir, ignore_errors=True)
                actions.append(f"Removed Start Menu folder {sm_dir}")
            self._remove_autostart()
            if not self.dry_run:
                self._win_cleanup_registry(install_dir)
                actions.append("Cleaned Windows registry keys and protocol handlers")

        self._emit(
            progress_cb,
            55,
            "Cleaning protocol & browser registrations",
            "Updating desktop database...",
        )
        if (
            self.platform_name == "linux"
            and not self.dry_run
            and shutil.which("update-desktop-database")
        ):
            subprocess.run(
                ["update-desktop-database", str(self._linux_desktop_path().parent)],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

        self._emit(progress_cb, 75, "Removing application installation directory", str(install_dir))
        try:
            if install_dir.exists() and install_dir != self.source_root.resolve():
                shutil.rmtree(install_dir, ignore_errors=True)
                actions.append(f"Removed install directory {install_dir}")
        except Exception as exc:
            errors.append(f"Could not remove {install_dir}: {exc}")

        self._emit(progress_cb, 90, "Cleaning installation metadata", "Finalizing uninstall...")
        if self._manifest_path.is_file():
            self._manifest_path.unlink()
            actions.append("Removed installation manifest")

        if not keep_user_data:
            for user_dir in (
                self._state_dir,
                self.home_dir / ".config" / "SpiderManager",
            ):
                if user_dir.exists():
                    shutil.rmtree(user_dir, ignore_errors=True)
                    actions.append(f"Removed user configuration directory {user_dir}")
        else:
            actions.append("Preserved user preferences, history, and downloads")

        self._emit(progress_cb, 100, "Uninstall complete", f"{APP_NAME} has been uninstalled.")
        return InstallResult(
            success=len(errors) == 0,
            action="uninstall",
            message=f"{APP_NAME} uninstalled"
            + (" (user settings preserved)" if keep_user_data else " completely"),
            install_dir=str(install_dir),
            actions_taken=actions,
            errors=errors,
        )

    def _win_cleanup_registry(self, install_dir: Path) -> None:
        try:
            from typing import Any
            import winreg as _winreg

            winreg: Any = _winreg

            for root_key in (
                r"Software\SpiderManager",
                r"Software\Microsoft\Windows\CurrentVersion\Uninstall\SpiderManager",
                r"Software\Classes\SpiderManager.Assoc",
                r"Software\Classes\.spider",
                rf"Software\Google\Chrome\NativeMessagingHosts\{HOST_NAME}",
                rf"Software\Microsoft\Edge\NativeMessagingHosts\{HOST_NAME}",
                rf"Software\Chromium\NativeMessagingHosts\{HOST_NAME}",
                rf"Software\Mozilla\NativeMessagingHosts\{HOST_NAME}",
            ):
                self._win_delete_tree(winreg.HKEY_CURRENT_USER, root_key)

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_ALL_ACCESS
            ) as k:
                try:
                    cur, _ = winreg.QueryValueEx(k, "Path")
                    target = str(install_dir).lower()
                    filtered = [p for p in cur.split(";") if p and p.lower() != target]
                    winreg.SetValueEx(k, "Path", 0, winreg.REG_EXPAND_SZ, ";".join(filtered))
                except FileNotFoundError:
                    pass
        except Exception as exc:
            log.debug("Registry cleanup error: %s", exc)

    @staticmethod
    def _win_delete_tree(hive, subkey: str) -> None:
        from typing import Any
        import winreg as _winreg

        winreg: Any = _winreg

        try:
            with winreg.OpenKey(hive, subkey, 0, winreg.KEY_ALL_ACCESS) as key:
                while True:
                    try:
                        child = winreg.EnumKey(key, 0)
                        SystemInstaller._win_delete_tree(hive, f"{subkey}\\{child}")
                    except OSError:
                        break
            winreg.DeleteKey(hive, subkey)
        except FileNotFoundError:
            pass


def sync_startup_registration(
    enabled: bool,
    *,
    start_minimized: bool = False,
    platform_name: str | None = None,
    home_dir: Path | None = None,
) -> bool:
    """Apply user's OS autostart and start-minimized preference immediately."""
    try:
        return SystemInstaller(platform_name=platform_name, home_dir=home_dir).sync_startup_entry(
            enabled, start_minimized=start_minimized
        )
    except Exception as exc:
        log.warning("Failed to synchronize OS startup entry: %s", exc)
        return False
