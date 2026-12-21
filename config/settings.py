"""
User preferences via QSettings (JSON-compatible IniFormat on Windows).
"""

import secrets
import tempfile
from pathlib import Path

from PyQt6.QtCore import QSettings

from config.constants import (
    DEFAULT_CONCURRENT,
    DEFAULT_SEGMENTS,
    DEFAULT_TASK_MAX_RETRIES,
)

_ORG = "SpiderManager"
_APP = "Spider"


def _settings() -> QSettings:
    return QSettings(QSettings.Format.IniFormat, QSettings.Scope.UserScope, _ORG, _APP)


def default_download_dir() -> str:
    return str(Path.home() / "Downloads")


def get_download_directory() -> str:
    s = _settings()
    path = s.value("download_directory", default_download_dir(), type=str)
    return path if path else default_download_dir()


def set_download_directory(path: str) -> None:
    s = _settings()
    s.setValue("download_directory", path)


def get_segment_count() -> int:
    s = _settings()
    n = int(s.value("segment_count", DEFAULT_SEGMENTS))
    return max(1, min(32, n))


def set_segment_count(n: int) -> None:
    _settings().setValue("segment_count", max(1, min(32, n)))


def get_max_concurrent() -> int:
    s = _settings()
    n = int(s.value("max_concurrent", DEFAULT_CONCURRENT))
    return max(1, min(10, n))


def set_max_concurrent(n: int) -> None:
    _settings().setValue("max_concurrent", max(1, min(10, n)))


def get_max_task_retries() -> int:
    s = _settings()
    n = int(s.value("max_task_retries", DEFAULT_TASK_MAX_RETRIES))
    return max(0, min(20, n))


def set_max_task_retries(n: int) -> None:
    _settings().setValue("max_task_retries", max(0, min(20, n)))


def get_speed_limit_kb() -> int:
    s = _settings()
    v = int(s.value("speed_limit_kb", 0))
    return max(0, min(999_999, v))


def set_speed_limit_kb(kb: int) -> None:
    _settings().setValue("speed_limit_kb", max(0, min(999_999, kb)))


def get_scheduler_enabled() -> bool:
    return bool(_settings().value("scheduler_enabled", False))


def set_scheduler_enabled(enabled: bool) -> None:
    _settings().setValue("scheduler_enabled", bool(enabled))


def get_scheduler_start() -> str:
    return _settings().value("scheduler_start", "", type=str) or ""


def set_scheduler_start(value: str) -> None:
    _settings().setValue("scheduler_start", value or "")


def get_scheduler_end() -> str:
    return _settings().value("scheduler_end", "", type=str) or ""


def set_scheduler_end(value: str) -> None:
    _settings().setValue("scheduler_end", value or "")


def get_clipboard_monitor() -> bool:
    return _parse_bool(_settings().value("clipboard_monitor", False), default=False)


def set_clipboard_monitor(enabled: bool) -> None:
    _settings().setValue("clipboard_monitor", bool(enabled))


def get_ui_theme() -> str:
    v = (_settings().value("ui_theme", "dark", type=str) or "dark").lower()
    return v if v in ("dark", "light") else "dark"


def set_ui_theme(theme: str) -> None:
    t = (theme or "dark").lower()
    _settings().setValue("ui_theme", t if t in ("dark", "light") else "dark")


def get_launch_on_startup() -> bool:
    return _parse_bool(_settings().value("launch_on_startup", False), default=False)


def set_launch_on_startup(enabled: bool) -> None:
    _settings().setValue("launch_on_startup", bool(enabled))


def get_start_minimized_to_tray() -> bool:
    return _parse_bool(_settings().value("start_minimized_to_tray", False), default=False)


def set_start_minimized_to_tray(enabled: bool) -> None:
    _settings().setValue("start_minimized_to_tray", bool(enabled))


def get_minimize_to_tray() -> bool:
    return _parse_bool(_settings().value("minimize_to_tray", True), default=True)


