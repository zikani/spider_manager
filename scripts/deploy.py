"""
Ghost-Downloader-3 style Nuitka Compilation & Installer Packaging Script.

Compiles Spider Manager with Nuitka (--standalone / --onefile, PyQt6 plugin)
and optionally packages native installers:
  - Windows: Inno Setup (.exe Setup) + Portable .zip
  - macOS:   .app bundle + .dmg disk image
  - Linux:   AppImage + .deb package + Portable .tar.xz

Usage:
  python scripts/deploy.py [--package] [--onefile] [--dry-run]
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from config.constants import APP_DESCRIPTION, APP_NAME, APP_VERSION  # noqa: E402

INCLUDE_PACKAGES = [
    "core",
    "ui",
    "plugins",
    "config",
    "utils",
    "resources",
    "yt_dlp",
    "m3u8",
    "wreq",
    "curl_cffi",
    "aiohttp",
    "aiofiles",
    "aiosqlite",
    "aioftp",
    "httpx",
    "requests",
    "qasync",
    "mutagen",
    "cryptography",
    "PIL",
    "psutil",
    "humanize",
    "pyperclip",
    "libtorrent",
]

NOFOLLOW_MODULES = (
    "tkinter",
    "pytest",
    "unittest",
    "doctest",
    "pdb",
    "setuptools",
    "pkg_resources",
    "pip",
    "wheel",
    "black",
    "mypy",
    "IPython",
    "matplotlib",
    "certifi.tests",
    "aiosqlite.tests",
    "aiohttp.pytest_plugin",
    "aiohttp.test_utils",
    "yt_dlp.extractor.lazy_extractors",
)


def detect_arch(override: str | None = None) -> str:
    if override:
        return override
    m = platform.machine().lower()
    if m in ("amd64", "x86_64"):
        return "x86_64"
    if m in ("arm64", "aarch64"):
        return "arm64"
    return m or "x86_64"


def _qt_plugins_arg(target_plat: str) -> str:
    """Return Qt plugin families supported cleanly without Nuitka missing-family fatals."""
    families = ["platforms", "iconengines", "imageformats", "tls"]
    if target_plat in ("windows", "darwin") and target_plat == platform.system().lower():
        try:
            import PyQt6.QtCore as qc

            styles_dir = Path(qc.__file__).resolve().parent / "Qt6" / "plugins" / "styles"
            if styles_dir.is_dir():
                families.append("styles")
        except Exception:
            pass
    return ",".join(families)


def _windows_numeric_version(version: str) -> str:
    """Normalize semantic version strings (e.g. '1.1.0-beta.1') to 4-part Windows PE version."""
    base = version.split("-", 1)[0].split("+", 1)[0]
    parts = [str(min(65535, int(p))) for p in re.findall(r"\d+", base)[:4]]
    if not parts:
        parts = ["1", "0", "0", "0"]
    while len(parts) < 4:
        parts.append("0")
    return ".".join(parts)


def ensure_icons(root: Path = ROOT_DIR) -> tuple[Path, Path]:
    """Ensure .ico, .png, and .icns brand icons exist, rendering from spider_logo.svg if needed."""
    brand_dir = root / "resources" / "icons" / "brand"
    svg_path = brand_dir / "spider_logo.svg"
    ico_path = brand_dir / "spider_logo.ico"
    png_path = brand_dir / "spider_logo.png"
    icns_path = brand_dir / "spider_logo.icns"

    need_render = not png_path.is_file() or not ico_path.is_file() or not icns_path.is_file()
    if need_render and (svg_path.is_file() or png_path.is_file()):
        try:
            from PIL import Image

            brand_dir.mkdir(parents=True, exist_ok=True)
            if not png_path.is_file() and svg_path.is_file():
                os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
                from PyQt6.QtCore import QBuffer, QIODevice, Qt
                from PyQt6.QtGui import QGuiApplication, QImage, QPainter
                from PyQt6.QtSvg import QSvgRenderer

                _ = QGuiApplication.instance() or QGuiApplication([])
                renderer = QSvgRenderer(str(svg_path))
                if renderer.isValid():
                    image = QImage(256, 256, QImage.Format.Format_ARGB32)
                    image.fill(Qt.GlobalColor.transparent)
                    painter = QPainter(image)
                    renderer.render(painter)
                    painter.end()

                    buf = QBuffer()
                    if buf.open(QIODevice.OpenModeFlag.WriteOnly) and image.save(buf, "PNG"):
                        png_path.write_bytes(bytes(buf.data()))
                        buf.close()

            if png_path.is_file():
                icon = Image.open(png_path).convert("RGBA")
                if not ico_path.is_file():
                    icon.save(
                        ico_path,
                        format="ICO",
                        sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
                    )
                if not icns_path.is_file():
                    icon.save(icns_path, format="ICNS")
        except Exception as exc:
            print(f"[deploy] Icon generation skipped: {exc}")

    return ico_path, png_path


def build_nuitka_command(
    *,
    target_platform: str | None = None,
    onefile: bool = False,
    version: str = APP_VERSION,
    output_dir: Path | None = None,
    root: Path = ROOT_DIR,
    python_exe: str | None = None,
    jobs: int | None = None,
) -> list[str]:
    """Construct Ghost-Downloader-3 style Nuitka command line arguments."""
    plat = (target_platform or platform.system()).lower()
    py = python_exe or sys.executable
    out_dir = output_dir or (root / "dist")
    ico_path = root / "resources" / "icons" / "brand" / "spider_logo.ico"
    icns_path = root / "resources" / "icons" / "brand" / "spider_logo.icns"
    png_path = root / "resources" / "icons" / "brand" / "spider_logo.png"
    svg_path = root / "resources" / "icons" / "brand" / "spider_logo.svg"

    cmd: list[str] = [
        py,
        "-m",
        "nuitka",
        "--onefile" if onefile else "--standalone",
        "--assume-yes-for-downloads",
        "--lto=no",
        "--python-flag=no_docstrings",
        "--noinclude-unittest-mode=nofollow",
        "--noinclude-pytest-mode=nofollow",
        "--noinclude-setuptools-mode=nofollow",
        "--plugin-enable=pyqt6",
        f"--include-qt-plugins={_qt_plugins_arg(plat)}",
        f"--output-dir={out_dir}",
        f"--include-data-dir={root / 'resources'}=resources",
        f"--include-data-dir={root / 'extension'}=extension",
        "--include-package-data=certifi",
    ]

    bridge_json = root / "com.spidermanager.bridge.json"
    if bridge_json.is_file():
        cmd.append(f"--include-data-files={bridge_json}=com.spidermanager.bridge.json")

    for pkg in INCLUDE_PACKAGES:
        spec = importlib.util.find_spec(pkg)
        if spec is None:
            continue
        if spec.submodule_search_locations is None:
            cmd.append(f"--include-module={pkg}")
        else:
            cmd.append(f"--include-package={pkg}")

    if importlib.util.find_spec("curl_cffi") is not None:
        cmd.append("--include-package-data=curl_cffi")

    # Exclude dev/test/packaging toolkits to avoid anti-bloat overhead and linker bloat
    for mod in NOFOLLOW_MODULES:
        cmd.append(f"--nofollow-import-to={mod}")

    if plat == "windows":
        win_ver = _windows_numeric_version(version)
        win_jobs = jobs if jobs is not None else 2
        cmd.extend(
            [
                "--low-memory",
                f"--jobs={win_jobs}",
                "--windows-console-mode=disable",
                "--windows-company-name=Spider Manager Team",
                f"--windows-product-name={APP_NAME}",
                f"--windows-file-version={win_ver}",
                f"--windows-product-version={win_ver}",
                f"--windows-file-description={APP_DESCRIPTION}",
                "--output-filename=SpiderManager.exe",
            ]
        )
        if ico_path.is_file():
            cmd.append(f"--windows-icon-from-ico={ico_path}")
    elif plat == "darwin":
        cmd.extend(
            [
                "--macos-create-app-bundle",
                f"--macos-app-name={APP_NAME}",
                "--macos-app-macos-min-version=12.0",
                f"--macos-app-version={version}",
            ]
        )
        if icns_path.is_file():
            cmd.append(f"--macos-app-icon={icns_path}")
        elif png_path.is_file():
            cmd.append(f"--macos-app-icon={png_path}")
    else:
        cmd.append("--output-filename=SpiderManager")
        if onefile:
            if png_path.is_file():
                cmd.append(f"--linux-icon={png_path}")
            elif svg_path.is_file():
                cmd.append(f"--linux-icon={svg_path}")

    if plat != "windows" and jobs is not None:
        cmd.append(f"--jobs={jobs}")

    cmd.append(str(root / "main.py"))
    return cmd


def _find_iscc() -> str | None:
    found = shutil.which("ISCC") or shutil.which("iscc")
    if found:
        return found
    for candidate in (
        r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
        r"C:\Program Files\Inno Setup 6\ISCC.exe",
    ):
        if Path(candidate).is_file():
            return candidate
    return None


def package_windows(
    *,
    root: Path,
    version: str,
    arch: str,
    dist_folder: Path,
    out_dir: Path,
    dry_run: bool = False,
) -> list[Path]:
    outputs: list[Path] = []
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1) Portable ZIP archive
    portable_zip = out_dir / f"SpiderManager-v{version}-Windows-{arch}-Portable.zip"
    if not dry_run and dist_folder.exists():
        with zipfile.ZipFile(portable_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for item in dist_folder.rglob("*"):
                if item.is_file():
                    zf.write(
                        item, (Path("SpiderManager") / item.relative_to(dist_folder)).as_posix()
                    )
    outputs.append(portable_zip)

    # 2) Inno Setup GUI Installer (.exe)
    iss_path = root / "scripts" / "SpiderManager.iss"
    iscc = _find_iscc() or "ISCC.exe"
    inno_cmd = [
        iscc,
        f"/DMyAppVersion={version}",
        f"/DMyArch={arch}",
        f"/DMySourceDir={dist_folder}",
        f"/DMyOutputDir={out_dir}",
        str(iss_path),
    ]
    print("[deploy] Inno Setup command:", " ".join(inno_cmd))
    if not dry_run:
        if not _find_iscc():
            raise FileNotFoundError("Inno Setup 6 compiler (ISCC.exe) not found in PATH")
        subprocess.run(inno_cmd, check=True, cwd=root)
    setup_exe = out_dir / f"SpiderManager-v{version}-Windows-{arch}-Setup.exe"
    outputs.append(setup_exe)
    return outputs


def package_macos(
    *,
    root: Path,
    version: str,
    arch: str,
    app_bundle: Path,
    out_dir: Path,
    dry_run: bool = False,
) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    dmg_path = out_dir / f"SpiderManager-v{version}-macOS-{arch}.dmg"
    staging = out_dir / "dmg_staging"
    if not dry_run:
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True, exist_ok=True)
        shutil.copytree(app_bundle, staging / "Spider Manager.app", dirs_exist_ok=True)
        apps_link = staging / "Applications"
        if not apps_link.exists():
            apps_link.symlink_to("/Applications")
        subprocess.run(
            [
                "hdiutil",
                "create",
                "-volname",
                f"{APP_NAME} {version}",
                "-srcfolder",
                str(staging),
                "-ov",
                "-format",
                "UDZO",
                str(dmg_path),
            ],
            check=True,
        )
        shutil.rmtree(staging, ignore_errors=True)
    return [dmg_path]


def package_linux(
    *,
    root: Path,
    version: str,
    arch: str,
    dist_folder: Path,
    out_dir: Path,
    dry_run: bool = False,
) -> list[Path]:
    outputs: list[Path] = []
    out_dir.mkdir(parents=True, exist_ok=True)
    svg_path = root / "resources" / "icons" / "brand" / "spider_logo.svg"

    # 1) Portable .tar.xz
    tar_path = out_dir / f"SpiderManager-v{version}-Linux-{arch}.tar.xz"
    if not dry_run and dist_folder.exists():
        with tarfile.open(tar_path, "w:xz") as tf:
            tf.add(dist_folder, arcname="SpiderManager")
    outputs.append(tar_path)

    # 2) Debian .deb package
    deb_arch = "amd64" if arch == "x86_64" else ("arm64" if arch == "arm64" else arch)
    deb_path = out_dir / f"spider-manager_{version}_{deb_arch}.deb"
    if not dry_run and dist_folder.exists() and shutil.which("dpkg-deb"):
        deb_root = out_dir / "deb_pkg"
        shutil.rmtree(deb_root, ignore_errors=True)
        opt_dir = deb_root / "opt" / "spider-manager"
        bin_dir = deb_root / "usr" / "bin"
        apps_dir = deb_root / "usr" / "share" / "applications"
        icon_dir = deb_root / "usr" / "share" / "icons" / "hicolor" / "scalable" / "apps"
        ctrl_dir = deb_root / "DEBIAN"

        for d in (opt_dir, bin_dir, apps_dir, icon_dir, ctrl_dir):
            d.mkdir(parents=True, exist_ok=True)

        shutil.copytree(dist_folder, opt_dir, dirs_exist_ok=True)
        if svg_path.is_file():
            shutil.copy2(svg_path, icon_dir / "spider-manager.svg")

        launcher = bin_dir / "spider-manager"
        launcher.write_text(
            '#!/usr/bin/env sh\nexec /opt/spider-manager/SpiderManager "$@"\n', encoding="utf-8"
        )
        launcher.chmod(0o755)

        (apps_dir / "spider-manager.desktop").write_text(
            "[Desktop Entry]\n"
            "Type=Application\n"
            f"Name={APP_NAME}\n"
            f"Comment={APP_DESCRIPTION}\n"
            "Exec=/usr/bin/spider-manager %u\n"
            "Icon=spider-manager\n"
            "Terminal=false\n"
            "Categories=Network;FileTransfer;Qt;\n"
            "MimeType=x-scheme-handler/magnet;application/x-bittorrent;application/x-spider-download;\n"
            "StartupWMClass=SpiderManager\n",
            encoding="utf-8",
        )
        (ctrl_dir / "control").write_text(
            f"Package: spider-manager\n"
            f"Version: {version}\n"
            f"Section: net\n"
            f"Priority: optional\n"
            f"Architecture: {deb_arch}\n"
            f"Maintainer: Spider Manager Team <support@spidermanager.app>\n"
            f"Description: {APP_DESCRIPTION}\n",
            encoding="utf-8",
        )
        subprocess.run(["dpkg-deb", "--build", str(deb_root), str(deb_path)], check=True)
        shutil.rmtree(deb_root, ignore_errors=True)
        outputs.append(deb_path)

    # 3) AppImage (when appimagetool is available)
    appimage_path = out_dir / f"SpiderManager-v{version}-Linux-{arch}.AppImage"
    if not dry_run and dist_folder.exists() and shutil.which("appimagetool"):
        app_dir = out_dir / "SpiderManager.AppDir"
        shutil.rmtree(app_dir, ignore_errors=True)
        shutil.copytree(dist_folder, app_dir / "usr" / "bin", dirs_exist_ok=True)
        if svg_path.is_file():
            shutil.copy2(svg_path, app_dir / "spider-manager.svg")
        apprun = app_dir / "AppRun"
        apprun.write_text(
            '#!/usr/bin/env sh\nHERE="$(dirname "$(readlink -f "$0")")"\nexec "$HERE/usr/bin/SpiderManager" "$@"\n',
            encoding="utf-8",
        )
        apprun.chmod(0o755)
        (app_dir / "spider-manager.desktop").write_text(
            "[Desktop Entry]\nType=Application\nName=Spider Manager\nExec=SpiderManager %u\nIcon=spider-manager\nCategories=Network;FileTransfer;\n",
            encoding="utf-8",
        )
        subprocess.run(["appimagetool", str(app_dir), str(appimage_path)], check=True)
        shutil.rmtree(app_dir, ignore_errors=True)
        outputs.append(appimage_path)

    return outputs


def deploy(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build & package Spider Manager with Nuitka + Inno Setup"
    )
    parser.add_argument("--platform", default=None, help="Target platform (windows, darwin, linux)")
    parser.add_argument("--arch", default=None, help="Target arch (x86_64, arm64)")
    parser.add_argument("--version", default=APP_VERSION, help="Build version")
    parser.add_argument(
        "--onefile",
        action="store_true",
        help="Compile single-file executable instead of standalone dir",
    )
    parser.add_argument(
        "--package",
        action="store_true",
        help="Run platform installer packager (Inno Setup / DMG / AppImage+deb)",
    )
    parser.add_argument(
        "--clean", action="store_true", help="Clean dist/build artifacts before building"
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=None,
        help="Max parallel C compiler jobs passed to Nuitka (defaults to 2 on Windows)",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Print build/package commands without executing"
    )
    args = parser.parse_args(argv)

    plat = (args.platform or platform.system()).lower()
    arch = detect_arch(args.arch)
    dist_dir = ROOT_DIR / "dist"
    nuitka_dist = dist_dir / "main.dist"

    if args.clean and not args.dry_run and dist_dir.exists():
        shutil.rmtree(dist_dir, ignore_errors=True)

    if not args.dry_run:
        ensure_icons(ROOT_DIR)

    nuitka_cmd = build_nuitka_command(
        target_platform=plat,
        onefile=args.onefile,
        version=args.version,
        output_dir=dist_dir,
        root=ROOT_DIR,
        jobs=args.jobs,
    )
    print("[deploy] Nuitka command:", " ".join(nuitka_cmd))
    if not args.dry_run:
        subprocess.run(nuitka_cmd, check=True, cwd=ROOT_DIR)

    nuitka_dist = next(
        (p for p in (dist_dir / "main.dist", dist_dir / "SpiderManager.dist") if p.exists()),
        dist_dir / "main.dist",
    )

    if args.package:
        if plat == "windows":
            package_windows(
                root=ROOT_DIR,
                version=args.version,
                arch=arch,
                dist_folder=nuitka_dist,
                out_dir=dist_dir,
                dry_run=args.dry_run,
            )
        elif plat == "darwin":
            app_bundle = next(
                (p for p in (dist_dir / "Spider Manager.app", dist_dir / "main.app") if p.exists()),
                dist_dir / "Spider Manager.app",
            )
            package_macos(
                root=ROOT_DIR,
                version=args.version,
                arch=arch,
                app_bundle=app_bundle,
                out_dir=dist_dir,
                dry_run=args.dry_run,
            )
        else:
            package_linux(
                root=ROOT_DIR,
                version=args.version,
                arch=arch,
                dist_folder=nuitka_dist,
                out_dir=dist_dir,
                dry_run=args.dry_run,
            )

    return 0


if __name__ == "__main__":
    raise SystemExit(deploy())
