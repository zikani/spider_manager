"""
Automated Windows Nuitka + Inno Setup build wrapper for Spider Manager.
Run with: python scripts/build_windows.py
"""

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.deploy import deploy  # noqa: E402


def build_windows() -> None:
    rc = deploy(["--platform", "windows", "--package", "--clean"])
    if rc != 0:
        raise RuntimeError(f"Windows Nuitka + Inno Setup build exited with code {rc}")


if __name__ == "__main__":
    build_windows()