def set_minimize_to_tray(enabled: bool) -> None:
    _settings().setValue("minimize_to_tray", bool(enabled))


def get_close_to_tray() -> bool:
    return _parse_bool(_settings().value("close_to_tray", True), default=True)


def set_close_to_tray(enabled: bool) -> None:
    _settings().setValue("close_to_tray", bool(enabled))


def get_show_start_dialog() -> bool:
    return _parse_bool(_settings().value("show_start_dialog", True), default=True)


def set_show_start_dialog(enabled: bool) -> None:
    _settings().setValue("show_start_dialog", bool(enabled))


def get_show_complete_dialog() -> bool:
    return _parse_bool(_settings().value("show_complete_dialog", True), default=True)


def set_show_complete_dialog(enabled: bool) -> None:
    _settings().setValue("show_complete_dialog", bool(enabled))


def get_auto_file_types() -> str:
    return (
        _settings().value(
            "auto_file_types",
            "3GP 7Z AAC ACE AIF ARJ ASF ASPX AVI BIN GZ GZIP IMG ISO LZH M4A M4V MKV MOV MP3 MP4 MPA MPE MPEG MPG MSI MSU OGG OGV PDF RA RAR RM RMVB SEA SIT SITX TAR TAZ TGZ TS VOB WAV WMA WMV Z ZIP",
            type=str,
        )
        or ""
    )


def set_auto_file_types(types: str) -> None:
    _settings().setValue("auto_file_types", types or "")


def get_ignore_sites() -> str:
    return _settings().value("ignore_sites", "", type=str) or ""


def set_ignore_sites(sites: str) -> None:
    _settings().setValue("ignore_sites", sites or "")


def get_temp_directory() -> str:
    temp = _settings().value("temp_directory", "", type=str)
    return temp if temp and Path(temp).exists() else tempfile.gettempdir()


def set_temp_directory(path: str) -> None:
    _settings().setValue("temp_directory", path or "")


_PROXY_MODES = ("none", "system", "manual")


def get_proxy_mode() -> str:
    v = (_settings().value("proxy_mode", "none", type=str) or "none").lower()
    return v if v in _PROXY_MODES else "none"


def set_proxy_mode(mode: str) -> None:
    m = (mode or "none").lower()
    _settings().setValue("proxy_mode", m if m in _PROXY_MODES else "none")


def get_proxy_host() -> str:
    return _settings().value("proxy_host", "", type=str) or ""


def set_proxy_host(host: str) -> None:
    _settings().setValue("proxy_host", host or "")


def get_proxy_port() -> int:
    try:
        v = int(_settings().value("proxy_port", 0))
    except (TypeError, ValueError):
        v = 0
    return max(0, min(65535, v))


def set_proxy_port(port: int) -> None:
    try:
        p = int(port)
    except (TypeError, ValueError):
        p = 0
    _settings().setValue("proxy_port", max(0, min(65535, p)))


def get_proxy_user() -> str:
    return _settings().value("proxy_user", "", type=str) or ""


def set_proxy_user(user: str) -> None:
    _settings().setValue("proxy_user", user or "")


def get_proxy_password() -> str:
    return _settings().value("proxy_password", "", type=str) or ""


def set_proxy_password(password: str) -> None:
    _settings().setValue("proxy_password", password or "")


def get_auto_categorize_enabled() -> bool:
    return bool(_settings().value("auto_categorize_enabled", True))


def set_auto_categorize_enabled(enabled: bool) -> None:
    _settings().setValue("auto_categorize_enabled", bool(enabled))


def get_category_directory(category: str) -> str:
    """Get directory for a specific file category."""
    base_dir = get_download_directory()
    category_dir = _settings().value(f"category_dir_{category}", "", type=str)
    if category_dir and Path(category_dir).exists():
        return category_dir
    return str(Path(base_dir) / category)


def set_category_directory(category: str, path: str) -> None:
    """Set directory for a specific file category."""
    _settings().setValue(f"category_dir_{category}", path or "")


def get_temp_cleanup_enabled() -> bool:
    return bool(_settings().value("temp_cleanup_enabled", True))


