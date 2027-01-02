"""
Switch the browser native-messaging host between the deployed app and the
dev/source checkout on the same machine.

Usage:
    python scripts/native_host_link.py status
    python scripts/native_host_link.py dev      # extension -> dev app (port 19998)
    python scripts/native_host_link.py prod     # extension -> deployed app (port 19999)

Manifests live in %LOCALAPPDATA%\\SpiderManager\\NativeMessaging so no admin
rights are needed. The browser only reads the registry value, so restart the
browser (or reload the extension) after switching.
"""

from __future__ import annotations

import json
import os
import sys
from importlib import import_module
from pathlib import Path
from typing import Any, cast

HOST_NAME = "com.spidermanager.bridge"
REPO_ROOT = Path(__file__).resolve().parent.parent

MANIFEST_DIR = (
    Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    / "SpiderManager"
    / "NativeMessaging"
)

HOSTS = {
    "dev": REPO_ROOT / "host_wrapper.bat",
    "prod": Path(r"C:\\Program Files\\Spider Manager\\host_wrapper.bat"),
}

ORIGINS = [
    "chrome-extension://lbampahbmaohjdjblbligfadnlcnpamk/",
    "chrome-extension://hbplanmncgfdccnogmhkckfoffnjfjje/",
    "chrome-extension://cmcnkkdahkeilbaacamplefpmmfekddh/",
    "chrome-extension://eikhgepojebokcbcjgdecjgagekgjage/",
    "chrome-extension://hlodigcdclpkhahckihhggoogofljjif/",
]

FIREFOX_EXTS = [
    "spidermanager@spidermanager.app",
    "{e7f4a21c-6c9f-4e43-8a74-5e2e033c7c88}",
]

BROWSERS = {
    "chrome": r"Software\\Google\\Chrome\\NativeMessagingHosts",
    "edge": r"Software\\Microsoft\\Edge\\NativeMessagingHosts",
    "chromium": r"Software\\Chromium\\NativeMessagingHosts",
    "firefox": r"Software\\Mozilla\\NativeMessagingHosts",
}


def _manifest_paths(mode: str) -> dict[str, Path]:
    suffix = "" if mode == "prod" else ".dev"
    return {
        "chrome": MANIFEST_DIR / f"{HOST_NAME}{suffix}.chrome.json",
        "firefox": MANIFEST_DIR / f"{HOST_NAME}{suffix}.firefox.json",
    }


def _write_manifests(mode: str) -> dict[str, Path]:
    host = str(HOSTS[mode])
    paths = _manifest_paths(mode)
    MANIFEST_DIR.mkdir(parents=True, exist_ok=True)

    chrome = {
        "name": HOST_NAME,
        "description": "Spider Manager Native Messaging Host",
        "path": host,
        "type": "stdio",
        "allowed_origins": ORIGINS,
    }
    firefox = {
        "name": HOST_NAME,
        "description": "Spider Manager Native Messaging Host",
        "path": host,
        "type": "stdio",
        "allowed_extensions": FIREFOX_EXTS,
    }
    paths["chrome"].write_text(json.dumps(chrome, indent=2) + "\\n", encoding="utf-8")
    paths["firefox"].write_text(json.dumps(firefox, indent=2) + "\\n", encoding="utf-8")
    return paths


def _set_registry(browser_key: str, manifest: Path) -> None:
    winreg = cast(Any, import_module("winreg"))
    key_path = rf"{BROWSERS[browser_key]}\\{HOST_NAME}"
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path) as key:
        winreg.SetValueEx(key, "", 0, winreg.REG_SZ, str(manifest))


def _current_manifest(browser_key: str) -> str | None:
    winreg = cast(Any, import_module("winreg"))
    key_path = rf"{BROWSERS[browser_key]}\\{HOST_NAME}"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            value, _ = winreg.QueryValueEx(key, "")
            return str(value)
    except OSError:
        return None


def _detect_mode(manifest_path: str | None) -> str:
    if not manifest_path:
        return "unknown"
    p = Path(manifest_path)
    if ".dev." in p.name:
        return "dev"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        host = str(data.get("path", ""))
    except Exception:
        return "unknown"
    if host == str(HOSTS["dev"]):
        return "dev"
    if host == str(HOSTS["prod"]):
        return "prod"
    return "unknown"


def switch(mode: str) -> int:
    if mode == "status":
        return status()
    if mode not in HOSTS:
        print(f"Unknown mode '{mode}'. Use: dev | prod | status")
        return 2

    paths = _write_manifests(mode)
    for browser in ("chrome", "edge", "chromium"):
        _set_registry(browser, paths["chrome"])
    _set_registry("firefox", paths["firefox"])

    print(f"Native messaging host -> {mode.upper()} ({HOSTS[mode]})")
    print("Port: 19998 (dev) / 19999 (prod) is resolved by the host process.")
    print("Restart the browser or reload the extension for the change to take effect.")
    return 0


def status() -> int:
    modes = {}
    for browser in BROWSERS:
        modes[browser] = _detect_mode(_current_manifest(browser))
    print("Native messaging host status:")
    for browser, mode in modes.items():
        print(f"  {browser:<9} -> {mode}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    mode = args[0].lower() if args else "status"
    return switch(mode)


if __name__ == "__main__":
    raise SystemExit(main())
