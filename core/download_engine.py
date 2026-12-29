"""
Spider Manager — Download Engine  v3.0
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
v3 improvements over the original:

STREAMING  (the main gap fixed)
  • DownloadMode-aware dispatch: DIRECT | STREAM_HLS | STREAM_DASH | YTDLP | BLOB
  • HLS download: fetches master → variant playlist → parallel segment download
    with per-segment retry, AES-128 decryption, and ffmpeg mux to .mp4
  • DASH download: fetches MPD → selects best video + audio → downloads both
    track sets in parallel → ffmpeg mux to .mp4
  • YTDLP download: subprocess wrapper around yt-dlp, real-time progress
    parsed from its JSON output lines
  • Blob URL fallback: routes to yt-dlp via page URL

DIRECT DOWNLOAD (significantly improved)
  • Adaptive segment count: small files → 1 seg, large files → up to N
  • Minimum segment size guard (1 MB) — stops micro-segment overhead
  • Chunk-level speed measurement with exponential moving average
  • Correct resume: re-reads existing .partN size before setting Range header
  • set_speed_limit() now works — SpeedLimiter is updated live per-task
  • Stale session detection: reconnects if server resets connection mid-download

INTEGRITY
  • Optional SHA-256 / MD5 checksum verification after merge
  • File-size mismatch raises a real error (was only a warning before)
  • Segment ordering enforced even if gather() completes out of order

FFMPEG
  • ffmpeg_merge_hls() / ffmpeg_merge_dash() — async subprocess helpers
  • ffmpeg binary auto-discovered (PATH → bundled → common system paths)
  • stderr captured and logged at DEBUG level; fatal errors raised

CONCURRENCY / LIFECYCLE
  • _active_tasks dict replaces _run_tasks — tracks Task + DownloadTask
  • pause() drains in-flight segments cleanly before returning
  • cancel() removes temp files for stream segments too
  • close() cancels all in-flight tasks before closing the session
  • DownloadEngine is usable as an async context manager

DIAGNOSTICS
  • probe() falls back from HEAD to GET+cancel when server rejects HEAD
  • DownloadTask.stats property — snapshot dict for UI / queue manager
  • Speed EMA window configurable; separate last-second peak speed tracked
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urljoin, urlparse

import aiofiles
import aiofiles.os
import aiohttp

from config.constants import (
    CONNECTION_TIMEOUT,
    DEFAULT_RETRY_COUNT,
    DEFAULT_SEGMENTS,
    READ_TIMEOUT,
    RETRY_DELAY,
    DownloadState,
)
from core.acquisition import (
    AcquisitionContext,
    AcquisitionError,
    AcquisitionResult,
    FailureCategory,
    HTMLInsteadOfFileError,
    classify_html_response_error,
    get_acquisition_registry,
    is_retryable_error,
)
from core.github_adapter import (
    GitHubAdapterError,
    classify_github_http_error,
    classify_github_url,
    is_github_provider_url,
    parse_lfs_pointer,
    resolve_github_probe_url,
    resolve_lfs_download,
)
from core.protocol_handler import (
    SandboxResourceError,
    UnsupportedProtocolError,
    get_protocol_registry,
    is_sandbox_url,
    register_default_handlers,
    sandbox_explanation_message,
)
from core.speed_limiter import SpeedLimiter
from utils.file_utils import sanitize_filename
from utils.logger import get_logger
from utils.network_utils import current_proxy
from utils.security import (
    build_origin_headers,
    redact_text,
    redact_url,
    resolve_redirect_url,
    sanitize_outbound_headers,
)
from utils.url_parser import extract_filename

try:
    import m3u8  # type: ignore[import-untyped]

    M3U8_AVAILABLE = True
except ImportError:
    m3u8 = None  # type: ignore[assignment]
    M3U8_AVAILABLE = False

try:
    from plugins.wreq_client import (
        WREQ_AVAILABLE,
        WreqPermanentError,
        match_identity_preset,
        wreq_fetch_bytes,
        wreq_fetch_text,
        wreq_probe,
        wreq_stream_download,
    )
except Exception:
    WREQ_AVAILABLE = False
    WreqPermanentError = RuntimeError  # type: ignore[misc,assignment]

    def match_identity_preset(preset: Any = None, *args: Any, **kwargs: Any) -> Any:  # type: ignore[misc]
        return None

    wreq_stream_download = None  # type: ignore[assignment]

log = get_logger(__name__)


CHUNK_SIZE = 131_072
MIN_SEGMENT_BYTES = 1_048_576
SPEED_EMA_ALPHA = 0.25
HLS_SEGMENT_TIMEOUT = 30.0
FFMPEG_TIMEOUT = 3_600
MAX_HLS_VARIANTS = 32
PROBE_FALLBACK_BYTES = 16_384


class AuthenticationRequiredError(RuntimeError):
    """Non-retryable error raised when a server requires authorization (HTTP 401)."""

    def __init__(self, message: str, *, status: int = 401, retryable: bool = False) -> None:
        super().__init__(redact_text(message))
        self.status = int(status or 401)
        self.retryable = bool(retryable)


class _SafeResponseContext:
    """
    Async context manager executing HTTP requests hop-by-hop with strict
    cross-origin credential stripping and per-URL structured cookie scoping.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        method: str,
        url: str,
        *,
        headers: Mapping[str, Any] | None = None,
        initial_url: str = "",
        cookie_records: Sequence[Mapping[str, Any]] | None = None,
        allowed_auth_origins: Iterable[tuple[str, str, int]] | None = None,
        max_redirects: int = 10,
        **kwargs: Any,
    ) -> None:
        self._session = session
        self._method = method.lower()
        self._url = url
        self._headers = headers
        self._initial_url = initial_url or url
        self._cookie_records = cookie_records
        self._allowed_auth_origins = allowed_auth_origins
        self._max_redirects = max_redirects
        self._kwargs = dict(kwargs)
        self._kwargs.pop("allow_redirects", None)
        self._active_cm: Any = None
        self.final_url: str = url

    async def __aenter__(self) -> Any:
        current_url = self._url
        method_name = self._method
        for _ in range(self._max_redirects + 1):
            if is_sandbox_url(current_url):
                raise SandboxResourceError(sandbox_explanation_message(current_url))
            hop_headers = build_origin_headers(
                self._headers,
                current_url,
                initial_url=self._initial_url,
                cookie_records=self._cookie_records,
                allowed_auth_origins=self._allowed_auth_origins,
            )
            fn = (
                getattr(self._session, method_name, None)
                if method_name in ("get", "head")
                else None
            )
            if fn is None:
                cm = self._session.request(
                    method_name.upper(),
                    current_url,
                    headers=hop_headers,
                    allow_redirects=False,
                    **self._kwargs,
                )
            else:
                cm = fn(
                    current_url,
                    headers=hop_headers,
                    allow_redirects=False,
                    **self._kwargs,
                )
            resp = await cm.__aenter__()
            status = getattr(resp, "status", None)
            if isinstance(status, int) and status in (301, 302, 303, 307, 308):
                resp_hdrs = getattr(resp, "headers", None) or {}
                loc = ""
                if isinstance(resp_hdrs, Mapping) or hasattr(resp_hdrs, "get"):
                    loc = resp_hdrs.get("Location") or resp_hdrs.get("location") or ""
                await cm.__aexit__(None, None, None)
                if isinstance(loc, str) and loc.strip():
                    next_url = resolve_redirect_url(current_url, loc)
                    if not next_url:
                        raise aiohttp.ClientResponseError(
                            request_info=getattr(resp, "request_info", None),  # type: ignore[arg-type]
                            history=getattr(resp, "history", ()),
                            status=status,
                            message="Redirect resolved to empty URL",
                        )
                    current_url = next_url
                    if status == 303 and method_name != "head":
                        method_name = "get"
                    continue
                raise aiohttp.ClientResponseError(
                    request_info=getattr(resp, "request_info", None),  # type: ignore[arg-type]
                    history=getattr(resp, "history", ()),
                    status=status,
                    message="Redirect missing Location header",
                )

            self._active_cm = cm
            resp_url = getattr(resp, "url", None)
            if isinstance(resp_url, str) and resp_url:
                self.final_url = resp_url
            elif resp_url is not None and type(resp_url).__name__ == "URL":
                self.final_url = str(resp_url)
            else:
                self.final_url = current_url
            return resp

        raise aiohttp.TooManyRedirects(
            request_info=None,  # type: ignore[arg-type]
            history=(),
        )

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
        if self._active_cm is not None:
            cm = self._active_cm
            self._active_cm = None
            return await cm.__aexit__(exc_type, exc, tb)
        return False


class RangeResumeError(RuntimeError):
    """Structured error raised when HTTP 416 or range validation detects stale offset or changed file."""

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        status: int = 416,
        seg_index: int = 0,
        local_offset: int = 0,
        expected_bytes: int = 0,
        task_total_size: int = 0,
        remote_total_size: int | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.status = status
        self.seg_index = seg_index
        self.local_offset = local_offset
        self.expected_bytes = expected_bytes
        self.task_total_size = task_total_size
        self.remote_total_size = remote_total_size


@dataclass
class DownloadSegment:
    """One byte-range segment of a direct (non-streaming) download."""

    index: int
    start: int
    end: int
    downloaded: int = 0
    temp_path: str = ""
    complete: bool = False

    @property
    def expected_bytes(self) -> int:
        return self.end - self.start + 1 if self.end > 0 else 0

    @property
    def remaining_bytes(self) -> int:
        return max(0, self.expected_bytes - self.downloaded)


@dataclass
class StreamSegment:
    """One fragment in an HLS or DASH stream."""

    url: str
    index: int = 0
    duration_sec: float = 0.0
    temp_path: str = ""
    complete: bool = False
    key_url: str = ""
    key_iv: str = ""
    byterange_start: int = 0
    byterange_length: int = 0
    media_sequence: int = 0
    init_url: str = ""
    init_byterange_start: int = 0
    init_byterange_length: int = 0


@dataclass
class DownloadTask:
    """
    Complete descriptor for one download job.

    New fields vs original:
      download_mode     — 'direct' | 'stream_hls' | 'stream_dash' | 'ytdlp' | 'blob'
      stream_manifest_url — the .m3u8 / .mpd URL
      stream_type       — 'hls' | 'dash' | ''
      stream_segments   — list[StreamSegment] built during HLS/DASH planning
      expected_checksum — 'sha256:<hex>' or 'md5:<hex>' (optional)
      peak_speed        — highest 1-second throughput seen so far
    """

    id: str
    url: str
    filename: str
    save_path: str

    total_size: int = 0
    downloaded: int = 0
    segments: list[DownloadSegment] = field(default_factory=list)

    download_mode: str = "direct"
    stream_manifest_url: str = ""
    stream_type: str = ""
    stream_segments: list[StreamSegment] = field(default_factory=list)
    stream_duration_sec: float = 0.0
    is_live: bool = False
    preferred_quality: str = ""
    selected_format_id: str = ""
    secondary_url: str = ""
    secondary_headers: dict = field(default_factory=dict)
    stream_expires_at: float = 0.0
    source_user_agent: str = ""
    source_url: str = ""
    client_profile: str = ""
    original_url: str = ""
    clip_start: str = ""
    clip_end: str = ""
    subtitle_langs: str = ""
    embed_subtitles: Optional[bool] = None
    subtitles: list[dict[str, Any]] = field(default_factory=list)
    zero_merge: Optional[bool] = None
    ftp_options: dict = field(default_factory=dict)
    stop_live_requested: bool = False

    torrent_info_hash: str = ""
    torrent_peers: int = 0
    torrent_seeds: int = 0
    torrent_upload_rate: float = 0.0
    torrent_uploaded: int = 0
    torrent_ratio: float = 0.0
    torrent_status_text: str = ""
    torrent_files: list[dict] = field(default_factory=list)
    torrent_trackers: list[str] = field(default_factory=list)
    torrent_selected_files: list[int] = field(default_factory=list)

    state: str = DownloadState.QUEUED
    speed: float = 0.0
    peak_speed: float = 0.0
    eta: int = 0
    error: str = ""
    failure_category: str = ""
    retry_count: int = 0
    retry_not_before: float = field(default=0.0, repr=False)

    expected_checksum: str = ""
    accepts_ranges: bool = True

    category: str = "Other"
    referrer: str = ""
    headers: dict = field(default_factory=dict)
    cookie_records: list[dict[str, Any]] = field(default_factory=list, repr=False)
    staged_blob_path: str = field(default="", repr=False)

    created_at: float = field(default_factory=time.time)
    started_at: Optional[float] = None
    completed_at: Optional[float] = None

    progress_callback: Optional[Callable] = None
    state_callback: Optional[Callable] = None

    _last_progress_time: float = field(default_factory=time.time)
    _range_state: dict = field(default_factory=lambda: {"broken": False, "keeper": -1}, repr=False)
    _plugin_name: str = field(default="", repr=False)
    _protocol: str = field(default="", repr=False)
    _lfs_resolved: bool = field(default=False, repr=False)

    @property
    def supports_resume(self) -> bool:
        """Backward-compatible alias for UI dialogs inspecting task resume capability."""
        return self.accepts_ranges

    @property
    def progress(self) -> float:
        """0–100 % completion."""
        if self.state == DownloadState.COMPLETED:
            return 100.0
        if self.download_mode in ("stream_hls", "stream_dash") and self.stream_segments:
            total = len(self.stream_segments)
            done = sum(1 for s in self.stream_segments if s.complete)
            return round(done / total * 100, 2)
        if self.total_size == 0:
            return 0.0
        return round(min(self.downloaded / self.total_size * 100, 100.0), 2)

    @property
    def full_path(self) -> str:
        return os.path.join(self.save_path, self.filename)

    @property
    def elapsed(self) -> float:
        """Seconds since download started (0 if not yet started)."""
        if self.started_at is None:
            return 0.0
        end = self.completed_at or time.time()
        return end - self.started_at

    @property
    def stats(self) -> dict:
        """Snapshot dict for UI / queue-manager polling."""
        return {
            "id": self.id,
            "filename": self.filename,
            "state": self.state,
            "progress": self.progress,
            "speed": self.speed,
            "peak_speed": self.peak_speed,
            "eta": self.eta,
            "downloaded": self.downloaded,
            "total_size": self.total_size,
            "elapsed": round(self.elapsed, 1),
            "download_mode": self.download_mode,
            "error": self.error,
            "retry_count": self.retry_count,
        }

    def _fire_progress(self):
        """Throttled progress callback - max 10 calls per second."""
        if not self.progress_callback:
            return

        now = time.time()
        # Throttle to max 10 calls per second (100ms minimum interval)
        if now - self._last_progress_time < 0.1:
            return

        self._last_progress_time = now
        try:
            self.progress_callback(self)
        except (TypeError, ValueError, RuntimeError):
            pass

    def _fire_state(self):
        if self.state_callback:
            try:
                self.state_callback(self)
            except (TypeError, ValueError, RuntimeError):
                pass


def _find_ffmpeg() -> str:
    """Locate the ffmpeg binary. Returns path or 'ffmpeg' (relies on PATH)."""
    try:
        from config.settings import get_settings

        cfg_path = get_settings().get("ffmpeg_path", "")
        if cfg_path and os.path.isfile(cfg_path):
            return cfg_path
    except (ImportError, KeyError, AttributeError):
        pass

    found = shutil.which("ffmpeg")
    if found:
        return found

    candidates = [
        "/usr/bin/ffmpeg",
        "/usr/local/bin/ffmpeg",
        r"C:\ffmpeg\bin\ffmpeg.exe",
        r"C:\Program Files\ffmpeg\bin\ffmpeg.exe",
    ]
    for c in candidates:
        if os.path.isfile(c):
            return c

    return "ffmpeg"


async def _ffmpeg_run(args: list[str], description: str = "ffmpeg") -> None:
    """
    Run an ffmpeg command asynchronously.
    Raises RuntimeError on non-zero exit.
    """
    cmd = [_find_ffmpeg()] + args
    log.debug("[ffmpeg] %s: %s", description, " ".join(cmd))

    if sys.platform == "win32":
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            startupinfo=startupinfo,
        )
    else:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

    try:
        _stdout, stderr = await asyncio.wait_for(proc.communicate(), FFMPEG_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        raise RuntimeError(f"ffmpeg timed out after {FFMPEG_TIMEOUT}s for {description}")

    if proc.returncode != 0:
        err_text = stderr.decode(errors="replace")[-2000:]
        raise RuntimeError(f"ffmpeg failed (exit {proc.returncode}) for {description}:\n{err_text}")
    log.debug("[ffmpeg] %s finished OK", description)


async def ffmpeg_concat_segments(
    segment_paths: list[str],
    output_path: str,
    task_filename: str = "",
) -> None:
    """
    Mux a list of raw .ts / .fmp4 segment files into a single .mp4
    using ffmpeg concat demuxer.
    """
    list_fd, list_path = tempfile.mkstemp(suffix=".txt", prefix="spider_concat_")
    try:
        with os.fdopen(list_fd, "w", encoding="utf-8") as f:
            for p in segment_paths:
                escaped = p.replace("\\", "/").replace("'", "'\\''")
                f.write(f"file '{escaped}'\n")

        await _ffmpeg_run(
            [
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                list_path,
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                output_path,
            ],
            description=f"concat→{os.path.basename(output_path)}",
        )
    finally:
        try:
            os.remove(list_path)
        except OSError:
            pass


async def ffmpeg_merge_av_tracks(
    video_path: str,
    audio_path: str,
    output_path: str,
) -> None:
    """Mux separate video and audio tracks (DASH) into one .mp4."""
    await _ffmpeg_run(
        [
            "-y",
            "-i",
            video_path,
            "-i",
            audio_path,
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            output_path,
        ],
        description=f"merge-av→{os.path.basename(output_path)}",
    )


async def ffmpeg_remux_url(
    manifest_url: str,
    output_path: str,
    headers: dict | None = None,
    proxy: str | None = None,
) -> None:
    """
    Ask ffmpeg to pull and mux a remote HLS/DASH manifest directly.
    Used as a fallback when segment-level download fails.
    """
    header_lines: list[str] = []
    for key, value in (headers or {}).items():
        if not isinstance(value, (str, int, float)):
            continue
        kl = key.lower()
        if kl in ("host", "content-length", "range") or kl.startswith("response-"):
            continue
        header_lines.append(f"{key}: {value}")

    extra_args: list[str] = []
    if header_lines:
        extra_args += ["-headers", "\r\n".join(header_lines) + "\r\n"]
    if proxy:
        extra_args += ["-http_proxy", proxy]

    await _ffmpeg_run(
        extra_args
        + [
            "-y",
            "-i",
            manifest_url,
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            output_path,
        ],
        description=f"remux→{os.path.basename(output_path)}",
    )


def _verify_checksum(file_path: str, expected: str) -> None:
    """
    Verify file against expected checksum.

    Args:
        file_path: Path to the completed file.
        expected:  'sha256:<hexdigest>' or 'md5:<hexdigest>'

    Raises:
        ValueError if checksum does not match.
        ValueError if algorithm is unsupported.
    """
    if not expected:
        return

    parts = expected.split(":", 1)
    if len(parts) != 2:
        log.warning("Invalid checksum format '%s' — skipping verification", expected)
        return

    algo, expected_hex = parts[0].lower(), parts[1].lower()
    if algo == "sha256":
        h = hashlib.sha256()
    elif algo == "md5":
        h = hashlib.md5()
    else:
        log.warning("Unsupported checksum algorithm '%s' — skipping", algo)
        return

    with open(file_path, "rb") as f:
        while chunk := f.read(1_048_576):
            h.update(chunk)

    actual_hex = h.hexdigest()
    if actual_hex != expected_hex:
        raise ValueError(
            f"Checksum mismatch for {os.path.basename(file_path)}: "
            f"expected {algo}:{expected_hex}, got {algo}:{actual_hex}"
        )
    log.info("Checksum OK (%s) for %s", algo, os.path.basename(file_path))


def _parse_hls_byterange(spec: str | None, next_offset: int) -> tuple[int, int, int]:
    """Parse HLS EXT-X-BYTERANGE ('length@offset' or 'length') -> (start, length, next_offset)."""
    if not spec:
        return 0, 0, next_offset
    parts = str(spec).strip().split("@", 1)
    try:
        length = int(parts[0])
        offset = int(parts[1]) if len(parts) > 1 and parts[1] != "" else next_offset
    except ValueError:
        return 0, 0, next_offset
    return offset, length, offset + length


def _parse_hls_master(text: str, base_url: str) -> list[dict]:
    """
    Parse an HLS master playlist using the `m3u8` library (with regex fallback)
    and return variants sorted best-first.
    Each entry: {url, bandwidth, resolution, width, height, fps, codecs, audio_group, audio_url}
    """
    variants: list[dict] = []

    if M3U8_AVAILABLE and m3u8 is not None:
        try:
            playlist = m3u8.loads(text, uri=base_url)
            audio_groups: dict[str, str] = {}
            for media in getattr(playlist, "media", []) or []:
                if (getattr(media, "type", "") or "").upper() != "AUDIO":
                    continue
                uri = getattr(media, "uri", None)
                group_id = getattr(media, "group_id", "") or ""
                if not uri or not group_id:
                    continue
                resolved = getattr(media, "absolute_uri", None) or (
                    uri if uri.startswith("http") else urljoin(base_url, uri)
                )
                is_default = (getattr(media, "default", "") or "").upper() == "YES"
                if group_id not in audio_groups or is_default:
                    audio_groups[group_id] = resolved

            for pl in getattr(playlist, "playlists", []) or []:
                si = getattr(pl, "stream_info", None)
                uri = getattr(pl, "uri", "") or ""
                if not uri:
                    continue
                url = getattr(pl, "absolute_uri", None) or (
                    uri if uri.startswith("http") else urljoin(base_url, uri)
                )
                entry: dict = {"url": url}
                bw = int(getattr(si, "bandwidth", 0) or getattr(si, "average_bandwidth", 0) or 0)
                if bw:
                    entry["bandwidth"] = bw
                res = getattr(si, "resolution", None)
                if isinstance(res, (tuple, list)) and len(res) == 2:
                    w, h = int(res[0] or 0), int(res[1] or 0)
                    if w:
                        entry["width"] = w
                    if h:
                        entry["height"] = h
                        entry["resolution"] = f"{h}p"
                codecs = getattr(si, "codecs", None)
                if codecs:
                    entry["codecs"] = codecs
                fps = getattr(si, "frame_rate", None)
                if fps:
                    entry["fps"] = float(fps)
                audio_group = getattr(si, "audio", None) or ""
                if audio_group:
                    entry["audio_group"] = audio_group
                    if audio_group in audio_groups:
                        entry["audio_url"] = audio_groups[audio_group]
                variants.append(entry)

            if variants:
                variants.sort(key=lambda v: v.get("bandwidth", 0), reverse=True)
                return variants[:MAX_HLS_VARIANTS]
        except Exception as exc:
            log.debug("[HLS] m3u8 master parse fallback to regex: %s", exc)

    current: dict = {}
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]

    for line in lines:
        if line.startswith("#EXT-X-STREAM-INF:"):
            current = {}
            bw_m = re.search(r"BANDWIDTH=(\d+)", line)
            if bw_m:
                current["bandwidth"] = int(bw_m.group(1))
            res_m = re.search(r"RESOLUTION=(\d+)x(\d+)", line)
            if res_m:
                current["width"] = int(res_m.group(1))
                current["height"] = int(res_m.group(2))
                current["resolution"] = f"{res_m.group(2)}p"
            cod_m = re.search(r'CODECS="([^"]+)"', line)
            if cod_m:
                current["codecs"] = cod_m.group(1)
        elif current and not line.startswith("#"):
            current["url"] = line if line.startswith("http") else urljoin(base_url, line)
            variants.append(current)
            current = {}

    variants.sort(key=lambda v: v.get("bandwidth", 0), reverse=True)
    return variants[:MAX_HLS_VARIANTS]