def set_temp_cleanup_enabled(enabled: bool) -> None:
    _settings().setValue("temp_cleanup_enabled", bool(enabled))


def get_temp_cleanup_hours() -> int:
    try:
        hours = int(_settings().value("temp_cleanup_hours", 24))
    except (TypeError, ValueError):
        hours = 24
    return max(1, min(168, hours))


def set_temp_cleanup_hours(hours: int) -> None:
    try:
        h = int(hours)
    except (TypeError, ValueError):
        h = 24
    _settings().setValue("temp_cleanup_hours", max(1, min(168, h)))


def get_remembered_directory(category: str) -> str:
    """Get the remembered directory for a specific category."""
    remembered_dir = _settings().value(f"remembered_dir_{category}", "", type=str)
    if remembered_dir and Path(remembered_dir).exists():
        return remembered_dir
    return ""


def set_remembered_directory(category: str, path: str) -> None:
    """Set the remembered directory for a specific category."""
    if path and Path(path).exists():
        _settings().setValue(f"remembered_dir_{category}", path)
    else:
        _settings().setValue(f"remembered_dir_{category}", "")


MAX_RECENT_FILES = 20


def get_recent_files() -> list[str]:
    """Get list of recent file paths."""
    s = _settings()
    recent = s.value("recent_files", [], type=list)
    if not isinstance(recent, list):
        return []
    existing_files = [f for f in recent if Path(f).exists()]
    if len(existing_files) != len(recent):
        set_recent_files(existing_files)
    return existing_files


def set_recent_files(files: list[str]) -> None:
    """Set list of recent file paths."""
    _settings().setValue("recent_files", files[:MAX_RECENT_FILES])


def add_recent_file(file_path: str) -> None:
    """Add a file to the recent files list."""
    if not file_path or not Path(file_path).exists():
        return

    recent = get_recent_files()
    if file_path in recent:
        recent.remove(file_path)
    recent.insert(0, file_path)
    recent = recent[:MAX_RECENT_FILES]
    set_recent_files(recent)


def clear_recent_files_settings() -> None:
    """Clear all recent files from settings."""
    set_recent_files([])


def get_sound_enabled(event: str) -> bool:
    """Check if sound is enabled for a specific event."""
    return bool(_settings().value(f"sound_enabled_{event}", True))


def set_sound_enabled(event: str, enabled: bool) -> None:
    """Enable or disable sound for a specific event."""
    _settings().setValue(f"sound_enabled_{event}", bool(enabled))


def get_sound_path(event: str) -> str:
    """Get the sound file path for a specific event."""
    return _settings().value(f"sound_path_{event}", "", type=str) or ""


def set_sound_path(event: str, path: str) -> None:
    """Set the sound file path for a specific event."""
    _settings().setValue(f"sound_path_{event}", path or "")


def get_master_volume() -> float:
    """Get master volume (0.0 to 1.0)."""
    try:
        vol = float(_settings().value("master_volume", 0.7))
    except (TypeError, ValueError):
        vol = 0.7
    return max(0.0, min(1.0, vol))


def set_master_volume(volume: float) -> None:
    """Set master volume (0.0 to 1.0)."""
    try:
        v = float(volume)
    except (TypeError, ValueError):
        v = 0.7
    _settings().setValue("master_volume", max(0.0, min(1.0, v)))


def get_sound_notifications_enabled() -> bool:
    """Check if sound notifications are globally enabled."""
    return bool(_settings().value("sound_notifications_enabled", True))


def set_sound_notifications_enabled(enabled: bool) -> None:
    """Enable or disable sound notifications globally."""
    _settings().setValue("sound_notifications_enabled", bool(enabled))


