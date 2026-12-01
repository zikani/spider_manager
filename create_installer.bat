@echo off
REM Spider Manager Setup Manager Launcher
REM This batch file launches the unified setup manager (install/uninstall)

echo Spider Manager Setup Manager
echo ============================
echo.

REM Check if Python is available
python --version >nul 2>&1
if errorlevel 1 (
    echo Error: Python is not installed or not in PATH
    echo Please install Python 3.11 or higher from https://www.python.org/
    pause
    exit /b 1
)

REM Check if installer files exist
if not exist "dist\SpiderManager\SpiderManager.exe" (
    echo Error: Installation files not found
    echo Please build the installer first:
    echo   python scripts/build_both.py
    pause
    exit /b 1
)

REM Run the unified setup manager
python setup_manager.py

if errorlevel 1 (
    echo.
    echo Setup failed or was cancelled
    pause
)
