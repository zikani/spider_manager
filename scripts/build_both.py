"""
Build both portable and installer versions of Spider Manager.
Run with: python scripts/build_both.py
"""
import subprocess
import shutil
import os
from pathlib import Path
import sys


def run_command(cmd, cwd=None):
    """Run command and check result."""
    print(f"Running: {cmd}")
    result = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True)
    if result.returncode != 0:
        print(f"Error: {result.stderr}")
        raise RuntimeError(f"Command failed: {cmd}")
    print(result.stdout)
    return result


def build_both():
    """Build both portable and installer versions."""
    root = Path(__file__).parent.parent

    print("=" * 70)
    print("Spider Manager - Dual Build System")
    print("=" * 70)
    print()

    # Clean previous builds
    print("Cleaning previous builds...")
    if (root / "build").exists():
        shutil.rmtree(root / "build")
    if (root / "dist").exists():
        try:
            shutil.rmtree(root / "dist")
        except PermissionError:
            print("Warning: Could not remove dist folder (file may be in use)")
            print("Please close SpiderManager.exe if it's running and try again")
            return

    # Check for required icon
    icon_path = root / "resources" / "icons" / "brand" / "spider_logo.ico"
    if not icon_path.exists():
        print("Generating icon...")
        try:
            run_command("python scripts/convert_svg_to_ico.py", cwd=root)
        except RuntimeError:
            print("Warning: Icon generation failed, using fallback")

    # Build portable version (single-file)
    print("\n" + "=" * 70)
    print("Building PORTABLE version (single-file executable)...")
    print("=" * 70)
    try:
        run_command("pyinstaller spider_manager_portable.spec --clean", cwd=root)

        portable_exe = root / "dist" / "SpiderManagerPortable.exe"
        if portable_exe.exists():
            size_mb = portable_exe.stat().st_size / (1024 * 1024)
            print(f"[OK] Portable executable created: {portable_exe}")
            print(f"  Size: {size_mb:.2f} MB")

            # Move to a dedicated folder
            portable_dir = root / "dist" / "portable"
            portable_dir.mkdir(exist_ok=True)
            portable_output = portable_dir / "SpiderManagerPortable.exe"
            shutil.move(str(portable_exe), str(portable_output))
            print(f"  Moved to: {portable_output}")
        else:
            raise RuntimeError("Portable build failed - executable not found")
    except Exception as e:
        print(f"[FAIL] Portable build failed: {e}")
        print("Continuing with installer build...")

    # Build installer version (directory mode)
    print("\n" + "=" * 70)
    print("Building INSTALLER version (directory mode)...")
    print("=" * 70)
    try:
        run_command("pyinstaller spider_manager.spec --clean", cwd=root)

        installer_dir = root / "dist" / "SpiderManager"
        if not installer_dir.exists():
            raise RuntimeError("Installer build failed - directory not found")

        exe_path = installer_dir / "SpiderManager.exe"
        if not exe_path.exists():
            raise RuntimeError("Installer build failed - executable not found")

        size_mb = sum(f.stat().st_size for f in installer_dir.rglob('*') if f.is_file()) / (1024 * 1024)
        print(f"[OK] Installer build created: {installer_dir}")
        print(f"  Size: {size_mb:.2f} MB")
    except Exception as e:
        print(f"[FAIL] Installer build failed: {e}")
        return

    # Build unified setup manager (combines installer and uninstaller)
    print("\n" + "=" * 70)
    print("Building unified setup manager (install + uninstall)...")
    print("=" * 70)
    try:
        # Only build if SpiderManager directory exists
        if (root / "dist" / "SpiderManager").exists():
            run_command("pyinstaller setup_manager.spec --clean", cwd=root)

            setup_manager = root / "dist" / "setup_manager.exe"
            if setup_manager.exists():
                size_mb = setup_manager.stat().st_size / (1024 * 1024)
                print(f"[OK] Setup manager created: {setup_manager}")
                print(f"  Size: {size_mb:.2f} MB")
            else:
                print("[WARN] Setup manager not found (may need to check output)")
        else:
            print("[INFO] Skipping setup manager build - SpiderManager directory not found")
            print("      Build separately with: pyinstaller setup_manager.spec")
    except Exception as e:
        print(f"[WARN] Setup manager build skipped or failed: {e}")
        print("  You can build the setup manager manually with: pyinstaller setup_manager.spec")

    # Build NSIS installer (optional, if NSIS is available)
    print("\n" + "=" * 70)
    print("Building NSIS installer (optional)...")
    print("=" * 70)
    try:
        # Try to find makensis in common locations
        makensis_paths = [
            r"C:\Program Files (x86)\NSIS\makensis.exe",
            r"C:\Program Files\NSIS\makensis.exe",
            "makensis.exe"
        ]

        makensis = None
        for path in makensis_paths:
            if Path(path).exists() or path == "makensis.exe":
                makensis = path
                break

        if makensis:
            run_command(f'"{makensis}" installer.nsi', cwd=root)

            nsis_installer = root / f"SpiderManager-1.1.0-NSIS-Setup.exe"
            if nsis_installer.exists():
                size_mb = nsis_installer.stat().st_size / (1024 * 1024)
                print(f"[OK] NSIS installer created: {nsis_installer}")
                print(f"  Size: {size_mb:.2f} MB")
            else:
                print("[WARN] NSIS installer not found (may need to check output)")
        else:
            print("[INFO] NSIS (makensis.exe) not found - skipping NSIS installer")
            print("  Install NSIS from: https://nsis.sourceforge.io/ if desired")
    except Exception as e:
        print(f"[INFO] NSIS build skipped: {e}")

    # Summary
    print("\n" + "=" * 70)
    print("BUILD SUMMARY")
    print("=" * 70)

    portable_exe = root / "dist" / "portable" / "SpiderManagerPortable.exe"
    if portable_exe.exists():
        print(f"[OK] Portable:  {portable_exe} ({portable_exe.stat().st_size / (1024*1024):.2f} MB)")
    else:
        print("[FAIL] Portable:  Not built")

    installer_dir = root / "dist" / "SpiderManager"
    if installer_dir.exists():
        print(f"[OK] Installer Build: {installer_dir}")
    else:
        print("[FAIL] Installer Build: Not built")

    setup_manager = root / "dist" / "setup_manager.exe"
    if setup_manager.exists():
        print(f"[OK] Setup Manager:  {setup_manager} ({setup_manager.stat().st_size / (1024*1024):.2f} MB)")
        print("     (Combined installer + uninstaller)")
    else:
        print("[INFO] Setup Manager:  Not built (build with: pyinstaller setup_manager.spec)")

    nsis_installer = root / "SpiderManager-1.1.0-NSIS-Setup.exe"
    if nsis_installer.exists():
        print(f"[OK] NSIS Setup:  {nsis_installer} ({nsis_installer.stat().st_size / (1024*1024):.2f} MB)")
    else:
        print("[INFO] NSIS Setup:  Not built (requires NSIS)")

    print("\n" + "=" * 70)
    print("Build complete!")
    print("=" * 70)


if __name__ == "__main__":
    try:
        build_both()
    except KeyboardInterrupt:
        print("\nBuild cancelled by user")
        sys.exit(1)
    except Exception as e:
        print(f"\nBuild failed: {e}")
        sys.exit(1)
