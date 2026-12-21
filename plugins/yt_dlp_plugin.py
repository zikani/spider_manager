"""
Spider Manager — yt-dlp Plugin  v1.0
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Full-featured video/audio extraction plugin.

New in v0.0.2 over v0.0.1:
  • Native HLS/DASH download via ffmpeg fallback — no more "streaming URL detected but skipped"
  • DownloadMode stamped on every PluginResult (DIRECT / STREAM_HLS / STREAM_DASH / YTDLP)
  • stream_manifest_url / stream_type / stream_duration_sec populated for all streaming results
  • Blob URL handling — detected and flagged as DownloadMode.BLOB
  • HLS variant selection — best variant picked per ctx.preferred_quality
  • DASH adaptation set selection — picks video + audio tracks correctly
  • is_live detection — prevents merge attempt, uses live-stream download opts
  • Fragmented MP4 / fMP4 support — detects DASH fMP4 init segments
  • Age-gate bypass options — cookies + Android client fallback
  • SponsorBlock, chapters, subtitles, thumbnails unchanged from v3
  • Per-URL metadata cache with TTL
  • Thread-pool executor for blocking yt-dlp calls
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import io
import os
import re
import tempfile
import time
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

from plugins.plugin_base import (
    DownloadMode,
    MediaFormat,
    PluginCapability,
    PluginContext,
    PluginDependencyMissing,
    PluginError,
    PluginResult,
    SpiderPlugin,
)
from plugins.wreq_client import (
    WREQ_AVAILABLE,
    register_wreq_handler,
    wreq_fetch_text_sync,
)
from utils.file_utils import sanitize_filename
from utils.logger import get_logger

log = get_logger(__name__)

_ANTIBOT_MARKERS = (
    "sign in to confirm",
    "not a bot",
    "http error 403",
    "403: forbidden",
    "forbidden",
    "cloudflare",
    "captcha",
    "challenge",
    "impersonat",
    "access denied",
    "just a moment",
    "http error 429",
    "too many requests",
)

_YOUTUBE_FALLBACK_CLIENT_SETS: tuple[list[str], ...] = (
    ["tv", "web_safari", "android_vr"],
    ["mweb", "android"],
)

_GENERIC_IMPERSONATE_TARGETS: tuple[str, ...] = ("firefox", "chrome", "safari", "edge")

_DIRECT_PROTOCOLS: frozenset[str] = frozenset({"https", "http"})

_ERROR_HINTS: tuple[tuple[str, str], ...] = (
    (
        "sign in to confirm",
        "YouTube flagged this IP/session for bot verification. Paste your browser Cookies or configure a Netscape cookies.txt / residential proxy in Preferences.",
    ),
    (
        "not a bot",
        "YouTube flagged this IP/session for bot verification. Paste your browser Cookies or configure a Netscape cookies.txt / residential proxy in Preferences.",
    ),
    (
        "cookies are no longer valid",
        "Provided cookies are expired or invalid. Refresh your cookies in Preferences.",
    ),
    ("members-only", "This video requires channel membership cookies."),
    ("join this channel", "This video requires channel membership cookies."),
    ("private video", "This video is private and requires authorized cookies."),
    ("sign in to confirm your age", "This video is age-restricted and requires signed-in cookies."),
    (
        "not available in your country",
        "This video is geo-blocked in your region. Try configuring a proxy in Preferences.",
    ),
    ("geo-restricted", "This content is geo-restricted. Try configuring a proxy in Preferences."),
    ("video unavailable", "This video is unavailable or has been removed."),
    (
        "n challenge",
        "YouTube challenge solver failed. Ensure Node/Deno/QuickJS is available or update yt-dlp.",
    ),
    (
        "signature extraction failed",
        "YouTube signature extraction failed. Ensure Node/Deno/QuickJS is available or update yt-dlp.",
    ),
    (
        "http error 403",
        "CDN rejected request with HTTP 403 Forbidden. Try refreshing cookies or changing TLS Client Profile in Preferences.",
    ),
)

_FORMAT_WARNING_HINTS: tuple[str, ...] = (
    "cookies are no longer valid",
    "only images are available",
    "requested format is not available",
)


def _is_antibot_error(err: Exception | str) -> bool:
    msg = str(err).lower()
    return any(marker in msg for marker in _ANTIBOT_MARKERS)


def format_ytdlp_error(err: Exception | str) -> str:
    """Attach Ghost-Downloader-3 style actionable hint to a yt-dlp error message."""
    raw = str(err).strip()
    low = raw.lower()
    for token, hint in _ERROR_HINTS:
        if token in low:
            if hint in raw:
                return raw
            return f"{raw}\n\nTip: {hint}"
    return raw


def extract_url_expire(url: str) -> float:
    """Extract UNIX expiration timestamp from `?expire=` query parameter, or 0.0."""
    if not url:
        return 0.0
    try:
        qs = parse_qs(urlparse(url).query)
        vals = qs.get("expire") or qs.get("exp") or []
        if vals:
            return float(int(vals[0]))
    except Exception:
        pass
    return 0.0


def is_url_fresh(url: str, buffer_seconds: int = 60, now: float | None = None) -> bool:
    """Return True if direct stream URL has not expired (or has no explicit expiry)."""
    exp = extract_url_expire(url)
    if exp <= 0:
        return bool(url)
    cur = time.time() if now is None else float(now)
    return cur < (exp - buffer_seconds)


def _cookie_domains_for_url(url: str) -> list[str]:
    host = ""
    if url:
        try:
            host = (urlparse(url).hostname or "").strip().lower()
        except Exception:
            host = ""
    if not host:
        return [".youtube.com", ".google.com"]
    parts = host.split(".")
    root = f".{'.'.join(parts[-2:])}" if len(parts) >= 2 else host
    domains = [root]
    if "youtube.com" in host or "youtu.be" in host:
        for d in (".youtube.com", ".google.com"):
            if d not in domains:
                domains.append(d)
    elif host != root.lstrip(".") and f".{host}" not in domains:
        domains.append(f".{host}")
    return domains


def cookies_from_header_string(cookie_str: str, url: str = "") -> io.StringIO | None:
    """
    Convert a raw Cookie header string (e.g. `SID=...; HSID=...`) into an in-memory
    Netscape HTTP Cookie File (`io.StringIO`) accepted by `yt_dlp.YoutubeDL({'cookiefile': ...})`.
    """
    raw = (cookie_str or "").strip()
    if not raw:
        return None
    if raw.lower().startswith("cookie:"):
        raw = raw[7:].strip()

    # If caller pasted an actual Netscape cookie text block directly, pass it through
    if raw.startswith("# Netscape HTTP Cookie File") or "\tTRUE\t" in raw or "\tFALSE\t" in raw:
        buf = io.StringIO(raw if raw.endswith("\n") else raw + "\n")
        buf.seek(0)
        return buf

    pairs: list[tuple[str, str]] = []
    for part in raw.split(";"):
        piece = part.strip()
        if not piece or "=" not in piece:
            continue
        k, v = piece.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k:
            pairs.append((k, v))

    if not pairs:
        return None

    expiry = str(int(time.time()) + 86400 * 365)
    domains = _cookie_domains_for_url(url)
    lines = ["# Netscape HTTP Cookie File", "# Generated by Spider Manager"]
    for dom in domains:
        subdomains = "TRUE" if dom.startswith(".") else "FALSE"
        for k, v in pairs:
            lines.append(f"{dom}\t{subdomains}\t/\tTRUE\t{expiry}\t{k}\t{v}")

    buf = io.StringIO("\n".join(lines) + "\n")
    buf.seek(0)
    return buf


def write_temp_netscape_cookies(cookie_str: str, url: str = "") -> str:
    """Materialize a raw Cookie header string into a temporary Netscape cookies file path."""
    buf = cookies_from_header_string(cookie_str, url=url)
    if buf is None:
        return ""
    fd, path = tempfile.mkstemp(prefix="spider_cookies_", suffix=".txt")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(buf.getvalue())
    return path


def _video_codec_rank(vcodec: str) -> int:
    vc = (vcodec or "").lower()
    if vc.startswith(("av01", "av1")):
        return 4
    if vc.startswith(("vp9", "vp09")):
        return 3
    if vc.startswith(("hev1", "hvc1", "h265", "hevc")):
        return 2
    if vc.startswith(("avc1", "h264")):
        return 1
    return 0


def _audio_codec_rank(acodec: str, prefer_ext: str = "mp4") -> int:
    ac = (acodec or "").lower()
    if prefer_ext in ("mp4", "m4a"):
        if ac.startswith(("mp4a", "aac")):
            return 3
        if "opus" in ac:
            return 2
    else:
        if "opus" in ac:
            return 3
        if ac.startswith(("mp4a", "aac")):
            return 2
    return 1 if ac and ac != "none" else 0


def build_format_pair(
    formats: list[dict[str, Any]],
    *,
    preferred_quality: str = "best",
    preferred_ext: str = "mp4",
    selected_format_id: str = "",
    prefer_audio_lang: str = "en",
) -> dict[str, Any] | None:
    """
    Ghost-Downloader-3 ADR-0007 format-pair selector.

    Filters playable direct HTTP(S) tracks (`googlevideo.com` / CDN URLs) from `info['formats']`
    and selects either:
      - `mode="split_av"`: separate direct `video_url` + `audio_url` for concurrent wreq download + ffmpeg copy merge
      - `mode="direct"`: single muxed video+audio or audio-only direct URL
    Returns `None` if no direct HTTP(S) media tracks are available (caller uses HLS/DASH/yt-dlp fallback).
    """
    if not formats:
        return None

    direct_formats: list[dict[str, Any]] = []
    for f in formats:
        if not isinstance(f, dict):
            continue
        furl = (f.get("url") or "").strip()
        if not furl or not furl.startswith(("http://", "https://")):
            continue
        proto = (f.get("protocol") or "").lower().strip()
        ext = (f.get("ext") or "").lower().strip()
        if proto and proto not in _DIRECT_PROTOCOLS:
            continue
        if ext == "mhtml" or "storyboard" in (f.get("format_note") or "").lower():
            continue
        if ".m3u8" in furl.lower() or ".mpd" in furl.lower():
            continue
        direct_formats.append(f)

    if not direct_formats:
        return None

    q = (preferred_quality or "best").lower().strip()
    sel = (selected_format_id or "").strip()
    pref_ext = (preferred_ext or "mp4").lower().strip()
    lang_low = (prefer_audio_lang or "").lower().strip()

    video_only = [
        f
        for f in direct_formats
        if (f.get("vcodec") or "none") != "none" and (f.get("acodec") or "none") == "none"
    ]
    audio_only = [
        f
        for f in direct_formats
        if (f.get("acodec") or "none") != "none" and (f.get("vcodec") or "none") == "none"
    ]
    muxed = [
        f
        for f in direct_formats
        if (f.get("vcodec") or "none") != "none" and (f.get("acodec") or "none") != "none"
    ]

    def _pick_audio(explicit_aid: str = "") -> dict[str, Any] | None:
        if explicit_aid:
            m = next((f for f in audio_only if str(f.get("format_id", "")) == explicit_aid), None)
            if m:
                return m
        if not audio_only:
            return None

        def _a_key(f: dict[str, Any]):
            flang = (f.get("language") or "").lower().strip()
            lang_match = (
                1
                if (lang_low and flang and (flang == lang_low or flang.startswith(lang_low + "-")))
                else 0
            )
            return (
                lang_match,
                _audio_codec_rank(f.get("acodec") or "", pref_ext),
                float(f.get("abr") or f.get("tbr") or 0),
                int(f.get("filesize") or f.get("filesize_approx") or 0),
            )

        return max(audio_only, key=_a_key)

    def _video_sort_key(f: dict[str, Any]):
        ext = (f.get("ext") or "").lower()
        ext_match = 1 if (pref_ext and ext == pref_ext) else 0
        return (
            int(f.get("height") or 0),
            float(f.get("fps") or 0),
            _video_codec_rank(f.get("vcodec") or ""),
            ext_match,
            float(f.get("tbr") or f.get("vbr") or 0),
        )

    # Explicit user format ID (supports "137+140" or single "137" or single "22")
    if sel and sel not in ("auto", "best"):
        if "+" in sel:
            vid_id, aud_id = sel.split("+", 1)
            vfmt = next(
                (f for f in direct_formats if str(f.get("format_id", "")) == vid_id.strip()), None
            )
            afmt = _pick_audio(aud_id.strip())
            if vfmt and afmt:
                exp = min(
                    (
                        e
                        for e in (extract_url_expire(vfmt["url"]), extract_url_expire(afmt["url"]))
                        if e > 0
                    ),
                    default=0.0,
                )
                return {
                    "mode": "split_av",
                    "video_url": vfmt["url"],
                    "audio_url": afmt["url"],
                    "video_headers": dict(vfmt.get("http_headers") or {}),
                    "audio_headers": dict(afmt.get("http_headers") or {}),
                    "video_format": vfmt,
                    "audio_format": afmt,
                    "ext": (
                        pref_ext
                        if pref_ext in ("mp4", "mkv", "webm")
                        else (vfmt.get("ext") or "mp4")
                    ),
                    "filesize": int(vfmt.get("filesize") or vfmt.get("filesize_approx") or 0)
                    + int(afmt.get("filesize") or afmt.get("filesize_approx") or 0),
                    "expire": exp,
                }
        else:
            exact = next((f for f in direct_formats if str(f.get("format_id", "")) == sel), None)
            if exact:
                is_vo = (exact.get("vcodec") or "none") != "none" and (
                    exact.get("acodec") or "none"
                ) == "none"
                if is_vo:
                    afmt = _pick_audio()
                    if afmt:
                        exp = min(
                            (
                                e
                                for e in (
                                    extract_url_expire(exact["url"]),
                                    extract_url_expire(afmt["url"]),
                                )
                                if e > 0
                            ),
                            default=0.0,
                        )
                        return {
                            "mode": "split_av",
                            "video_url": exact["url"],
                            "audio_url": afmt["url"],
                            "video_headers": dict(exact.get("http_headers") or {}),
                            "audio_headers": dict(afmt.get("http_headers") or {}),
                            "video_format": exact,
                            "audio_format": afmt,
                            "ext": (
                                pref_ext
                                if pref_ext in ("mp4", "mkv", "webm")
                                else (exact.get("ext") or "mp4")
                            ),
                            "filesize": int(
                                exact.get("filesize") or exact.get("filesize_approx") or 0
                            )
                            + int(afmt.get("filesize") or afmt.get("filesize_approx") or 0),
                            "expire": exp,
                        }
                return {
                    "mode": "direct",
                    "video_url": exact["url"],
                    "audio_url": "",
                    "video_headers": dict(exact.get("http_headers") or {}),
                    "audio_headers": {},
                    "video_format": exact,
                    "audio_format": None,
                    "ext": exact.get("ext") or pref_ext,
                    "filesize": int(exact.get("filesize") or exact.get("filesize_approx") or 0),
                    "expire": extract_url_expire(exact["url"]),
                }

    # Audio-only preference
    if q == "audio":
        afmt = _pick_audio() or (muxed[-1] if muxed else None)
        if afmt:
            return {
                "mode": "direct",
                "video_url": afmt["url"],
                "audio_url": "",
                "video_headers": dict(afmt.get("http_headers") or {}),
                "audio_headers": {},
                "video_format": None,
                "audio_format": afmt,
                "ext": afmt.get("ext") or "m4a",
                "filesize": int(afmt.get("filesize") or afmt.get("filesize_approx") or 0),
                "expire": extract_url_expire(afmt["url"]),
            }
        return None

    # Video resolution / quality constraint
    target_h: int | None = None
    target_fps: float | None = None
    m = re.match(r"^(\d+)p(?:(\d+)fps)?$", q)
    if m:
        target_h = int(m.group(1))
        if m.group(2):
            target_fps = float(m.group(2))

    # Prefer split video-only + audio-only whenever adaptive tracks exist (YouTube 1080p+/4K)
    if video_only and audio_only:
        candidates = video_only
        if target_h is not None:
            under = [f for f in video_only if 0 < int(f.get("height") or 0) <= target_h]
            if under:
                candidates = under
        if target_fps is not None:
            fps_ok = [f for f in candidates if float(f.get("fps") or 0) <= target_fps + 0.5]
            if fps_ok:
                candidates = fps_ok

        vfmt = (
            min(candidates, key=_video_sort_key)
            if q == "worst"
            else max(candidates, key=_video_sort_key)
        )
        afmt = _pick_audio()
        if vfmt and afmt:
            # Determine cleanest container extension compatible with chosen streams or preference
            out_ext = pref_ext if pref_ext in ("mp4", "mkv", "webm") else "mp4"
            exp = min(
                (
                    e
                    for e in (extract_url_expire(vfmt["url"]), extract_url_expire(afmt["url"]))
                    if e > 0
                ),
                default=0.0,
            )
            return {
                "mode": "split_av",
                "video_url": vfmt["url"],
                "audio_url": afmt["url"],
                "video_headers": dict(vfmt.get("http_headers") or {}),
                "audio_headers": dict(afmt.get("http_headers") or {}),
                "video_format": vfmt,
                "audio_format": afmt,
                "ext": out_ext,
                "filesize": int(vfmt.get("filesize") or vfmt.get("filesize_approx") or 0)
                + int(afmt.get("filesize") or afmt.get("filesize_approx") or 0),
                "expire": exp,
            }

    if muxed:
        candidates = muxed
        if target_h is not None:
            under = [f for f in muxed if 0 < int(f.get("height") or 0) <= target_h]
            if under:
                candidates = under
        chosen_m = (
            min(candidates, key=_video_sort_key)
            if q == "worst"
            else max(candidates, key=_video_sort_key)
        )
        return {
            "mode": "direct",
            "video_url": chosen_m["url"],
            "audio_url": "",
            "video_headers": dict(chosen_m.get("http_headers") or {}),
            "audio_headers": {},
            "video_format": chosen_m,
            "audio_format": None,
            "ext": chosen_m.get("ext") or pref_ext,
            "filesize": int(chosen_m.get("filesize") or chosen_m.get("filesize_approx") or 0),
            "expire": extract_url_expire(chosen_m["url"]),
        }

    return None


# Cloud-storage / file-hosting services with dedicated yt-dlp extractors.
# Page links AND intercepted download/CDN URLs are routed through yt-dlp so
# confirm-token pages, virus-scan interstitials and filename resolution work.
_CLOUD_STORAGE_DOMAINS: frozenset[str] = frozenset(
    {
        "drive.google.com",
        "docs.google.com",
        "drive.usercontent.google.com",
        "dropbox.com",
        "box.com",
        "sharepoint.com",
    }
)

_YT_DLP_DOMAINS: frozenset[str] = frozenset(
    {
        "youtube.com",
        "youtu.be",
        "music.youtube.com",
        "youtube-nocookie.com",
        "yt.be",
        "vimeo.com",
        "player.vimeo.com",
        "dailymotion.com",
        "dai.ly",
        "twitch.tv",
        "clips.twitch.tv",
        "m.twitch.tv",
        "facebook.com",
        "fb.watch",
        "m.facebook.com",
        "twitter.com",
        "x.com",
        "t.co",
        "mobile.twitter.com",
        "instagram.com",
        "www.instagram.com",
        "tiktok.com",
        "vm.tiktok.com",
        "www.tiktok.com",
        "reddit.com",
        "v.redd.it",
        "old.reddit.com",
        "bilibili.com",
        "b23.tv",
        "nicovideo.jp",
        "niconico.jp",
        "nico.ms",
        "soundcloud.com",
        "m.soundcloud.com",
        "bandcamp.com",
        "mixcloud.com",
        "audiomack.com",
        "odysee.com",
        "rumble.com",
        "bitchute.com",
        "peertube.tv",
        "brighteon.com",
        "gab.com",
        "ok.ru",
        "vk.com",
        "vkvideo.ru",
        "streamable.com",
        "streamtape.com",
        "streamff.com",
        "clippituser.tv",
        "ted.com",
        "bbc.co.uk",
        "bbc.com",
        "arte.tv",
        "cnn.com",
        "nbcnews.com",
        "abcnews.go.com",
        "coursera.org",
        "udemy.com",
        "skillshare.com",
        "masterclass.com",
        "pornhub.com",
        "xvideos.com",
        "xhamster.com",
    }
    | _CLOUD_STORAGE_DOMAINS
)


_HLS_INDICATORS = frozenset(
    {
        ".m3u8",
        ".m3u",
        "master.m3u8",
        "playlist.m3u8",
        "index.m3u8",
        "/hls/",
        "hls/stream",
        "hls/live",
        "hls/vod",
    }
)

_DASH_INDICATORS = frozenset(
    {
        ".mpd",
        "/dash/",
        "dash/manifest",
        "manifest.mpd",
    }
)

_GENERIC_STREAM_INDICATORS = frozenset(
    {
        "manifest",
        "videoplayback",
        "googlevideo.com",
        ".f4m",
    }
)


def _detect_stream_type(url: str) -> str:
    """Return 'hls', 'dash', 'blob', or '' for a given URL."""
    if not url:
        return ""
    url_lower = url.lower()
    if url_lower.startswith("blob:"):
        return "blob"
    if any(ind in url_lower for ind in _HLS_INDICATORS):
        return "hls"
    if any(ind in url_lower for ind in _DASH_INDICATORS):
        return "dash"
    return ""


def _audio_postprocessors(ext: str) -> list[dict[str, Any]]:
    """FFmpeg postprocessors for audio extraction."""
    return [
        {
            "key": "FFmpegExtractAudio",
            "preferredcodec": ext,
            "preferredquality": "0",
        }
    ]


def _video_postprocessors(embed_subs: bool, embed_thumbnail: bool) -> list[dict[str, Any]]:
    """FFmpeg postprocessors for video merging and embedding."""
    pps: list[dict[str, Any]] = [{"key": "FFmpegVideoConvertor", "preferedformat": "mp4"}]
    if embed_subs:
        pps.append({"key": "FFmpegEmbedSubtitle"})
    if embed_thumbnail:
        pps.append({"key": "EmbedThumbnail"})
    pps.append(
        {
            "key": "FFmpegMetadata",
            "add_metadata": True,
            "add_chapters": True,
        }
    )
    return pps


def _hls_postprocessors(ctx: PluginContext) -> list[dict[str, Any]]:
    """Post-processors for HLS stream download (ffmpeg mux)."""
    pps: list[dict[str, Any]] = []
    if ctx.hls_use_mpegts:
        pps.append({"key": "FFmpegVideoConvertor", "preferedformat": "mp4"})
    if ctx.embed_subs:
        pps.append({"key": "FFmpegEmbedSubtitle"})
    pps.append({"key": "FFmpegMetadata", "add_metadata": True, "add_chapters": True})
    return pps


class YtDlpPlugin(SpiderPlugin):
    """
    Full-featured yt-dlp integration for Spider Manager.
    Handles 1 000+ sites: video, audio, playlists, live streams,
    subtitles, thumbnails, chapters, SponsorBlock, and more.
    """

    _max_workers: int = 4
    _executor: Optional[concurrent.futures.ThreadPoolExecutor] = (
        concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="yt-dlp")
    )

    _cache: dict[str, tuple[float, dict]] = {}
    _CACHE_TTL = 300.0

    @property
    def name(self) -> str:
        return "yt-dlp"

    @property
    def description(self) -> str:
        return (
            "Extract video/audio from YouTube, Vimeo, TikTok, SoundCloud "
            "and 1 000+ more sites using yt-dlp."
        )

    @property
    def version(self) -> str:
        try:
            import yt_dlp

            return yt_dlp.version.__version__
        except Exception:
            return "not-installed"

    @property
    def author(self) -> str:
        return "yt-dlp contributors"

    @property
    def capabilities(self) -> PluginCapability:
        return (
            PluginCapability.RESUMABLE
            | PluginCapability.PLAYLIST
            | PluginCapability.STREAMING
            | PluginCapability.STREAMING_HLS
            | PluginCapability.STREAMING_DASH
            | PluginCapability.STREAMING_LIVE
            | PluginCapability.FRAGMENT_DOWNLOAD
            | PluginCapability.SUBTITLE
            | PluginCapability.THUMBNAIL
            | PluginCapability.CHECKSUM
            | PluginCapability.AUTH_REQUIRED
            | PluginCapability.METADATA_ONLY
        )

    @property
    def priority(self) -> int:
        return 90

    @classmethod
    def _ensure_executor(cls) -> concurrent.futures.ThreadPoolExecutor:
        if cls._executor is None or getattr(cls._executor, "_shutdown", False):
            cls._executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=cls._max_workers, thread_name_prefix="yt-dlp"
            )
        return cls._executor

    @classmethod
    def set_workers(cls, n: int) -> None:
        """Hot-swap the thread-pool size (call before any downloads start)."""
        cls._max_workers = max(1, n)
        if cls._executor is not None:
            cls._executor.shutdown(wait=False)
        cls._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=cls._max_workers, thread_name_prefix="yt-dlp"
        )

    async def _run(self, fn, *args):
        """Run a blocking function in the yt-dlp thread-pool."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._ensure_executor(), fn, *args)

    def _cache_get(self, url: str) -> Optional[dict]:
        entry = self._cache.get(url)
        if entry and (time.monotonic() - entry[0]) < self._CACHE_TTL:
            log.debug("[yt-dlp] Cache hit for %s", url)
            return entry[1]
        return None

    def _cache_put(self, url: str, info: dict) -> None:
        self._cache[url] = (time.monotonic(), info)
        now = time.monotonic()
        self._cache = {k: v for k, v in self._cache.items() if now - v[0] < self._CACHE_TTL}

    @staticmethod
    def is_youtube_url(url: str) -> bool:
        """Detect YouTube / YouTube Music / youtu.be URLs."""
        if not url:
            return False
        try:
            host = (urlparse(url).hostname or "").lower().removeprefix("www.").removeprefix("m.")
        except Exception:
            return False
        return host in (
            "youtube.com",
            "youtu.be",
            "music.youtube.com",
            "youtube-nocookie.com",
            "yt.be",
        ) or host.endswith(".youtube.com")

    @staticmethod
    def is_streaming_url(url: str) -> bool:
        """Detect if URL is a direct streaming media URL (HLS, DASH, etc.)."""
        if not url:
            return False
        url_lower = url.lower()
        streaming_indicators = (
            ".m3u8",
            ".m3u",
            ".mpd",
            ".f4m",
            "blob:",
            "master.m3u8",
            "playlist.m3u8",
            "index.m3u8",
            "manifest.m3u8",
            "manifest.mpd",
            "/hls/",
            "hls/stream",
            "hls/live",
            "hls/vod",
            "/dash/",
            "dash/manifest",
            "googlevideo.com",
            "videoplayback",
        )
        return any(indicator in url_lower for indicator in streaming_indicators)

    @staticmethod
    def is_cloud_storage_url(url: str) -> bool:
        """Detect cloud-storage / file-hosting URLs that yt-dlp can resolve."""
        if not url:
            return False
        try:
            host = urlparse(url).hostname or ""
        except Exception:
            return False
        host_stripped = host.lower().removeprefix("www.").removeprefix("m.")
        for domain in _CLOUD_STORAGE_DOMAINS:
            if host_stripped == domain or host_stripped.endswith("." + domain):
                return True
        return False

    def can_handle(self, url: str) -> bool:
        """
        Four-stage check:
          1. Blob URL detection (browser-captured, can't DL directly)
          2. Direct streaming URL detection (HLS, DASH, etc.)
          3. Domain allow-list  (fast, zero-import)
          4. yt-dlp extractor discovery  (accurate, cached)
        """
        if not url:
            return False

        if url.startswith("blob:"):
            return True

        if _detect_stream_type(url):
            return True

        url_lower = url.lower()
        if any(ind in url_lower for ind in _GENERIC_STREAM_INDICATORS):
            return True

        try:
            host = urlparse(url).hostname or ""
        except Exception:
            return False

        host_stripped = host.lower().removeprefix("www.").removeprefix("m.")
        for domain in _YT_DLP_DOMAINS:
            if host_stripped == domain or host_stripped.endswith("." + domain):
                return True

        # Skip slow extractor scan for obvious binary/archive/document extensions
        path_lower = (urlparse(url).path or "").lower()
        if path_lower.endswith(
            (
                ".zip",
                ".tar",
                ".gz",
                ".bz2",
                ".xz",
                ".7z",
                ".rar",
                ".iso",
                ".exe",
                ".msi",
                ".dmg",
                ".deb",
                ".rpm",
                ".apk",
                ".pdf",
                ".torrent",
            )
        ):
            return False

        cached = self._cache_get(url)
        if cached is not None:
            return True
        try:
            import yt_dlp

            for ie_cls in yt_dlp.extractor.gen_extractor_classes():
                if getattr(ie_cls, "IE_NAME", "generic") != "generic" and ie_cls.suitable(url):
                    return True
        except Exception:
            pass
        return False

    def _build_ydl_opts(
        self,
        ctx: PluginContext,
        format_str: str = "bestvideo+bestaudio/best",
        extract_flat: bool = False,
        simulate: bool = True,
        postprocessors: Optional[list[dict]] = None,
        extra_opts: Optional[dict] = None,
        is_streaming: bool = False,
        target_url: str = "",
        use_cookies: bool = True,
    ) -> dict:
        """
        Build a complete yt-dlp options dict following Ghost-Downloader-3 ADR-0007:
          - WreqRH registered for TLS/HTTP2 impersonation
          - remote_components={'ejs:github'} + JS runtimes (qjs/quickjs, deno, node)
          - Netscape cookies.txt OR raw Cookie header converted to StringIO
          - nocheckcertificate honoring ctx.verify_ssl
        """
        import shutil

        if WREQ_AVAILABLE:
            register_wreq_handler()

        opts: dict = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": False,
            "extract_flat": extract_flat,
            "format": format_str,
            "simulate": simulate,
            "retries": 5,
            "fragment_retries": 10,
            "socket_timeout": 30,
            "sleep_interval": 0,
            "max_sleep_interval": 0,
            "hls_prefer_native": ctx.prefer_native_hls,
            "concurrent_fragment_downloads": ctx.max_concurrent_fragments,
            "remote_components": {"ejs:github"},
            "nocheckcertificate": not bool(getattr(ctx, "verify_ssl", True)),
        }

        ffmpeg_loc = ctx.ffmpeg_path or shutil.which("ffmpeg")
        if ffmpeg_loc:
            opts["ffmpeg_location"] = ffmpeg_loc

        js_runtimes: dict[str, dict] = {}
        for rt_key, bins in (("qjs", ("qjs", "quickjs")), ("deno", ("deno",)), ("node", ("node",))):
            for b in bins:
                if shutil.which(b):
                    js_runtimes[rt_key] = {}
                    break
        if js_runtimes:
            opts["js_runtimes"] = js_runtimes

        if ctx.proxy:
            opts["proxy"] = ctx.proxy

        http_headers: dict[str, str] = {}
        raw_cookie_header = ""
        extra_headers = ctx.extra.get("headers") if isinstance(ctx.extra, dict) else None
        if isinstance(extra_headers, dict):
            for hk, hv in extra_headers.items():
                hl = hk.lower()
                if hl == "cookie":
                    raw_cookie_header = str(hv)
                    continue
                if hl not in ("host", "content-length", "range") and not hl.startswith("response-"):
                    http_headers[hk] = str(hv)
        if ctx.source_user_agent and "user-agent" not in {k.lower() for k in http_headers}:
            http_headers["User-Agent"] = ctx.source_user_agent
        elif ctx.user_agent and "user-agent" not in {k.lower() for k in http_headers}:
            if "Spider-Manager" not in ctx.user_agent and is_streaming:
                http_headers["User-Agent"] = ctx.user_agent
        if isinstance(ctx.extra, dict) and ctx.extra.get("referrer"):
            http_headers.setdefault("Referer", str(ctx.extra["referrer"]))
        if http_headers:
            opts["http_headers"] = http_headers

        if use_cookies:
            if ctx.cookies_file and os.path.isfile(ctx.cookies_file):
                opts["cookiefile"] = ctx.cookies_file
            else:
                cookie_source = (
                    (ctx.extra.get("user_cookie") if isinstance(ctx.extra, dict) else "")
                    or getattr(ctx, "user_cookie", "")
                    or raw_cookie_header
                )
                if cookie_source:
                    cookie_io = cookies_from_header_string(cookie_source, url=target_url)
                    if cookie_io is not None:
                        opts["cookiefile"] = cookie_io

        if ctx.embed_subs:
            raw_sub_langs = ctx.extra.get("subtitle_langs") if isinstance(ctx.extra, dict) else None
            if isinstance(raw_sub_langs, str):
                sub_langs = [s.strip() for s in raw_sub_langs.split(",") if s.strip()]
            elif isinstance(raw_sub_langs, list):
                sub_langs = [str(s).strip() for s in raw_sub_langs if str(s).strip()]
            else:
                sub_langs = []
            if not sub_langs:
                sub_langs = ["en", "en-US", "en-GB", "en-orig"]
            opts.update(
                {
                    "writesubtitles": True,
                    "writeautomaticsub": True,
                    "subtitleslangs": sub_langs,
                    "subtitlesformat": "srt/vtt/best",
                }
            )

        if ctx.write_thumbnail:
            opts["writethumbnail"] = True

        opts["geo_bypass"] = True

        if ctx.extra.get("sponsorblock"):
            opts["sponsorblock_mark"] = "all"

        archive_file = ctx.extra.get("download_archive")
        if archive_file:
            opts["download_archive"] = archive_file

        playlist_sleep = ctx.extra.get("playlist_sleep", 0)
        if playlist_sleep > 0:
            opts["sleep_interval"] = playlist_sleep
            opts["max_sleep_interval"] = playlist_sleep * 2

        extractor_args = ctx.extra.get("extractor_args")
        if extractor_args:
            opts["extractor_args"] = extractor_args
        else:
            opts["extractor_args"] = {"generic": ["impersonate"]}
            profile_name = (getattr(ctx, "client_profile", "auto") or "auto").lower().strip()
            if WREQ_AVAILABLE and profile_name != "raw":
                try:
                    from yt_dlp.networking.impersonate import ImpersonateTarget

                    target_str = (
                        profile_name
                        if profile_name in ("chrome", "firefox", "edge", "safari")
                        else "chrome"
                    )
                    opts.setdefault("impersonate", ImpersonateTarget.from_str(target_str))
                except Exception:
                    pass

        if is_streaming:
            opts["live_from_start"] = ctx.extra.get("live_from_start", False)

        if postprocessors:
            opts["postprocessors"] = postprocessors

        if extra_opts:
            opts.update(extra_opts)

        return opts

    def _format_str_for_ctx(self, ctx: PluginContext, is_streaming: bool = False) -> str:
        """
        Map (preferred_quality, preferred_ext) → yt-dlp format selector string.
        For streaming URLs, prefers adaptive formats with the right containers.

        Quality tokens:
          "best"         → best video + audio merged
          "worst"        → worst available
          "audio"        → audio-only, best quality
          "<N>p"         → nearest height (e.g. "1080p", "720p", "480p")
          "<N>p<fps>fps" → height + frame-rate (e.g. "1080p60fps")
          "<format_id>"  → raw yt-dlp format ID (advanced)
        """
        q = ctx.preferred_quality.lower().strip()
        ext = ctx.preferred_ext.lower().strip()

        if q == "audio":
            audio_ext = ext if ext in ("mp3", "aac", "opus", "flac", "m4a", "vorbis") else "mp3"
            return f"bestaudio[ext={audio_ext}]/bestaudio/best"

        if q == "worst":
            return "worstvideo+worstaudio/worst"

        if is_streaming:
            if q == "best":
                return "bestvideo[ext=mp4]+bestaudio[ext=m4a]" "/bestvideo+bestaudio" "/best"
            import re as _re

            m = _re.match(r"^(\d+)p(?:(\d+)fps)?$", q)
            if m:
                h = m.group(1)
                fps = m.group(2)
                fps_filter = f"[fps<={fps}]" if fps else ""
                return (
                    f"bestvideo[height<={h}]{fps_filter}[ext=mp4]+bestaudio[ext=m4a]"
                    f"/bestvideo[height<={h}]{fps_filter}+bestaudio"
                    f"/best[height<={h}]/best"
                )

        if q == "best":
            if ext in ("mp4", "webm", "mkv"):
                return (
                    f"bestvideo[ext={ext}]+bestaudio[ext=m4a]"
                    f"/bestvideo[ext={ext}]+bestaudio"
                    f"/bestvideo+bestaudio/best"
                )
            return "bestvideo+bestaudio/best"

        import re as _re

        m = _re.match(r"^(\d+)p(?:(\d+)fps)?$", q)
        if m:
            h = m.group(1)
            fps = m.group(2)
            fps_filter = f"[fps<={fps}]" if fps else ""
            ext_filter = f"[ext={ext}]" if ext in ("mp4", "webm") else ""
            return (
                f"bestvideo[height<={h}]{fps_filter}{ext_filter}+bestaudio[ext=m4a]"
                f"/bestvideo[height<={h}]{fps_filter}+bestaudio"
                f"/best[height<={h}]/best"
            )

        return q

    @staticmethod
    def _extract_subtitle_tracks(info: dict) -> list[dict[str, Any]]:
        """Extract normalized subtitle & auto-caption tracks from a yt-dlp info dict."""
        tracks: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        pref_order = ("vtt", "srt", "ass", "ssa", "ttml", "srv3")

        def _collect(bucket: Any, is_auto: bool) -> None:
            if not isinstance(bucket, dict):
                return
            for lang, sub_list in bucket.items():
                if not isinstance(sub_list, list) or not sub_list:
                    continue
                chosen = None
                for pref_ext in pref_order:
                    chosen = next(
                        (
                            s
                            for s in sub_list
                            if isinstance(s, dict)
                            and (s.get("ext") or "").lower() == pref_ext
                            and s.get("url")
                        ),
                        None,
                    )
                    if chosen:
                        break
                if chosen is None:
                    chosen = next(
                        (s for s in sub_list if isinstance(s, dict) and s.get("url")), None
                    )
                if not chosen:
                    continue
                url = str(chosen.get("url") or "").strip()
                if not url or not url.startswith(("http://", "https://")):
                    continue
                key = (str(lang), url)
                if key in seen:
                    continue
                seen.add(key)
                fmt = str(chosen.get("ext") or "vtt").lower()
                label = str(chosen.get("name") or lang)
                tracks.append(
                    {
                        "lang": str(lang),
                        "label": label,
                        "url": url,
                        "format": fmt,
                        "auto": bool(is_auto),
                    }
                )

        _collect(info.get("subtitles"), False)
        _collect(info.get("automatic_captions"), True)
        return tracks

    @staticmethod
    def _build_impersonate_retry_opts(base_opts: dict, target_str: str) -> Optional[dict]:
        """Build yt-dlp options switched to a clean alternate TLS/browser impersonation profile."""
        try:
            from yt_dlp.networking.impersonate import ImpersonateTarget

            retry_opts = dict(base_opts)
            retry_opts["impersonate"] = ImpersonateTarget.from_str(target_str)
            clean_hdrs = {
                k: v
                for k, v in dict(retry_opts.get("http_headers") or {}).items()
                if k.lower() != "user-agent" and not k.lower().startswith("sec-ch-ua")
            }
            if clean_hdrs:
                retry_opts["http_headers"] = clean_hdrs
            else:
                retry_opts.pop("http_headers", None)
            retry_ea = dict(retry_opts.get("extractor_args") or {})
            retry_ea["generic"] = ["impersonate"]
            retry_opts["extractor_args"] = retry_ea
            return retry_opts
        except Exception:
            return None

    async def probe_media_info(self, url: str, ctx: PluginContext) -> dict[str, Any]:
        """
        Probe formats, subtitles, and metadata for `url` without downloading,
        applying cookie fallback and anti-bot impersonation retries.
        """
        cached = self._cache_get(url)
        if cached:
            return {
                "title": str(cached.get("title") or cached.get("id") or ""),
                "formats": self._process_format_list(cached.get("formats") or []),
                "subtitles": self._extract_subtitle_tracks(cached),
                "duration": float(cached.get("duration") or 0),
                "is_live": bool(cached.get("is_live") or cached.get("was_live")),
            }

        opts = self._build_ydl_opts(
            ctx, format_str="all", simulate=True, target_url=url, use_cookies=True
        )

        def _extract_info_sync() -> Optional[dict]:
            import yt_dlp

            if WREQ_AVAILABLE:
                register_wreq_handler()
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=False)
                    if info:
                        self._cache_put(url, info)
                    return info
            except Exception as exc:
                err_low = str(exc).lower()
                if "cookiefile" in opts and "requested format is not available" in err_low:
                    try:
                        no_cookie_opts = self._build_ydl_opts(
                            ctx, format_str="all", simulate=True, target_url=url, use_cookies=False
                        )
                        with yt_dlp.YoutubeDL(no_cookie_opts) as ydl:
                            info = ydl.extract_info(url, download=False)
                            if info:
                                self._cache_put(url, info)
                            return info
                    except Exception:
                        pass
                if _is_antibot_error(exc):
                    if self.is_youtube_url(url):
                        for clients in _YOUTUBE_FALLBACK_CLIENT_SETS:
                            retry_opts = dict(opts)
                            retry_ea = dict(retry_opts.get("extractor_args") or {})
                            retry_ea["youtube"] = {"player_client": clients}
                            retry_opts["extractor_args"] = retry_ea
                            try:
                                with yt_dlp.YoutubeDL(retry_opts) as ydl:
                                    info = ydl.extract_info(url, download=False)
                                    if info:
                                        self._cache_put(url, info)
                                    return info
                            except Exception:
                                continue
                    for target_str in _GENERIC_IMPERSONATE_TARGETS:
                        imp_opts = self._build_impersonate_retry_opts(opts, target_str)
                        if not imp_opts:
                            continue
                        try:
                            with yt_dlp.YoutubeDL(imp_opts) as ydl:
                                info = ydl.extract_info(url, download=False)
                                if info:
                                    self._cache_put(url, info)
                                return info
                        except Exception:
                            continue
                log.warning("[yt-dlp] preferred_formats failed: %s", exc)
                return None

        info = await self._run(_extract_info_sync)
        if not info:
            return {"title": "", "formats": [], "subtitles": [], "duration": 0.0, "is_live": False}
        return {
            "title": str(info.get("title") or info.get("id") or ""),
            "formats": self._process_format_list(info.get("formats") or []),
            "subtitles": self._extract_subtitle_tracks(info),
            "duration": float(info.get("duration") or 0),
            "is_live": bool(info.get("is_live") or info.get("was_live")),
        }

    async def preferred_formats(self, url: str, ctx: PluginContext) -> list[MediaFormat]:
        """
        Return all formats available for `url` without downloading.
        Results are deduplicated by format_id and sorted:
          1. Video (descending height, fps)
          2. Audio-only (descending bitrate)
        """
        probed = await self.probe_media_info(url, ctx)
        return probed["formats"]

    def _process_format_list(self, raw: list[dict]) -> list[MediaFormat]:
        """Deduplicate, convert and sort a raw yt-dlp formats list."""
        seen: set[str] = set()
        formats: list[MediaFormat] = []
        for f in raw:
            fid = str(f.get("format_id", ""))
            if fid in seen:
                continue
            seen.add(fid)
            formats.append(self._raw_to_media_format(f))

        video = sorted(
            [f for f in formats if not f.is_audio_only],
            key=lambda f: (f.height, f.fps, f.video_bitrate),
            reverse=True,
        )
        audio = sorted(
            [f for f in formats if f.is_audio_only],
            key=lambda f: f.audio_bitrate,
            reverse=True,
        )
        return video + audio

    @staticmethod
    def _raw_to_media_format(f: dict) -> MediaFormat:
        """Convert a single raw yt-dlp format dict to a MediaFormat."""
        height = int(f.get("height") or 0)
        width = int(f.get("width") or 0)
        ext = (f.get("ext") or "mp4").strip()
        fps = float(f.get("fps") or 0)
        abr = float(f.get("abr") or 0)
        vbr = float(f.get("vbr") or 0)
        vcodec = (f.get("vcodec") or "").split(".")[0]
        acodec = (f.get("acodec") or "").split(".")[0]

        no_video = vcodec in ("none", "", None)
        no_audio = acodec in ("none", "", None)

        protocol = (f.get("protocol") or "").lower()
        manifest_url = f.get("manifest_url") or f.get("url") or ""
        is_hls = "m3u8" in protocol or ".m3u8" in manifest_url.lower() or ext in ("m3u8", "ts")
        is_dash = "dash" in protocol or ".mpd" in manifest_url.lower()
        is_frag = bool(f.get("fragments")) or is_hls or is_dash

        parts: list[str] = []
        if height:
            parts.append(f"{height}p")
            if fps >= 50:
                parts.append(f"{int(fps)}fps")
        else:
            parts.append(f.get("format_note") or f.get("format_id") or "Unknown")

        dynamic_range = (f.get("dynamic_range") or "").upper()
        if dynamic_range in ("HDR10", "HDR10+", "HLG", "DOLBY_VISION", "HDR"):
            parts.append("HDR")

        codec_parts = []
        if vcodec and not no_video:
            codec_parts.append(vcodec)
        if acodec and not no_audio:
            codec_parts.append(acodec)
        if codec_parts:
            parts.append(f"({'+'.join(codec_parts)})")

        if is_hls:
            parts.append("HLS")
        elif is_dash:
            parts.append("DASH")
        else:
            parts.append(ext.upper())

        label = " ".join(parts)

        return MediaFormat(
            format_id=str(f.get("format_id", "")),
            label=label,
            ext=ext,
            width=width,
            height=height,
            fps=fps,
            audio_bitrate=int(abr),
            video_bitrate=int(vbr),
            filesize=int(f.get("filesize") or f.get("filesize_approx") or 0),
            is_audio_only=no_video and not no_audio,
            is_video_only=no_audio and not no_video,
            vcodec=vcodec,
            acodec=acodec,
            note=f.get("format_note") or "",
            is_hls=is_hls,
            is_dash=is_dash,
            is_fragmented=is_frag,
            manifest_url=manifest_url,
            bandwidth_bps=int(f.get("tbr", 0) * 1000) if f.get("tbr") else 0,
        )

    async def process(self, url: str, ctx: PluginContext) -> PluginResult:
        """
        Resolve `url` to a direct download descriptor.

        Handles:
          • Single video / audio  (YouTube, Vimeo, TikTok …)
          • Playlist  (returns PluginResult with playlist_items populated)
          • Live stream  (is_live flag, streaming download mode)
          • HLS streams  (.m3u8 master/variant playlists)
          • DASH streams  (.mpd manifests)
          • Blob URLs  (flags as BLOB mode for browser extension)
          • Audio-only extraction
          • Age-gated content  (requires cookies)
        """
        stream_type = _detect_stream_type(url)
        is_streaming_url = bool(stream_type)

        try:
            import yt_dlp
        except ImportError:
            if is_streaming_url:
                return await self._handle_raw_stream(url, stream_type, ctx)
            raise PluginDependencyMissing("yt-dlp")

        if url.startswith("blob:"):
            return PluginResult(
                url=url,
                filename="blob_stream.mp4",
                download_mode=DownloadMode.BLOB,
                stream_type="blob",
                title="Blob stream (requires browser capture)",
            )

        cached = self._cache_get(url)
        info: Optional[dict[str, Any]] = None
        if cached is not None:
            info = cached
        else:
            format_str = self._format_str_for_ctx(ctx, is_streaming=is_streaming_url)
            flat = bool(ctx.extra.get("flat_playlist", False))

            opts = self._build_ydl_opts(
                ctx,
                format_str=format_str,
                extract_flat=flat,
                simulate=True,
                is_streaming=is_streaming_url,
                target_url=url,
                use_cookies=True,
            )

            def _extract(extract_opts: dict) -> Optional[dict]:
                with yt_dlp.YoutubeDL(extract_opts) as ydl:
                    return ydl.extract_info(url, download=False)

            try:
                info = await self._run(_extract, opts)
            except yt_dlp.utils.DownloadError as exc:
                err_low = str(exc).lower()
                # Ghost-Downloader-3 ADR-0007: retry without cookies when account cookies break format availability
                if "cookiefile" in opts and "requested format is not available" in err_low:
                    log.info(
                        "[yt-dlp] Requested format unavailable with cookies — retrying without cookies"
                    )
                    no_cookie_opts = self._build_ydl_opts(
                        ctx,
                        format_str=format_str,
                        extract_flat=flat,
                        simulate=True,
                        is_streaming=is_streaming_url,
                        target_url=url,
                        use_cookies=False,
                    )
                    try:
                        info = await self._run(_extract, no_cookie_opts)
                    except yt_dlp.utils.DownloadError as no_cookie_exc:
                        exc = no_cookie_exc
                        info = None
                else:
                    info = None

                if info is None:
                    if _is_antibot_error(exc):
                        last_exc: Exception = exc
                        if self.is_youtube_url(url):
                            for clients in _YOUTUBE_FALLBACK_CLIENT_SETS:
                                retry_opts = dict(opts)
                                retry_ea = dict(retry_opts.get("extractor_args") or {})
                                retry_ea["youtube"] = {"player_client": clients}
                                retry_opts["extractor_args"] = retry_ea
                                log.info(
                                    "[yt-dlp] Retrying YouTube extraction via wreq + player_client=%s",
                                    ",".join(clients),
                                )
                                try:
                                    info = await self._run(_extract, retry_opts)
                                    if info:
                                        break
                                except yt_dlp.utils.DownloadError as retry_exc:
                                    last_exc = retry_exc
                        if not info:
                            for target_str in _GENERIC_IMPERSONATE_TARGETS:
                                imp_opts = self._build_impersonate_retry_opts(opts, target_str)
                                if not imp_opts:
                                    continue
                                log.info(
                                    "[yt-dlp] Retrying extraction with impersonate=%s",
                                    target_str,
                                )
                                try:
                                    info = await self._run(_extract, imp_opts)
                                    if info:
                                        break
                                except yt_dlp.utils.DownloadError as retry_exc:
                                    last_exc = retry_exc
                        if not info:
                            if is_streaming_url:
                                log.warning(
                                    "[yt-dlp] Anti-bot stream extraction failed, trying generic: %s",
                                    last_exc,
                                )
                                return await self._handle_raw_stream(url, stream_type, ctx)
                            raise PluginError(
                                f"[yt-dlp] {format_ytdlp_error(last_exc)}"
                            ) from last_exc
                    elif is_streaming_url:
                        log.warning("[yt-dlp] Stream extraction failed, trying generic: %s", exc)
                        return await self._handle_raw_stream(url, stream_type, ctx)
                    else:
                        raise PluginError(f"[yt-dlp] {format_ytdlp_error(exc)}") from exc
            except Exception as exc:
                raise PluginError(f"[yt-dlp] extraction failed: {format_ytdlp_error(exc)}") from exc

            if not info:
                if is_streaming_url:
                    return await self._handle_raw_stream(url, stream_type, ctx)
                raise PluginError(f"[yt-dlp] no info returned for {url!r}")

            self._cache_put(url, info)

        assert info is not None
        entry_type = info.get("_type", "video")
        if entry_type == "playlist" or "entries" in info:
            return await self._build_playlist_result(info, ctx)

        return self._build_single_result(info, ctx, original_url=url)

    async def _handle_raw_stream(
        self, url: str, stream_type: str, ctx: PluginContext
    ) -> PluginResult:
        """
        Handle a raw HLS/DASH URL that yt-dlp couldn't extract via site extractor.
        Builds a PluginResult so the engine can invoke ffmpeg or the fragment DL directly.
        """
        from pathlib import PurePosixPath
        from urllib.parse import urlparse

        parsed = urlparse(url)
        basename = PurePosixPath(parsed.path).name or "stream"
        stem = basename.split("?")[0].rsplit(".", 1)[0] or "stream"
        ext_out = "mp4"

        filename = sanitize_filename(f"{stem}.{ext_out}")
        log.info("[yt-dlp] Handling raw %s stream: %s → %s", stream_type.upper(), url, filename)

        if stream_type == "hls":
            formats = await self._parse_hls_formats(url, ctx)
            best = self.select_format(formats, ctx) if formats else None
            chosen_url = best.manifest_url if (best and best.manifest_url) else url
            duration_sec = float(getattr(best, "_duration_sec", 0.0) or 0.0) if best else 0.0
            return PluginResult(
                url=chosen_url,
                filename=filename,
                download_mode=DownloadMode.STREAM_HLS,
                stream_manifest_url=url,
                stream_type="hls",
                duration_sec=duration_sec,
                all_formats=formats,
                chosen_format=best,
                headers={"User-Agent": ctx.user_agent} if ctx.user_agent else {},
            )

        if stream_type == "dash":
            formats = await self._parse_dash_formats(url, ctx)
            best = self.select_format(formats, ctx) if formats else None
            return PluginResult(
                url=url,
                filename=filename,
                download_mode=DownloadMode.STREAM_DASH,
                stream_manifest_url=url,
                stream_type="dash",
                all_formats=formats,
                chosen_format=best,
                headers={"User-Agent": ctx.user_agent} if ctx.user_agent else {},
            )

        return PluginResult(
            url=url,
            filename=filename,
            download_mode=DownloadMode.DIRECT,
            headers={"User-Agent": ctx.user_agent} if ctx.user_agent else {},
        )

    async def _parse_hls_formats(self, manifest_url: str, ctx: PluginContext) -> list[MediaFormat]:
        """Parse an HLS master/media playlist via `m3u8` (with regex fallback) as MediaFormat list."""
        import re
        from urllib.parse import urljoin

        def _fetch() -> str:
            req_headers = (
                dict(ctx.extra.get("headers") or {}) if isinstance(ctx.extra, dict) else {}
            )
            if WREQ_AVAILABLE:
                return wreq_fetch_text_sync(
                    manifest_url,
                    headers=req_headers or None,
                    proxy=ctx.proxy,
                    timeout=15.0,
                    user_agent=ctx.user_agent or "",
                )
            import urllib.request

            req = urllib.request.Request(
                manifest_url,
                headers={"User-Agent": ctx.user_agent or "Spider-Manager/1.0", **req_headers},
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.read().decode("utf-8", errors="replace")

        try:
            text = await self._run(_fetch)
        except Exception as exc:
            log.warning("[yt-dlp] HLS manifest fetch failed: %s", exc)
            return []

        try:
            import m3u8  # type: ignore[import-untyped]

            playlist = m3u8.loads(text, uri=manifest_url)
            formats: list[MediaFormat] = []
            for pl in getattr(playlist, "playlists", []) or []:
                uri = getattr(pl, "uri", "") or ""
                if not uri:
                    continue
                variant_url = getattr(pl, "absolute_uri", None) or (
                    uri if uri.startswith("http") else urljoin(manifest_url, uri)
                )
                si = getattr(pl, "stream_info", None)
                bw = int(getattr(si, "bandwidth", 0) or getattr(si, "average_bandwidth", 0) or 0)
                res = getattr(si, "resolution", None)
                w, h = (
                    (int(res[0] or 0), int(res[1] or 0))
                    if isinstance(res, (tuple, list)) and len(res) == 2
                    else (0, 0)
                )
                fps = float(getattr(si, "frame_rate", 0.0) or 0.0)
                raw_codec = getattr(si, "codecs", None) or ""
                vcodec = raw_codec.split(",")[0].split(".")[0] if raw_codec else ""
                acodec = (
                    raw_codec.split(",")[1].split(".")[0] if raw_codec and "," in raw_codec else ""
                )
                label_parts = []
                if h:
                    label_parts.append(f"{h}p")
                    if fps >= 50:
                        label_parts.append(f"{int(fps)}fps")
                elif bw:
                    label_parts.append(f"{bw // 1000} kbps")
                label_parts.append("HLS")

                formats.append(
                    MediaFormat(
                        format_id=f"hls_{h or bw or len(formats)}",
                        label=" ".join(label_parts),
                        ext="mp4",
                        width=w,
                        height=h,
                        fps=fps,
                        is_hls=True,
                        is_fragmented=True,
                        manifest_url=variant_url,
                        bandwidth_bps=bw,
                        vcodec=vcodec,
                        acodec=acodec,
                    )
                )

            if formats:
                formats.sort(key=lambda f: (f.height, f.bandwidth_bps), reverse=True)
                return formats

            segments = getattr(playlist, "segments", []) or []
            if segments:
                total_dur = sum(float(getattr(s, "duration", 0.0) or 0.0) for s in segments)
                fmt = MediaFormat(
                    format_id="hls_default",
                    label="HLS Stream",
                    ext="mp4",
                    is_hls=True,
                    is_fragmented=True,
                    manifest_url=manifest_url,
                    segment_count=len(segments),
                )
                setattr(fmt, "_duration_sec", total_dur)
                return [fmt]
        except Exception as exc:
            log.debug("[yt-dlp] m3u8 format parse fallback to regex: %s", exc)

        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        formats = []
        current: dict[str, Any] = {}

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
                fps_m = re.search(r"FRAME-RATE=([\d.]+)", line)
                if fps_m:
                    current["fps"] = float(fps_m.group(1))
                codecs_m = re.search(r'CODECS="([^"]+)"', line)
                if codecs_m:
                    raw_codec = codecs_m.group(1)
                    current["vcodec"] = raw_codec.split(",")[0].split(".")[0]
                    if "," in raw_codec:
                        current["acodec"] = raw_codec.split(",")[1].split(".")[0]

            elif current and not line.startswith("#"):
                variant_url = line if line.startswith("http") else urljoin(manifest_url, line)
                h = current.get("height", 0)
                w = current.get("width", 0)
                bw = current.get("bandwidth", 0)
                fps = current.get("fps", 0.0)
                label_parts = []
                if h:
                    label_parts.append(f"{h}p")
                    if fps >= 50:
                        label_parts.append(f"{int(fps)}fps")
                else:
                    label_parts.append(f"{bw // 1000} kbps")
                label_parts.append("HLS")

                formats.append(
                    MediaFormat(
                        format_id=f"hls_{h or bw}",
                        label=" ".join(label_parts),
                        ext="mp4",
                        width=w,
                        height=h,
                        fps=fps,
                        is_hls=True,
                        is_fragmented=True,
                        manifest_url=variant_url,
                        bandwidth_bps=bw,
                        vcodec=current.get("vcodec", ""),
                        acodec=current.get("acodec", ""),
                    )
                )
                current = {}

        formats.sort(key=lambda f: (f.height, f.bandwidth_bps), reverse=True)
        return formats

    async def _parse_dash_formats(self, manifest_url: str, ctx: PluginContext) -> list[MediaFormat]:
        """Parse a DASH manifest and return available representations."""

        def _fetch() -> str:
            req_headers = (
                dict(ctx.extra.get("headers") or {}) if isinstance(ctx.extra, dict) else {}
            )
            if WREQ_AVAILABLE:
                return wreq_fetch_text_sync(
                    manifest_url,
                    headers=req_headers or None,
                    proxy=ctx.proxy,
                    timeout=15.0,
                    user_agent=ctx.user_agent or "",
                )
            import urllib.request

            req = urllib.request.Request(
                manifest_url,
                headers={"User-Agent": ctx.user_agent or "Spider-Manager/1.0", **req_headers},
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.read().decode("utf-8", errors="replace")

        try:
            text = await self._run(_fetch)
        except Exception as exc:
            log.warning("[yt-dlp] DASH manifest fetch failed: %s", exc)
            return []

        formats = []
        try:
            import xml.etree.ElementTree as ET

            ns = {"mpd": "urn:mpeg:dash:schema:mpd:2011"}
            root = ET.fromstring(text)

            for adap_set in root.findall(".//mpd:AdaptationSet", ns):
                mime = adap_set.get("mimeType", "")
                is_video = "video" in mime
                is_audio = "audio" in mime

                for rep in adap_set.findall("mpd:Representation", ns):
                    width = int(rep.get("width", 0))
                    height = int(rep.get("height", 0))
                    bandwidth = int(rep.get("bandwidth", 0))
                    codecs = rep.get("codecs", "")
                    rep_id = rep.get("id", "")

                    label_parts = []
                    if is_video and height:
                        label_parts.append(f"{height}p")
                    elif is_audio:
                        label_parts.append(f"Audio {bandwidth // 1000} kbps")
                    label_parts.append("DASH")

                    formats.append(
                        MediaFormat(
                            format_id=f"dash_{rep_id}",
                            label=" ".join(label_parts),
                            ext="mp4",
                            width=width,
                            height=height,
                            bandwidth_bps=bandwidth,
                            vcodec=codecs.split(",")[0].split(".")[0] if is_video else "",
                            acodec=codecs.split(",")[-1].split(".")[0] if is_audio else "",
                            is_dash=True,
                            is_fragmented=True,
                            is_audio_only=is_audio and not is_video,
                            manifest_url=manifest_url,
                        )
                    )

        except Exception as exc:
            log.warning("[yt-dlp] DASH manifest parse failed: %s", exc)

        formats.sort(key=lambda f: (f.height, f.bandwidth_bps), reverse=True)
        return formats

    def _build_single_result(
        self,
        info: dict,
        ctx: PluginContext,
        original_url: str = "",
    ) -> PluginResult:
        """Convert a yt-dlp info dict for a single media item to PluginResult."""

        raw_title = (info.get("title") or info.get("id") or "video").strip()
        ext = (info.get("ext") or ctx.preferred_ext or "mp4").strip()
        is_live = bool(info.get("is_live") or info.get("was_live"))
        webpage_url = info.get("webpage_url") or original_url or ""

        filename = sanitize_filename(f"{raw_title}.{ext}")

        direct_url = info.get("url") or ""
        manifest_url_raw = info.get("manifest_url") or ""

        if not direct_url:
            formats = info.get("formats") or []
            for fmt in reversed(formats):
                candidate = fmt.get("url") or fmt.get("manifest_url") or ""
                if candidate:
                    direct_url = candidate
                    if not manifest_url_raw:
                        manifest_url_raw = fmt.get("manifest_url") or ""
                    break

        if not direct_url and not is_live:
            raise PluginError(f"[yt-dlp] Could not resolve a direct URL for {webpage_url!r}")

        resolved_stream_type = _detect_stream_type(direct_url or manifest_url_raw)
        if not resolved_stream_type:
            resolved_stream_type = _detect_stream_type(original_url)

        if is_live:
            dl_mode = DownloadMode.STREAM_HLS
        elif resolved_stream_type == "hls":
            dl_mode = DownloadMode.STREAM_HLS
        elif resolved_stream_type == "dash":
            dl_mode = DownloadMode.STREAM_DASH
        elif resolved_stream_type == "blob":
            dl_mode = DownloadMode.BLOB
        else:
            dl_mode = DownloadMode.DIRECT

        size = int(info.get("filesize") or info.get("filesize_approx") or 0)

        http_headers = dict(info.get("http_headers") or {})

        all_formats = [self._raw_to_media_format(f) for f in (info.get("formats") or [])]
        chosen: Optional[MediaFormat] = None
        if all_formats:
            chosen = self.select_format(all_formats, ctx)

        subtitles: dict[str, str] = {}
        for lang, sub_list in (info.get("subtitles") or {}).items():
            if isinstance(sub_list, list) and sub_list:
                for pref_ext in ("srt", "vtt", "srv3", "ttml"):
                    match = next((s for s in sub_list if s.get("ext") == pref_ext), None)
                    if match and match.get("url"):
                        subtitles[lang] = match["url"]
                        break
                else:
                    subtitles[lang] = sub_list[0].get("url", "")

        for lang, sub_list in (info.get("automatic_captions") or {}).items():
            if lang not in subtitles and isinstance(sub_list, list) and sub_list:
                subtitles[lang] = sub_list[0].get("url", "")

        chapters: list[dict] = [
            {
                "title": ch.get("title", ""),
                "start_time": ch.get("start_time", 0),
                "end_time": ch.get("end_time", 0),
            }
            for ch in (info.get("chapters") or [])
        ]

        thumbnail_url = info.get("thumbnail") or ""
        thumbnails = info.get("thumbnails") or []
        if thumbnails:
            best_thumb = max(
                thumbnails,
                key=lambda t: (t.get("width") or 0) * (t.get("height") or 0),
                default=None,
            )
            if best_thumb and best_thumb.get("url"):
                thumbnail_url = best_thumb["url"]

        split_pair = None
        if not is_live and (info.get("formats") or []):
            split_pair = build_format_pair(
                info.get("formats") or [],
                preferred_quality=ctx.preferred_quality,
                preferred_ext=ctx.preferred_ext,
                selected_format_id=getattr(ctx, "selected_format_id", ""),
                prefer_audio_lang=ctx.dash_prefer_audio_lang,
            )

        if split_pair:
            direct_url = split_pair["video_url"]
            if split_pair.get("ext"):
                ext = split_pair["ext"]
                filename = sanitize_filename(f"{raw_title}.{ext}")
            if not size and split_pair.get("filesize"):
                size = int(split_pair["filesize"])
            if split_pair.get("video_headers"):
                http_headers = {**http_headers, **split_pair["video_headers"]}

        secondary_url = split_pair.get("audio_url", "") if split_pair else ""
        secondary_headers = dict(split_pair.get("audio_headers") or {}) if split_pair else {}
        stream_expires_at = float(
            (split_pair.get("expire") if split_pair else 0.0)
            or extract_url_expire(direct_url or manifest_url_raw)
        )
        if secondary_url and not is_live:
            dl_mode = DownloadMode.YTDLP

        result = PluginResult(
            url=direct_url or manifest_url_raw,
            filename=filename,
            download_mode=dl_mode,
            size=size,
            headers=http_headers,
            referrer=webpage_url,
            stream_manifest_url=manifest_url_raw
            or (direct_url if dl_mode != DownloadMode.DIRECT else ""),
            stream_type=resolved_stream_type,
            stream_duration_sec=float(info.get("duration") or 0),
            is_live=is_live,
            title=raw_title,
            description=(info.get("description") or "")[:1000],
            thumbnail_url=thumbnail_url,
            duration_sec=float(info.get("duration") or 0),
            uploader=(info.get("uploader") or info.get("channel") or info.get("creator") or ""),
            upload_date=info.get("upload_date") or "",
            view_count=int(info.get("view_count") or 0),
            like_count=int(info.get("like_count") or 0),
            chosen_format=chosen,
            all_formats=all_formats,
            subtitles=subtitles,
            secondary_url=secondary_url,
            secondary_headers=secondary_headers,
            stream_expires_at=stream_expires_at,
            source_user_agent=getattr(ctx, "source_user_agent", "") or "",
            source_url=webpage_url or original_url or "",
        )

        result.__dict__["chapters"] = chapters
        result.__dict__["is_live"] = is_live
        result.__dict__["extractor"] = info.get("extractor_key") or info.get("ie_key") or ""
        result.__dict__["age_limit"] = int(info.get("age_limit") or 0)
        result.__dict__["tags"] = list(info.get("tags") or [])
        if split_pair:
            result.__dict__["split_pair"] = split_pair

        return result

    async def _build_playlist_result(self, info: dict, ctx: PluginContext) -> PluginResult:
        """
        Build a PluginResult for a playlist.

        Two modes:
          flat=True  → entries contain only URL + title (fast, no per-item probe)
          flat=False → each entry is a full info dict (slower but complete)
        """
        entries = list(info.get("entries") or [])
        playlist_title = (
            info.get("title") or info.get("playlist_title") or info.get("playlist") or "playlist"
        ).strip()

        max_items = int(ctx.extra.get("playlist_max_items", 0))
        if max_items > 0:
            entries = entries[:max_items]

        start = int(ctx.extra.get("playlist_start", 1)) - 1
        end = int(ctx.extra.get("playlist_end", 0))
        if end > 0:
            entries = entries[start:end]
        elif start > 0:
            entries = entries[start:]

        items: list[PluginResult] = []
        errors = 0

        for i, entry in enumerate(entries, 1):
            if entry is None:
                continue
            try:
                entry_url = (
                    entry.get("url") or entry.get("webpage_url") or entry.get("original_url")
                )
                if not entry_url:
                    log.warning("[yt-dlp] Playlist item %d has no URL — skipping", i)
                    continue

                if entry.get("formats") or entry.get("ext"):
                    item = self._build_single_result(entry, ctx, original_url=entry_url)
                else:
                    title = (entry.get("title") or entry.get("id") or f"item_{i}").strip()
                    ext = ctx.preferred_ext or "mp4"
                    filename = sanitize_filename(f"{title}.{ext}")
                    item = PluginResult(
                        url=entry_url,
                        filename=filename,
                        title=title,
                        duration_sec=float(entry.get("duration") or 0),
                        thumbnail_url=entry.get("thumbnail") or "",
                        uploader=entry.get("uploader") or "",
                    )

                item.plugin_name = self.name
                items.append(item)

            except Exception as exc:
                errors += 1
                log.warning("[yt-dlp] Playlist item %d failed: %s (skipping)", i, exc)

        if errors:
            log.warning(
                "[yt-dlp] Playlist '%s': %d/%d items failed",
                playlist_title,
                errors,
                len(entries),
            )

        log.info(
            "[yt-dlp] Playlist '%s': %d item(s) resolved",
            playlist_title,
            len(items),
        )

        root_url = (
            info.get("webpage_url")
            or info.get("original_url")
            or info.get("url")
            or (items[0].url if items else "")
        )
        root_filename = sanitize_filename(f"{playlist_title}.m3u")

        result = PluginResult(
            url=root_url,
            filename=root_filename,
            title=playlist_title,
            is_playlist=True,
            playlist_title=playlist_title,
            playlist_items=items,
            uploader=info.get("uploader") or info.get("channel") or "",
        )
        result.__dict__["playlist_count"] = len(items)
        result.__dict__["playlist_errors"] = errors
        return result

    def on_start(self, url: str, ctx: PluginContext) -> None:
        log.info("[yt-dlp v%s] Processing: %s", self.version, url)

    def on_success(self, url: str, result: PluginResult) -> None:
        if result.is_playlist:
            log.info(
                "[yt-dlp] Playlist '%s': %d item(s)",
                result.playlist_title,
                len(result.playlist_items),
            )
        else:
            live_tag = " [LIVE]" if result.__dict__.get("is_live") else ""
            dl_mode = getattr(result, "download_mode", None)
            mode_str = f" mode={dl_mode.name}" if dl_mode else ""
            log.info(
                "[yt-dlp] Done%s%s: %s  size=%d  fmt=%s",
                live_tag,
                mode_str,
                result.filename,
                result.size,
                result.chosen_format.label if result.chosen_format else "auto",
            )

    def on_failure(self, url: str, error: Exception) -> None:
        log.error("[yt-dlp] Failed for %s: %s", url, error)

    @classmethod
    def clear_cache(cls) -> None:
        """Flush the per-session metadata cache."""
        cls._cache.clear()
        log.debug("[yt-dlp] Cache cleared.")

    @classmethod
    def shutdown(cls) -> None:
        """Shut down the thread-pool executor gracefully."""
        if cls._executor is not None:
            cls._executor.shutdown(wait=True)
            cls._executor = None
        log.debug("[yt-dlp] Executor shut down.")

    def __repr__(self) -> str:
        return (
            f"<YtDlpPlugin v{self.version} "
            f"priority={self.priority} "
            f"cached={len(self._cache)}>"
        )