def _parse_hls_subtitles(text: str, base_url: str) -> list[dict[str, Any]]:
    """Parse `#EXT-X-MEDIA:TYPE=SUBTITLES|CLOSED-CAPTIONS` tracks from an HLS master playlist."""
    tracks: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    if M3U8_AVAILABLE and m3u8 is not None:
        try:
            playlist = m3u8.loads(text, uri=base_url)
            for media in getattr(playlist, "media", []) or []:
                mtype = (getattr(media, "type", "") or "").upper()
                if mtype not in ("SUBTITLES", "CLOSED-CAPTIONS"):
                    continue
                uri = getattr(media, "uri", None) or ""
                if not uri:
                    continue
                resolved = getattr(media, "absolute_uri", None) or (
                    uri if uri.startswith("http") else urljoin(base_url, uri)
                )
                if resolved in seen_urls:
                    continue
                seen_urls.add(resolved)
                lang = str(getattr(media, "language", "") or "und")
                label = str(getattr(media, "name", "") or lang)
                fmt = "vtt" if ".vtt" in resolved.lower() else "hls"
                tracks.append(
                    {
                        "lang": lang,
                        "label": label,
                        "url": resolved,
                        "format": fmt,
                        "auto": False,
                    }
                )
            if tracks:
                return tracks
        except Exception:
            pass

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line.startswith("#EXT-X-MEDIA:"):
            continue
        type_m = re.search(r"TYPE=([A-Z-]+)", line)
        if not type_m or type_m.group(1) not in ("SUBTITLES", "CLOSED-CAPTIONS"):
            continue
        uri_m = re.search(r'URI="([^"]+)"', line)
        if not uri_m:
            continue
        uri = uri_m.group(1)
        resolved = uri if uri.startswith("http") else urljoin(base_url, uri)
        if resolved in seen_urls:
            continue
        seen_urls.add(resolved)
        lang_m = re.search(r'LANGUAGE="([^"]+)"', line)
        name_m = re.search(r'NAME="([^"]+)"', line)
        lang = lang_m.group(1) if lang_m else "und"
        label = name_m.group(1) if name_m else lang
        fmt = "vtt" if ".vtt" in resolved.lower() else "hls"
        tracks.append(
            {
                "lang": lang,
                "label": label,
                "url": resolved,
                "format": fmt,
                "auto": False,
            }
        )
    return tracks


def _select_stream_variant(variants: list[dict], preferred_quality: str = "") -> dict:
    """Select the best variant matching preferred_quality (e.g. '1080p', '720p', 'worst', 'best')."""
    if not variants:
        return {}
    q = (preferred_quality or "best").lower().strip()
    ordered = sorted(
        variants, key=lambda v: (v.get("height", 0), v.get("bandwidth", 0)), reverse=True
    )
    if q == "worst":
        return ordered[-1]
    m = re.match(r"^(\d+)p", q)
    if m:
        target_h = int(m.group(1))
        with_height = []
        for v in ordered:
            h = v.get("height", 0)
            if not h and isinstance(v.get("resolution"), str):
                wh = re.match(r"^\d+x(\d+)$", v["resolution"].strip())
                if wh:
                    h = int(wh.group(1))
                else:
                    rm = re.match(r"(\d+)", v["resolution"].strip())
                    if rm:
                        h = int(rm.group(1))
            with_height.append((h, v))
        under = [pair for pair in with_height if 0 < pair[0] <= target_h]
        if under:
            under.sort(key=lambda pair: (pair[0], pair[1].get("bandwidth", 0)), reverse=True)
            return under[0][1]
        nonzero = [pair for pair in with_height if pair[0] > 0]
        if nonzero:
            nonzero.sort(key=lambda pair: (abs(pair[0] - target_h), -pair[1].get("bandwidth", 0)))
            return nonzero[0][1]
    return ordered[0]


def _parse_hls_media(text: str, base_url: str) -> list[dict]:
    """
    Parse an HLS media playlist (.m3u8) using the `m3u8` library (with regex fallback).
    Returns list of segment dicts:
      {url, duration, media_sequence, key_method, key_url, key_iv,
       byterange_start, byterange_length, init_url, init_byterange_start, init_byterange_length}
    """
    segments: list[dict] = []

    if M3U8_AVAILABLE and m3u8 is not None:
        try:
            playlist = m3u8.loads(text, uri=base_url)
            raw_segments = getattr(playlist, "segments", []) or []
            if raw_segments:
                base_seq = int(getattr(playlist, "media_sequence", 0) or 0)
                next_offset = 0
                init_next_offset = 0
                for idx, seg in enumerate(raw_segments):
                    seg_uri = getattr(seg, "uri", "") or ""
                    if not seg_uri:
                        continue
                    seg_url = getattr(seg, "absolute_uri", None) or (
                        seg_uri if seg_uri.startswith("http") else urljoin(base_url, seg_uri)
                    )
                    key_method = ""
                    key_url = ""
                    key_iv = ""
                    seg_key = getattr(seg, "key", None)
                    if seg_key is not None:
                        method = (getattr(seg_key, "method", "") or "").upper()
                        if method and method != "NONE":
                            key_method = method
                            k_uri = getattr(seg_key, "uri", None) or ""
                            if k_uri:
                                key_url = getattr(seg_key, "absolute_uri", None) or (
                                    k_uri if k_uri.startswith("http") else urljoin(base_url, k_uri)
                                )
                            raw_iv = getattr(seg_key, "iv", None) or ""
                            if raw_iv.lower().startswith("0x"):
                                raw_iv = raw_iv[2:]
                            key_iv = raw_iv

                    br_start, br_len, next_offset = _parse_hls_byterange(
                        getattr(seg, "byterange", None), next_offset
                    )

                    init_url = ""
                    init_start = 0
                    init_len = 0
                    init_sec = getattr(seg, "init_section", None)
                    if init_sec is not None and getattr(init_sec, "uri", None):
                        i_uri = init_sec.uri
                        init_url = getattr(init_sec, "absolute_uri", None) or (
                            i_uri if i_uri.startswith("http") else urljoin(base_url, i_uri)
                        )
                        init_start, init_len, init_next_offset = _parse_hls_byterange(
                            getattr(init_sec, "byterange", None), init_next_offset
                        )

                    entry: dict = {
                        "url": seg_url,
                        "duration": float(getattr(seg, "duration", 0.0) or 0.0),
                        "media_sequence": base_seq + idx,
                        "key_method": key_method,
                        "key_url": key_url,
                        "key_iv": key_iv,
                        "init_url": init_url,
                        "init_byterange_start": init_start,
                        "init_byterange_length": init_len,
                    }
                    if br_len > 0:
                        entry["byterange_start"] = br_start
                        entry["byterange_length"] = br_len
                    segments.append(entry)

                if segments:
                    return segments
        except Exception as exc:
            log.debug("[HLS] m3u8 media parse fallback to regex: %s", exc)

    current: dict = {}
    key_url = ""
    key_iv = ""
    key_method = ""
    init_url = ""
    init_start = 0
    init_len = 0
    next_offset = 0
    media_seq = 0
    seg_idx = 0

    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue

        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            try:
                media_seq = int(line.split(":", 1)[1].strip())
            except ValueError:
                pass

        elif line.startswith("#EXT-X-MAP:"):
            m_uri = re.search(r'URI="([^"]+)"', line)
            if m_uri:
                raw_map = m_uri.group(1)
                init_url = raw_map if raw_map.startswith("http") else urljoin(base_url, raw_map)
            m_br = re.search(r'BYTERANGE="([^"]+)"', line)
            if m_br:
                init_start, init_len, _ = _parse_hls_byterange(m_br.group(1), 0)

        elif line.startswith("#EXTINF:"):
            dur_str = line.split(":", 1)[1].rstrip(",").split(",")[0]
            try:
                current["duration"] = float(dur_str) if dur_str else 0.0
            except ValueError:
                current["duration"] = 0.0

        elif line.startswith("#EXT-X-KEY:"):
            method_m = re.search(r"METHOD=([A-Za-z0-9-]+)", line)
            method = method_m.group(1).upper() if method_m else ""
            if method == "NONE":
                key_method = ""
                key_url = ""
                key_iv = ""
            else:
                key_method = method
                m = re.search(r'URI="([^"]+)"', line)
                if m:
                    raw = m.group(1)
                    key_url = raw if raw.startswith("http") else urljoin(base_url, raw)
                iv_m = re.search(r"IV=0[xX]([0-9a-fA-F]+)", line)
                key_iv = iv_m.group(1) if iv_m else ""

        elif line.startswith("#EXT-X-BYTERANGE:"):
            br_start, br_len, next_offset = _parse_hls_byterange(line.split(":", 1)[1], next_offset)
            current["byterange_length"] = br_len
            current["byterange_start"] = br_start

        elif not line.startswith("#"):
            seg_url = line if line.startswith("http") else urljoin(base_url, line)
            current["url"] = seg_url
            current["media_sequence"] = media_seq + seg_idx
            current["key_method"] = key_method
            current["key_url"] = key_url
            current["key_iv"] = key_iv
            current["init_url"] = init_url
            current["init_byterange_start"] = init_start
            current["init_byterange_length"] = init_len
            segments.append(current)
            current = {}
            seg_idx += 1

    return segments


def _parse_dash_mpd(text: str, base_url: str) -> dict:
    """
    Parse a DASH .mpd manifest.
    Returns {'video': [rep...], 'audio': [rep...]}  sorted best-first.
    Each rep: {url, bandwidth, width, height, codecs, mime_type, id}
    """
    import xml.etree.ElementTree as ET

    NS = {"mpd": "urn:mpeg:dash:schema:mpd:2011"}

    try:
        root = ET.fromstring(text)
    except ET.ParseError as e:
        raise RuntimeError(f"DASH manifest parse error: {e}") from e

    video_reps: list[dict] = []
    audio_reps: list[dict] = []
    subtitle_tracks: list[dict[str, Any]] = []
    seen_sub_urls: set[str] = set()

    adapts = root.findall(".//mpd:AdaptationSet", NS)
    ns_map: dict[str, str] | None = NS
    prefix = "mpd:"
    if not adapts:
        adapts = root.findall(".//AdaptationSet")
        ns_map = None
        prefix = ""

    def _find(el, child_name: str):
        return el.find(f"{prefix}{child_name}", ns_map) if ns_map else el.find(child_name)

    def _findall(el, child_name: str):
        return el.findall(f"{prefix}{child_name}", ns_map) if ns_map else el.findall(child_name)

    for adapt in adapts:
        mime = adapt.get("mimeType", "")
        ctype = (adapt.get("contentType") or "").lower()
        lang = adapt.get("lang") or "und"
        is_video = "video" in mime or ctype == "video"
        is_audio = "audio" in mime or ctype == "audio"
        is_sub = (
            ctype == "text"
            or "vtt" in mime.lower()
            or "ttml" in mime.lower()
            or "srt" in mime.lower()
            or mime.lower().startswith("text/")
        )
        if not is_video and not is_audio and not is_sub:
            first = _find(adapt, "Representation")
            if first is not None:
                rep_mime = first.get("mimeType", "")
                is_video = "video" in rep_mime
                is_audio = "audio" in rep_mime
                is_sub = (
                    "vtt" in rep_mime.lower()
                    or "ttml" in rep_mime.lower()
                    or rep_mime.lower().startswith("text/")
                )

        for rep in _findall(adapt, "Representation"):
            rep_id = rep.get("id", "")
            bandwidth = int(rep.get("bandwidth", 0))
            codecs = rep.get("codecs", "")
            width = int(rep.get("width", 0))
            height = int(rep.get("height", 0))
            rep_mime = rep.get("mimeType", mime)

            base_el = _find(rep, "BaseURL")
            if base_el is None:
                base_el = _find(adapt, "BaseURL")
            seg_url = base_url
            if base_el is not None and base_el.text:
                raw = base_el.text.strip()
                seg_url = raw if raw.startswith("http") else urljoin(base_url, raw)

            if is_sub or "vtt" in rep_mime.lower() or "ttml" in rep_mime.lower():
                if base_el is not None and seg_url not in seen_sub_urls:
                    seen_sub_urls.add(seg_url)
                    fmt = (
                        "ttml"
                        if "ttml" in rep_mime.lower()
                        else ("srt" if "srt" in rep_mime.lower() else "vtt")
                    )
                    subtitle_tracks.append(
                        {
                            "lang": lang,
                            "label": rep_id or lang,
                            "url": seg_url,
                            "format": fmt,
                            "auto": False,
                        }
                    )
                continue

            entry = {
                "id": rep_id,
                "url": seg_url,
                "bandwidth": bandwidth,
                "width": width,
                "height": height,
                "codecs": codecs,
                "mime_type": rep_mime,
            }

            if is_video:
                video_reps.append(entry)
            elif is_audio:
                audio_reps.append(entry)

    video_reps.sort(key=lambda r: r["bandwidth"], reverse=True)
    audio_reps.sort(key=lambda r: r["bandwidth"], reverse=True)

    return {"video": video_reps, "audio": audio_reps, "subtitles": subtitle_tracks}


async def _fetch_aes_key(
    session: aiohttp.ClientSession,
    key_url: str,
    proxy: str | None,
    headers: dict | None = None,
    key_cache: dict[str, bytes] | None = None,
    *,
    initial_url: str = "",
    cookie_records: Sequence[Mapping[str, Any]] | None = None,
) -> bytes:
    if key_cache is not None and key_url in key_cache:
        return key_cache[key_url]
    anchor = initial_url or key_url
    try:
        async with _SafeResponseContext(
            session,
            "GET",
            key_url,
            headers=headers or {},
            initial_url=anchor,
            cookie_records=cookie_records,
            proxy=proxy,
        ) as resp:
            if getattr(resp, "status", 200) == 401:
                raise AuthenticationRequiredError(
                    f"Authentication required for HLS encryption key (HTTP 401): {redact_url(key_url)}"
                )
            resp.raise_for_status()
            key_bytes = await resp.read()
    except AuthenticationRequiredError:
        raise
    except Exception:
        if WREQ_AVAILABLE:
            key_bytes = await wreq_fetch_bytes(
                key_url,
                headers=headers or {},
                proxy=proxy,
                timeout=HLS_SEGMENT_TIMEOUT,
                initial_url=anchor,
                cookie_records=cookie_records,
            )
        else:
            raise
    if key_cache is not None:
        key_cache[key_url] = key_bytes
    return key_bytes


async def _decrypt_segment(
    data: bytes,
    key_url: str,
    key_iv: str,
    session: aiohttp.ClientSession,
    proxy: str | None,
    seg_index: int,
    headers: dict | None = None,
    key_cache: dict[str, bytes] | None = None,
    media_sequence: int | None = None,
    *,
    initial_url: str = "",
    cookie_records: Sequence[Mapping[str, Any]] | None = None,
) -> bytes:
    """AES-128-CBC decrypt an HLS segment using cryptography or pycryptodome(x)."""
    key = await _fetch_aes_key(
        session,
        key_url,
        proxy,
        headers=headers,
        key_cache=key_cache,
        initial_url=initial_url,
        cookie_records=cookie_records,
    )
    seq_for_iv = seg_index if media_sequence is None else media_sequence
    iv = bytes.fromhex(key_iv.zfill(32)) if key_iv else seq_for_iv.to_bytes(16, "big")

    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        from cryptography.hazmat.primitives import padding as sym_padding

        decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        padded = decryptor.update(data) + decryptor.finalize()
        try:
            unpadder = sym_padding.PKCS7(128).unpadder()
            return unpadder.update(padded) + unpadder.finalize()
        except ValueError:
            return padded
    except ImportError:
        pass

    for mod_name in ("Cryptodome.Cipher.AES", "Crypto.Cipher.AES"):
        try:
            mod = __import__(mod_name, fromlist=["AES"])
            cipher = mod.new(key, mod.MODE_CBC, iv)
            return cipher.decrypt(data)
        except ImportError:
            continue

    log.warning("[HLS] No AES library installed — skipping AES decryption")
    return data


