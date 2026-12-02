#!/usr/bin/env sh
# Spider Manager Cross-Platform Installer & Uninstaller Script
# Modeled on XiaoYouChR/Ghost-Downloader-3 (scripts/install.sh)
#
# Usage:
#   sh scripts/install.sh [options]
#
# Options:
#   --gui            Launch the PyQt6 GUI Setup / Uninstall wizard
#   --uninstall      Uninstall Spider Manager cleanly
#   --dir PATH       Custom installation directory (default: ~/.local/opt/spider-manager)
#   --version VER    Install specific version (default: latest)
#   --source SOURCE  Download source (github, default: github)
#   --no-desktop     Skip desktop shortcut and .desktop menu creation

set -eu

REPO="yourusername/spider-manager"
APP_NAME="Spider Manager"
INSTALL_DIR="${HOME}/.local/opt/spider-manager"
BIN_LINK="${HOME}/.local/bin/spider-manager"
DESKTOP_FILE="${HOME}/.local/share/applications/spider-manager.desktop"
UNINSTALL_DESKTOP_FILE="${HOME}/.local/share/applications/spider-manager-uninstall.desktop"
DESKTOP_SHORTCUT="${HOME}/Desktop/spider-manager.desktop"
ICON_DEST="${HOME}/.local/share/icons/hicolor/scalable/apps/spider-manager.svg"
VERSION="latest"
SOURCE="github"
UNINSTALL=0
LAUNCH_GUI=0
NO_DESKTOP=0

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PROJECT_ROOT=$(CDPATH= cd -- "${SCRIPT_DIR}/.." && pwd)

while [ "$#" -gt 0 ]; do
  case "$1" in
    --gui)
      LAUNCH_GUI=1
      shift
      ;;
    --uninstall)
      UNINSTALL=1
      shift
      ;;
    --dir)
      INSTALL_DIR="$2"
      shift 2
      ;;
    --version)
      VERSION="$2"
      shift 2
      ;;
    --source)
      SOURCE="$2"
      shift 2
      ;;
    --no-desktop)
      NO_DESKTOP=1
      shift
      ;;
    -h|--help)
      sed -n '2,15p' "$0"
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 1
      ;;
  esac
done

if [ "${LAUNCH_GUI}" -eq 1 ]; then
  if [ "${UNINSTALL}" -eq 1 ]; then
    exec python3 "${PROJECT_ROOT}/main.py" --uninstall
  else
    exec python3 "${PROJECT_ROOT}/main.py" --install
  fi
fi

if [ "${UNINSTALL}" -eq 1 ]; then
  echo "Uninstalling ${APP_NAME}..."
  if [ -f "${PROJECT_ROOT}/main.py" ] && command -v python3 >/dev/null 2>&1; then
    python3 - <<PY
from pathlib import Path
from core.system_installer import SystemInstaller
res = SystemInstaller().uninstall(keep_user_data=True)
print(res.message)
PY
  else
    rm -f "${BIN_LINK}" "${DESKTOP_FILE}" "${UNINSTALL_DESKTOP_FILE}" "${DESKTOP_SHORTCUT}" "${ICON_DEST}"
    rm -rf "${INSTALL_DIR}"
    if command -v update-desktop-database >/dev/null 2>&1; then
      update-desktop-database "${HOME}/.local/share/applications" >/dev/null 2>&1 || true
    fi
    echo "Removed ${APP_NAME} files and shortcuts."
  fi
  exit 0
fi

echo "Installing ${APP_NAME} to ${INSTALL_DIR}..."
if [ -f "${PROJECT_ROOT}/main.py" ] && command -v python3 >/dev/null 2>&1; then
  DESKTOP_ARG="${NO_DESKTOP}" INSTALL_TARGET="${INSTALL_DIR}" python3 - <<PY
import os
from pathlib import Path
from core.system_installer import InstallOptions, SystemInstaller

installer = SystemInstaller()
no_desk = os.environ.get("DESKTOP_ARG", "0") == "1"
opts = InstallOptions(
    install_dir=Path(os.environ["INSTALL_TARGET"]),
    create_desktop_shortcut=not no_desk,
    create_menu_entry=not no_desk,
    register_protocols=True,
    install_browser_host=True,
    add_to_path=True,
)
res = installer.install(opts)
print(res.message)
if not res.success:
    raise SystemExit(1)
PY
  exit 0
fi

OS_NAME=$(uname -s)
ARCH_NAME=$(uname -m)
case "${ARCH_NAME}" in
  x86_64|amd64) ARCH="x86_64" ;;
  arm64|aarch64) ARCH="arm64" ;;
  *) echo "Unsupported architecture: ${ARCH_NAME}" >&2; exit 1 ;;
esac

if [ "${OS_NAME}" != "Linux" ]; then
  echo "Remote release installer supports Linux; use Setup.exe (Windows) or .dmg (macOS) for desktop packages." >&2
  exit 1
fi

TMP_ARCHIVE=$(mktemp /tmp/spider-manager-XXXXXX.tar.xz)
trap 'rm -f "${TMP_ARCHIVE}"' EXIT

if [ "${VERSION}" = "latest" ]; then
  DL_URL="https://github.com/${REPO}/releases/latest/download/SpiderManager-Linux-${ARCH}.tar.xz"
else
  DL_URL="https://github.com/${REPO}/releases/download/v${VERSION}/SpiderManager-v${VERSION}-Linux-${ARCH}.tar.xz"
fi

echo "Downloading ${DL_URL} (source=${SOURCE})..."
curl -fsSL "${DL_URL}" -o "${TMP_ARCHIVE}"
mkdir -p "${INSTALL_DIR}"
tar -xJf "${TMP_ARCHIVE}" -C "${INSTALL_DIR}" --strip-components=1
mkdir -p "$(dirname "${BIN_LINK}")"
ln -sf "${INSTALL_DIR}/SpiderManager" "${BIN_LINK}"
echo "Installed ${APP_NAME} to ${INSTALL_DIR}"
