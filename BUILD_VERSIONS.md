# Spider Manager - Build Versions

Spider Manager provides two distribution options to suit different use cases:

## 1. Portable Version (Single-File Executable)

### Characteristics
- **Single .exe file** - No installation required
- **Runs from anywhere** - USB drive, network share, cloud storage
- **No registry entries** - Clean, no traces left on system
- **No shortcuts created** - Manual launch only
- **Slower startup** - Extracts to temp on each run
- **File size** - ~78 MB (actual built size)

### Use Cases
- Running from USB drives
- Temporary use on shared computers
- Testing without installation
- Users without admin rights
- Portable app collections

### Build Command
```bash
python scripts/build_both.py
```

Output: `dist/portable/SpiderManagerPortable.exe`

### Manual Build
```bash
pyinstaller spider_manager_portable.spec --clean
```

### Testing
Run the portable exe directly from any location.

## 2. GUI Installer Version (Python-based Setup)

### Characteristics
- **GUI installer** - Professional PyQt6-based installation wizard
- **Program Files installation** - Standard Windows location
- **Shortcuts created** - Start Menu and Desktop (optional)
- **Registry entries** - Proper Windows integration
- **File associations** - .spider file type registered (optional)
- **No external dependencies** - Works without NSIS
- **Single-file installer** - ~128 MB executable
- **Cross-platform compatible** - Uses PyQt6 (already a dependency)

### Use Cases
- Permanent installation
- Standard deployment
- Users who prefer proper installation
- Systems without NSIS
- Quick and easy installation

### Build Command
```bash
python scripts/build_both.py
```

Output: `dist/SpiderManager-1.1.0-Setup.exe`

### Manual Build
```bash
# Build the directory version first
pyinstaller spider_manager.spec --clean

# Build the GUI installer
pyinstaller installer.spec --clean
```

### Installation Features
- Welcome page with feature overview
- License agreement page
- Installation location selection (Program Files, Local AppData, or custom)
- Optional shortcuts (Desktop and Start Menu)
- Optional file association registration
- Progress bar with real-time status
- Installation log display
- Finish page with launch option

## 3. NSIS Installer Version (Optional)

### Characteristics
- **NSIS-based installer** - Traditional Windows installer
- **Program Files installation** - Standard Windows location
- **Shortcuts created** - Start Menu and Desktop
- **Registry entries** - Proper Windows integration
- **File associations** - .spider file type registered
- **Uninstaller included** - Clean removal
- **Smaller size** - ~50-70 MB (compressed)
- **Requires NSIS** - Must be installed to build

### Use Cases
- Professional distribution
- Enterprise environments
- Smaller installer size needed
- Traditional Windows installer preference

### Build Command
```bash
# Requires NSIS to be installed
python scripts/build_both.py
```

Output: `SpiderManager-1.1.0-NSIS-Setup.exe`

### Manual Build
```bash
# Build the directory version first
pyinstaller spider_manager.spec --clean

# Build NSIS installer (requires NSIS installed)
makensis installer.nsi
```

## Build All Versions

The recommended way to build all versions:

```bash
python scripts/build_both.py
```

This will:
1. Clean previous builds
2. Build portable version (single-file)
3. Build installer version (directory mode)
4. Build GUI installer (Python-based)
5. Build NSIS installer (if NSIS is available)
6. Display summary of all builds

## Output Structure

```
dist/
├── portable/
│   └── SpiderManagerPortable.exe       # Portable single-file (78 MB)
├── SpiderManager/                       # Installer build (directory)
│   ├── SpiderManager.exe
│   └── _internal/                       # Dependencies (192 MB total)
└── SpiderManager-1.1.0-Setup.exe       # GUI installer (128 MB)

SpiderManager-1.1.0-NSIS-Setup.exe      # NSIS installer (if NSIS available)
```

## NSIS Installation Requirements

To build the NSIS installer, you need:
1. Download NSIS from: https://nsis.sourceforge.io/
2. Install to default location or add to PATH
3. The build script will automatically find it in:
   - `C:\Program Files (x86)\NSIS\makensis.exe`
   - `C:\Program Files\NSIS\makensis.exe`
   - System PATH

## Installation Behavior

### Portable Version
1. Download `SpiderManagerPortable.exe`
2. Run from any location
3. Application starts immediately
4. Config stored in app directory
5. No system changes

### GUI Installer Version
1. Download `SpiderManager-1.1.0-Setup.exe`
2. Run installer (no admin rights required for Local AppData)
3. Welcome screen with feature overview
4. Accept license agreement
5. Choose installation location:
   - Program Files (requires admin)
   - Local AppData (no admin required)
   - Custom location
6. Select options:
   - Create shortcuts (Desktop and Start Menu)
   - Register file associations
7. Installation progress with status updates
8. Finish screen with launch option
9. Launch from Start Menu or Desktop (if shortcuts created)

### NSIS Installer Version
1. Download `SpiderManager-1.1.0-NSIS-Setup.exe`
2. Run installer with admin rights
3. Choose installation location (default: Program Files)
4. Select components (shortcuts, etc.)
5. Installation completes
6. Launch from Start Menu or Desktop

## Uninstallation

### Portable Version
Simply delete the exe file. No uninstaller needed.

### GUI Installer Version
1. Manually delete the installation folder
2. Remove shortcuts from Desktop and Start Menu
3. Remove registry entries (optional):
   - `HKEY_LOCAL_MACHINE\Software\SpiderManager`
   - `HKEY_CLASSES_ROOT\.spider`
   - `HKEY_CLASSES_ROOT\SpiderManager.Download`

### NSIS Installer Version
1. Go to Control Panel > Programs and Features
2. Find "Spider Manager"
3. Click Uninstall
4. Or run uninstaller from Start Menu

## Distribution

### Portable Version
- Upload to file sharing sites
- Share via email/cloud
- Distribute on USB drives
- No installation instructions needed

### Installer Version
- Upload to GitHub Releases
- Distribute via download page
- Include in software repositories
- Professional distribution

## Choosing the Right Version

| Feature | Portable | GUI Installer | NSIS Installer |
|---------|----------|---------------|---------------|
| No installation | ✅ | ❌ | ❌ |
| Runs from USB | ✅ | ❌ | ❌ |
| No admin rights (Local AppData) | ✅ | ✅ | ❌ |
| Fast startup | ❌ | ✅ | ✅ |
| Smaller size | ✅ (78 MB) | ❌ (128 MB) | ✅ (~50-70 MB) |
| Professional install | ❌ | ✅ | ✅ |
| Easy uninstall | ✅ (delete) | ❌ (manual) | ✅ (Control Panel) |
| Shortcuts | ❌ | ✅ (optional) | ✅ |
| File associations | ❌ | ✅ (optional) | ✅ |
| Registry entries | ❌ | ✅ | ✅ |
| No external tools needed | ✅ | ✅ | ❌ (needs NSIS) |
| GUI wizard | ❌ | ✅ | ✅ |

## Troubleshooting

### Portable Version Issues
- **Antivirus blocking**: Add to exclusions
- **Extraction errors**: Check disk space
- **Slow startup**: Normal for single-file mode

### Installer Version Issues
- **Admin rights required**: Run as Administrator
- **Installation path**: Ensure write permissions
- **Uninstaller missing**: Manually delete from Program Files

## Development

For development, run directly from source:
```bash
python main.py
```

No build needed during development.
