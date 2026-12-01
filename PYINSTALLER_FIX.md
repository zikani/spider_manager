# PyInstaller "Failed to Load Embedded PKG Archive" Fix

## Problem
The original `spider_manager.spec` file was configured for single-file mode but incorrectly included binaries, zipfiles, and datas directly in the EXE section. This caused the error:
```
Failed to load PyInstaller's embedded pkg archive from the executable
```

## Root Cause
In PyInstaller, when building a single-file executable, you cannot include binaries, zipfiles, and datas directly in the EXE block. The original spec had:
```python
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,      # ❌ Incorrect for single-file
    a.zipfiles,      # ❌ Incorrect for single-file
    a.datas,         # ❌ Incorrect for single-file
    ...
)
```

## Solution
Changed to directory mode (COLLECT) which is more reliable and avoids the embedded archive error:

### Key Changes in `spider_manager.spec`:

1. **Set `noarchive=True`** in Analysis section
   ```python
   noarchive=True,  # Instead of noarchive=False
   ```

2. **Exclude binaries from EXE** and set `exclude_binaries=True`
   ```python
   exe = EXE(
       pyz,
       a.scripts,
       [],  # Empty list instead of a.binaries, a.zipfiles, a.datas
       exclude_binaries=True,  # New: exclude binaries from EXE
       ...
   )
   ```

3. **Add COLLECT section** to bundle everything
   ```python
   coll = COLLECT(
       exe,
       a.binaries,
       a.zipfiles,
       a.datas,
       strip=False,
       upx=True,
       upx_exclude=[],
       name='SpiderManager',
   )
   ```

### Additional Improvements:

1. **Added missing hidden imports** for:
   - `aiohttp.http_parser`, `aiohttp.streams`
   - `yt_dlp.utils`
   - `aiofiles.os` (critical - was causing runtime error)
   - `aioftp`, `libtorrent`
   - `xml.etree.ElementTree`

2. **Removed non-existent hidden imports** (caused warnings but didn't break build):
   - `Pillow` (PIL is used instead)
   - `Crypto.Cipher`, `Crypto.Cipher.AES` (not installed in environment)

2. **Updated build script** (`scripts/build_windows.py`) to check for directory mode output:
   ```python
   if not (root / "dist" / "SpiderManager" / "SpiderManager.exe").exists():
   ```

3. **Updated NSIS installer** (`installer.nsi`):
   - Fixed icon path to use correct location
   - Updated version to 1.1.0
   - Removed PATH environment variable modifications (unnecessary and caused issues)

4. **Updated GitHub workflow** (`.github/workflows/build.yml`):
   - Changed artifact path to upload directory: `dist/SpiderManager/`

5. **Updated documentation** (`docs/BUILD.md`):
   - Documented the directory mode approach
   - Updated all paths to reflect directory mode output

## Build Instructions

### Quick Build
```bash
# Clean build
pyinstaller spider_manager.spec --clean

# Or use the build script
python scripts/build_windows.py
```

### Output Location
- **Directory mode**: `dist/SpiderManager/SpiderManager.exe`
- **Installer**: `SpiderManager-1.1.0-Setup.exe` (if NSIS is available)

## Benefits of Directory Mode

1. **More reliable**: No embedded PKG archive issues
2. **Faster startup**: No need to extract archive on each run
3. **Easier debugging**: Can inspect individual files in the distribution
4. **Better for large applications**: No single-file size limitations
5. **Installer-friendly**: NSIS can easily package the directory

## Testing

After building, test the executable:
```bash
cd dist/SpiderManager
SpiderManager.exe
```

The application should start without the PKG archive error.

### Build Results
- **Executable size**: ~293 KB (SpiderManager.exe)
- **Total distribution size**: ~192 MB (with _internal dependencies)
- **Build time**: ~3-4 minutes on modern hardware
- **Status**: ✅ Successful, no PKG archive errors

## Rollback (If Needed)

If you need single-file mode, the spec would need to be completely restructured. However, directory mode is recommended for applications of this size with many dependencies like PyQt6, aiohttp, etc.
