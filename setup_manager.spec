# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller spec file for Spider Manager Unified Setup Manager
Creates a single executable that can both install and uninstall Spider Manager.

Note: The dist/SpiderManager folder must exist before building this.
Run: python scripts/build_both.py to build SpiderManager first.
"""
from pathlib import Path

block_cipher = None

# Check if SpiderManager build exists
spiderman_dist = Path('dist/SpiderManager')
datas = []
if spiderman_dist.exists():
    datas = [('dist/SpiderManager', 'dist/SpiderManager')]

a = Analysis(
    ['setup_manager.py'],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=[
        'PyQt6.QtCore',
        'PyQt6.QtGui',
        'PyQt6.QtWidgets',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        'tkinter',
        'matplotlib',
        'pandas',
        'numpy',
        'scipy',
        'IPython',
        'jupyter',
        'notebook',
        'PyQt5',
        'PySide2',
        'PySide6',
        'aiohttp',
        'aiofiles',
        'yt_dlp',
        'requests',
        'urllib3',
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name='setup_manager',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='resources/icons/brand/spider_logo.ico' if Path('resources/icons/brand/spider_logo.ico').exists() else None,
)