def _parse_bool(value, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    s = str(value).strip().lower()
    if s in ("true", "1", "yes", "on"):
        return True
    if s in ("false", "0", "no", "off", ""):
        return False
    return default


DEFAULT_IDENTITY_PRESETS: list[dict] = [
    {
        "name": "Baidu Netdisk",
        "client_profile": "raw",
        "user_agent": "pan.baidu.com",
        "hosts": ["*.pcs.baidu.com"],
        "is_enabled": True,
    },
]


def get_cookies_file() -> str:
    """Get path to Netscape cookies.txt file for yt-dlp/streaming downloads."""
    return _settings().value("cookies_file", "", type=str) or ""


def set_cookies_file(path: str) -> None:
    """Set path to Netscape cookies.txt file for yt-dlp/streaming downloads."""
    _settings().setValue("cookies_file", (path or "").strip())


def get_user_cookie() -> str:
    """Get raw Cookie header string (e.g. from browser DevTools) for yt-dlp/wreq."""
    return _settings().value("user_cookie", "", type=str) or ""


def set_user_cookie(cookie: str) -> None:
    """Set raw Cookie header string for yt-dlp/wreq."""
    _settings().setValue("user_cookie", (cookie or "").strip())


def get_client_profile() -> str:
    """Get wreq browser TLS/HTTP2 emulation profile ('auto', 'raw', family, or exact profile)."""
    v = (_settings().value("client_profile", "auto", type=str) or "auto").strip()
    return v or "auto"


def set_client_profile(profile: str) -> None:
    """Set wreq browser TLS/HTTP2 emulation profile."""
    _settings().setValue("client_profile", (profile or "auto").strip() or "auto")


def get_verify_ssl() -> bool:
    """Whether TLS certificate verification (certifi) is enabled for wreq/yt-dlp."""
    return _parse_bool(_settings().value("verify_ssl", True), default=True)


def set_verify_ssl(enabled: bool) -> None:
    """Enable or disable TLS certificate verification for wreq/yt-dlp."""
    _settings().setValue("verify_ssl", bool(enabled))


def get_use_system_dns() -> bool:
    """Whether wreq should use the OS system DNS resolver."""
    return _parse_bool(_settings().value("use_system_dns", True), default=True)


def set_use_system_dns(enabled: bool) -> None:
    """Enable or disable OS system DNS resolution in wreq."""
    _settings().setValue("use_system_dns", bool(enabled))


def get_identity_presets() -> list[dict]:
    """Get host-specific TLS/User-Agent identity presets."""
    import json

    raw = _settings().value("identity_presets", "", type=str) or ""
    if not raw:
        return [
            dict(item, hosts=list(item.get("hosts") or [])) for item in DEFAULT_IDENTITY_PRESETS
        ]
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            cleaned: list[dict] = []
            for item in parsed:
                if not isinstance(item, dict):
                    continue
                cleaned.append(
                    {
                        "name": str(item.get("name") or ""),
                        "client_profile": str(item.get("client_profile") or "auto"),
                        "user_agent": str(item.get("user_agent") or ""),
                        "hosts": [str(h) for h in (item.get("hosts") or []) if h],
                        "is_enabled": bool(item.get("is_enabled", True)),
                    }
                )
            return cleaned
    except Exception:
        pass
    return [dict(item, hosts=list(item.get("hosts") or [])) for item in DEFAULT_IDENTITY_PRESETS]


def set_identity_presets(presets: list[dict]) -> None:
    """Persist host-specific TLS/User-Agent identity presets."""
    import json

    _settings().setValue("identity_presets", json.dumps(list(presets or [])))


def get_preferred_video_quality() -> str:
    """Get preferred video quality token (best, 2160p, 1080p, 720p, 480p, 360p, audio)."""
    v = (_settings().value("preferred_video_quality", "best", type=str) or "best").strip()
    return v or "best"


def set_preferred_video_quality(quality: str) -> None:
    """Set preferred video quality token."""
    _settings().setValue("preferred_video_quality", (quality or "best").strip())


def get_preferred_video_ext() -> str:
    """Get preferred video container extension (mp4, mkv, webm)."""
    v = (_settings().value("preferred_video_ext", "mp4", type=str) or "mp4").lower().strip()
    return v if v in ("mp4", "mkv", "webm") else "mp4"


def set_preferred_video_ext(ext: str) -> None:
    """Set preferred video container extension."""
    e = (ext or "mp4").lower().strip()
    _settings().setValue("preferred_video_ext", e if e in ("mp4", "mkv", "webm") else "mp4")


def get_embed_subtitles() -> bool:
    """Whether yt-dlp downloads should fetch and embed subtitles."""
    return _parse_bool(_settings().value("embed_subtitles", False), default=False)


def set_embed_subtitles(enabled: bool) -> None:
    """Enable or disable automatic subtitle download/embedding."""
    _settings().setValue("embed_subtitles", bool(enabled))


def get_github_mirror_enabled() -> bool:
    """Whether GitHub mirror acceleration is enabled."""
    return _parse_bool(_settings().value("github_mirror_enabled", False), default=False)


def set_github_mirror_enabled(enabled: bool) -> None:
    """Enable or disable GitHub mirror acceleration."""
    _settings().setValue("github_mirror_enabled", bool(enabled))


def get_github_mirror_url() -> str:
    """Get GitHub mirror base/prefix URL."""
    v = (
        _settings().value("github_mirror_url", "https://gh-proxy.com/", type=str)
        or "https://gh-proxy.com/"
    ).strip()
    return v or "https://gh-proxy.com/"


def set_github_mirror_url(url: str) -> None:
    """Set GitHub mirror base/prefix URL."""
    _settings().setValue("github_mirror_url", (url or "https://gh-proxy.com/").strip())


def get_huggingface_mirror_enabled() -> bool:
    """Whether Hugging Face mirror acceleration is enabled."""
    return _parse_bool(_settings().value("huggingface_mirror_enabled", False), default=False)


def set_huggingface_mirror_enabled(enabled: bool) -> None:
    """Enable or disable Hugging Face mirror acceleration."""
    _settings().setValue("huggingface_mirror_enabled", bool(enabled))


def get_huggingface_mirror_url() -> str:
    """Get Hugging Face mirror base URL."""
    v = (
        _settings().value("huggingface_mirror_url", "https://hf-mirror.com", type=str)
        or "https://hf-mirror.com"
    ).strip()
    return v or "https://hf-mirror.com"


def set_huggingface_mirror_url(url: str) -> None:
    """Set Hugging Face mirror base URL."""
    _settings().setValue("huggingface_mirror_url", (url or "https://hf-mirror.com").strip())


def get_aria2_rpc_enabled() -> bool:
    """Whether the local aria2-compatible JSON-RPC 2.0 server is enabled."""
    return _parse_bool(_settings().value("aria2_rpc_enabled", False), default=False)


def set_aria2_rpc_enabled(enabled: bool) -> None:
    """Enable or disable the aria2 JSON-RPC 2.0 server."""
    _settings().setValue("aria2_rpc_enabled", bool(enabled))


def get_aria2_rpc_port() -> int:
    """Get TCP port for the aria2 JSON-RPC 2.0 server."""
    try:
        p = int(_settings().value("aria2_rpc_port", 6800))
    except (TypeError, ValueError):
        p = 6800
    return max(1024, min(65535, p))


def set_aria2_rpc_port(port: int) -> None:
    """Set TCP port for the aria2 JSON-RPC 2.0 server."""
    try:
        p = int(port)
    except (TypeError, ValueError):
        p = 6800
    _settings().setValue("aria2_rpc_port", max(1024, min(65535, p)))


def get_aria2_rpc_secret() -> str:
    """Get required high-entropy bearer secret token for aria2 JSON-RPC requests."""
    return _settings().value("aria2_rpc_secret", "", type=str) or ""


def set_aria2_rpc_secret(secret: str) -> None:
    """Set bearer secret token for aria2 JSON-RPC requests."""
    _settings().setValue("aria2_rpc_secret", (secret or "").strip())


def generate_aria2_rpc_secret() -> str:
    """Generate a high-entropy URL-safe secret token for the aria2 RPC server."""
    return secrets.token_urlsafe(24)


def get_aria2_rpc_allowed_origins() -> list[str]:
    """Get explicitly allowed CORS origins (e.g., chrome-extension://<id>) for aria2 RPC."""
    import json

    raw = (_settings().value("aria2_rpc_allowed_origins", "", type=str) or "").strip()
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(item).strip() for item in parsed if str(item).strip()]
    except Exception:
        pass
    return [part.strip() for part in raw.replace("\n", ",").split(",") if part.strip()]


