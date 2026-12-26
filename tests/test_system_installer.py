"""Tests for Ghost-Downloader-3 style Nuitka/Inno Setup packaging & GUI Installer/Uninstaller."""

from __future__ import annotations

import json
import os

from core.system_installer import InstallOptions, SystemInstaller
from scripts.deploy import ROOT_DIR, build_nuitka_command, deploy


def test_linux_install_and_uninstall_preserve_and_wipe_user_data(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    install_dir = home / ".local" / "opt" / "spider-manager"
    state_dir = home / ".spider_manager"
    state_dir.mkdir()
    (state_dir / "queue.json").write_text("[]", encoding="utf-8")

    installer = SystemInstaller(
        platform_name="linux",
        home_dir=home,
        source_root=ROOT_DIR,
        dry_run=True,
    )
    assert installer.detect_status().installed is False

    opts = InstallOptions(
        install_dir=install_dir,
        create_desktop_shortcut=True,
        create_menu_entry=True,
        register_protocols=True,
        install_browser_host=True,
        add_to_path=True,
        autostart=True,
        copy_runtime_files=True,
    )
    res = installer.install(opts)
    assert res.success is True
    assert (install_dir / "spider-manager").is_file()
    assert (install_dir / "spider-manager-host").is_file()
    assert (install_dir / "spider-manager-uninstall").is_file()
    launcher = home / ".local" / "bin" / "spider-manager"
    assert launcher.is_symlink() or (os.name == "nt" and launcher.is_file())

    desktop_entry = home / ".local" / "share" / "applications" / "spider-manager.desktop"
    uninstall_entry = (
        home / ".local" / "share" / "applications" / "spider-manager-uninstall.desktop"
    )
    desk_shortcut = home / "Desktop" / "spider-manager.desktop"
    autostart_entry = home / ".config" / "autostart" / "spider-manager.desktop"
    assert desktop_entry.is_file()
    assert uninstall_entry.is_file()
    assert desk_shortcut.is_file()
    assert autostart_entry.is_file()
    assert "x-scheme-handler/magnet" in desktop_entry.read_text(encoding="utf-8")

    chrome_host = (
        home
        / ".config"
        / "google-chrome"
        / "NativeMessagingHosts"
        / "com.spidermanager.bridge.json"
    )
    firefox_host = home / ".mozilla" / "native-messaging-hosts" / "com.spidermanager.bridge.json"
    assert chrome_host.is_file()
    assert firefox_host.is_file()
    assert json.loads(chrome_host.read_text(encoding="utf-8"))["path"] == str(
        install_dir / "spider-manager-host"
    )
    assert "allowed_extensions" in json.loads(firefox_host.read_text(encoding="utf-8"))

    status = installer.detect_status()
    assert status.installed is True
    assert status.menu_entry is True
    assert status.desktop_shortcut is True
    assert status.browser_host is True
    assert status.path_launcher is True
    assert status.autostart is True

    # Uninstall keeping user data
    ures = installer.uninstall(keep_user_data=True)
    assert ures.success is True
    assert not desktop_entry.exists()
    assert not uninstall_entry.exists()
    assert not desk_shortcut.exists()
    assert not autostart_entry.exists()
    assert not chrome_host.exists()
    assert not firefox_host.exists()
    assert not install_dir.exists()
    assert (state_dir / "queue.json").is_file()
    assert installer.detect_status().installed is False

    # Reinstall then uninstall wiping user data
    installer.install(opts)
    ures_full = installer.uninstall(keep_user_data=False)
    assert ures_full.success is True
    assert not state_dir.exists()


def test_linux_appimage_avoids_tmp_mount_in_desktop_entry(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    fake_appimage = tmp_path / "SpiderManager-x86_64.AppImage"
    fake_appimage.write_bytes(b"#!/bin/sh\necho ok\n")
    monkeypatch.setenv("APPIMAGE", str(fake_appimage))

    install_dir = home / ".local" / "opt" / "spider-manager"
    installer = SystemInstaller(
        platform_name="linux",
        home_dir=home,
        source_root=ROOT_DIR,
        dry_run=True,
    )
    res = installer.install(InstallOptions(install_dir=install_dir, copy_runtime_files=True))
    assert res.success is True
    copied = install_dir / "SpiderManager.AppImage"
    assert copied.is_file()
    launcher_txt = (install_dir / "spider-manager").read_text(encoding="utf-8")
    assert str(copied) in launcher_txt
    assert "/tmp/.mount_" not in launcher_txt


def test_windows_and_macos_layouts_and_clean_uninstall(tmp_path):
    # Windows layout
    win_home = tmp_path / "win_home"
    win_home.mkdir()
    win_inst = SystemInstaller(
        platform_name="windows",
        home_dir=win_home,
        source_root=ROOT_DIR,
        dry_run=True,
    )
    win_dir = win_home / "AppData" / "Local" / "Programs" / "Spider Manager"
    wres = win_inst.install(InstallOptions(install_dir=win_dir))
    assert wres.success is True
    assert (win_dir / "SpiderManager.cmd").is_file()
    assert (win_dir / "Uninstall.cmd").is_file()
    assert (win_dir / "host_wrapper.bat").is_file()
    assert win_inst.uninstall(keep_user_data=True).success is True
    assert not win_dir.exists()

    # macOS layout
    mac_home = tmp_path / "mac_home"
    mac_home.mkdir()
    mac_inst = SystemInstaller(
        platform_name="darwin",
        home_dir=mac_home,
        source_root=ROOT_DIR,
        dry_run=True,
    )
    mac_app = mac_home / "Applications" / "Spider Manager.app"
    mres = mac_inst.install(InstallOptions(install_dir=mac_app, autostart=True))
    assert mres.success is True
    plist = mac_app / "Contents" / "Info.plist"
    assert plist.is_file()
    assert "magnet" in plist.read_text(encoding="utf-8")
    assert (mac_home / "Library" / "LaunchAgents" / "com.spidermanager.app.plist").is_file()
    assert mac_inst.uninstall(keep_user_data=True).success is True
    assert not mac_app.exists()


def test_deploy_nuitka_and_inno_setup_spec(tmp_path, monkeypatch):
    import zipfile
    from PIL import Image
    import scripts.deploy as deploy_mod
    from scripts.deploy import ensure_icons, package_windows

    ensure_icons(ROOT_DIR)
    ico_path = ROOT_DIR / "resources" / "icons" / "brand" / "spider_logo.ico"
    with Image.open(ico_path) as ico_img:
        assert (256, 256) in ico_img.info.get("sizes", set())

    win_cmd = build_nuitka_command(target_platform="windows", onefile=False, version="1.2.3-beta.1")
    assert "nuitka" in win_cmd
    assert "--standalone" in win_cmd
    assert "--lto=no" in win_cmd
    assert "--python-flag=no_docstrings" in win_cmd
    assert "--noinclude-unittest-mode=nofollow" in win_cmd
    assert "--nofollow-import-to=unittest" in win_cmd
    assert "--nofollow-import-to=certifi.tests" in win_cmd
    assert "--nofollow-import-to=yt_dlp.extractor.lazy_extractors" in win_cmd
    assert "--low-memory" in win_cmd
    assert "--jobs=2" in win_cmd
    assert "--include-package=m3u8" in win_cmd
    assert "--include-package=curl_cffi" in win_cmd
    assert "--include-package-data=curl_cffi" in win_cmd
    assert "--include-package=certifi" not in win_cmd
    assert "--include-package-data=certifi" in win_cmd
    assert "--plugin-enable=pyqt6" in win_cmd
    assert "--windows-console-mode=disable" in win_cmd
    assert "--windows-file-version=1.2.3.0" in win_cmd
    assert "--windows-product-version=1.2.3.0" in win_cmd
    assert any(arg.startswith("--windows-icon-from-ico=") for arg in win_cmd)

    # Missing optional package must be skipped instead of passing bogus --include-package
    monkeypatch.setattr(deploy_mod, "INCLUDE_PACKAGES", ["m3u8", "nonexistent_optional_pkg"])
    trimmed_cmd = build_nuitka_command(target_platform="linux", onefile=False)
    assert "--include-package=m3u8" in trimmed_cmd
    assert "--include-package=nonexistent_optional_pkg" not in trimmed_cmd
    monkeypatch.undo()

    # Portable ZIP packs files under SpiderManager/ rather than raw main.dist/
    fake_dist = tmp_path / "main.dist"
    fake_dist.mkdir()
    (fake_dist / "SpiderManager.exe").write_bytes(b"MZ")
    out_dir = tmp_path / "out"
    monkeypatch.setattr(deploy_mod, "_find_iscc", lambda: "ISCC.exe")
    inno_calls = []
    monkeypatch.setattr(deploy_mod.subprocess, "run", lambda cmd, **kwargs: inno_calls.append(cmd))
    outputs = package_windows(
        root=ROOT_DIR,
        version="1.1.0",
        arch="x86_64",
        dist_folder=fake_dist,
        out_dir=out_dir,
        dry_run=False,
    )
    zip_out = out_dir / "SpiderManager-v1.1.0-Windows-x86_64-Portable.zip"
    assert outputs[0] == zip_out
    assert zip_out.is_file()
    with zipfile.ZipFile(zip_out, "r") as zf:
        assert "SpiderManager/SpiderManager.exe" in zf.namelist()
    assert len(inno_calls) == 1
    assert any(f"/DMySourceDir={fake_dist}" == arg for arg in inno_calls[0])

    mac_cmd = build_nuitka_command(target_platform="darwin", onefile=False)
    assert "--macos-create-app-bundle" in mac_cmd
    assert any(arg.startswith("--macos-app-icon=") and arg.endswith(".icns") for arg in mac_cmd)

    linux_cmd = build_nuitka_command(target_platform="linux", onefile=True)
    assert "--onefile" in linux_cmd
    qt_arg = next(arg for arg in linux_cmd if arg.startswith("--include-qt-plugins="))
    assert "styles" not in qt_arg

    assert deploy(["--platform", "windows", "--package", "--dry-run"]) == 0

    iss_text = (ROOT_DIR / "scripts" / "SpiderManager.iss").read_text(encoding="utf-8")
    assert "[Setup]" in iss_text
    assert "ArchitecturesAllowed=x64compatible" in iss_text
    assert "{uninstallexe}" in iss_text
    assert "NativeMessagingHosts" in iss_text
    assert "CurUninstallStepChanged" in iss_text

    assert not (ROOT_DIR / "installer.nsi").exists()
    assert not (ROOT_DIR / "spider_manager.spec").exists()
    assert not (ROOT_DIR / "setup.py").exists()


def test_gui_installer_and_uninstaller_wizard(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication
    from ui.dialogs.installer_dialog import InstallerWizardDialog

    app = QApplication.instance() or QApplication([])
    home = tmp_path / "gui_home"
    home.mkdir()
    installer = SystemInstaller(
        platform_name="linux",
        home_dir=home,
        source_root=ROOT_DIR,
        dry_run=True,
    )

    dlg = InstallerWizardDialog(mode="install", installer=installer, standalone=True)
    assert dlg.stack.currentIndex() == InstallerWizardDialog.PAGE_INSTALL_OPTS
    assert not hasattr(dlg, "chk_autostart")
    assert dlg.chk_start_minimized.text() == "Startup minimized to system tray"
    dlg.chk_start_minimized.setChecked(True)
    custom_dir = home / "CustomSpider"
    dlg.install_dir_edit.setText(str(custom_dir))
    dlg._start_install(action="install")
    assert dlg._worker is not None
    dlg._worker.wait(5000)
    app.processEvents()

    assert dlg.stack.currentIndex() == InstallerWizardDialog.PAGE_FINISH
    status = installer.detect_status()
    assert status.installed is True
    assert status.autostart is True
    assert status.start_minimized is True
    autostart_file = home / ".config" / "autostart" / "spider-manager.desktop"
    assert autostart_file.is_file()
    assert "--minimized" in autostart_file.read_text(encoding="utf-8")
    assert (home / ".local" / "share" / "applications" / "spider-manager.desktop").is_file()
    dlg.close()

    udlg = InstallerWizardDialog(mode="uninstall", installer=installer, standalone=True)
    assert udlg.stack.currentIndex() == InstallerWizardDialog.PAGE_UNINSTALL_OPTS
    udlg.chk_keep_user_data.setChecked(False)
    udlg._start_uninstall()
    assert udlg._worker is not None
    udlg._worker.wait(5000)
    app.processEvents()

    assert udlg.stack.currentIndex() == InstallerWizardDialog.PAGE_FINISH
    assert installer.detect_status().installed is False
    assert not custom_dir.exists()
    udlg.close()
