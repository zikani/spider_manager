# Spider Manager Build & Installer Documentation

## Building from Source

### Prerequisites

- Python 3.11 or higher
- pip & git
- **Nuitka** (`pip install nuitka ordered-set zstandard Pillow`) for native C/C++ compilation
- **Inno Setup 6** (`ISCC.exe`) for building the Windows GUI installer (`.exe`)
- **ffmpeg** (for merging video/audio streams at runtime)

### Development Run

```bash
git clone https://github.com/yourusername/spider-manager.git
cd spider-manager

python -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate

pip install -r requirements.txt
python main.py
```

## GUI Installer & Uninstaller (In-App or Standalone)

Spider Manager includes an integrated multi-step PyQt6 GUI Setup & Uninstaller Wizard (`ui/dialogs/installer_dialog.py` + `core/system_installer.py`):

```bash
# Open GUI Installer / System Integration Wizard
python main.py --install

# Open GUI Uninstaller Wizard
python main.py --uninstall
```

You can also open it inside the running application from:
- **Tools -> Install / Uninstall Integration...**
- **Tools -> Browser Integration...**
- **Help -> Uninstall Spider Manager...**
- **Preferences -> General -> Open Installer / Uninstaller...**

## Packaging & Platform Installers (Nuitka + Inno Setup)

All platform builds use `scripts/deploy.py` (modeled on Ghost-Downloader-3).

### Windows (Nuitka + Inno Setup)

```powershell
# Compile standalone Nuitka bundle and build Inno Setup .exe + Portable .zip
python scripts/deploy.py --platform windows --arch x86_64 --package --clean
```

Outputs in `dist/`:
- `SpiderManager-v<version>-Windows-x86_64-Setup.exe` (Inno Setup 6 GUI installer & uninstaller built from `scripts/SpiderManager.iss`)
- `SpiderManager-v<version>-Windows-x86_64-Portable.zip`

The Windows wrapper script `scripts/build_windows.py` delegates directly to this pipeline.

### macOS (Nuitka `.app` + `.dmg`)

```bash
python3 scripts/deploy.py --platform darwin --package --clean
```

Outputs `dist/SpiderManager-v<version>-macOS-<arch>.dmg`.

### Linux (Nuitka `.tar.xz`, `.deb`, `AppImage`, and `install.sh`)

```bash
python3 scripts/deploy.py --platform linux --arch x86_64 --package --clean
```

Linux users can also install or uninstall directly using `scripts/install.sh`:

```bash
# Install cleanly (with desktop entry, magnet:/torrent MIME handlers, and browser host)
sh scripts/install.sh

# Launch GUI Installer / Uninstaller
sh scripts/install.sh --gui
sh scripts/install.sh --gui --uninstall

# CLI Uninstall
sh scripts/install.sh --uninstall
```

## CI/CD Workflows

Automated builds and releases run via:
- `.github/workflows/build.yml` (Windows Nuitka + Inno Setup, macOS DMG, Linux packages)
- `.github/workflows/release.yml` (multi-platform release artifacts + `SHA256SUMS.txt`)