def set_aria2_rpc_allowed_origins(origins: list[str] | str) -> None:
    """Persist explicitly allowed CORS origins for the aria2 RPC listener."""
    import json

    if isinstance(origins, str):
        items = [part.strip() for part in origins.replace("\n", ",").split(",") if part.strip()]
    else:
        items = [str(part).strip() for part in (origins or []) if str(part).strip()]
    _settings().setValue("aria2_rpc_allowed_origins", json.dumps(items))


def get_ed2k_web_gateway() -> str:
    """Get optional eD2k HTTP gateway URL template."""
    return _settings().value("ed2k_web_gateway", "", type=str) or ""


def set_ed2k_web_gateway(template: str) -> None:
    """Set optional eD2k HTTP gateway URL template."""
    _settings().setValue("ed2k_web_gateway", (template or "").strip())


def get_zero_merge_direct() -> bool:
    """Whether segmented direct downloads write directly by file offset (no .part merge)."""
    return _parse_bool(_settings().value("zero_merge_direct", False), default=False)


def set_zero_merge_direct(enabled: bool) -> None:
    """Enable or disable zero-merge direct offset writing."""
    _settings().setValue("zero_merge_direct", bool(enabled))


def get_github_adapter_enabled() -> bool:
    """Whether the GitHub web/release/LFS provider adapter is enabled."""
    return _parse_bool(_settings().value("github_adapter_enabled", True), default=True)


