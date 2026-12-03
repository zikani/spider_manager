---
description: Build Spider Manager with Nuitka and Inno Setup
---

# Build Workflow

This workflow guides you through building Spider Manager native binaries and installers.

## Prerequisites

- Python 3.11+ installed
- Dependencies installed: `pip install -r requirements.txt`
- Nuitka installed: `pip install nuitka ordered-set zstandard Pillow`
- Windows: Inno Setup 6 (`ISCC.exe`) installed for `.exe` installer packaging
- Linux: `patchelf`, `ccache`, `dpkg`, `libfuse2`

## Steps

1. **Clean & run Nuitka + platform packager**
   ```bash
   python scripts/deploy.py --package --clean
   ```
   On Windows, you can also run:
   ```bash
   python scripts/build_windows.py
   ```

2. **Preview build commands without executing**
   ```bash
   python scripts/deploy.py --platform windows --package --dry-run
   ```

3. **Outputs in `dist/`**
   - Windows: `SpiderManager-v<version>-Windows-x86_64-Setup.exe` (via `scripts/SpiderManager.iss`) and `SpiderManager-v<version>-Windows-x86_64-Portable.zip`
   - macOS: `SpiderManager-v<version>-macOS-<arch>.dmg`
   - Linux: `SpiderManager-v<version>-Linux-<arch>.tar.xz`, `.deb`, and `.AppImage`

4. **Test the GUI Installer & Uninstaller**
   ```bash
   python main.py --install
   python main.py --uninstall
   ```

## Troubleshooting

- **Missing Inno Setup compiler on Windows:** Ensure `ISCC.exe` (Inno Setup 6) is installed under `C:\Program Files (x86)\Inno Setup 6\ISCC.exe` or on `PATH`.
- **Missing modules in standalone build:** Add the module name to `INCLUDE_PACKAGES` in `scripts/deploy.py`.
- **Linux desktop entry issues:** Verify with `python main.py --install` or `sh scripts/install.sh`.
