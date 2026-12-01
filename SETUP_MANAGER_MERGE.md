# Spider Manager Setup Manager - Unified Installer/Uninstaller

## Overview

The installer and uninstaller have been merged into a single application (`setup_manager.py`) to reduce the overall application size and simplify maintenance.

## Changes Made

### New Files
- **setup_manager.py** - Unified application that handles both installation and uninstallation
- **setup_manager.spec** - PyInstaller spec file for building the unified executable

### Modified Files
- **scripts/build_both.py** - Updated to build the unified setup manager instead of separate installer and uninstaller
- **create_installer.bat** - Updated to launch the unified setup manager

### Deprecated Files (Can be removed)
- **installer_gui.py** - Old installer (functionality merged into setup_manager.py)
- **uninstall.py** - Old uninstaller (functionality merged into setup_manager.py)
- **installer.spec** - Old installer spec
- **uninstall.spec** - Old uninstaller spec

## How It Works

The unified setup manager has two modes:

### 1. Mode Selection (Default)
When run without arguments, it shows a wizard that lets users choose between:
- **Install** - Full installation wizard with all the original options
- **Uninstall** - Uninstallation wizard with options for what to remove

### 2. Direct Uninstall Mode
When run with `--uninstall` flag, it goes directly to the uninstall wizard:
```bash
setup_manager.exe --uninstall
```

This is used by the Windows registry entry created during installation.

## Building

### Build the Main Application First
```bash
python scripts/build_both.py
```

This builds:
- Portable version (SpiderManagerPortable.exe)
- Installer version (dist/SpiderManager/)
- Unified setup manager (dist/setup_manager.exe)

### Build Setup Manager Separately
If you only need to rebuild the setup manager:
```bash
pyinstaller setup_manager.spec --clean
```

## Installation Process

When installing, the setup manager:
1. Copies SpiderManager files to the installation directory
2. Creates desktop and Start Menu shortcuts (optional)
3. Registers file associations (optional)
4. **Copies itself** (setup_manager.exe) to the installation directory
5. Writes uninstall information to registry pointing to the copied setup_manager.exe

## Uninstallation Process

When uninstalling (via `--uninstall` flag):
1. Stops any running SpiderManager instances
2. Removes shortcuts (optional)
3. Removes registry entries and file associations (optional)
4. Removes installation directory
5. Optionally removes user data

## Registry Entries

The unified setup manager writes these registry entries during installation:

**HKLM\Software\Microsoft\Windows\CurrentVersion\Uninstall\SpiderManager**
- DisplayName: "Spider Manager"
- UninstallString: `"C:\Path\To\Install\setup_manager.exe" --uninstall`

**HKLM\Software\SpiderManager**
- InstallLocation: Installation path
- Version: Application version

## Size Comparison

- **Old approach**: installer_gui.exe + uninstall.exe ≈ 256 MB
- **New approach**: setup_manager.exe ≈ 128 MB
- **Savings**: ~50% reduction in setup application size

## Usage

### For Developers
- Use `setup_manager.py` for development and testing
- Run directly with Python to test UI
- Build with PyInstaller to create the executable

### For End Users
- Run `setup_manager.exe` to install or uninstall
- Select operation from the mode selection screen
- Or use "Add/Remove Programs" in Windows Control Panel to uninstall

## Migration Notes

If you have existing installations:
1. The old uninstaller (uninstall.exe) will still work
2. New installations will use the unified setup manager
3. You can safely delete the old installer/uninstaller files from the project

## Testing

To test the unified setup manager:

### Test Installation Mode
```bash
python setup_manager.py
# Select "Install" from the mode selection
# Complete the installation wizard
```

### Test Uninstall Mode
```bash
python setup_manager.py
# Select "Uninstall" from the mode selection
# Complete the uninstallation wizard
```

### Test Direct Uninstall
```bash
python setup_manager.py --uninstall
# Should go directly to uninstall wizard
```

## Future Improvements

Potential enhancements:
1. Add repair/modification mode
2. Add update checking
3. Add custom install components selection
4. Improve error handling and logging
5. Add silent install/uninstall options for automation