class DownloadEngine:
    """
    Multi-mode async download engine.

    Supports:
      DIRECT     — segmented byte-range HTTP download with resume + checksum
      STREAM_HLS — HLS master/media playlist download + ffmpeg mux
      STREAM_DASH— DASH MPD download + ffmpeg A/V merge
      YTDLP      — yt-dlp subprocess with real-time progress parsing
      BLOB       — redirects to yt-dlp using the page URL

    Usage::

        async with DownloadEngine() as engine:
            await engine.start(task)

    """

    def __init__(
        self,
        segments: int = DEFAULT_SEGMENTS,
        speed_limiter: SpeedLimiter | None = None,
    ):
        self.segments = segments
        self.speed_limiter = speed_limiter or SpeedLimiter()

        self._active: dict[str, tuple[asyncio.Task, DownloadTask]] = {}
        self._torrent_handles: dict[str, Any] = {}
        self._session: Optional[aiohttp.ClientSession] = None

        # Initialize protocol registry
        self._protocol_registry = get_protocol_registry()
        register_default_handlers(self._protocol_registry)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self.close()

    def validate_protocol(self, url: str) -> bool:
        """
        Validate that the URL protocol is supported.

        Args:
            url: The URL to validate

        Returns:
            True if protocol is supported, False otherwise
        """
        protocol = self._protocol_registry.detect_protocol(url)
        return self._protocol_registry.is_protocol_supported(protocol)

    def get_supported_protocols(self) -> list[str]:
        """Return list of supported protocols."""
        return self._protocol_registry.get_supported_protocols()

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(
                limit=100,
                limit_per_host=16,
                ttl_dns_cache=3600,  # Increased from 300s to 1 hour
                enable_cleanup_closed=True,
                force_close=False,  # Enable connection keep-alive
                keepalive_timeout=30,  # Keep connections alive for 30s
            )
            timeout = aiohttp.ClientTimeout(
                connect=CONNECTION_TIMEOUT,
                sock_read=READ_TIMEOUT,
            )
            from utils.network_utils import default_user_agent

            self._session = aiohttp.ClientSession(
                connector=connector,
                timeout=timeout,
                headers={"User-Agent": default_user_agent()},
            )
        return self._session

    async def acquire(
        self,
        raw_url: str,
        context: AcquisitionContext | None = None,
        *,
        verify_remote: bool = False,
    ) -> AcquisitionResult:
        """Resolve an arbitrary input via the provider-neutral acquisition registry."""
        registry = get_acquisition_registry()
        session = await self._get_session() if verify_remote else None
        return await registry.resolve(raw_url, context, session=session)

    async def probe(
        self,
        url: str,
        headers: dict | None = None,
        *,
        cookie_records: Sequence[Mapping[str, Any]] | None = None,
        initial_url: str = "",
    ) -> dict:
        """
        HEAD request to get file metadata.
        Falls back to a partial GET if the server rejects HEAD.

        Returns dict with keys:
          size, filename, resumable, content_type, url, accepts_ranges
        """
        if is_sandbox_url(url):
            raise SandboxResourceError(sandbox_explanation_message(url))

        # Validate protocol using protocol registry
        from config import settings as app_settings
        from core.protocol_handler import is_torrent_or_magnet_url, normalize_url

        protocol = self._protocol_registry.detect_protocol(url)
        is_torrent_source = is_torrent_or_magnet_url(url)
        if protocol in ("magnet", "torrent") or is_torrent_source:
            from plugins.torrent_plugin import TorrentPlugin, parse_magnet_uri_basic
            from plugins.plugin_base import PluginContext

            norm = normalize_url(url)
            if protocol == "magnet" or norm.lower().startswith("magnet:"):
                basic = parse_magnet_uri_basic(norm)
                fname = basic.get("dn") or (
                    f"magnet_{basic['info_hash'][:12]}"
                    if basic.get("info_hash")
                    else "torrent_download"
                )
                return {
                    "size": 0,
                    "filename": sanitize_filename(fname),
                    "resumable": True,
                    "content_type": "application/x-bittorrent",
                    "url": norm,
                    "accepts_ranges": False,
                    "is_torrent": True,
                    "torrent_info": {
                        "name": basic.get("dn", ""),
                        "info_hash": basic.get("info_hash", ""),
                        "trackers": list(basic.get("tr", [])),
                        "files": [],
                        "size": 0,
                    },
                }
            t_plugin = TorrentPlugin()
            ctx = PluginContext.from_settings()
            if headers:
                ctx.extra["headers"] = dict(headers)
            meta = await t_plugin.get_metadata(norm, ctx)
            has_meta = bool(
                meta and (meta.get("name") or meta.get("files") or meta.get("info_hash"))
            )
            if has_meta or not norm.lower().startswith(("http://", "https://")):
                fname = meta.get("name") or extract_filename(norm) or "torrent_download"
                return {
                    "size": int(meta.get("size") or 0),
                    "filename": sanitize_filename(fname),
                    "resumable": True,
                    "content_type": "application/x-bittorrent",
                    "url": norm,
                    "accepts_ranges": False,
                    "is_torrent": True,
                    "torrent_info": meta,
                }

        if protocol in ("ftp", "ftps"):
            from plugins.ftp_plugin import FTPPlugin
            from plugins.plugin_base import PluginContext

            norm = normalize_url(url)
            parsed_ftp = urlparse(norm)
            ftp_plugin = FTPPlugin()
            ctx = PluginContext.from_settings()
            if headers:
                ctx.extra["headers"] = dict(headers)
                if isinstance(headers.get("ftp"), dict):
                    ctx.extra["ftp"] = dict(headers["ftp"])
            meta = await ftp_plugin.get_metadata(norm, ctx)
            raw_fname = (
                extract_filename(norm) or (parsed_ftp.path or "").split("/")[-1] or "download"
            )
            return {
                "size": int(meta.get("size") or 0),
                "filename": sanitize_filename(raw_fname),
                "resumable": True,
                "content_type": "application/octet-stream",
                "url": norm,
                "accepts_ranges": True,
                "is_ftp": True,
            }

        if protocol == "ed2k":
            from plugins.ed2k_plugin import parse_ed2k_uri

            norm = normalize_url(url)
            meta = parse_ed2k_uri(norm)
            return {
                "size": int(meta.get("size") or 0),
                "filename": sanitize_filename(meta.get("filename") or "ed2k_download"),
                "resumable": bool(meta.get("web_sources")),
                "content_type": "application/octet-stream",
                "url": norm,
                "accepts_ranges": bool(meta.get("web_sources")),
                "is_ed2k": True,
                "ed2k_info": meta,
            }

        if not self._protocol_registry.is_protocol_supported(protocol):
            raise UnsupportedProtocolError(f"Protocol '{protocol}' is not supported")

        orig_input_url = url
        gh_resolution = None
        if app_settings.get_github_adapter_enabled() and is_github_provider_url(url):
            gh_resolution = resolve_github_probe_url(url)
            if gh_resolution is not None and gh_resolution.resolved_url:
                url = gh_resolution.resolved_url

        from core.mirror_accelerator import apply_mirror_url

        original_url = url
        mirrored_url = apply_mirror_url(url)
        probe_candidates = [mirrored_url] if mirrored_url != url else [url]
        if mirrored_url != url:
            probe_candidates.append(url)

        last_exc: Exception | None = None
        for idx, candidate_url in enumerate(probe_candidates):
            try:
                res = await self._probe_http(
                    candidate_url,
                    headers=headers,
                    cookie_records=cookie_records,
                    initial_url=initial_url or candidate_url,
                    github_meta=gh_resolution,
                )
                if gh_resolution is not None and orig_input_url != res.get("url"):
                    res.setdefault("original_url", orig_input_url)
                elif idx == 0 and mirrored_url != original_url:
                    res["original_url"] = original_url
                if (
                    gh_resolution is not None
                    and gh_resolution.suggested_filename
                    and res.get("filename") in ("", "download")
                ):
                    res["filename"] = sanitize_filename(gh_resolution.suggested_filename)
                return res
            except (
                AuthenticationRequiredError,
                SandboxResourceError,
                GitHubAdapterError,
                AcquisitionError,
            ):
                raise
            except WreqPermanentError:
                if idx == len(probe_candidates) - 1:
                    raise
                last_exc = WreqPermanentError("Mirror probe permanently failed")
            except Exception as exc:
                last_exc = exc
                if idx < len(probe_candidates) - 1:
                    log.info(
                        "[probe] Mirror probe failed (%s), falling back to original URL %s",
                        redact_text(str(exc)),
                        redact_url(original_url),
                    )
        if last_exc is not None:
            raise last_exc
        raise RuntimeError(f"Probe failed for {redact_url(orig_input_url)}")

    async def _probe_http(
        self,
        url: str,
        headers: dict | None = None,
        *,
        cookie_records: Sequence[Mapping[str, Any]] | None = None,
        initial_url: str = "",
        github_meta: Any = None,
    ) -> dict:
        """Probe a single HTTP/HTTPS URL via HEAD + ranged GET + wreq fallback."""
        if is_sandbox_url(url):
            raise SandboxResourceError(sandbox_explanation_message(url))

        proxy = current_proxy()
        anchor_url = initial_url or url

        # If a host-specific Identity Preset matches (e.g. Baidu Netdisk *.pcs.baidu.com),
        # probe directly via wreq so the preset UA / raw TLS profile is honored immediately.
        if WREQ_AVAILABLE and match_identity_preset(url):
            try:
                return await wreq_probe(
                    url,
                    headers=headers,
                    proxy=proxy,
                    initial_url=anchor_url,
                    cookie_records=cookie_records,
                )
            except WreqPermanentError:
                raise
            except Exception as preset_exc:
                log.debug(
                    "[probe] wreq preset probe failed for %s: %s", redact_url(url), preset_exc
                )

        session = await self._get_session()
        h = sanitize_outbound_headers(headers)

        head_exc: Exception | None = None
        head_result: dict | None = None
        head_ctx = _SafeResponseContext(
            session,
            "HEAD",
            url,
            headers=h,
            initial_url=anchor_url,
            cookie_records=cookie_records,
            proxy=proxy,
        )
        try:
            async with head_ctx as resp:
                resp_status = getattr(resp, "status", 200)
                resp_hdrs = getattr(resp, "headers", None) or {}
                if resp_status == 401:
                    if is_github_provider_url(head_ctx.final_url) or is_github_provider_url(url):
                        gh_err = classify_github_http_error(401, resp_hdrs, "", head_ctx.final_url)
                        if gh_err is not None:
                            raise gh_err
                    raise AuthenticationRequiredError(
                        f"Authentication required (HTTP 401) for {redact_url(head_ctx.final_url)}"
                    )
                if resp_status < 400:
                    head_result = self._parse_probe_response(resp, head_ctx.final_url)
                    is_gh_small = bool(
                        (github_meta is not None or is_github_provider_url(head_ctx.final_url))
                        and head_result.get("size", 0) <= 1024
                    )
                    if "bytes" in resp_hdrs.get("Accept-Ranges", "") and not is_gh_small:
                        return head_result
                    # HEAD succeeded but didn't advertise range support (or is a small GitHub file
                    # that might be a Git LFS pointer) — inspect via partial GET.
        except (
            AuthenticationRequiredError,
            SandboxResourceError,
            GitHubAdapterError,
            AcquisitionError,
        ):
            raise
        except Exception as e:
            head_exc = e
            log.debug("HEAD failed for %s (%s), falling back to GET probe", redact_url(url), e)

        h["Range"] = f"bytes=0-{PROBE_FALLBACK_BYTES - 1}"
        get_ctx = _SafeResponseContext(
            session,
            "GET",
            url,
            headers=h,
            initial_url=anchor_url,
            cookie_records=cookie_records,
            proxy=proxy,
        )
        try:
            async with get_ctx as resp:
                resp_status = getattr(resp, "status", 200)
                resp_hdrs = getattr(resp, "headers", None) or {}
                is_gh_target = bool(
                    github_meta is not None
                    or is_github_provider_url(get_ctx.final_url)
                    or is_github_provider_url(url)
                )
                if resp_status == 401:
                    body_txt = ""
                    try:
                        body_txt = await resp.text()
                    except Exception:
                        pass
                    if is_gh_target:
                        gh_err = classify_github_http_error(
                            401, resp_hdrs, body_txt, get_ctx.final_url
                        )
                        if gh_err is not None:
                            raise gh_err
                    raise AuthenticationRequiredError(
                        f"Authentication required (HTTP 401) for {redact_url(get_ctx.final_url)}"
                    )
                if is_gh_target and isinstance(resp_status, int) and resp_status in (403, 404, 429):
                    body_txt = ""
                    try:
                        body_txt = await resp.text()
                    except Exception:
                        pass
                    gh_err = classify_github_http_error(
                        resp_status, resp_hdrs, body_txt, get_ctx.final_url
                    )
                    if gh_err is not None:
                        raise gh_err

                resp.raise_for_status()
                probe_bytes = await resp.content.read(1024)
                parsed_meta = self._parse_probe_response(resp, get_ctx.final_url)

                html_err = classify_html_response_error(
                    get_ctx.final_url,
                    resp_status,
                    resp_hdrs,
                    probe_bytes or b"",
                    expected_filename=str(parsed_meta.get("filename") or ""),
                )
                if html_err is not None:
                    if WREQ_AVAILABLE:
                        try:
                            from plugins.wreq_client import is_antibot_response

                            is_ab, _ = is_antibot_response(
                                resp_status, resp_hdrs, probe_bytes or b""
                            )
                            if is_ab:
                                return await wreq_probe(
                                    url,
                                    headers=headers,
                                    proxy=proxy,
                                    initial_url=anchor_url,
                                    cookie_records=cookie_records,
                                )
                        except Exception:
                            pass
                    raise html_err

                if (
                    is_gh_target
                    and isinstance(probe_bytes, (bytes, bytearray))
                    and len(probe_bytes) <= 1024
                ):
                    lfs = parse_lfs_pointer(bytes(probe_bytes))
                    if lfs is not None:
                        gh_info = github_meta or classify_github_url(url)
                        owner = getattr(gh_info, "owner", "") if gh_info else ""
                        repo = getattr(gh_info, "repo", "") if gh_info else ""
                        lfs_dl_url, lfs_hdrs, resolved_size = await resolve_lfs_download(
                            session,
                            owner=owner,
                            repo=repo,
                            oid=lfs["oid"],
                            size=lfs["size"],
                            headers=headers,
                            proxy=proxy,
                        )
                        parsed_meta["url"] = lfs_dl_url
                        parsed_meta["original_url"] = url
                        parsed_meta["size"] = resolved_size
                        parsed_meta["is_lfs"] = True
                        parsed_meta["lfs_oid"] = lfs["oid"]
                        parsed_meta["lfs_headers"] = lfs_hdrs
                        parsed_meta["expected_checksum"] = f"sha256:{lfs['oid']}"
                        parsed_meta["resumable"] = True
                        parsed_meta["accepts_ranges"] = True

                return parsed_meta
        except (
            AuthenticationRequiredError,
            SandboxResourceError,
            GitHubAdapterError,
            AcquisitionError,
        ):
            raise
        except Exception as get_exc:
            status = getattr(get_exc, "status", None)
            if status == 401:
                raise AuthenticationRequiredError(
                    f"Authentication required (HTTP 401) for {redact_url(get_ctx.final_url)}"
                ) from get_exc
            should_wreq_fallback = (
                WREQ_AVAILABLE
                and not isinstance(head_exc, asyncio.TimeoutError)
                and not isinstance(get_exc, asyncio.TimeoutError)
                and (status in (403, 429) or isinstance(get_exc, aiohttp.ClientError))
            )
            if should_wreq_fallback:
                try:
                    log.info(
                        "[probe] aiohttp failed (%s) — retrying via wreq browser emulation",
                        redact_text(str(get_exc)),
                    )
                    return await wreq_probe(
                        url,
                        headers=headers,
                        proxy=proxy,
                        initial_url=anchor_url,
                        cookie_records=cookie_records,
                    )
                except Exception as wreq_exc:
                    log.debug("[probe] wreq fallback failed for %s: %s", redact_url(url), wreq_exc)
            if head_result is not None:
                log.debug(
                    "GET range probe failed for %s (%s); using HEAD result",
                    redact_url(url),
                    get_exc,
                )
                return head_result
            raise get_exc

    @staticmethod
    def _parse_probe_response(resp: aiohttp.ClientResponse, final_url: str) -> dict:
        from core.protocol_handler import is_torrent_or_magnet_url

        raw_filename = extract_filename(final_url, dict(resp.headers))
        filename = sanitize_filename(raw_filename)
        cr = resp.headers.get("Content-Range", "")
        crm = re.search(r"/(\d+)$", cr)
        size = int(crm.group(1)) if crm else int(resp.headers.get("Content-Length", 0) or 0)
        content_type = resp.headers.get("Content-Type", "")
        is_torrent = (
            "bittorrent" in content_type.lower()
            or filename.lower().endswith(".torrent")
            or is_torrent_or_magnet_url(final_url)
        )
        return {
            "size": size,
            "filename": filename,
            "resumable": "bytes" in resp.headers.get("Accept-Ranges", ""),
            "content_type": content_type,
            "url": final_url,
            "accepts_ranges": resp.status in (200, 206)
            and "bytes" in resp.headers.get("Accept-Ranges", ""),
            "is_torrent": is_torrent,
        }

    async def start(self, task: DownloadTask):
        """
        Begin or resume a download.
        Dispatches to the correct strategy based on task.download_mode.
        """
        if task.state in (DownloadState.COMPLETED, DownloadState.DOWNLOADING):
            return

        if is_sandbox_url(task.url):
            task.state = DownloadState.ERROR
            task.failure_category = FailureCategory.UNSUPPORTED_LINK.value
            task.error = sandbox_explanation_message(task.url)
            task._fire_state()
            return

        from config import settings as app_settings
        from core.protocol_handler import is_torrent_or_magnet_url
        from plugins.ed2k_plugin import is_ed2k_url

        mode = task.download_mode
        if mode == "blob_staged":
            t = asyncio.create_task(self._run_blob(task))
            self._active[task.id] = (t, task)
            try:
                await t
            except asyncio.CancelledError:
                pass
            finally:
                self._active.pop(task.id, None)
                task._fire_state()
            return

        url_low = (task.url or "").strip().lower()
        if mode == "direct" and is_torrent_or_magnet_url(task.url):
            mode = "torrent"
            task.download_mode = "torrent"
        elif mode == "direct" and url_low.startswith(("ftp://", "ftps://")):
            mode = "ftp"
            task.download_mode = "ftp"
        elif mode == "direct" and is_ed2k_url(task.url):
            mode = "ed2k"
            task.download_mode = "ed2k"
        elif mode == "direct" and (
            task.stream_type == "hls" or (urlparse(task.url).path or "").lower().endswith(".m3u8")
        ):
            mode = "stream_hls"
            task.download_mode = "stream_hls"
            if not task.stream_manifest_url:
                task.stream_manifest_url = task.url
        elif mode == "direct":
            cloud_routed = False
            try:
                from plugins.yt_dlp_plugin import YtDlpPlugin

                if YtDlpPlugin.is_cloud_storage_url(task.url):
                    mode = "ytdlp"
                    task.download_mode = "ytdlp"
                    cloud_routed = True
            except Exception:
                pass
            if not cloud_routed and mode == "direct":
                # File-host page URLs (MediaFire, GoFile, Pixeldrain, ...) are
                # resolved to their real direct-download URL up front.
                try:
                    from core.file_hosts import (
                        FileHostError,
                        resolve_file_host_link,
                        supported_file_host,
                    )

                    fh = None
                    if supported_file_host(task.url):
                        fh_session = await self._get_session()
                        fh = await resolve_file_host_link(
                            task.url, fh_session, headers=task.headers
                        )
                    if fh is not None and fh.url and fh.url != task.url:
                        if not task.original_url:
                            task.original_url = task.url
                        task.url = fh.url
                        merged_headers = dict(task.headers or {})
                        if fh.referer and not any(k.lower() == "referer" for k in merged_headers):
                            merged_headers["Referer"] = fh.referer
                        if fh.extra_headers:
                            merged_headers.update(fh.extra_headers)
                        task.headers = merged_headers
                        if fh.filename and (
                            not task.filename
                            or task.filename.lower()
                            in ("download", "download.bin", "video_download", "file")
                        ):
                            task.filename = fh.filename
                        if fh.size:
                            task.total_size = fh.size
                except FileHostError as fh_err:
                    task.state = DownloadState.ERROR
                    task.failure_category = FailureCategory.UNSUPPORTED_LINK.value
                    task.error = str(fh_err)
                    task._fire_state()
                    return
                except Exception as fh_exc:
                    # Known file-host that failed to resolve: erroring is
                    # better than silently saving the HTML page as "the file".
                    log.warning(
                        "[file-hosts] resolution crashed for %s: %s",
                        redact_url(task.url),
                        fh_exc,
                    )
                    task.state = DownloadState.ERROR
                    task.failure_category = FailureCategory.PROVIDER_UNAVAILABLE.value
                    task.error = f"File host link resolution failed: {fh_exc}"
                    task._fire_state()
                    return

        if (
            mode == "direct"
            and app_settings.get_github_adapter_enabled()
            and is_github_provider_url(task.url)
        ):
            try:
                gh_res = resolve_github_probe_url(task.url)
                if gh_res is not None and gh_res.resolved_url != task.url:
                    if not task.original_url:
                        task.original_url = task.url
                    task.url = gh_res.resolved_url
            except GitHubAdapterError as gh_err:
                task.state = DownloadState.ERROR
                task.error = str(gh_err)
                task._fire_state()
                return

        coro = {
            "direct": self._run_direct,
            "stream_hls": self._run_hls,
            "stream_dash": self._run_dash,
            "ytdlp": self._run_ytdlp,
            "ytdlp_split": self._run_ytdlp_split,
            "blob": self._run_blob,
            "torrent": self._run_torrent,
            "ftp": self._run_ftp,
            "ed2k": self._run_ed2k,
        }.get(mode, self._run_direct)(task)

        t = asyncio.create_task(coro)
        self._active[task.id] = (t, task)

        try:
            await t
        except asyncio.CancelledError:
            pass
        finally:
            self._active.pop(task.id, None)
            task._fire_state()

    async def pause(self, task: DownloadTask):
        """Signal the task to pause and wait until it drains."""
        task.state = DownloadState.PAUSED
        entry = self._active.get(task.id)
        if entry:
            t, _ = entry
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass
        task._fire_state()

    async def resume(self, task: DownloadTask):
        """Resume a paused or errored task from where it left off."""
        if task.state not in (DownloadState.PAUSED, DownloadState.ERROR, DownloadState.QUEUED):
            return
        task.state = DownloadState.QUEUED
        task.error = ""
        task.retry_count += 1
        self._active.pop(task.id, None)
        await self.start(task)

    def stop_live_recording(self, task: DownloadTask) -> None:
        """Gracefully stop live HLS capture and mux already-recorded segments."""
        task.stop_live_requested = True
        task._fire_state()

    def update_task_source(
        self,
        task: DownloadTask,
        *,
        url: str | None = None,
        headers: dict | None = None,
        referrer: str | None = None,
        reset_segments: bool = False,
    ) -> None:
        """Update URL/headers/referrer for a task without discarding partial progress."""
        if url is not None and url.strip():
            new_url = url.strip()
            if task.original_url and task.url != task.original_url:
                task.original_url = new_url
            task.url = new_url
            if task.source_url:
                task.source_url = new_url
            if task.stream_manifest_url and new_url.lower().endswith((".m3u8", ".mpd")):
                task.stream_manifest_url = new_url
        if headers is not None:
            task.headers = dict(headers)
        if referrer is not None:
            task.referrer = referrer
        if reset_segments:
            self._cleanup_temp_files(task)
            task.segments.clear()
            task.downloaded = 0
        task._range_state = {"broken": False, "keeper": -1}
        task.error = ""
        task._fire_state()

    async def cancel(self, task: DownloadTask):
        """Cancel and clean up all temp files for the task."""
        task.state = DownloadState.CANCELLED
        entry = self._active.pop(task.id, None)
        if entry:
            t, _ = entry
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass

        self._cleanup_temp_files(task)
        handle = self._torrent_handles.pop(task.id, None)
        if handle is not None:
            try:
                from plugins.torrent_plugin import TorrentPlugin

                TorrentPlugin.remove_handle(handle, delete_files=False)
            except Exception:
                pass
        task._fire_state()

    def _cleanup_temp_files(self, task: DownloadTask):
        """Remove all temp/part files for a task."""
        for seg in task.segments:
            _safe_remove(seg.temp_path)
        for sseg in task.stream_segments:
            _safe_remove(sseg.temp_path)

    def set_speed_limit(self, task_id_or_limit, limit_kbps: int | None = None):
        """
        Update the global speed limiter ceiling (and any active torrent handles).
        Accepts either ``set_speed_limit(limit_kbps)`` or ``set_speed_limit(task_id, limit_kbps)``.
        """
        if limit_kbps is None:
            target_id = None
            kbps = int(task_id_or_limit or 0)
        else:
            target_id = str(task_id_or_limit)
            kbps = int(limit_kbps or 0)
        bps = kbps * 1024 if kbps > 0 else 0
        self.speed_limiter.set_limit_bps(bps)
        for tid, handle in list(self._torrent_handles.items()):
            if target_id and tid != target_id:
                continue
            try:
                handle.set_download_limit(bps)
            except Exception:
                pass

    async def close(self):
        """Cancel all active downloads and close the HTTP session."""
        for _task_id, (t, task) in list(self._active.items()):
            task.state = DownloadState.CANCELLED
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass
        self._active.clear()

        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    def _plan_segments(self, task: DownloadTask) -> list[DownloadSegment]:
        """
        Divide the file into parallel byte-range segments.
        Adaptive: uses fewer segments for small files.
        """
        os.makedirs(task.save_path, exist_ok=True)
        temp_dir = self._temp_dir_for(task)
        os.makedirs(temp_dir, exist_ok=True)

        size = task.total_size

        if size <= 0:
            return [DownloadSegment(0, 0, 0, temp_path=os.path.join(temp_dir, f"{task.id}.part0"))]

        n = self.segments
        if not task.accepts_ranges or size < MIN_SEGMENT_BYTES:
            n = 1
        else:
            max_segs = max(1, size // MIN_SEGMENT_BYTES)
            n = min(n, max_segs)

        seg_size = size // n
        segs: list[DownloadSegment] = []

        for i in range(n):
            start = i * seg_size
            end = size - 1 if i == n - 1 else start + seg_size - 1
            tmp = os.path.join(temp_dir, f"{task.id}.part{i}")
            segs.append(DownloadSegment(i, start, end, temp_path=tmp))

        return segs

    @staticmethod
    def _temp_dir_for(task: DownloadTask) -> str:
        """Return the temp directory path for a task."""
        try:
            from config.settings import get_download_directory
            from utils.file_categorizer import DownloadPathManager

            pm = DownloadPathManager(get_download_directory())
            return str(pm.get_temp_path())
        except (ImportError, KeyError, AttributeError, OSError):
            return task.save_path

    @staticmethod
    def _range_state(task: DownloadTask) -> dict:
        """Per-task state tracking servers that ignore HTTP Range requests."""
        st = getattr(task, "_range_state", None)
        if st is None:
            st = {"broken": False, "keeper": -1}
            task._range_state = st
        return st

    @staticmethod
    def _range_state_aborted(state: dict, seg_index: int) -> bool:
        """True when range support is broken and this segment is not the keeper."""
        return bool(state.get("broken")) and seg_index != state.get("keeper", -1)

    @staticmethod
    def _note_range_response(
        state: dict, seg_index: int, status: int, range_requested: bool
    ) -> None:
        """Record a 200 response to a Range request; first responder becomes keeper."""
        if status == 200 and range_requested and not state.get("broken"):
            state["broken"] = True
            state["keeper"] = seg_index

    async def _maybe_resolve_lfs_post_download(
        self, session: aiohttp.ClientSession, task: DownloadTask
    ) -> bool:
        """
        Check whether a small downloaded GitHub file is actually a Git LFS pointer.
        If so, deletes the pointer file and resolves the real LFS object, updating
        ``task`` for a follow-up download (or raising ``GitHubAdapterError``).
        Returns True if the task was updated to download the resolved LFS object.
        """
        if task._lfs_resolved:
            return False
        final_path = task.full_path
        if not os.path.exists(final_path):
            return False
        try:
            fsize = os.path.getsize(final_path)
        except OSError:
            return False
        if fsize <= 0 or fsize > 1024:
            return False

        is_gh = is_github_provider_url(task.original_url or task.url) or is_github_provider_url(
            task.url
        )
        try:
            with open(final_path, "rb") as fh:
                snippet = fh.read(1024)
        except OSError:
            return False

        lfs = parse_lfs_pointer(snippet)
        if lfs is None:
            return False
        if not is_gh:
            # Avoid corrupting legitimate non-GitHub text unless clearly LFS pointer
            pass

        # Never leave a raw Git LFS pointer file saved as the completed binary
        _safe_remove(final_path)

        gh_info = classify_github_url(task.original_url or task.url) or classify_github_url(
            task.url
        )
        owner = gh_info.owner if gh_info else ""
        repo = gh_info.repo if gh_info else ""

        web_host = "https://github.com"
        parsed_orig = urlparse(task.original_url or task.url)
        if (parsed_orig.hostname or "").lower() not in (
            "raw.githubusercontent.com",
            "gist.githubusercontent.com",
        ):
            if parsed_orig.scheme in ("http", "https") and parsed_orig.netloc:
                if not is_github_provider_url(task.original_url or task.url):
                    web_host = f"{parsed_orig.scheme}://{parsed_orig.netloc}"

        dl_url, dl_headers, resolved_size = await resolve_lfs_download(
            session,
            owner=owner,
            repo=repo,
            oid=lfs["oid"],
            size=lfs["size"],
            headers=task.headers,
            proxy=current_proxy(),
            web_host=web_host,
        )
        task._lfs_resolved = True
        task.url = dl_url
        task.total_size = resolved_size
        task.downloaded = 0
        task.expected_checksum = f"sha256:{lfs['oid']}"
        if dl_headers:
            merged_hdrs = dict(task.headers or {})
            merged_hdrs.update(dl_headers)
            task.headers = merged_hdrs
        task.segments = self._plan_segments(task)
        task._range_state = {"broken": False, "keeper": -1}
        return True

    async def _run_direct(self, task: DownloadTask):
        """Full direct-download pipeline: plan → parallel segments → merge (or zero-merge) → verify."""
        from config import settings as app_settings
        from core.mirror_accelerator import apply_mirror_url
        from core.resume_handler import hydrate_partial_segments

        if is_sandbox_url(task.url):
            task.state = DownloadState.ERROR
            task.error = sandbox_explanation_message(task.url)
            return

        if not task.original_url:
            rewritten = apply_mirror_url(task.url)
            if rewritten != task.url:
                task.original_url = task.url
                task.url = rewritten

        session = await self._get_session()

        if not task.segments:
            task.segments = self._plan_segments(task)

        has_part_files = any(os.path.exists(s.temp_path) for s in task.segments)
        use_zero_merge = bool(
            (
                task.zero_merge
                if task.zero_merge is not None
                else app_settings.get_zero_merge_direct()
            )
            and task.total_size > 0
            and task.accepts_ranges
            and len(task.segments) > 1
            and not has_part_files
        )

        if use_zero_merge:
            try:
                await self._run_direct_zero_merge(session, task)
                if await self._maybe_resolve_lfs_post_download(session, task):
                    await self._run_direct(task)
                return
            except asyncio.CancelledError:
                raise
            except (
                AuthenticationRequiredError,
                SandboxResourceError,
                GitHubAdapterError,
                AcquisitionError,
            ) as non_retry_exc:
                _safe_remove(task.full_path)
                task.state = DownloadState.ERROR
                if isinstance(non_retry_exc, AcquisitionError):
                    task.failure_category = non_retry_exc.category.value
                elif isinstance(non_retry_exc, SandboxResourceError):
                    task.failure_category = FailureCategory.UNSUPPORTED_LINK.value
                elif isinstance(non_retry_exc, AuthenticationRequiredError):
                    task.failure_category = FailureCategory.SIGN_IN_REQUIRED.value
                task.error = redact_text(str(non_retry_exc))
                log.error("[direct:zero-merge] %s failed: %s", task.filename, task.error)
                return
            except Exception as zm_exc:
                if task.downloaded == 0 and task.original_url and task.url != task.original_url:
                    log.warning(
                        "[direct] Mirror failed (%s), retrying with original URL %s",
                        redact_text(str(zm_exc)),
                        redact_url(task.original_url),
                    )
                    task.url = task.original_url
                    try:
                        await self._run_direct_zero_merge(session, task)
                        if await self._maybe_resolve_lfs_post_download(session, task):
                            await self._run_direct(task)
                        return
                    except Exception as retry_exc:
                        zm_exc = retry_exc
                task.state = DownloadState.ERROR
                task.error = redact_text(str(zm_exc))
                log.error("[direct:zero-merge] %s failed: %s", task.filename, task.error)
                return

        hydrate_partial_segments(task)

        if task.total_size > 0 and all(s.complete for s in task.segments):
            await self._merge_and_verify(task)
            task.state = DownloadState.COMPLETED
            task.completed_at = time.time()
            task._fire_state()
            return

        task.state = DownloadState.DOWNLOADING
        task.started_at = task.started_at or time.time()

        speed_task = asyncio.create_task(self._speed_loop(task))
        try:
            pending = [s for s in task.segments if not s.complete]
            if pending:
                try:
                    await asyncio.gather(
                        *[self._download_segment(session, task, s) for s in pending]
                    )
                except (
                    AuthenticationRequiredError,
                    SandboxResourceError,
                    GitHubAdapterError,
                    AcquisitionError,
                ):
                    raise
                except Exception as first_err:
                    # Do not mirror-fallback on GitHub /blob/ original web page or mirror when auth failed
                    gh_orig = (
                        classify_github_url(task.original_url)
                        if is_github_provider_url(task.original_url)
                        else None
                    )
                    can_fallback_orig = bool(
                        task.downloaded == 0
                        and task.original_url
                        and task.url != task.original_url
                        and is_retryable_error(first_err)
                        and getattr(first_err, "status", None) != 401
                        and not (gh_orig is not None and gh_orig.kind == "blob")
                    )
                    if can_fallback_orig:
                        log.warning(
                            "[direct] Mirror failed (%s), falling back to original URL %s",
                            redact_text(str(first_err)),
                            redact_url(task.original_url),
                        )
                        task.url = task.original_url
                        task._range_state = {"broken": False, "keeper": -1}
                        pending = [s for s in task.segments if not s.complete]
                        await asyncio.gather(
                            *[self._download_segment(session, task, s) for s in pending]
                        )
                    else:
                        raise

            if task.state in (DownloadState.PAUSED, DownloadState.CANCELLED):
                return

            incomplete = [s for s in task.segments if not s.complete]
            range_broken = bool((getattr(task, "_range_state", None) or {}).get("broken"))
            if incomplete and task.total_size > 0 and not range_broken:
                task.state = DownloadState.ERROR
                task.error = f"{len(incomplete)} segment(s) incomplete"
                return

            await self._merge_and_verify(task)

            if await self._maybe_resolve_lfs_post_download(session, task):
                speed_task.cancel()
                try:
                    await speed_task
                except asyncio.CancelledError:
                    pass
                await self._run_direct(task)
                return

            task.state = DownloadState.COMPLETED
            task.completed_at = time.time()

        except asyncio.CancelledError:
            raise
        except Exception as e:
            task.state = DownloadState.ERROR
            if isinstance(e, AcquisitionError):
                task.failure_category = e.category.value
            elif isinstance(e, AuthenticationRequiredError):
                task.failure_category = FailureCategory.SIGN_IN_REQUIRED.value
            elif isinstance(e, SandboxResourceError):
                task.failure_category = FailureCategory.UNSUPPORTED_LINK.value
            task.error = redact_text(str(e))
            log.error("[direct] %s failed: %s", task.filename, task.error)
        finally:
            speed_task.cancel()
            try:
                await speed_task
            except asyncio.CancelledError:
                pass

    async def _run_direct_zero_merge(
        self,
        session: aiohttp.ClientSession,
        task: DownloadTask,
    ) -> None:
        """
        Zero-merge direct download: pre-allocates `task.full_path` and writes
        concurrent byte-range segments directly at their final file offsets.
        """
        os.makedirs(task.save_path, exist_ok=True)
        final_path = task.full_path

        if not os.path.exists(final_path):
            for s in task.segments:
                s.downloaded = 0
                s.complete = False
            task.downloaded = 0

        open_flags = os.O_RDWR | os.O_CREAT | int(getattr(os, "O_BINARY", 0))
        fd = os.open(final_path, open_flags, 0o666)
        write_lock = threading.Lock()
        try:
            if task.total_size > 0:
                cur_size = os.fstat(fd).st_size
                if cur_size != task.total_size:
                    os.ftruncate(fd, task.total_size)

            task.downloaded = sum(s.downloaded for s in task.segments)
            if task.total_size > 0 and all(s.complete for s in task.segments):
                if task.expected_checksum:
                    _verify_checksum(final_path, task.expected_checksum)
                task.state = DownloadState.COMPLETED
                task.completed_at = time.time()
                task._fire_state()
                return

            task.state = DownloadState.DOWNLOADING
            task.started_at = task.started_at or time.time()
            speed_task = asyncio.create_task(self._speed_loop(task))
            try:
                pending = [s for s in task.segments if not s.complete]
                await asyncio.gather(
                    *[
                        self._download_segment_offset(session, task, s, fd, write_lock)
                        for s in pending
                    ]
                )
            finally:
                speed_task.cancel()
                try:
                    await speed_task
                except asyncio.CancelledError:
                    pass

            if task.state in (DownloadState.PAUSED, DownloadState.CANCELLED):
                return

            incomplete = [s for s in task.segments if not s.complete]
            range_broken = bool((getattr(task, "_range_state", None) or {}).get("broken"))
            if incomplete and task.total_size > 0 and not range_broken:
                task.state = DownloadState.ERROR
                task.error = f"{len(incomplete)} segment(s) incomplete"
                return

            if range_broken:
                keeper_idx = (getattr(task, "_range_state", None) or {}).get("keeper", -1)
                keeper = next((s for s in task.segments if s.index == keeper_idx), None)
                if keeper and keeper.downloaded > 0:
                    os.ftruncate(fd, keeper.downloaded)
                    task.total_size = keeper.downloaded
                    task.downloaded = keeper.downloaded
        finally:
            os.close(fd)

        actual = os.path.getsize(final_path)
        if task.total_size > 0 and actual != task.total_size:
            raise RuntimeError(
                f"Size mismatch after zero-merge write: expected {task.total_size:,} B, "
                f"got {actual:,} B for {task.filename}"
            )
        if task.expected_checksum:
            _verify_checksum(final_path, task.expected_checksum)

        task.state = DownloadState.COMPLETED
        task.completed_at = time.time()
        task._fire_state()
        log.info("[direct:zero-merge] Complete without temp parts: %s", task.filename)

    @staticmethod
    def _write_at_offset(fd: int, offset: int, data: bytes, lock: threading.Lock) -> None:
        if hasattr(os, "pwrite"):
            written = 0
            while written < len(data):
                n = os.pwrite(fd, data[written:], offset + written)
                if n <= 0:
                    raise OSError("Short pwrite")
                written += n
            return
        with lock:
            os.lseek(fd, offset, os.SEEK_SET)
            written = 0
            while written < len(data):
                n = os.write(fd, data[written:])
                if n <= 0:
                    raise OSError("Short write")
                written += n

    @staticmethod
    def _parse_content_range_total(headers: Mapping[str, Any] | None) -> int | None:
        """Extract total entity length from an HTTP Content-Range header (e.g. 'bytes */1024')."""
        if not headers:
            return None
        raw = ""
        for k, v in headers.items():
            if str(k).lower() == "content-range":
                raw = str(v or "")
                break
        if not raw:
            return None
        match = re.search(r"bytes\s+(?:\*/|\d+-\d+/)(\d+)", raw, re.IGNORECASE)
        if not match:
            return None
        try:
            return int(match.group(1))
        except (TypeError, ValueError):
            return None

    @classmethod
    def _validate_http_416(
        cls,
        task: DownloadTask,
        seg: DownloadSegment,
        already: int,
        resp_headers: Mapping[str, Any] | None = None,
    ) -> None:
        """
        Validate HTTP 416 (Range Not Satisfiable) before marking a segment complete.

        Only treats 416 as completion when the local byte state matches the expected
        segment bounds and the server's Content-Range representation (when present).
        Raises a structured RangeResumeError for oversized offsets, changed remote files,
        or unsatisfiable incomplete ranges.
        """
        expected = seg.expected_bytes
        range_start = seg.start + already
        task_total = int(task.total_size or 0)
        remote_total = cls._parse_content_range_total(resp_headers)

        if expected > 0 and already > expected:
            raise RangeResumeError(
                f"Stale oversized offset for segment {seg.index} of {task.filename}: "
                f"local={already:,} B exceeds expected={expected:,} B",
                reason="oversized_offset",
                seg_index=seg.index,
                local_offset=already,
                expected_bytes=expected,
                task_total_size=task_total,
                remote_total_size=remote_total,
            )

        if remote_total is not None:
            if task_total > 0 and remote_total != task_total:
                raise RangeResumeError(
                    f"Remote file changed for {task.filename}: expected {task_total:,} B, "
                    f"server reports {remote_total:,} B",
                    reason="remote_file_changed",
                    seg_index=seg.index,
                    local_offset=already,
                    expected_bytes=expected,
                    task_total_size=task_total,
                    remote_total_size=remote_total,
                )
            if range_start > remote_total:
                raise RangeResumeError(
                    f"Stale oversized offset for segment {seg.index} of {task.filename}: "
                    f"offset={range_start:,} exceeds remote size={remote_total:,} B",
                    reason="oversized_offset",
                    seg_index=seg.index,
                    local_offset=already,
                    expected_bytes=expected,
                    task_total_size=task_total,
                    remote_total_size=remote_total,
                )
            if expected > 0 and already < expected:
                raise RangeResumeError(
                    f"Remote file changed or truncated for {task.filename} "
                    f"(segment {seg.index}: {already:,}/{expected:,} B downloaded, "
                    f"server size {remote_total:,} B)",
                    reason="remote_file_changed",
                    seg_index=seg.index,
                    local_offset=already,
                    expected_bytes=expected,
                    task_total_size=task_total,
                    remote_total_size=remote_total,
                )
            if expected == 0:
                if already == remote_total:
                    if task_total == 0:
                        task.total_size = remote_total
                    return
                raise RangeResumeError(
                    f"Unsatisfiable range at offset {range_start:,} for {task.filename} "
                    f"(server size {remote_total:,} B)",
                    reason="range_mismatch",
                    seg_index=seg.index,
                    local_offset=already,
                    expected_bytes=expected,
                    task_total_size=task_total,
                    remote_total_size=remote_total,
                )
            return

        if expected > 0 and already == expected:
            return

        raise RangeResumeError(
            f"HTTP 416 Range Not Satisfiable at offset {range_start:,} for {task.filename} "
            f"(local {already:,} B, expected {expected:,} B)",
            reason="unsatisfiable_incomplete_range",
            seg_index=seg.index,
            local_offset=already,
            expected_bytes=expected,
            task_total_size=task_total,
            remote_total_size=None,
        )

    async def _download_segment_offset(
        self,
        session: aiohttp.ClientSession,
        task: DownloadTask,
        seg: DownloadSegment,
        fd: int,
        write_lock: threading.Lock,
    ) -> None:
        """Download one byte-range segment directly at its file offset (zero-merge)."""
        if seg.complete:
            return
        range_state = self._range_state(task)
        if self._range_state_aborted(range_state, seg.index):
            return

        already = max(0, int(seg.downloaded or 0))
        expected = seg.expected_bytes
        if expected > 0 and already > expected:
            raise RangeResumeError(
                f"Stale oversized offset for segment {seg.index} of {task.filename}: "
                f"local={already:,} B exceeds expected={expected:,} B",
                reason="oversized_offset",
                seg_index=seg.index,
                local_offset=already,
                expected_bytes=expected,
                task_total_size=int(task.total_size or 0),
            )

        headers = dict(task.headers)
        verifying_eof = False
        if seg.end > 0:
            range_start = seg.start + already
            if range_start > seg.end:
                if task.total_size > 0 and seg.end + 1 < task.total_size:
                    seg.complete = True
                    return
                headers["Range"] = f"bytes={range_start}-"
                verifying_eof = True
            else:
                headers["Range"] = f"bytes={range_start}-{seg.end}"

        proxy = current_proxy()

        for attempt in range(DEFAULT_RETRY_COUNT):
            try:
                req_ctx = _SafeResponseContext(
                    session,
                    "GET",
                    task.url,
                    headers=headers,
                    initial_url=task.url,
                    cookie_records=task.cookie_records,
                    proxy=proxy,
                )
                async with req_ctx as resp:
                    if resp.status == 401:
                        body_txt = ""
                        try:
                            body_txt = await resp.text()
                        except Exception:
                            pass
                        if is_github_provider_url(req_ctx.final_url) or is_github_provider_url(
                            task.url
                        ):
                            gh_err = classify_github_http_error(
                                401, resp.headers, body_txt, req_ctx.final_url
                            )
                            if gh_err is not None:
                                raise gh_err
                        raise AuthenticationRequiredError(
                            f"Authentication required (HTTP 401) for {redact_url(req_ctx.final_url)}"
                        )
                    if resp.status == 416:
                        self._validate_http_416(task, seg, already, resp.headers)
                        seg.complete = True
                        return
                    if is_github_provider_url(req_ctx.final_url) and resp.status in (403, 404, 429):
                        body_txt = ""
                        try:
                            body_txt = await resp.text()
                        except Exception:
                            pass
                        gh_err = classify_github_http_error(
                            resp.status, resp.headers, body_txt, req_ctx.final_url
                        )
                        if gh_err is not None:
                            raise gh_err
                    resp.raise_for_status()

                    if verifying_eof:
                        remote_total = self._parse_content_range_total(resp.headers)
                        if resp.status == 206 or (
                            remote_total is not None
                            and task.total_size > 0
                            and remote_total != task.total_size
                        ):
                            raise RangeResumeError(
                                f"Remote file changed for {task.filename}: expected "
                                f"{task.total_size:,} B, server reports {remote_total or 'larger'}",
                                reason="remote_file_changed",
                                status=resp.status,
                                seg_index=seg.index,
                                local_offset=already,
                                expected_bytes=expected,
                                task_total_size=int(task.total_size or 0),
                                remote_total_size=remote_total,
                            )
                        cl = int(resp.headers.get("Content-Length") or 0)
                        if task.total_size > 0 and cl > 0 and cl != task.total_size:
                            raise RangeResumeError(
                                f"Remote file changed for {task.filename}: expected "
                                f"{task.total_size:,} B, server reports {cl:,} B",
                                reason="remote_file_changed",
                                status=resp.status,
                                seg_index=seg.index,
                                local_offset=already,
                                expected_bytes=expected,
                                task_total_size=int(task.total_size or 0),
                                remote_total_size=cl,
                            )
                        seg.complete = True
                        return

                    self._note_range_response(
                        range_state, seg.index, resp.status, "Range" in headers
                    )
                    if self._range_state_aborted(range_state, seg.index):
                        return

                    if resp.status == 200 and "Range" in headers:
                        # Range ignored — keeper writes full stream sequentially from offset 0
                        task.downloaded = max(0, task.downloaded - seg.downloaded)
                        seg.downloaded = 0
                        write_base = 0
                    else:
                        if resp.status != 206 and already > 0:
                            task.downloaded = max(0, task.downloaded - seg.downloaded)
                            seg.downloaded = 0
                        write_base = seg.start

                    checked_html = False
                    async for chunk in resp.content.iter_chunked(CHUNK_SIZE):
                        if task.state in (DownloadState.PAUSED, DownloadState.CANCELLED):
                            return
                        if self._range_state_aborted(range_state, seg.index):
                            return
                        if not checked_html and chunk:
                            checked_html = True
                            if (
                                resp.status == 200
                                and seg.index == 0
                                and write_base == 0
                                and seg.downloaded == 0
                            ):
                                html_err = classify_html_response_error(
                                    req_ctx.final_url,
                                    resp.status,
                                    resp.headers,
                                    chunk,
                                    expected_filename=task.filename,
                                )
                                if html_err is not None:
                                    raise html_err
                        offset = write_base + seg.downloaded
                        self._write_at_offset(fd, offset, chunk, write_lock)
                        await self.speed_limiter.consume(len(chunk))
                        seg.downloaded += len(chunk)
                        task.downloaded += len(chunk)
                        task._fire_progress()

                if seg.expected_bytes == 0 or seg.downloaded >= seg.expected_bytes:
                    seg.complete = True
                return
            except (
                asyncio.CancelledError,
                RangeResumeError,
                AuthenticationRequiredError,
                SandboxResourceError,
                GitHubAdapterError,
                AcquisitionError,
            ):
                raise
            except aiohttp.ClientResponseError as e:
                if e.status == 401:
                    raise AuthenticationRequiredError(
                        f"Authentication required (HTTP 401) for {redact_url(task.url)}"
                    ) from e
                if e.status in (403, 404, 410):
                    raise
                if attempt == DEFAULT_RETRY_COUNT - 1:
                    raise
                await asyncio.sleep(RETRY_DELAY * (2**attempt))
            except Exception:
                if attempt == DEFAULT_RETRY_COUNT - 1:
                    raise
                await asyncio.sleep(RETRY_DELAY * (2**attempt))

    async def _download_segment(
        self,
        session: aiohttp.ClientSession,
        task: DownloadTask,
        seg: DownloadSegment,
    ):
        """Download one byte-range segment with retry and partial-resume."""
        if seg.complete:
            return

        range_state = self._range_state(task)
        if self._range_state_aborted(range_state, seg.index):
            return

        os.makedirs(os.path.dirname(seg.temp_path) or ".", exist_ok=True)

        already = (
            os.path.getsize(seg.temp_path)
            if os.path.exists(seg.temp_path)
            else max(0, int(seg.downloaded or 0))
        )
        if already > 0:
            seg.downloaded = already
            task.downloaded = max(0, task.downloaded)

        expected = seg.expected_bytes
        if expected > 0 and already > expected:
            raise RangeResumeError(
                f"Stale oversized offset for segment {seg.index} of {task.filename}: "
                f"local={already:,} B exceeds expected={expected:,} B",
                reason="oversized_offset",
                seg_index=seg.index,
                local_offset=already,
                expected_bytes=expected,
                task_total_size=int(task.total_size or 0),
            )

        headers = dict(task.headers)
        verifying_eof = False
        if seg.end > 0:
            range_start = seg.start + already
            if range_start > seg.end:
                if task.total_size > 0 and seg.end + 1 < task.total_size:
                    seg.complete = True
                    return
                headers["Range"] = f"bytes={range_start}-"
                verifying_eof = True
            else:
                headers["Range"] = f"bytes={range_start}-{seg.end}"

        proxy = current_proxy()

        use_wreq_primary = bool(
            WREQ_AVAILABLE
            and wreq_stream_download is not None
            and (
                match_identity_preset(task.url) is not None
                or bool(task.source_user_agent)
                or bool(task.client_profile)
                or "googlevideo.com" in task.url.lower()
            )
        )
        if use_wreq_primary:
            try:
                await self._download_segment_wreq(
                    url=task.url,
                    task=task,
                    seg=seg,
                    headers=headers,
                    proxy=proxy,
                    already=already,
                )
                return
            except (
                WreqPermanentError,
                RangeResumeError,
                AuthenticationRequiredError,
                SandboxResourceError,
                GitHubAdapterError,
                asyncio.CancelledError,
            ):
                raise
            except Exception as wreq_err:
                log.debug(
                    "[direct] wreq primary failed for seg %d (%s), trying aiohttp fallback",
                    seg.index,
                    redact_text(str(wreq_err)),
                )

        for attempt in range(DEFAULT_RETRY_COUNT):
            try:
                req_ctx = _SafeResponseContext(
                    session,
                    "GET",
                    task.url,
                    headers=headers,
                    initial_url=task.url,
                    cookie_records=task.cookie_records,
                    proxy=proxy,
                )
                async with req_ctx as resp:
                    if resp.status == 401:
                        body_txt = ""
                        try:
                            body_txt = await resp.text()
                        except Exception:
                            pass
                        if is_github_provider_url(req_ctx.final_url) or is_github_provider_url(
                            task.url
                        ):
                            gh_err = classify_github_http_error(
                                401, resp.headers, body_txt, req_ctx.final_url
                            )
                            if gh_err is not None:
                                raise gh_err
                        raise AuthenticationRequiredError(
                            f"Authentication required (HTTP 401) for {redact_url(req_ctx.final_url)}"
                        )
                    if resp.status == 416:
                        self._validate_http_416(task, seg, already, resp.headers)
                        seg.complete = True
                        return
                    if is_github_provider_url(req_ctx.final_url) and resp.status in (403, 404, 429):
                        body_txt = ""
                        try:
                            body_txt = await resp.text()
                        except Exception:
                            pass
                        gh_err = classify_github_http_error(
                            resp.status, resp.headers, body_txt, req_ctx.final_url
                        )
                        if gh_err is not None:
                            raise gh_err
                    resp.raise_for_status()

                    if verifying_eof:
                        remote_total = self._parse_content_range_total(resp.headers)
                        if resp.status == 206 or (
                            remote_total is not None
                            and task.total_size > 0
                            and remote_total != task.total_size
                        ):
                            raise RangeResumeError(
                                f"Remote file changed for {task.filename}: expected "
                                f"{task.total_size:,} B, server reports {remote_total or 'larger'}",
                                reason="remote_file_changed",
                                status=resp.status,
                                seg_index=seg.index,
                                local_offset=already,
                                expected_bytes=expected,
                                task_total_size=int(task.total_size or 0),
                                remote_total_size=remote_total,
                            )
                        cl = int(resp.headers.get("Content-Length") or 0)
                        if task.total_size > 0 and cl > 0 and cl != task.total_size:
                            raise RangeResumeError(
                                f"Remote file changed for {task.filename}: expected "
                                f"{task.total_size:,} B, server reports {cl:,} B",
                                reason="remote_file_changed",
                                status=resp.status,
                                seg_index=seg.index,
                                local_offset=already,
                                expected_bytes=expected,
                                task_total_size=int(task.total_size or 0),
                                remote_total_size=cl,
                            )
                        seg.complete = True
                        return

                    self._note_range_response(
                        range_state, seg.index, resp.status, "Range" in headers
                    )
                    if self._range_state_aborted(range_state, seg.index):
                        return

                    write_mode = "ab" if already > 0 and resp.status == 206 else "wb"
                    if write_mode == "wb":
                        seg.downloaded = 0

                    checked_html = False
                    abort_html: HTMLInsteadOfFileError | None = None
                    async with aiofiles.open(seg.temp_path, write_mode) as f:
                        async for chunk in resp.content.iter_chunked(CHUNK_SIZE):
                            if task.state in (DownloadState.PAUSED, DownloadState.CANCELLED):
                                return
                            if self._range_state_aborted(range_state, seg.index):
                                return
                            if not checked_html and chunk:
                                checked_html = True
                                if resp.status == 200 and seg.index == 0 and already == 0:
                                    html_err = classify_html_response_error(
                                        req_ctx.final_url,
                                        resp.status,
                                        resp.headers,
                                        chunk,
                                        expected_filename=task.filename,
                                    )
                                    if html_err is not None:
                                        abort_html = html_err
                                        break
                            await f.write(chunk)
                            await self.speed_limiter.consume(len(chunk))
                            seg.downloaded += len(chunk)
                            task.downloaded += len(chunk)
                            task._fire_progress()

                    if abort_html is not None:
                        _safe_remove(seg.temp_path)
                        raise abort_html

                if seg.expected_bytes == 0 or seg.downloaded >= seg.expected_bytes:
                    seg.complete = True
                return

            except (
                asyncio.CancelledError,
                RangeResumeError,
                AuthenticationRequiredError,
                SandboxResourceError,
                GitHubAdapterError,
                AcquisitionError,
            ):
                raise
            except aiohttp.ClientResponseError as e:
                if e.status == 401:
                    raise AuthenticationRequiredError(
                        f"Authentication required (HTTP 401) for {redact_url(task.url)}"
                    ) from e
                if e.status in (403, 429) and WREQ_AVAILABLE and wreq_stream_download is not None:
                    try:
                        log.info(
                            "[direct] HTTP %s for seg %d — retrying via wreq browser emulation",
                            e.status,
                            seg.index,
                        )
                        await self._download_segment_wreq(
                            url=task.url,
                            task=task,
                            seg=seg,
                            headers=headers,
                            proxy=proxy,
                            already=already,
                        )
                        return
                    except WreqPermanentError:
                        raise
                    except Exception as wreq_exc:
                        log.debug(
                            "[direct] wreq fallback failed for seg %d: %s", seg.index, wreq_exc
                        )
                if e.status in (403, 404, 410):
                    raise
                if attempt == DEFAULT_RETRY_COUNT - 1:
                    raise
                log.warning(
                    "[direct] seg %d retry %d/%d (%s): %s",
                    seg.index,
                    attempt + 1,
                    DEFAULT_RETRY_COUNT,
                    task.filename,
                    redact_text(str(e)),
                )
                await asyncio.sleep(RETRY_DELAY * (2**attempt))
            except Exception as e:
                if attempt == DEFAULT_RETRY_COUNT - 1:
                    raise
                log.warning(
                    "[direct] seg %d retry %d/%d (%s): %s",
                    seg.index,
                    attempt + 1,
                    DEFAULT_RETRY_COUNT,
                    task.filename,
                    redact_text(str(e)),
                )
                await asyncio.sleep(RETRY_DELAY * (2**attempt))

    async def _download_segment_wreq(
        self,
        *,
        url: str,
        task: DownloadTask,
        seg: DownloadSegment,
        headers: dict[str, str],
        proxy: str | None,
        already: int = 0,
        range_state: dict | None = None,
    ) -> int:
        """Stream one byte-range segment using Ghost-Downloader-3's wreq client."""
        if not WREQ_AVAILABLE or wreq_stream_download is None:
            raise RuntimeError("wreq streaming helper unavailable")

        if range_state is None:
            range_state = self._range_state(task)

        os.makedirs(os.path.dirname(seg.temp_path) or ".", exist_ok=True)
        write_mode = "ab" if (already > 0 and seg.end > 0) else "wb"
        if write_mode == "wb":
            seg.downloaded = 0

        async with aiofiles.open(seg.temp_path, write_mode) as f:

            async def _on_chunk(chunk: bytes) -> None:
                if task.state in (DownloadState.PAUSED, DownloadState.CANCELLED):
                    return
                await f.write(chunk)
                await self.speed_limiter.consume(len(chunk))
                seg.downloaded += len(chunk)
                task.downloaded += len(chunk)
                task._fire_progress()

            status, _resp_hdrs = await wreq_stream_download(
                url,
                _on_chunk,
                headers=headers,
                proxy=proxy,
                timeout=READ_TIMEOUT,
                source_user_agent=task.source_user_agent,
                client_profile=task.client_profile or None,
                initial_url=task.url,
                cookie_records=task.cookie_records,
                should_stop=lambda: task.state in (DownloadState.PAUSED, DownloadState.CANCELLED)
                or self._range_state_aborted(range_state, seg.index),
            )

        if status == 416:
            self._validate_http_416(task, seg, already, _resp_hdrs or {})
            seg.complete = True
            return status
        if task.state in (DownloadState.PAUSED, DownloadState.CANCELLED):
            return status
        self._note_range_response(
            range_state,
            seg.index,
            status,
            any(k.lower() == "range" for k in headers),
        )
        if self._range_state_aborted(range_state, seg.index):
            return status
        if seg.expected_bytes == 0 or seg.downloaded >= seg.expected_bytes:
            seg.complete = True
        return status

    async def _merge_and_verify(self, task: DownloadTask):
        """Concatenate segment temp files, move to final path, verify checksum."""
        task.state = DownloadState.MERGING
        task._fire_state()

        os.makedirs(task.save_path, exist_ok=True)
        temp_dir = self._temp_dir_for(task)
        temp_out_path = os.path.join(temp_dir, task.filename)

        try:
            # Use larger buffer for better performance
            MERGE_CHUNK_SIZE = CHUNK_SIZE * 8  # 1MB chunks

            range_state = getattr(task, "_range_state", None) or {}
            ordered = sorted(task.segments, key=lambda s: s.index)
            if range_state.get("broken"):
                # The server ignored Range requests, so each finished part
                # holds a full copy of the file — merge means keeping the
                # keeper segment's part instead of concatenating.
                keeper_idx = range_state.get("keeper", -1)
                ordered = [s for s in ordered if s.index == keeper_idx and s.complete]
                if not ordered and task.total_size > 0:
                    ordered = [
                        s
                        for s in sorted(task.segments, key=lambda s: s.index)
                        if s.complete
                        and os.path.exists(s.temp_path)
                        and os.path.getsize(s.temp_path) == task.total_size
                    ][:1]
                if not ordered:
                    raise RuntimeError(
                        "Server does not support range requests and no complete "
                        "segment was produced"
                    )

            async with aiofiles.open(temp_out_path, "wb") as out:
                for seg in ordered:
                    if not os.path.exists(seg.temp_path):
                        if seg.expected_bytes > 0:
                            log.warning("Missing segment file: %s", seg.temp_path)
                        continue
                    if os.path.getsize(seg.temp_path) == 0:
                        log.warning("Empty segment file: %s", seg.temp_path)
                        continue
                    async with aiofiles.open(seg.temp_path, "rb") as part:
                        while True:
                            data = await part.read(MERGE_CHUNK_SIZE)
                            if not data:
                                break
                            await out.write(data)
                    _safe_remove(seg.temp_path)
                if range_state.get("broken"):
                    for s in task.segments:
                        _safe_remove(s.temp_path)

            if task.total_size > 0:
                actual = os.path.getsize(temp_out_path)
                if actual != task.total_size:
                    raise RuntimeError(
                        f"Size mismatch after merge: expected {task.total_size:,} B, "
                        f"got {actual:,} B for {task.filename}"
                    )

            if task.expected_checksum:
                _verify_checksum(temp_out_path, task.expected_checksum)

            final = task.full_path
            if temp_out_path != final:
                os.makedirs(os.path.dirname(final), exist_ok=True)
                try:
                    await aiofiles.os.replace(temp_out_path, final)
                except (ImportError, AttributeError, OSError):
                    await asyncio.to_thread(shutil.move, temp_out_path, final)

            log.info("[direct] Merge complete: %s", task.filename)

        except Exception as e:
            log.error("[direct] Merge failed for %s: %s", task.filename, e)
            raise

    async def _fetch_hls_init_bytes(
        self,
        session: aiohttp.ClientSession,
        init_url: str,
        start: int,
        length: int,
        headers: dict,
        proxy: str | None,
        init_cache: dict[tuple[str, int, int], bytes],
        *,
        initial_url: str = "",
        cookie_records: Sequence[Mapping[str, Any]] | None = None,
    ) -> bytes:
        cache_key = (init_url, start, length)
        if cache_key in init_cache:
            return init_cache[cache_key]
        req_headers = dict(headers)
        if length > 0:
            req_headers["Range"] = f"bytes={start}-{start + length - 1}"
        timeout = aiohttp.ClientTimeout(sock_read=HLS_SEGMENT_TIMEOUT)
        anchor = initial_url or init_url
        try:
            async with _SafeResponseContext(
                session,
                "GET",
                init_url,
                headers=req_headers,
                initial_url=anchor,
                cookie_records=cookie_records,
                proxy=proxy,
                timeout=timeout,
            ) as resp:
                if getattr(resp, "status", 200) == 401:
                    raise AuthenticationRequiredError(
                        f"Authentication required for HLS init section (HTTP 401): {redact_url(init_url)}"
                    )
                resp.raise_for_status()
                data = await resp.read()
        except AuthenticationRequiredError:
            raise
        except Exception:
            if WREQ_AVAILABLE:
                data = await wreq_fetch_bytes(
                    init_url,
                    headers=req_headers,
                    proxy=proxy,
                    timeout=HLS_SEGMENT_TIMEOUT,
                    initial_url=anchor,
                    cookie_records=cookie_records,
                )
            else:
                raise
        init_cache[cache_key] = data
        return data

    @staticmethod
    async def _concat_ts_segments(seg_paths: list[str], out_path: str) -> str:
        """Byte-concatenate MPEG-TS segments without ffmpeg. Returns the output path."""
        ts_path = os.path.splitext(out_path)[0] + ".ts"
        async with aiofiles.open(ts_path, "wb") as out_f:
            for path in seg_paths:
                async with aiofiles.open(path, "rb") as in_f:
                    while True:
                        chunk = await in_f.read(1024 * 1024)
                        if not chunk:
                            break
                        await out_f.write(chunk)
        return ts_path

    async def _mux_hls_segments(
        self,
        session: aiohttp.ClientSession,
        task: DownloadTask,
        segments: list[StreamSegment],
        out_path: str,
        media_url: str,
        proxy: str | None,
        init_cache: dict[tuple[str, int, int], bytes],
    ) -> str:
        """Assemble downloaded HLS segments (MPEG-TS or fMP4 with EXT-X-MAP) into out_path.

        Returns the actual output path (may differ from out_path when the
        ffmpeg-less TS concatenation fallback is used).
        """
        seg_paths = [s.temp_path for s in segments if os.path.exists(s.temp_path)]
        if not seg_paths:
            raise RuntimeError("No HLS segment files to merge")

        has_init = any(s.init_url for s in segments)
        if has_init:
            combined_tmp = f"{out_path}.fmp4_combined.mp4"
            try:
                last_init_key: tuple[str, int, int] | None = None
                async with aiofiles.open(combined_tmp, "wb") as out_f:
                    for seg in segments:
                        if not os.path.exists(seg.temp_path):
                            continue
                        if seg.init_url:
                            ikey = (
                                seg.init_url,
                                seg.init_byterange_start,
                                seg.init_byterange_length,
                            )
                            if ikey != last_init_key:
                                init_bytes = await self._fetch_hls_init_bytes(
                                    session,
                                    seg.init_url,
                                    seg.init_byterange_start,
                                    seg.init_byterange_length,
                                    task.headers,
                                    proxy,
                                    init_cache,
                                    initial_url=task.stream_manifest_url or task.url,
                                    cookie_records=task.cookie_records,
                                )
                                await out_f.write(init_bytes)
                                last_init_key = ikey
                        async with aiofiles.open(seg.temp_path, "rb") as in_f:
                            await out_f.write(await in_f.read())
                try:
                    await _ffmpeg_run(
                        [
                            "-y",
                            "-i",
                            combined_tmp,
                            "-c",
                            "copy",
                            "-movflags",
                            "+faststart",
                            out_path,
                        ],
                        description=f"remux-fmp4→{os.path.basename(out_path)}",
                    )
                except Exception as ffmpeg_err:
                    log.warning(
                        "[HLS] fMP4 ffmpeg remux failed (%s) — keeping combined MP4", ffmpeg_err
                    )
                    shutil.move(combined_tmp, out_path)
            finally:
                _safe_remove(combined_tmp)
            return out_path

        try:
            await ffmpeg_concat_segments(seg_paths, out_path, task.filename)
        except Exception as ffmpeg_err:
            log.warning("[HLS] ffmpeg concat failed (%s) — trying direct ffmpeg remux", ffmpeg_err)
            try:
                await ffmpeg_remux_url(media_url, out_path, task.headers, proxy=proxy)
            except Exception as remux_err:
                log.warning(
                    "[HLS] ffmpeg remux failed (%s) — using raw TS concatenation", remux_err
                )
                ts_path = await self._concat_ts_segments(seg_paths, out_path)
                if ts_path != out_path:
                    task.filename = os.path.basename(ts_path)
                return ts_path
        return out_path

    async def _run_hls(self, task: DownloadTask):
        """
        Full HLS download pipeline powered by `m3u8`:
          1. Fetch master playlist → select best variant (+ paired EXT-X-MEDIA audio if present)
          2. Fetch media playlist(s) → build StreamSegment list (AES-128, byteranges, fMP4 EXT-X-MAP)
          3. Download all segments in parallel (with concurrency cap + AES key caching)
          4. Decrypt AES-128 segments if encrypted
          5. Mux via ffmpeg concat / fMP4 remux / A+V merge → .mp4
        """
        session = await self._get_session()
        proxy = current_proxy()
        manifest = task.stream_manifest_url or task.url

        task.state = DownloadState.DOWNLOADING
        task.started_at = task.started_at or time.time()

        speed_task = asyncio.create_task(self._speed_loop(task))
        audio_segments: list[StreamSegment] = []

        try:
            manifest_text = await self._fetch_text(
                session,
                manifest,
                task.headers,
                proxy,
                initial_url=manifest,
                cookie_records=task.cookie_records,
            )

            media_url = manifest
            audio_url = ""
            hls_subtitles: list[dict[str, Any]] = []
            for _ in range(2):
                is_master = "#EXT-X-STREAM-INF" in manifest_text
                if not is_master and M3U8_AVAILABLE and m3u8 is not None:
                    try:
                        is_master = bool(
                            getattr(m3u8.loads(manifest_text, uri=media_url), "is_variant", False)
                        )
                    except Exception:
                        pass
                if not is_master:
                    break
                if not hls_subtitles:
                    hls_subtitles = _parse_hls_subtitles(manifest_text, media_url)
                variants = _parse_hls_master(manifest_text, media_url)
                if not variants:
                    raise RuntimeError("HLS master playlist has no variants")
                chosen = _select_stream_variant(variants, task.preferred_quality)
                media_url = chosen["url"]
                if chosen.get("audio_url") and not audio_url:
                    audio_url = chosen["audio_url"]
                log.info(
                    "[HLS] Selected variant: %s (bandwidth=%s%s)",
                    chosen.get("resolution", "?"),
                    chosen.get("bandwidth", "?"),
                    ", separate-audio" if audio_url else "",
                )
                manifest_text = await self._fetch_text(
                    session,
                    media_url,
                    task.headers,
                    proxy,
                    initial_url=manifest,
                    cookie_records=task.cookie_records,
                )

            if "METHOD=SAMPLE-AES" in manifest_text.upper():
                log.info("[HLS] Detected SAMPLE-AES DRM playlist — delegating to yt-dlp")
                speed_task.cancel()
                try:
                    await speed_task
                except asyncio.CancelledError:
                    pass
                await self._run_ytdlp(task)
                return

            raw_segs = _parse_hls_media(manifest_text, media_url)
            if not raw_segs:
                raise RuntimeError("HLS media playlist contained no segments")

            temp_dir = self._temp_dir_for(task)
            os.makedirs(temp_dir, exist_ok=True)

            if not task.stream_segments:
                task.stream_segments = [
                    StreamSegment(
                        url=s["url"],
                        index=i,
                        duration_sec=s.get("duration", 0.0),
                        temp_path=os.path.join(
                            temp_dir,
                            f"{task.id}_hls_{i:05d}.{'m4s' if s.get('init_url') else 'ts'}",
                        ),
                        key_url=s.get("key_url", ""),
                        key_iv=s.get("key_iv", ""),
                        byterange_start=s.get("byterange_start", 0),
                        byterange_length=s.get("byterange_length", 0),
                        media_sequence=s.get("media_sequence", i),
                        init_url=s.get("init_url", ""),
                        init_byterange_start=s.get("init_byterange_start", 0),
                        init_byterange_length=s.get("init_byterange_length", 0),
                    )
                    for i, s in enumerate(raw_segs)
                ]

            if audio_url:
                audio_manifest_text = await self._fetch_text(
                    session,
                    audio_url,
                    task.headers,
                    proxy,
                    initial_url=manifest,
                    cookie_records=task.cookie_records,
                )
                if "METHOD=SAMPLE-AES" in audio_manifest_text.upper():
                    audio_url = ""
                else:
                    raw_audio_segs = _parse_hls_media(audio_manifest_text, audio_url)
                    if raw_audio_segs:
                        audio_segments = [
                            StreamSegment(
                                url=s["url"],
                                index=i,
                                duration_sec=s.get("duration", 0.0),
                                temp_path=os.path.join(
                                    temp_dir,
                                    f"{task.id}_hls_audio_{i:05d}.{'m4s' if s.get('init_url') else 'ts'}",
                                ),
                                key_url=s.get("key_url", ""),
                                key_iv=s.get("key_iv", ""),
                                byterange_start=s.get("byterange_start", 0),
                                byterange_length=s.get("byterange_length", 0),
                                media_sequence=s.get("media_sequence", i),
                                init_url=s.get("init_url", ""),
                                init_byterange_start=s.get("init_byterange_start", 0),
                                init_byterange_length=s.get("init_byterange_length", 0),
                            )
                            for i, s in enumerate(raw_audio_segs)
                        ]

            key_cache: dict[str, bytes] = {}
            init_cache: dict[tuple[str, int, int], bytes] = {}

            is_endlist = "#EXT-X-ENDLIST" in manifest_text
            if not is_endlist and M3U8_AVAILABLE and m3u8 is not None:
                try:
                    is_endlist = bool(
                        getattr(m3u8.loads(manifest_text, uri=media_url), "is_endlist", False)
                    )
                except Exception:
                    pass

            target_dur = 2.0
            td_m = re.search(r"#EXT-X-TARGETDURATION:(\d+(?:\.\d+)?)", manifest_text)
            if td_m:
                try:
                    target_dur = float(td_m.group(1))
                except ValueError:
                    target_dur = 2.0
            poll_interval = max(0.2, min(target_dur * 0.5, 4.0))

            pending = [s for s in task.stream_segments if not s.complete] + [
                s for s in audio_segments if not s.complete
            ]
            max_workers = min(getattr(task, "_max_concurrent_fragments", 4), len(pending))
            await self._bounded_gather(
                [
                    self._download_hls_segment(session, task, s, proxy, key_cache=key_cache)
                    for s in pending
                ],
                concurrency=max(1, max_workers),
            )

            # Live HLS recording loop: poll dynamic playlists until #EXT-X-ENDLIST or stop_live_requested
            if (
                not is_endlist
                and task.state == DownloadState.DOWNLOADING
                and not task.stop_live_requested
            ):
                task.is_live = True
                task._fire_state()
                seen_keys = {(s.media_sequence, s.url) for s in task.stream_segments}
                next_idx = len(task.stream_segments)
                stale_polls = 0
                while (
                    not is_endlist
                    and task.state == DownloadState.DOWNLOADING
                    and not task.stop_live_requested
                ):
                    slept = 0.0
                    while slept < poll_interval:
                        if task.stop_live_requested or task.state != DownloadState.DOWNLOADING:
                            break
                        step = min(0.2, poll_interval - slept)
                        await asyncio.sleep(step)
                        slept += step
                    if task.stop_live_requested or task.state != DownloadState.DOWNLOADING:
                        break
                    try:
                        live_text = await self._fetch_text(
                            session,
                            media_url,
                            task.headers,
                            proxy,
                            initial_url=manifest,
                            cookie_records=task.cookie_records,
                        )
                    except Exception as poll_exc:
                        log.warning(
                            "[HLS-live] Poll stopped (%s) — finalizing captured recording", poll_exc
                        )
                        break

                    if "#EXT-X-ENDLIST" in live_text:
                        is_endlist = True
                    live_raw = _parse_hls_media(live_text, media_url)
                    new_segs: list[StreamSegment] = []
                    for s in live_raw:
                        seg_key = (s.get("media_sequence", 0), s["url"])
                        if seg_key in seen_keys:
                            continue
                        seen_keys.add(seg_key)
                        seg_obj = StreamSegment(
                            url=s["url"],
                            index=next_idx,
                            duration_sec=s.get("duration", 0.0),
                            temp_path=os.path.join(
                                temp_dir,
                                f"{task.id}_hls_{next_idx:05d}.{'m4s' if s.get('init_url') else 'ts'}",
                            ),
                            key_url=s.get("key_url", ""),
                            key_iv=s.get("key_iv", ""),
                            byterange_start=s.get("byterange_start", 0),
                            byterange_length=s.get("byterange_length", 0),
                            media_sequence=s.get("media_sequence", next_idx),
                            init_url=s.get("init_url", ""),
                            init_byterange_start=s.get("init_byterange_start", 0),
                            init_byterange_length=s.get("init_byterange_length", 0),
                        )
                        task.stream_segments.append(seg_obj)
                        new_segs.append(seg_obj)
                        next_idx += 1

                    if new_segs:
                        stale_polls = 0
                        await self._bounded_gather(
                            [
                                self._download_hls_segment(
                                    session, task, s, proxy, key_cache=key_cache
                                )
                                for s in new_segs
                            ],
                            concurrency=max(
                                1, min(getattr(task, "_max_concurrent_fragments", 4), len(new_segs))
                            ),
                        )
                    else:
                        stale_polls += 1
                        if stale_polls >= 30:
                            log.info(
                                "[HLS-live] Playlist unchanged for 30 polls — finalizing capture"
                            )
                            break

            if task.state in (DownloadState.PAUSED, DownloadState.CANCELLED) and not (
                task.stop_live_requested and task.state != DownloadState.CANCELLED
            ):
                return

            task.state = DownloadState.MERGING
            task._fire_state()

            os.makedirs(task.save_path, exist_ok=True)
            out_path = task.full_path

            video_tmp = ""
            audio_tmp = ""
            if audio_segments:
                video_tmp = os.path.join(temp_dir, f"{task.id}_hls_video_mux.mp4")
                audio_tmp = os.path.join(temp_dir, f"{task.id}_hls_audio_mux.m4a")
                video_out = audio_out = ""
                try:
                    video_out = await self._mux_hls_segments(
                        session, task, task.stream_segments, video_tmp, media_url, proxy, init_cache
                    )
                    audio_out = await self._mux_hls_segments(
                        session,
                        task,
                        audio_segments,
                        audio_tmp,
                        audio_url,
                        proxy,
                        init_cache,
                    )
                    await ffmpeg_merge_av_tracks(video_out, audio_out, out_path)
                finally:
                    _safe_remove(video_out or video_tmp)
                    _safe_remove(audio_out or audio_tmp)
            else:
                out_path = await self._mux_hls_segments(
                    session, task, task.stream_segments, out_path, media_url, proxy, init_cache
                )

            for seg in task.stream_segments:
                _safe_remove(seg.temp_path)
            for seg in audio_segments:
                _safe_remove(seg.temp_path)

            if task.expected_checksum and os.path.exists(out_path):
                _verify_checksum(out_path, task.expected_checksum)

            if os.path.exists(out_path):
                task.total_size = max(task.total_size, os.path.getsize(out_path))
                task.downloaded = task.total_size

            await self._download_sidecar_subtitles(
                session, task, hls_subtitles, proxy=proxy, initial_url=manifest
            )

            task.state = DownloadState.COMPLETED
            task.completed_at = time.time()
            log.info("[HLS] Complete: %s  (%d segments)", task.filename, len(task.stream_segments))

        except asyncio.CancelledError:
            raise
        except (AuthenticationRequiredError, SandboxResourceError, AcquisitionError) as auth_err:
            task.state = DownloadState.ERROR
            if isinstance(auth_err, AcquisitionError):
                task.failure_category = auth_err.category.value
            task.error = redact_text(str(auth_err))
            log.error("[HLS] %s failed: %s", task.filename, task.error)
        except Exception as e:
            log.warning(
                "[HLS] Native HLS pipeline failed (%s) — falling back to yt-dlp",
                redact_text(str(e)),
            )
            for seg in task.stream_segments:
                _safe_remove(seg.temp_path)
            for seg in audio_segments:
                _safe_remove(seg.temp_path)
            task.stream_segments.clear()
            await self._run_ytdlp(task)
        finally:
            speed_task.cancel()
            try:
                await speed_task
            except asyncio.CancelledError:
                pass

    async def _download_hls_segment(
        self,
        session: aiohttp.ClientSession,
        task: DownloadTask,
        seg: StreamSegment,
        proxy: str | None,
        key_cache: dict[str, bytes] | None = None,
    ):
        """Download + optionally decrypt one HLS segment."""
        if seg.complete:
            return
        if task.state in (DownloadState.PAUSED, DownloadState.CANCELLED):
            return

        seg_timeout = aiohttp.ClientTimeout(sock_read=HLS_SEGMENT_TIMEOUT)
        manifest_anchor = task.stream_manifest_url or task.url

        headers = dict(task.headers)
        if seg.byterange_length > 0:
            end = seg.byterange_start + seg.byterange_length - 1
            headers["Range"] = f"bytes={seg.byterange_start}-{end}"

        for attempt in range(DEFAULT_RETRY_COUNT):
            try:
                async with _SafeResponseContext(
                    session,
                    "GET",
                    seg.url,
                    headers=headers,
                    initial_url=manifest_anchor,
                    cookie_records=task.cookie_records,
                    proxy=proxy,
                    timeout=seg_timeout,
                ) as resp:
                    if getattr(resp, "status", 200) == 401:
                        raise AuthenticationRequiredError(
                            f"Authentication required for HLS segment (HTTP 401): {redact_url(seg.url)}"
                        )
                    resp.raise_for_status()
                    data = await resp.read()

                if seg.key_url:
                    data = await _decrypt_segment(
                        data,
                        seg.key_url,
                        seg.key_iv,
                        session,
                        proxy,
                        seg.index,
                        headers=task.headers,
                        key_cache=key_cache,
                        media_sequence=seg.media_sequence,
                        initial_url=manifest_anchor,
                        cookie_records=task.cookie_records,
                    )

                os.makedirs(os.path.dirname(seg.temp_path) or ".", exist_ok=True)
                async with aiofiles.open(seg.temp_path, "wb") as f:
                    await f.write(data)

                seg.complete = True
                task.downloaded += len(data)
                task._fire_progress()
                return

            except (asyncio.CancelledError, AuthenticationRequiredError, SandboxResourceError):
                raise
            except Exception as e:
                if getattr(e, "status", None) == 401:
                    raise AuthenticationRequiredError(
                        f"Authentication required for HLS segment (HTTP 401): {redact_url(seg.url)}"
                    ) from e
                if attempt == DEFAULT_RETRY_COUNT - 1:
                    if WREQ_AVAILABLE:
                        try:
                            data = await wreq_fetch_bytes(
                                seg.url,
                                headers=headers,
                                proxy=proxy,
                                timeout=HLS_SEGMENT_TIMEOUT,
                                initial_url=manifest_anchor,
                                cookie_records=task.cookie_records,
                            )
                            if seg.key_url:
                                data = await _decrypt_segment(
                                    data,
                                    seg.key_url,
                                    seg.key_iv,
                                    session,
                                    proxy,
                                    seg.index,
                                    headers=task.headers,
                                    key_cache=key_cache,
                                    media_sequence=seg.media_sequence,
                                    initial_url=manifest_anchor,
                                    cookie_records=task.cookie_records,
                                )
                            os.makedirs(os.path.dirname(seg.temp_path) or ".", exist_ok=True)
                            async with aiofiles.open(seg.temp_path, "wb") as f:
                                await f.write(data)
                            seg.complete = True
                            task.downloaded += len(data)
                            task._fire_progress()
                            return
                        except Exception as wreq_exc:
                            log.debug("[HLS] seg %d wreq fallback failed: %s", seg.index, wreq_exc)
                    log.error(
                        "[HLS] seg %d gave up after %d attempts: %s",
                        seg.index,
                        DEFAULT_RETRY_COUNT,
                        redact_text(str(e)),
                    )
                    raise
                log.warning(
                    "[HLS] seg %d retry %d/%d: %s",
                    seg.index,
                    attempt + 1,
                    DEFAULT_RETRY_COUNT,
                    redact_text(str(e)),
                )
                await asyncio.sleep(RETRY_DELAY * (2**attempt))

    async def _run_dash(self, task: DownloadTask):
        """
        DASH download pipeline:
          1. Fetch .mpd → parse video + audio representations
          2. Select best video track + best audio track
          3. Download both tracks in parallel to separate temp files
          4. ffmpeg A/V merge → .mp4
        """
        session = await self._get_session()
        proxy = current_proxy()
        manifest = task.stream_manifest_url or task.url

        task.state = DownloadState.DOWNLOADING
        task.started_at = task.started_at or time.time()

        speed_task = asyncio.create_task(self._speed_loop(task))

        try:
            mpd_text = await self._fetch_text(
                session,
                manifest,
                task.headers,
                proxy,
                initial_url=manifest,
                cookie_records=task.cookie_records,
            )
            if "<SegmentTemplate" in mpd_text or "<SegmentList" in mpd_text:
                log.info("[DASH] Detected segmented MPD manifest — delegating to yt-dlp")
                speed_task.cancel()
                try:
                    await speed_task
                except asyncio.CancelledError:
                    pass
                await self._run_ytdlp(task)
                return

            parsed = _parse_dash_mpd(mpd_text, manifest)

            if not parsed["video"]:
                raise RuntimeError("DASH MPD has no video representations")

            best_video = _select_stream_variant(parsed["video"], task.preferred_quality)
            best_audio = parsed["audio"][0] if parsed["audio"] else None

            if best_video["url"] == manifest:
                log.info("[DASH] MPD lacks direct BaseURL — delegating to yt-dlp")
                speed_task.cancel()
                try:
                    await speed_task
                except asyncio.CancelledError:
                    pass
                await self._run_ytdlp(task)
                return

            log.info(
                "[DASH] Selected video: %dp %d kbps  audio: %s",
                best_video.get("height", 0),
                best_video.get("bandwidth", 0) // 1000,
                f"{best_audio['bandwidth'] // 1000} kbps" if best_audio else "none",
            )

            temp_dir = self._temp_dir_for(task)
            os.makedirs(temp_dir, exist_ok=True)

            video_tmp = os.path.join(temp_dir, f"{task.id}_dash_video.mp4")
            audio_tmp = os.path.join(temp_dir, f"{task.id}_dash_audio.m4a")

            dl_coros = [
                self._download_dash_track(session, task, best_video["url"], video_tmp, proxy)
            ]
            if best_audio:
                dl_coros.append(
                    self._download_dash_track(session, task, best_audio["url"], audio_tmp, proxy)
                )
            await asyncio.gather(*dl_coros)

            if task.state in (DownloadState.PAUSED, DownloadState.CANCELLED):
                return

            task.state = DownloadState.MERGING
            task._fire_state()

            os.makedirs(task.save_path, exist_ok=True)
            out_path = task.full_path

            if best_audio and os.path.exists(audio_tmp):
                await ffmpeg_merge_av_tracks(video_tmp, audio_tmp, out_path)
            else:
                shutil.move(video_tmp, out_path)

            _safe_remove(video_tmp)
            _safe_remove(audio_tmp)

            if task.expected_checksum and os.path.exists(out_path):
                _verify_checksum(out_path, task.expected_checksum)

            if os.path.exists(out_path):
                task.total_size = max(task.total_size, os.path.getsize(out_path))
                task.downloaded = task.total_size

            await self._download_sidecar_subtitles(
                session,
                task,
                parsed.get("subtitles") or [],
                proxy=proxy,
                initial_url=manifest,
            )

            task.state = DownloadState.COMPLETED
            task.completed_at = time.time()
            log.info("[DASH] Complete: %s", task.filename)

        except asyncio.CancelledError:
            raise
        except (AuthenticationRequiredError, SandboxResourceError, AcquisitionError) as auth_err:
            task.state = DownloadState.ERROR
            if isinstance(auth_err, AcquisitionError):
                task.failure_category = auth_err.category.value
            task.error = redact_text(str(auth_err))
            log.error("[DASH] %s failed: %s", task.filename, task.error)
        except Exception as e:
            log.warning(
                "[DASH] Native DASH pipeline failed (%s) — falling back to yt-dlp",
                redact_text(str(e)),
            )
            await self._run_ytdlp(task)
        finally:
            speed_task.cancel()
            try:
                await speed_task
            except asyncio.CancelledError:
                pass

    async def _download_dash_track(
        self,
        session: aiohttp.ClientSession,
        task: DownloadTask,
        url: str,
        out_path: str,
        proxy: str | None,
    ):
        """Stream a DASH track (video or audio) to a temp file."""
        manifest_anchor = task.stream_manifest_url or task.url
        for attempt in range(DEFAULT_RETRY_COUNT):
            try:
                async with _SafeResponseContext(
                    session,
                    "GET",
                    url,
                    headers=task.headers,
                    initial_url=manifest_anchor,
                    cookie_records=task.cookie_records,
                    proxy=proxy,
                ) as resp:
                    if getattr(resp, "status", 200) == 401:
                        raise AuthenticationRequiredError(
                            f"Authentication required for DASH track (HTTP 401): {redact_url(url)}"
                        )
                    resp.raise_for_status()
                    async with aiofiles.open(out_path, "wb") as f:
                        async for chunk in resp.content.iter_chunked(CHUNK_SIZE):
                            if task.state in (DownloadState.PAUSED, DownloadState.CANCELLED):
                                return
                            await f.write(chunk)
                            await self.speed_limiter.consume(len(chunk))
                            task.downloaded += len(chunk)
                            task._fire_progress()
                return
            except (asyncio.CancelledError, AuthenticationRequiredError, SandboxResourceError):
                raise
            except Exception as e:
                if getattr(e, "status", None) == 401:
                    raise AuthenticationRequiredError(
                        f"Authentication required for DASH track (HTTP 401): {redact_url(url)}"
                    ) from e
                if attempt == DEFAULT_RETRY_COUNT - 1:
                    if WREQ_AVAILABLE:
                        try:
                            data = await wreq_fetch_bytes(
                                url,
                                headers=task.headers,
                                proxy=proxy,
                                initial_url=manifest_anchor,
                                cookie_records=task.cookie_records,
                            )
                            async with aiofiles.open(out_path, "wb") as f:
                                await f.write(data)
                            await self.speed_limiter.consume(len(data))
                            task.downloaded += len(data)
                            task._fire_progress()
                            return
                        except Exception as wreq_exc:
                            log.debug("[DASH] wreq fallback failed: %s", wreq_exc)
                    raise
                log.warning(
                    "[DASH] Track retry %d/%d: %s",
                    attempt + 1,
                    DEFAULT_RETRY_COUNT,
                    redact_text(str(e)),
                )
                await asyncio.sleep(RETRY_DELAY * (2**attempt))

    def _build_ytdlp_cmd(
        self,
        target_url: str,
        task: DownloadTask,
        extra_args: list[str] | None = None,
    ) -> list[str]:
        """Build the yt-dlp CLI command (backed by WreqRH when available) for a task and target URL."""
        from config import settings as app_settings
        from plugins.browser_extension import is_deployed_runtime

        if is_deployed_runtime():
            # Frozen exe cannot run `-m <module>`; route through the hidden
            # --ytdlp-cli flag handled in main() instead.
            cmd_prefix = [sys.executable, "--ytdlp-cli"]
        elif WREQ_AVAILABLE:
            cmd_prefix = [sys.executable, "-m", "plugins.wreq_ytdlp_cli"]
        else:
            ytdlp_bin = shutil.which("yt-dlp") or shutil.which("yt_dlp")
            cmd_prefix = [ytdlp_bin] if ytdlp_bin else [sys.executable, "-m", "yt_dlp"]

        generic_names = {"", "video_download", "download", "stream", "blob_stream.mp4", "media.mp4"}
        raw_stem = Path(task.filename).stem if task.filename else ""
        if (
            raw_stem
            and task.filename.lower() not in generic_names
            and raw_stem.lower() not in generic_names
        ):
            output_tmpl = os.path.join(task.save_path, f"{sanitize_filename(raw_stem)}.%(ext)s")
        else:
            output_tmpl = os.path.join(task.save_path, "%(title).200B.%(ext)s")

        ffmpeg_bin = _find_ffmpeg()
        has_ffmpeg = bool(
            shutil.which("ffmpeg") or (ffmpeg_bin != "ffmpeg" and os.path.isfile(ffmpeg_bin))
        )

        pref_quality = (
            (task.preferred_quality or app_settings.get_preferred_video_quality()).lower().strip()
        )
        pref_ext = app_settings.get_preferred_video_ext().lower().strip()
        selected_fid = (task.selected_format_id or "").strip()

        cmd = cmd_prefix + [
            "--no-warnings",
            "--no-simulate",
            "--newline",
            "--continue",
            "--no-playlist",
            "--retries",
            "5",
            "--fragment-retries",
            "10",
            "--progress-template",
            "download:%(progress)j",
            "--print",
            "after_move:SPIDER_FILEPATH:%(filepath)s",
            "--output",
            output_tmpl,
        ]

        if has_ffmpeg:
            cmd += ["--ffmpeg-location", ffmpeg_bin]

        # Enable JS runtime & EJS challenge solver for YouTube signature/n-challenge solving
        for rt_key, bins in (("qjs", ("qjs", "quickjs")), ("deno", ("deno",)), ("node", ("node",))):
            if any(shutil.which(b) for b in bins):
                cmd += ["--js-runtimes", rt_key]
        cmd += ["--remote-components", "ejs:github"]

        if not app_settings.get_verify_ssl():
            cmd += ["--no-check-certificate"]

        # Format selection & container merge
        if selected_fid and selected_fid not in ("auto", "best"):
            if "+" in selected_fid or not has_ffmpeg:
                cmd += ["-f", f"{selected_fid}/best"]
            else:
                cmd += [
                    "-f",
                    f"{selected_fid}+bestaudio/{selected_fid}/best",
                    "--merge-output-format",
                    pref_ext,
                ]
        elif pref_quality == "audio":
            audio_ext = (
                pref_ext if pref_ext in ("mp3", "aac", "opus", "flac", "m4a", "vorbis") else "mp3"
            )
            cmd += ["-f", f"bestaudio[ext={audio_ext}]/bestaudio/best"]
            if has_ffmpeg:
                cmd += ["-x", "--audio-format", audio_ext]
        else:
            height_filter = ""
            if pref_quality.endswith("p") and pref_quality[:-1].isdigit():
                height_filter = f"[height<={pref_quality[:-1]}]"
            if has_ffmpeg:
                fmt = (
                    f"bestvideo{height_filter}[ext={pref_ext}]+bestaudio[ext=m4a]"
                    f"/bestvideo{height_filter}+bestaudio"
                    f"/best{height_filter}/best"
                )
                cmd += ["-f", fmt, "--merge-output-format", pref_ext]
            else:
                fmt = f"best{height_filter}[ext={pref_ext}]/best{height_filter}/best"
                cmd += ["-f", fmt]

        # Netscape cookies.txt or raw Cookie string -> temp Netscape cookies file
        cookies_file = app_settings.get_cookies_file()
        if cookies_file and os.path.isfile(cookies_file):
            cmd += ["--cookies", cookies_file]
        else:
            raw_cookie = (
                (task.headers or {}).get("Cookie")
                or (task.headers or {}).get("cookie")
                or app_settings.get_user_cookie()
            )
            if raw_cookie:
                try:
                    from plugins.yt_dlp_plugin import write_temp_netscape_cookies

                    tmp_cookie = write_temp_netscape_cookies(str(raw_cookie), url=target_url)
                    if tmp_cookie:
                        setattr(task, "_temp_cookie_file", tmp_cookie)
                        cmd += ["--cookies", tmp_cookie]
                except Exception:
                    pass

        # Pass HTTP headers (excluding Cookie handled above & hop-by-hop) cleanly via --add-header
        has_origin = False
        for hk, hv in (task.headers or {}).items():
            if not isinstance(hv, (str, int, float)):
                continue
            hl = hk.lower()
            if hl in ("host", "content-length", "range", "cookie") or hl.startswith("response-"):
                continue
            if hl == "origin":
                has_origin = True
            if hl == "referer":
                if not task.referrer:
                    cmd += ["--referer", str(hv)]
                continue
            cmd += ["--add-header", f"{hk}:{hv}"]

        if task.source_user_agent and "user-agent" not in {k.lower() for k in (task.headers or {})}:
            cmd += ["--user-agent", task.source_user_agent]

        if task.referrer:
            cmd += ["--referer", task.referrer]
            if not has_origin:
                parsed_ref = urlparse(task.referrer)
                if parsed_ref.scheme and parsed_ref.netloc:
                    cmd += ["--add-header", f"Origin:{parsed_ref.scheme}://{parsed_ref.netloc}"]

        proxy = current_proxy()
        if proxy:
            cmd += ["--proxy", proxy]

        # Enable wreq browser impersonation across streaming sites & YouTube
        url_lower = target_url.lower()
        is_youtube = "youtube.com" in url_lower or "youtu.be" in url_lower
        profile_name = (
            (task.client_profile or app_settings.get_client_profile() or "auto").lower().strip()
        )
        if WREQ_AVAILABLE and profile_name != "raw":
            if not extra_args or "--impersonate" not in extra_args:
                imp_target = (
                    profile_name
                    if profile_name in ("chrome", "firefox", "edge", "safari")
                    else "chrome"
                )
                cmd += ["--impersonate", imp_target]
            if not is_youtube:
                cmd += ["--extractor-args", "generic:impersonate"]
        elif not is_youtube and profile_name != "raw":
            cmd += ["--extractor-args", "generic:impersonate"]

        from core.mirror_accelerator import apply_mirror_url

        if not task.original_url:
            mirrored = apply_mirror_url(target_url)
            if mirrored != target_url:
                task.original_url = target_url
                target_url = mirrored

        # Time-range / clip cutting support
        if task.clip_start or task.clip_end:
            c_start = (task.clip_start or "").strip() or "0"
            c_end = (task.clip_end or "").strip() or "inf"
            cmd += ["--download-sections", f"*{c_start}-{c_end}"]
            if has_ffmpeg:
                cmd += ["--force-keyframes-at-cuts"]

        # Subtitle download & embedding support
        raw_sub_langs = task.subtitle_langs
        if isinstance(raw_sub_langs, list):
            sub_langs_str = ",".join(str(x).strip() for x in raw_sub_langs if str(x).strip())
        else:
            sub_langs_str = str(raw_sub_langs or "").strip()
        want_subs = bool(
            (
                task.embed_subtitles
                if task.embed_subtitles is not None
                else app_settings.get_embed_subtitles()
            )
            or sub_langs_str
        )
        if want_subs:
            sub_langs = sub_langs_str or "en.*,en"
            cmd += ["--write-subs", "--write-auto-subs", "--sub-langs", sub_langs]
            if has_ffmpeg:
                cmd += ["--embed-subs"]

        if extra_args:
            cmd += list(extra_args)

        # Speed limit support (bytes/s -> yt-dlp -r)
        limit_bps = getattr(self.speed_limiter, "limit_bps", 0) or 0
        if limit_bps > 0:
            cmd += ["--limit-rate", str(int(limit_bps))]

        cmd.append(target_url)
        return cmd

    async def _exec_ytdlp_url(
        self,
        target_url: str,
        task: DownloadTask,
        extra_args: list[str] | None = None,
    ) -> tuple[int, str, str]:
        """Execute yt-dlp subprocess for target_url and return (returncode, final_filepath, stderr_tail)."""
        import json as _json

        cmd = self._build_ytdlp_cmd(target_url, task, extra_args=extra_args)
        log.info("[yt-dlp] Starting: %s", target_url)

        if sys.platform == "win32":
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = subprocess.SW_HIDE
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                startupinfo=startupinfo,
            )
        else:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )

        final_filepath: str = ""
        stderr_chunks: list[str] = []
        max_dl_seen = 0

        async def _read_progress():
            nonlocal final_filepath, max_dl_seen
            assert proc.stdout is not None
            async for line in proc.stdout:
                raw = line.decode(errors="replace").strip()
                if not raw:
                    continue
                if raw.startswith("SPIDER_FILEPATH:"):
                    fp = raw.split("SPIDER_FILEPATH:", 1)[1].strip()
                    if fp:
                        final_filepath = fp
                        task.filename = os.path.basename(fp)
                        task._fire_state()
                    continue
                try:
                    obj = _json.loads(raw)
                except (_json.JSONDecodeError, ValueError):
                    log.debug("[yt-dlp] %s", raw)
                    continue

                status = obj.get("status")
                dl_bytes = int(obj.get("downloaded_bytes") or 0)
                total_bytes = int(obj.get("total_bytes") or obj.get("total_bytes_estimate") or 0)
                frag_idx = int(obj.get("fragment_index") or 0)
                frag_cnt = int(obj.get("fragment_count") or 0)

                if total_bytes <= 0 and frag_cnt > 0 and frag_idx > 0 and dl_bytes > 0:
                    total_bytes = max(dl_bytes, int(dl_bytes * frag_cnt / frag_idx))

                if dl_bytes > 0:
                    max_dl_seen = max(max_dl_seen, dl_bytes)
                    task.downloaded = max_dl_seen
                if total_bytes > 0:
                    task.total_size = max(task.total_size, total_bytes)
                if status == "finished" and task.total_size > 0:
                    task.downloaded = max(task.downloaded, task.total_size)

                task.speed = float(obj.get("speed") or 0.0)
                task.eta = int(obj.get("eta") or 0)
                task.peak_speed = max(task.peak_speed, task.speed)
                task._fire_progress()

        async def _read_stderr():
            assert proc.stderr is not None
            async for line in proc.stderr:
                txt = line.decode(errors="replace").rstrip()
                if txt:
                    stderr_chunks.append(txt)
                    if len(stderr_chunks) > 100:
                        stderr_chunks.pop(0)

        try:
            await asyncio.gather(_read_progress(), _read_stderr())
            await proc.wait()
        except asyncio.CancelledError:
            if proc.returncode is None:
                try:
                    proc.kill()
                except (ProcessLookupError, OSError):
                    pass
            raise

        return proc.returncode or 0, final_filepath, "\n".join(stderr_chunks)[-1200:]

    async def _download_url_segmented_wreq(
        self,
        task: DownloadTask,
        url: str,
        out_path: str,
        headers: dict[str, str],
        temp_prefix: str,
        known_size: int = 0,
    ) -> None:
        """
        Download a single CDN media track (video or audio) using multi-segment wreq
        Range downloads and merge parts into `out_path` (Ghost-Downloader-3 ADR-0007).
        """
        proxy = current_proxy()
        probe_size = int(known_size or 0)
        resumable = False
        if WREQ_AVAILABLE:
            try:
                meta = await wreq_probe(
                    url,
                    headers=headers,
                    proxy=proxy,
                    source_user_agent=task.source_user_agent,
                    client_profile=task.client_profile or None,
                )
                if int(meta.get("size") or 0) > 0:
                    probe_size = int(meta["size"])
                resumable = bool(meta.get("resumable") or meta.get("accepts_ranges"))
            except WreqPermanentError:
                raise
            except Exception as exc:
                log.debug("[split-av] wreq probe skipped/failed (%s), using single stream", exc)

        temp_dir = self._temp_dir_for(task)
        os.makedirs(temp_dir, exist_ok=True)
        os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)

        if probe_size >= MIN_SEGMENT_BYTES and resumable:
            n = min(self.segments, max(1, probe_size // MIN_SEGMENT_BYTES))
        else:
            n = 1

        segs: list[DownloadSegment] = []
        if n == 1 or probe_size <= 0:
            segs.append(
                DownloadSegment(
                    index=0,
                    start=0,
                    end=max(0, probe_size - 1) if probe_size > 0 else 0,
                    temp_path=os.path.join(temp_dir, f"{task.id}_{temp_prefix}.part0"),
                )
            )
        else:
            seg_size = probe_size // n
            for i in range(n):
                start = i * seg_size
                end = probe_size - 1 if i == n - 1 else start + seg_size - 1
                segs.append(
                    DownloadSegment(
                        index=i,
                        start=start,
                        end=end,
                        temp_path=os.path.join(temp_dir, f"{task.id}_{temp_prefix}.part{i}"),
                    )
                )

        if probe_size > 0:
            task.total_size = max(task.total_size, probe_size)

        range_state = {"broken": False, "keeper": -1}

        async def _dl_one(seg: DownloadSegment) -> None:
            if self._range_state_aborted(range_state, seg.index):
                return
            seg_headers = dict(headers)
            already = 0
            if os.path.exists(seg.temp_path):
                already = os.path.getsize(seg.temp_path)
                if seg.expected_bytes > 0 and already >= seg.expected_bytes:
                    seg.downloaded = seg.expected_bytes
                    seg.complete = True
                    return
                if already > 0 and seg.end > 0:
                    seg.downloaded = already
            if seg.end > 0:
                seg_headers["Range"] = f"bytes={seg.start + already}-{seg.end}"

            if WREQ_AVAILABLE and wreq_stream_download is not None:
                await self._download_segment_wreq(
                    url=url,
                    task=task,
                    seg=seg,
                    headers=seg_headers,
                    proxy=proxy,
                    already=already,
                    range_state=range_state,
                )
            else:
                session = await self._get_session()
                async with session.get(url, headers=seg_headers, proxy=proxy) as resp:
                    if resp.status == 416:
                        self._validate_http_416(task, seg, already, resp.headers)
                        seg.complete = True
                        return
                    resp.raise_for_status()
                    self._note_range_response(
                        range_state, seg.index, resp.status, "Range" in seg_headers
                    )
                    if self._range_state_aborted(range_state, seg.index):
                        return
                    write_mode = "ab" if already > 0 and resp.status == 206 else "wb"
                    async with aiofiles.open(seg.temp_path, write_mode) as f:
                        async for chunk in resp.content.iter_chunked(CHUNK_SIZE):
                            if task.state in (DownloadState.PAUSED, DownloadState.CANCELLED):
                                return
                            if self._range_state_aborted(range_state, seg.index):
                                return
                            await f.write(chunk)
                            await self.speed_limiter.consume(len(chunk))
                            seg.downloaded += len(chunk)
                            task.downloaded += len(chunk)
                            task._fire_progress()
                    seg.complete = True

        try:
            await asyncio.gather(*[_dl_one(s) for s in segs])
            if task.state in (DownloadState.PAUSED, DownloadState.CANCELLED):
                return
            ordered = sorted(segs, key=lambda s: s.index)
            if range_state["broken"]:
                # Server ignored Range requests — each finished part holds the
                # whole track, so keep only the keeper segment's part.
                keeper_idx = range_state["keeper"]
                ordered = [
                    s
                    for s in ordered
                    if s.index == keeper_idx
                    and os.path.exists(s.temp_path)
                    and os.path.getsize(s.temp_path) > 0
                ]
                if not ordered:
                    raise RuntimeError(
                        "Track server does not support range requests and no "
                        "complete segment was produced"
                    )
            async with aiofiles.open(out_path, "wb") as out:
                for seg in ordered:
                    if not os.path.exists(seg.temp_path):
                        continue
                    async with aiofiles.open(seg.temp_path, "rb") as part:
                        while True:
                            buf = await part.read(CHUNK_SIZE * 4)
                            if not buf:
                                break
                            await out.write(buf)
            if probe_size > 0 and os.path.getsize(out_path) != probe_size:
                raise RuntimeError(
                    f"Track size mismatch after merge: expected {probe_size:,} B, "
                    f"got {os.path.getsize(out_path):,} B for {out_path}"
                )
        finally:
            if task.state not in (DownloadState.PAUSED,):
                for s in segs:
                    _safe_remove(s.temp_path)

    async def _run_ytdlp_split(self, task: DownloadTask):
        """
        Ghost-Downloader-3 ADR-0007 split YouTube / streaming pipeline:
          1. Verify direct video/audio URLs are present & not expired (`?expire=` fresh check);
             if missing or expired, re-extract via `YtDlpPlugin` (library mode + WreqRH + EJS/cookies).
          2. Download video + audio CDN tracks concurrently via wreq multi-segment Range downloads.
          3. Mux via `ffmpeg -i video -i audio -c copy -movflags +faststart`.
          4. Fall back seamlessly to `_run_ytdlp` subprocess if direct split fails or stream is HLS/DASH/live.
        """
        from plugins.plugin_base import PluginContext
        from plugins.yt_dlp_plugin import YtDlpPlugin, is_url_fresh

        os.makedirs(task.save_path, exist_ok=True)
        task.state = DownloadState.DOWNLOADING
        task.started_at = task.started_at or time.time()

        source_page = task.source_url or task.referrer or task.url
        speed_task = asyncio.create_task(self._speed_loop(task))
        video_tmp = ""
        audio_tmp = ""

        try:
            needs_extract = False
            video_url = task.url
            audio_url = task.secondary_url
            video_headers = dict(task.headers or {})
            audio_headers = dict(task.secondary_headers or task.headers or {})

            # If task still points to a page URL (e.g. youtube.com/watch) instead of resolved CDN URL,
            # or if CDN URLs are close to their ?expire= deadline, run extraction now.
            is_cdn_video = (
                video_url.startswith(("http://", "https://"))
                and not YtDlpPlugin.is_youtube_url(video_url)
                and (
                    bool(audio_url)
                    or "googlevideo.com" in video_url.lower()
                    or "videoplayback" in video_url.lower()
                )
            )
            if not is_cdn_video:
                needs_extract = True
            elif task.stream_expires_at and time.time() >= (task.stream_expires_at - 60):
                needs_extract = True
            elif not is_url_fresh(video_url) or (audio_url and not is_url_fresh(audio_url)):
                needs_extract = True

            if needs_extract:
                log.info("[split-av] Extracting fresh direct tracks for %s", source_page)
                plugin = YtDlpPlugin()
                ctx = PluginContext.from_settings()
                if task.preferred_quality:
                    ctx.preferred_quality = task.preferred_quality
                if task.selected_format_id:
                    ctx.selected_format_id = task.selected_format_id
                if task.source_user_agent:
                    ctx.source_user_agent = task.source_user_agent
                if task.client_profile:
                    ctx.client_profile = task.client_profile
                ctx.extra = {"headers": dict(task.headers or {}), "referrer": task.referrer}
                plugin.clear_cache()
                res = await plugin.process(source_page, ctx)

                if res.is_live or res.stream_type in ("hls", "dash"):
                    task.url = source_page
                    task.download_mode = "ytdlp"
                    speed_task.cancel()
                    try:
                        await speed_task
                    except asyncio.CancelledError:
                        pass
                    await self._run_ytdlp(task)
                    return

                video_url = res.url
                audio_url = res.secondary_url
                video_headers = dict(res.headers or {})
                audio_headers = dict(res.secondary_headers or res.headers or {})
                task.url = video_url
                task.secondary_url = audio_url
                task.headers = video_headers
                task.secondary_headers = audio_headers
                task.stream_expires_at = float(res.stream_expires_at or 0.0)
                task.source_url = source_page
                if res.filename and task.filename in ("", "video_download", "download"):
                    task.filename = res.filename
                if res.size and res.size > 0:
                    task.total_size = int(res.size)

            temp_dir = self._temp_dir_for(task)
            os.makedirs(temp_dir, exist_ok=True)
            video_tmp = os.path.join(temp_dir, f"{task.id}_split_video.mp4")
            audio_tmp = os.path.join(temp_dir, f"{task.id}_split_audio.m4a")

            if audio_url:
                await asyncio.gather(
                    self._download_url_segmented_wreq(
                        task, video_url, video_tmp, video_headers, "sv"
                    ),
                    self._download_url_segmented_wreq(
                        task, audio_url, audio_tmp, audio_headers, "sa"
                    ),
                )
            else:
                await self._download_url_segmented_wreq(
                    task, video_url, video_tmp, video_headers, "sv"
                )

            if task.state in (DownloadState.PAUSED, DownloadState.CANCELLED):
                return

            task.state = DownloadState.MERGING
            task._fire_state()

            out_path = task.full_path
            os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)

            if audio_url and os.path.exists(audio_tmp):
                await ffmpeg_merge_av_tracks(video_tmp, audio_tmp, out_path)
            else:
                try:
                    await aiofiles.os.replace(video_tmp, out_path)
                except (ImportError, AttributeError):
                    shutil.move(video_tmp, out_path)

            if task.expected_checksum and os.path.exists(out_path):
                _verify_checksum(out_path, task.expected_checksum)

            if os.path.exists(out_path):
                actual = os.path.getsize(out_path)
                task.total_size = max(task.total_size, actual)
                task.downloaded = actual

            if getattr(task, "subtitles", None):
                try:
                    sess = await self._get_session()
                    await self._download_sidecar_subtitles(
                        sess, task, task.subtitles, proxy=current_proxy(), initial_url=source_page
                    )
                except Exception as sub_exc:
                    log.debug("[split-av] Sidecar subtitle download skipped: %s", sub_exc)

            task.speed = 0.0
            task.eta = 0
            task.state = DownloadState.COMPLETED
            task.completed_at = time.time()
            log.info("[split-av] Complete via wreq + ffmpeg merge: %s", task.filename)

        except asyncio.CancelledError:
            raise
        except Exception as split_exc:
            log.warning(
                "[split-av] wreq split pipeline failed (%s) — falling back to yt-dlp", split_exc
            )
            speed_task.cancel()
            try:
                await speed_task
            except asyncio.CancelledError:
                pass
            if source_page and source_page != task.url:
                task.url = source_page
            task.download_mode = "ytdlp"
            await self._run_ytdlp(task)
            return
        finally:
            _safe_remove(video_tmp)
            _safe_remove(audio_tmp)
            if not speed_task.done():
                speed_task.cancel()
                try:
                    await speed_task
                except asyncio.CancelledError:
                    pass

    async def _run_ytdlp(self, task: DownloadTask):
        """
        Run yt-dlp as a subprocess with real-time JSON progress parsing,
        ffmpeg merging, JS runtime support, custom headers/cookies,
        stream_manifest_url fallback, and ffmpeg direct remux fallback.
        """
        try:
            os.makedirs(task.save_path, exist_ok=True)
            task.state = DownloadState.DOWNLOADING
            task.started_at = task.started_at or time.time()

            primary_url = task.source_url or task.url
            candidates = [primary_url]
            if (
                task.stream_manifest_url
                and task.stream_manifest_url != primary_url
                and task.stream_manifest_url.startswith(("http://", "https://"))
            ):
                candidates.append(task.stream_manifest_url)

            rc = 1
            final_filepath = ""
            err_text = ""

            for idx, target_url in enumerate(candidates):
                if idx > 0:
                    log.info(
                        "[yt-dlp] Primary URL failed, retrying with manifest fallback: %s",
                        target_url,
                    )
                rc, final_filepath, err_text = await self._exec_ytdlp_url(target_url, task)
                if rc == 0:
                    break

                err_low = err_text.lower()
                is_yt_target = (
                    "youtube.com" in target_url.lower() or "youtu.be" in target_url.lower()
                )
                is_antibot = any(
                    tok in err_low
                    for tok in (
                        "sign in to confirm",
                        "not a bot",
                        "403",
                        "forbidden",
                        "cloudflare",
                        "captcha",
                        "challenge",
                        "access denied",
                        "429",
                    )
                )
                if is_yt_target and is_antibot:
                    for client_spec in ("tv,web_safari,android_vr", "mweb,android"):
                        log.info(
                            "[yt-dlp] Retrying YouTube via wreq + player_client=%s", client_spec
                        )
                        rc, final_filepath, err_text = await self._exec_ytdlp_url(
                            target_url,
                            task,
                            extra_args=[
                                "--extractor-args",
                                f"youtube:player_client={client_spec}",
                                "--impersonate",
                                "chrome",
                            ],
                        )
                        if rc == 0:
                            break
                    if rc == 0:
                        break
                if rc != 0 and is_antibot and WREQ_AVAILABLE:
                    for imp_prof in ("firefox", "safari", "edge"):
                        log.info(
                            "[yt-dlp] Retrying with anti-bot impersonate=%s for %s",
                            imp_prof,
                            redact_url(target_url),
                        )
                        rc, final_filepath, err_text = await self._exec_ytdlp_url(
                            target_url,
                            task,
                            extra_args=[
                                "--extractor-args",
                                "generic:impersonate",
                                "--impersonate",
                                imp_prof,
                            ],
                        )
                        if rc == 0:
                            break
                    if rc == 0:
                        break

            # Last-resort ffmpeg remux for raw HLS/DASH manifest URLs if yt-dlp exited non-zero
            if rc != 0:
                stream_fallback = next(
                    (
                        u
                        for u in candidates
                        if any(ind in u.lower() for ind in (".m3u8", ".mpd", "/hls/", "/dash/"))
                    ),
                    "",
                )
                if stream_fallback:
                    try:
                        log.info(
                            "[yt-dlp] Attempting direct ffmpeg remux fallback for %s",
                            stream_fallback,
                        )
                        task.state = DownloadState.MERGING
                        task._fire_state()
                        out_name = (
                            task.filename
                            if "." in (task.filename or "")
                            else f"{task.filename or 'stream'}.mp4"
                        )
                        if not out_name.lower().endswith((".mp4", ".mkv", ".ts")):
                            out_name = f"{Path(out_name).stem}.mp4"
                        task.filename = sanitize_filename(out_name)
                        out_path = task.full_path
                        await ffmpeg_remux_url(
                            stream_fallback, out_path, task.headers, proxy=current_proxy()
                        )
                        if os.path.exists(out_path) and os.path.getsize(out_path) > 0:
                            rc = 0
                            final_filepath = out_path
                    except Exception as remux_exc:
                        log.warning("[yt-dlp] Direct ffmpeg remux fallback failed: %s", remux_exc)

            if rc == 0:
                if final_filepath and os.path.exists(final_filepath):
                    task.filename = os.path.basename(final_filepath)
                    actual_size = os.path.getsize(final_filepath)
                    if actual_size > 0:
                        task.total_size = actual_size
                        task.downloaded = actual_size
                elif task.total_size > 0:
                    task.downloaded = task.total_size
                if getattr(task, "subtitles", None):
                    try:
                        sess = await self._get_session()
                        await self._download_sidecar_subtitles(
                            sess,
                            task,
                            task.subtitles,
                            proxy=current_proxy(),
                            initial_url=primary_url,
                        )
                    except Exception as sub_exc:
                        log.debug("[yt-dlp] Sidecar subtitle download skipped: %s", sub_exc)
                task.speed = 0.0
                task.eta = 0
                task.state = DownloadState.COMPLETED
                task.completed_at = time.time()
                log.info("[yt-dlp] Complete: %s -> %s", primary_url, task.filename)
            else:
                try:
                    from plugins.yt_dlp_plugin import format_ytdlp_error

                    err_text = format_ytdlp_error(err_text)
                except Exception:
                    pass
                task.state = DownloadState.ERROR
                task.error = f"yt-dlp exit {rc}: {err_text}"
                log.error("[yt-dlp] %s", task.error)

        except asyncio.CancelledError:
            raise
        except Exception as e:
            task.state = DownloadState.ERROR
            task.error = str(e)
            log.error("[yt-dlp] Failed: %s", e)
        finally:
            tmp_cookie = getattr(task, "_temp_cookie_file", "")
            if tmp_cookie:
                _safe_remove(tmp_cookie)
                setattr(task, "_temp_cookie_file", "")

    async def _run_blob(self, task: DownloadTask):
        """
        Complete a chunk-staged browser blob download (SM-14) or, ONLY when an
        explicit supported media stream/extractor matches the page URL, delegate to yt-dlp.
        """
        staged_path = getattr(task, "staged_blob_path", "") or ""
        if staged_path:
            task.state = DownloadState.VERIFYING
            task._fire_state()
            try:
                if not os.path.isfile(staged_path):
                    raise RuntimeError("Staged browser blob file is missing or already cleaned up.")
                actual_size = os.path.getsize(staged_path)
                if task.total_size > 0 and actual_size != task.total_size:
                    raise RuntimeError(
                        f"Staged blob size mismatch: expected {task.total_size:,} B, got {actual_size:,} B"
                    )
                if task.expected_checksum:
                    _verify_checksum(staged_path, task.expected_checksum)

                os.makedirs(task.save_path, exist_ok=True)
                final = task.full_path
                try:
                    await aiofiles.os.replace(staged_path, final)
                except (ImportError, AttributeError, OSError):
                    await asyncio.to_thread(shutil.move, staged_path, final)

                task.staged_blob_path = ""
                task.total_size = actual_size
                task.downloaded = actual_size
                task.state = DownloadState.COMPLETED
                task.completed_at = time.time()
                task._fire_state()
                log.info("[blob] Staged transfer completed: %s (%d B)", task.filename, actual_size)
                return
            except Exception as exc:
                _safe_remove(staged_path)
                task.staged_blob_path = ""
                task.state = DownloadState.ERROR
                task.error = redact_text(str(exc))
                log.error("[blob] Staged blob failed for %s: %s", task.filename, task.error)
                return

        page_url = task.original_url or task.referrer or ""
        if not page_url or not page_url.lower().startswith(("http://", "https://")):
            task.state = DownloadState.ERROR
            task.error = "Blob URL requires in-browser chunked transfer (no media fallback URL)"
            log.error("[blob] %s", task.error)
            return

        # Gate yt-dlp media fallback strictly to supported media extractors or stream manifests
        is_media_supported = bool(task.stream_manifest_url)
        if not is_media_supported:
            try:
                from plugins.yt_dlp_plugin import YtDlpPlugin

                is_media_supported = YtDlpPlugin().can_handle(page_url)
            except Exception:
                is_media_supported = False

        if not is_media_supported:
            task.state = DownloadState.ERROR
            task.error = (
                "Blob URL is not a supported streaming media page; use chunked browser transfer."
            )
            log.error("[blob] Rejected generic yt-dlp fallback for %s", redact_url(page_url))
            return

        log.info(
            "[blob] Redirecting media blob URL to yt-dlp with page URL: %s", redact_url(page_url)
        )
        original_url = task.url
        task.url = page_url
        task.download_mode = "ytdlp"
        await self._run_ytdlp(task)
        task.url = original_url

    async def _run_torrent(self, task: DownloadTask):
        """
        Torrent/magnet download pipeline using TorrentPlugin.
        Delegates to the plugin's download_torrent method which uses libtorrent.
        """
        from core.protocol_handler import normalize_url
        from plugins.plugin_base import PluginContext
        from plugins.torrent_plugin import TorrentPlugin, parse_magnet_uri_basic

        try:
            task.url = normalize_url(task.url)
        except Exception:
            pass

        task.state = DownloadState.DOWNLOADING
        task.started_at = task.started_at or time.time()
        task.torrent_status_text = (
            "Fetching metadata..."
            if task.url.lower().startswith("magnet:")
            else "Connecting to peers..."
        )

        if task.url.lower().startswith("magnet:") and not task.torrent_info_hash:
            basic = parse_magnet_uri_basic(task.url)
            task.torrent_info_hash = basic.get("info_hash", "")
            if basic.get("tr") and not task.torrent_trackers:
                task.torrent_trackers = list(basic["tr"])
            if basic.get("dn") and task.filename in ("", "torrent_download", "download"):
                task.filename = sanitize_filename(basic["dn"])
            log.debug(
                "[torrent] magnet parsed for task %s: info_hash=%r trackers=%d dn=%r",
                task.id,
                task.torrent_info_hash,
                len(task.torrent_trackers),
                basic.get("dn"),
            )

        os.makedirs(task.save_path, exist_ok=True)

        plugin = TorrentPlugin()
        ctx = PluginContext.from_settings()
        ctx.output_dir = task.save_path
        ctx.extra["headers"] = {
            k: v
            for k, v in (task.headers or {}).items()
            if k != "torrent_options" and isinstance(v, str)
        }
        if task.torrent_selected_files:
            ctx.extra["selected_files"] = list(task.torrent_selected_files)

        # Extract torrent options from task if available
        if (
            hasattr(task, "headers")
            and isinstance(task.headers, dict)
            and "torrent_options" in task.headers
        ):
            topts = task.headers["torrent_options"]
            if isinstance(topts, dict):
                ctx.extra.update(topts)

        log.debug(
            "[torrent] starting download_torrent for task %s: url=%r save_path=%r "
            "selected_files=%s torrent_extras=%s",
            task.id,
            task.url,
            task.save_path,
            ctx.extra.get("selected_files"),
            {k: v for k, v in ctx.extra.items() if k != "headers"},
        )

        def _on_handle(handle):
            self._torrent_handles[task.id] = handle
            cur_limit = getattr(self.speed_limiter, "limit_bps", 0) or 0
            if cur_limit > 0:
                try:
                    handle.set_download_limit(int(cur_limit))
                except Exception:
                    pass

        def progress_callback(progress_data):
            """Update task from libtorrent progress callbacks."""
            if progress_data.get("has_metadata"):
                resolved_name = (progress_data.get("name") or "").strip()
                if (
                    resolved_name
                    and task.filename in ("", "torrent_download", "download")
                    or (
                        resolved_name
                        and task.url.lower().startswith("magnet:")
                        and task.filename.startswith("magnet_")
                    )
                ):
                    task.filename = sanitize_filename(resolved_name)
                if progress_data.get("info_hash"):
                    task.torrent_info_hash = progress_data["info_hash"]
                if progress_data.get("trackers"):
                    task.torrent_trackers = list(progress_data["trackers"])
                if progress_data.get("files"):
                    task.torrent_files = list(progress_data["files"])

            total = int(progress_data.get("total", 0) or 0)
            if total > 0:
                task.total_size = total
            task.downloaded = int(progress_data.get("downloaded", 0) or 0)
            dl_rate = float(progress_data.get("download_rate", 0.0) or 0.0)
            task.speed = dl_rate  # bytes/sec
            task.peak_speed = max(task.peak_speed, dl_rate)
            task.eta = (
                int((task.total_size - task.downloaded) / dl_rate)
                if (dl_rate > 0 and task.total_size > task.downloaded)
                else 0
            )

            task.torrent_peers = int(progress_data.get("num_peers", 0) or 0)
            task.torrent_seeds = int(progress_data.get("num_seeds", 0) or 0)
            task.torrent_upload_rate = float(progress_data.get("upload_rate", 0.0) or 0.0)
            task.torrent_uploaded = int(progress_data.get("all_time_upload", 0) or 0)
            task.torrent_ratio = float(progress_data.get("ratio", 0.0) or 0.0)
            task.torrent_status_text = str(progress_data.get("status_text") or "Downloading")
            task._fire_progress()

        try:
            save_path = Path(task.save_path)
            await plugin.download_torrent(
                url=task.url,
                save_path=save_path,
                ctx=ctx,
                progress_callback=progress_callback,
                handle_callback=_on_handle,
            )

            task.state = DownloadState.COMPLETED
            task.completed_at = time.time()
            task.torrent_status_text = "Completed"
            task.speed = 0.0
            task.eta = 0
            if task.total_size > 0:
                task.downloaded = task.total_size
            log.info("[torrent] Complete: %s", task.filename)

        except asyncio.CancelledError:
            if task.state != DownloadState.CANCELLED:
                task.state = DownloadState.PAUSED
                task.torrent_status_text = "Paused"
            else:
                task.torrent_status_text = "Cancelled"
            log.info("[torrent] Stopped (%s): %s", task.state, task.filename)
            raise
        except Exception as e:
            task.state = DownloadState.ERROR
            task.error = str(e)
            task.torrent_status_text = "Error"
            log.error("[torrent] %s failed: %s", task.filename, e)
        finally:
            self._torrent_handles.pop(task.id, None)

    async def _run_ftp(self, task: DownloadTask):
        """FTP/FTPS download pipeline using FTPPlugin (aioftp) with resume and speed limiting."""
        from plugins.ftp_plugin import FTPPlugin
        from plugins.plugin_base import PluginContext

        os.makedirs(task.save_path, exist_ok=True)
        task.state = DownloadState.DOWNLOADING
        task.started_at = task.started_at or time.time()

        plugin = FTPPlugin()
        ctx = PluginContext.from_settings()
        ctx.output_dir = task.save_path
        extra_opts = dict(task.ftp_options or {})
        if isinstance(task.headers, dict) and isinstance(task.headers.get("ftp"), dict):
            extra_opts.update(task.headers["ftp"])
        if extra_opts:
            ctx.extra["ftp"] = extra_opts

        out_path = Path(task.full_path)
        if out_path.exists():
            task.downloaded = out_path.stat().st_size

        speed_task = asyncio.create_task(self._speed_loop(task))
        try:
            if task.total_size <= 0:
                try:
                    meta = await plugin.get_metadata(task.url, ctx)
                    if int(meta.get("size") or 0) > 0:
                        task.total_size = int(meta["size"])
                except Exception:
                    pass

            loop = asyncio.get_running_loop()

            def _on_bytes(nbytes: int) -> None:
                task.downloaded += int(nbytes)
                task._fire_progress()
                limit_bps = getattr(self.speed_limiter, "limit_bps", 0) or 0
                if limit_bps > 0:
                    loop.create_task(self.speed_limiter.consume(int(nbytes)))

            await plugin.download_file(
                task.url,
                out_path,
                ctx,
                resume=True,
                progress_callback=_on_bytes,
                should_stop=lambda: task.state in (DownloadState.PAUSED, DownloadState.CANCELLED),
            )

            if task.state in (DownloadState.PAUSED, DownloadState.CANCELLED):
                return

            if out_path.exists():
                actual = out_path.stat().st_size
                task.total_size = max(task.total_size, actual)
                task.downloaded = actual

            if task.expected_checksum and out_path.exists():
                _verify_checksum(str(out_path), task.expected_checksum)

            task.speed = 0.0
            task.eta = 0
            task.state = DownloadState.COMPLETED
            task.completed_at = time.time()
            log.info("[FTP] Complete: %s", task.filename)
        except asyncio.CancelledError:
            if task.state != DownloadState.CANCELLED:
                task.state = DownloadState.PAUSED
            raise
        except Exception as e:
            task.state = DownloadState.ERROR
            task.error = str(e)
            log.error("[FTP] %s failed: %s", task.filename, e)
        finally:
            speed_task.cancel()
            try:
                await speed_task
            except asyncio.CancelledError:
                pass

    async def _run_ed2k(self, task: DownloadTask):
        """eD2k (ed2k://) download pipeline via ED2KPlugin with MD4 chunk verification."""
        from plugins.ed2k_plugin import ED2KPlugin
        from plugins.plugin_base import PluginContext

        os.makedirs(task.save_path, exist_ok=True)
        task.state = DownloadState.DOWNLOADING
        task.started_at = task.started_at or time.time()

        plugin = ED2KPlugin()
        ctx = PluginContext.from_settings()
        ctx.output_dir = task.save_path
        ctx.proxy = current_proxy()

        speed_task = asyncio.create_task(self._speed_loop(task))
        try:

            def _on_progress(downloaded: int, total: int) -> None:
                task.downloaded = int(downloaded)
                if total > 0:
                    task.total_size = max(task.total_size, int(total))
                task._fire_progress()

            out_path = await plugin.download_ed2k(
                task.url,
                Path(task.save_path),
                task.filename,
                ctx,
                progress_callback=_on_progress,
                should_stop=lambda: task.state in (DownloadState.PAUSED, DownloadState.CANCELLED),
            )

            if task.state in (DownloadState.PAUSED, DownloadState.CANCELLED):
                return

            if out_path.exists():
                actual = out_path.stat().st_size
                task.total_size = max(task.total_size, actual)
                task.downloaded = actual

            task.speed = 0.0
            task.eta = 0
            task.state = DownloadState.COMPLETED
            task.completed_at = time.time()
            log.info("[eD2k] Complete: %s", task.filename)
        except asyncio.CancelledError:
            if task.state != DownloadState.CANCELLED:
                task.state = DownloadState.PAUSED
            raise
        except Exception as e:
            task.state = DownloadState.ERROR
            task.error = str(e)
            log.error("[eD2k] %s failed: %s", task.filename, e)
        finally:
            speed_task.cancel()
            try:
                await speed_task
            except asyncio.CancelledError:
                pass

    @staticmethod
    async def _fetch_text(
        session: aiohttp.ClientSession,
        url: str,
        headers: dict,
        proxy: str | None,
        *,
        initial_url: str = "",
        cookie_records: Sequence[Mapping[str, Any]] | None = None,
    ) -> str:
        """Fetch URL as text with origin-isolated redirects, retry, and wreq anti-bot fallback."""
        anchor = initial_url or url
        for attempt in range(DEFAULT_RETRY_COUNT):
            try:
                async with _SafeResponseContext(
                    session,
                    "GET",
                    url,
                    headers=headers,
                    initial_url=anchor,
                    cookie_records=cookie_records,
                    proxy=proxy,
                ) as resp:
                    if getattr(resp, "status", 200) == 401:
                        raise AuthenticationRequiredError(
                            f"Authentication required (HTTP 401) for {redact_url(url)}"
                        )
                    resp.raise_for_status()
                    return await resp.text()
            except (asyncio.CancelledError, AuthenticationRequiredError, SandboxResourceError):
                raise
            except Exception as exc:
                if getattr(exc, "status", None) == 401:
                    raise AuthenticationRequiredError(
                        f"Authentication required (HTTP 401) for {redact_url(url)}"
                    ) from exc
                if attempt == DEFAULT_RETRY_COUNT - 1:
                    if WREQ_AVAILABLE:
                        try:
                            return await wreq_fetch_text(
                                url,
                                headers=headers,
                                proxy=proxy,
                                initial_url=anchor,
                                cookie_records=cookie_records,
                            )
                        except Exception:
                            pass
                    raise
                await asyncio.sleep(RETRY_DELAY * (2**attempt))
        return ""

    async def _download_sidecar_subtitles(
        self,
        session: aiohttp.ClientSession,
        task: DownloadTask,
        discovered_subtitles: list[dict[str, Any]] | None = None,
        *,
        proxy: str | None = None,
        initial_url: str = "",
    ) -> list[str]:
        """Download matching sidecar subtitle files (.vtt/.srt/.ass/.ttml) alongside video output."""
        from config import settings as app_settings

        raw_langs = task.subtitle_langs
        if isinstance(raw_langs, list):
            wanted_langs = [str(x).strip().lower() for x in raw_langs if str(x).strip()]
        else:
            wanted_langs = [
                part.strip().lower() for part in str(raw_langs or "").split(",") if part.strip()
            ]

        want_subs = bool(
            (
                task.embed_subtitles
                if task.embed_subtitles is not None
                else app_settings.get_embed_subtitles()
            )
            or wanted_langs
        )
        if not want_subs:
            return []

        merged: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        for src in list(getattr(task, "subtitles", None) or []) + list(discovered_subtitles or []):
            if not isinstance(src, dict):
                continue
            s_url = str(src.get("url") or "").strip()
            if (
                not s_url
                or not s_url.lower().startswith(("http://", "https://"))
                or s_url in seen_urls
            ):
                continue
            seen_urls.add(s_url)
            merged.append(src)

        if not merged:
            return []

        if wanted_langs and "all" not in wanted_langs:
            filtered = [
                s
                for s in merged
                if any(
                    str(s.get("lang") or "").lower() == wl
                    or str(s.get("lang") or "").lower().startswith(wl + "-")
                    for wl in wanted_langs
                )
            ]
            if filtered:
                merged = filtered

        saved_paths: list[str] = []
        stem = Path(task.filename).stem if task.filename else "video"
        anchor = initial_url or task.stream_manifest_url or task.url
        used_langs: dict[str, int] = {}

        for track in merged[:5]:
            sub_url = str(track["url"])
            lang = sanitize_filename(str(track.get("lang") or "sub")) or "sub"
            idx_num = used_langs.get(lang, 0)
            used_langs[lang] = idx_num + 1
            lang_suffix = lang if idx_num == 0 else f"{lang}_{idx_num}"

            fmt = str(track.get("format") or track.get("ext") or "").lower().strip(".")
            if fmt in ("hls", "") or ".m3u8" in sub_url.lower():
                fmt = "vtt"

            try:
                content = await self._fetch_text(
                    session,
                    sub_url,
                    task.headers,
                    proxy,
                    initial_url=anchor,
                    cookie_records=task.cookie_records,
                )
                if not content:
                    continue
                if "#EXTM3U" in content and ".vtt" in content.lower():
                    vtt_parts: list[str] = []
                    for line in content.splitlines():
                        line_s = line.strip()
                        if not line_s or line_s.startswith("#"):
                            continue
                        seg_u = line_s if line_s.startswith("http") else urljoin(sub_url, line_s)
                        try:
                            seg_txt = await self._fetch_text(
                                session,
                                seg_u,
                                task.headers,
                                proxy,
                                initial_url=anchor,
                                cookie_records=task.cookie_records,
                            )
                            if seg_txt:
                                vtt_parts.append(seg_txt)
                        except Exception:
                            continue
                    if vtt_parts:
                        content = "\n\n".join(vtt_parts)

                out_sub = os.path.join(task.save_path, f"{stem}.{lang_suffix}.{fmt}")
                async with aiofiles.open(out_sub, "w", encoding="utf-8") as fh:
                    await fh.write(content)
                saved_paths.append(out_sub)
                log.info("[Subtitles] Saved sidecar subtitle: %s", os.path.basename(out_sub))
            except Exception as sub_err:
                log.debug("[Subtitles] Failed fetching %s: %s", redact_url(sub_url), sub_err)

        return saved_paths

    @staticmethod
    async def _bounded_gather(coros, concurrency: int = 4):
        """Run coroutines with a semaphore cap on concurrency."""
        sem = asyncio.Semaphore(concurrency)

        async def _wrap(coro):
            async with sem:
                return await coro

        await asyncio.gather(*[_wrap(c) for c in coros])

    async def _speed_loop(self, task: DownloadTask):
        """
        Background coroutine that updates task.speed (EMA) and task.eta
        every 500 ms while the task is DOWNLOADING.
        """
        last_dl = task.downloaded
        last_time = time.monotonic()
        try:
            while task.state == DownloadState.DOWNLOADING:
                await asyncio.sleep(0.5)
                now = time.monotonic()
                dt = now - last_time
                if dt <= 0:
                    continue
                ddl = task.downloaded - last_dl
                instant = ddl / dt

                if task.speed == 0.0:
                    task.speed = instant
                else:
                    task.speed = SPEED_EMA_ALPHA * instant + (1 - SPEED_EMA_ALPHA) * task.speed

                task.peak_speed = max(task.peak_speed, task.speed)

                if task.total_size > 0 and task.speed > 0:
                    remaining = task.total_size - task.downloaded
                    task.eta = max(0, int(remaining / task.speed))

                last_dl = task.downloaded
                last_time = now

        except asyncio.CancelledError:
            raise


def _safe_remove(path: str) -> None:
    """Remove a file without raising."""
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError as e:
            log.debug("Could not remove temp file %s: %s", path, e)