def set_github_adapter_enabled(enabled: bool) -> None:
    """Enable or disable the optional GitHub provider adapter."""
    _settings().setValue("github_adapter_enabled", bool(enabled))


def get_settings() -> dict:
    """Get all settings as a dictionary for plugin compatibility."""
    return {
        "download_path": get_download_directory(),
        "preferred_video_ext": get_preferred_video_ext(),
        "preferred_quality": get_preferred_video_quality(),
        "embed_subtitles": get_embed_subtitles(),
        "write_thumbnail": False,
        "cookies_file": get_cookies_file(),
        "user_cookie": get_user_cookie(),
        "client_profile": get_client_profile(),
        "verify_ssl": get_verify_ssl(),
        "use_system_dns": get_use_system_dns(),
        "identity_presets": get_identity_presets(),
        "max_concurrent_fragments": 4,
        "stream_segment_timeout": 30.0,
        "prefer_native_hls": False,
        "hls_use_mpegts": True,
        "dash_prefer_audio_lang": "en",
        "ffmpeg_path": "",
        "stream_retry_count": 3,
        "github_mirror_enabled": get_github_mirror_enabled(),
        "github_mirror_url": get_github_mirror_url(),
        "huggingface_mirror_enabled": get_huggingface_mirror_enabled(),
        "huggingface_mirror_url": get_huggingface_mirror_url(),
        "aria2_rpc_enabled": get_aria2_rpc_enabled(),
        "aria2_rpc_port": get_aria2_rpc_port(),
        "aria2_rpc_secret": get_aria2_rpc_secret(),
        "aria2_rpc_allowed_origins": get_aria2_rpc_allowed_origins(),
        "ed2k_web_gateway": get_ed2k_web_gateway(),
        "zero_merge_direct": get_zero_merge_direct(),
        "github_adapter_enabled": get_github_adapter_enabled(),
        "launch_on_startup": get_launch_on_startup(),
        "start_minimized_to_tray": get_start_minimized_to_tray(),
        "minimize_to_tray": get_minimize_to_tray(),
        "close_to_tray": get_close_to_tray(),
    }
