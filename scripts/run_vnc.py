"""
Run Spider Manager inside an Xvfb + Openbox + x11vnc + noVNC desktop session.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib
import importlib.util
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DISPLAY_NUM = os.environ.get("VNC_DISPLAY", ":99")
SCREEN_GEOMETRY = os.environ.get("VNC_GEOMETRY", "1280x800x24")
VNC_PORT = int(os.environ.get("VNC_PORT", "5900"))


def _resolve_web_port() -> int:
    for key in ("VNC_WEB_PORT", "DEFAULT_APP_PORT"):
        val = os.environ.get(key)
        if val:
            return int(val)
    port_val = os.environ.get("PORT")
    nginx_port = os.environ.get("NGINX_PORT")
    if port_val and port_val != nginx_port:
        return int(port_val)
    return 3000


WEB_PORT = _resolve_web_port()
NOVNC_DIR = Path("/usr/share/novnc")


def _wait_for_port(host: str, port: int, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.2)
            if sock.connect_ex((host, port)) == 0:
                return True
        time.sleep(0.1)
    return False


def _wait_for_x_socket(display: str, timeout: float = 10.0) -> bool:
    disp_num = display.lstrip(":").split(".")[0]
    sock_path = Path(f"/tmp/.X11-unix/X{disp_num}")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if sock_path.exists():
            return True
        time.sleep(0.1)
    return False


def _cleanup_stale_x(display: str) -> None:
    disp_num = display.lstrip(":").split(".")[0]
    for path in (Path(f"/tmp/.X{disp_num}-lock"), Path(f"/tmp/.X11-unix/X{disp_num}")):
        try:
            if path.exists():
                path.unlink()
        except OSError:
            pass


def _terminate_stale_processes() -> None:
    """Stop orphaned websockify/Xvfb/x11vnc processes holding our display or ports."""
    my_pid = os.getpid()
    patterns = (
        f"0.0.0.0:{WEB_PORT}",
        f"Xvfb\x00{DISPLAY_NUM}",
        f"-rfbport\x00{VNC_PORT}",
    )
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return
    killed_pids: list[int] = []
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == my_pid:
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes().decode("utf-8", errors="replace")
        except OSError:
            continue
        if any(pat in cmdline for pat in patterns):
            try:
                os.kill(pid, signal.SIGTERM)
                killed_pids.append(pid)
            except OSError:
                pass
    if killed_pids:
        time.sleep(0.4)
        for pid in killed_pids:
            try:
                os.kill(pid, 0)
                os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
            except OSError:
                pass
        time.sleep(0.1)


def _ensure_novnc_index() -> None:
    index_path = NOVNC_DIR / "index.html"
    if NOVNC_DIR.is_dir() and not index_path.exists():
        try:
            index_path.write_text(
                '<!doctype html><html><head><meta charset="utf-8">'
                '<meta http-equiv="refresh" content="0; url=vnc.html?autoconnect=1&resize=scale">'
                "<title>Spider Manager</title></head><body>"
                '<script>location.replace("vnc.html?autoconnect=1&resize=scale");</script>'
                "</body></html>\n",
                encoding="utf-8",
            )
        except OSError:
            pass


def _app_python() -> str:
    venv_py = BASE_DIR / ".venv" / "bin" / "python"
    if venv_py.is_file():
        return str(venv_py)
    return sys.executable


class _ReusableHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def _start_bootstrap_http_server(port: int) -> _ReusableHTTPServer | None:
    """Bind WEB_PORT immediately while cold-container apt/pip setup runs."""

    class _Handler(BaseHTTPRequestHandler):
        def _send_head(self, length: int) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(length))
            self.send_header("Connection", "close")
            self.end_headers()

        def do_HEAD(self) -> None:  # noqa: N802
            self._send_head(0)

        def do_GET(self) -> None:  # noqa: N802
            body = (
                b"<!doctype html><html><head><meta charset='utf-8'>"
                b"<meta http-equiv='refresh' content='3'>"
                b"<title>Spider Manager - Starting</title></head>"
                b"<body style='background:#0d1117;color:#e6edf3;font-family:sans-serif;"
                b"display:flex;align-items:center;justify-content:center;height:100vh;margin:0'>"
                b"<div><h2>Starting Spider Manager desktop session...</h2>"
                b"<p>Installing runtime dependencies, this page will refresh automatically.</p>"
                b"</div></body></html>"
            )
            self._send_head(len(body))
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    try:
        server = _ReusableHTTPServer(("0.0.0.0", port), _Handler)
    except OSError:
        return None
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


_REQUIRED_PY_MODULES = (
    "PyQt6",
    "PyQt6.QtWidgets",
    "qasync",
    "aiohttp",
    "aiofiles",
    "m3u8",
    "yt_dlp",
)


def _has_module(name: str) -> bool:
    """Return True if `name` is importable without raising for missing parent packages."""
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def _needs_runtime_setup() -> bool:
    missing_bins = [b for b in ("websockify", "Xvfb", "openbox", "x11vnc") if not shutil.which(b)]
    need_novnc = not NOVNC_DIR.is_dir()
    missing_py = any(not _has_module(mod) for mod in _REQUIRED_PY_MODULES)
    return bool(missing_bins or need_novnc or missing_py)


def _ensure_runtime_environment() -> None:
    """Install X11/noVNC tools or Python packages if the container was reset."""
    if not _needs_runtime_setup():
        return

    _terminate_stale_processes()
    bootstrap_srv = _start_bootstrap_http_server(WEB_PORT)
    try:
        missing_bins = [
            b for b in ("websockify", "Xvfb", "openbox", "x11vnc") if not shutil.which(b)
        ]
        need_novnc = not NOVNC_DIR.is_dir()
        need_pip = not _has_module("pip")
        if missing_bins or need_novnc or need_pip:
            if shutil.which("apt-get"):
                env = os.environ.copy()
                env["DEBIAN_FRONTEND"] = "noninteractive"
                if shutil.which("dpkg"):
                    subprocess.run(["dpkg", "--configure", "-a"], check=False, env=env)
                apt_lists = Path("/var/lib/apt/lists")
                if not apt_lists.is_dir() or not any(apt_lists.glob("*Packages*")):
                    subprocess.run(["apt-get", "update"], check=False, env=env)
                apt_pkgs = [
                    "xvfb",
                    "openbox",
                    "x11vnc",
                    "novnc",
                    "websockify",
                    "libgl1",
                    "libegl1",
                    "libxkbcommon-x11-0",
                    "libdbus-1-3",
                    "libxcb-cursor0",
                    "libxcb-icccm4",
                    "libxcb-image0",
                    "libxcb-keysyms1",
                    "libxcb-randr0",
                    "libxcb-render-util0",
                    "libxcb-xinerama0",
                    "libxcb-xfixes0",
                    "libfontconfig1",
                ]
                if need_pip:
                    apt_pkgs.append("python3-pip")
                res = subprocess.run(
                    ["apt-get", "install", "-y", "--no-install-recommends", *apt_pkgs],
                    check=False,
                    env=env,
                )
                if res.returncode != 0:
                    subprocess.run(["apt-get", "update"], check=False, env=env)
                    subprocess.run(
                        ["apt-get", "install", "-y", "--no-install-recommends", *apt_pkgs],
                        check=False,
                        env=env,
                    )

                importlib.invalidate_caches()

        py = _app_python()
        req_file = BASE_DIR / "requirements.txt"
        missing_py = any(not _has_module(mod) for mod in _REQUIRED_PY_MODULES)
        if req_file.is_file() and missing_py:
            subprocess.run(
                [
                    py,
                    "-m",
                    "pip",
                    "install",
                    "--break-system-packages",
                    "--disable-pip-version-check",
                    "--no-input",
                    "--no-cache-dir",
                    "-r",
                    str(req_file),
                ],
                check=False,
                cwd=str(BASE_DIR),
            )
            importlib.invalidate_caches()
    finally:
        if bootstrap_srv is not None:
            bootstrap_srv.shutdown()
            bootstrap_srv.server_close()
            time.sleep(0.1)


def main() -> int:
    _ensure_runtime_environment()
    procs: list[subprocess.Popen[bytes]] = []
    stopping = False

    def shutdown(*_args: object) -> None:
        nonlocal stopping
        if stopping:
            return
        stopping = True
        for proc in reversed(procs):
            if proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
        deadline = time.monotonic() + 3.0
        for proc in reversed(procs):
            if proc.poll() is None:
                remaining = max(0.1, deadline - time.monotonic())
                try:
                    proc.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                    except OSError:
                        pass

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    try:
        _terminate_stale_processes()
        # 1. Start websockify/noVNC first so WEB_PORT binds immediately.
        _ensure_novnc_index()
        websockify_cmd = [
            "websockify",
            "--web",
            str(NOVNC_DIR),
            f"0.0.0.0:{WEB_PORT}",
            f"127.0.0.1:{VNC_PORT}",
        ]
        ws_proc = None
        for attempt in range(3):
            candidate = subprocess.Popen(websockify_cmd, cwd=str(BASE_DIR))
            if _wait_for_port("127.0.0.1", WEB_PORT, timeout=6.0) and candidate.poll() is None:
                ws_proc = candidate
                procs.append(ws_proc)
                break
            if candidate.poll() is None:
                candidate.terminate()
            if attempt < 2:
                time.sleep(0.5)
        if ws_proc is None:
            print(f"ERROR: websockify failed to bind port {WEB_PORT}", file=sys.stderr)
            shutdown()
            return 1

        # 2. Start virtual X11 display.
        _cleanup_stale_x(DISPLAY_NUM)
        xvfb_cmd = [
            "Xvfb",
            DISPLAY_NUM,
            "-screen",
            "0",
            SCREEN_GEOMETRY,
            "-ac",
            "+extension",
            "GLX",
            "+render",
            "-noreset",
        ]
        xvfb_proc = subprocess.Popen(xvfb_cmd, cwd=str(BASE_DIR))
        procs.append(xvfb_proc)
        if not _wait_for_x_socket(DISPLAY_NUM, timeout=10.0) or xvfb_proc.poll() is not None:
            print(f"ERROR: Xvfb failed to start on {DISPLAY_NUM}", file=sys.stderr)
            shutdown()
            return 1

        runtime_dir = Path("/tmp/runtime-spider")
        runtime_dir.mkdir(parents=True, exist_ok=True)
        try:
            runtime_dir.chmod(0o700)
        except OSError:
            pass

        x_env = os.environ.copy()
        x_env["DISPLAY"] = DISPLAY_NUM
        x_env["QT_QPA_PLATFORM"] = "xcb"
        x_env["SPIDER_VNC_CHILD"] = "1"
        x_env.setdefault("XDG_RUNTIME_DIR", str(runtime_dir))
        x_env.pop("PORT", None)
        x_env.pop("HOST", None)

        # 3. Start Openbox window manager.
        ob_proc = subprocess.Popen(["openbox"], env=x_env, cwd=str(BASE_DIR))
        procs.append(ob_proc)
        time.sleep(0.3)

        # 4. Start x11vnc bound to localhost (proxied via websockify).
        x11vnc_cmd = [
            "x11vnc",
            "-display",
            DISPLAY_NUM,
            "-rfbport",
            str(VNC_PORT),
            "-listen",
            "127.0.0.1",
            "-forever",
            "-shared",
            "-nopw",
            "-noxdamage",
            "-xrandr",
            "resize",
            "-quiet",
        ]
        vnc_proc = subprocess.Popen(x11vnc_cmd, env=x_env, cwd=str(BASE_DIR))
        procs.append(vnc_proc)
        if not _wait_for_port("127.0.0.1", VNC_PORT, timeout=10.0) or vnc_proc.poll() is not None:
            print(f"ERROR: x11vnc failed to start on port {VNC_PORT}", file=sys.stderr)
            shutdown()
            return 1

        # 5. Launch Spider Manager GUI inside the Xvfb session.
        while not stopping:
            app_proc = subprocess.Popen(
                [_app_python(), str(BASE_DIR / "main.py")],
                env=x_env,
                cwd=str(BASE_DIR),
            )
            procs.append(app_proc)
            code = app_proc.wait()
            procs.remove(app_proc)
            if stopping:
                break
            print(f"Spider Manager exited with code {code}; restarting in 2s...", flush=True)
            time.sleep(2.0)

        return 0
    finally:
        shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
