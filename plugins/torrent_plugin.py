"""
Spider Manager — BitTorrent Plugin
BitTorrent protocol support plugin using libtorrent
"""

from __future__ import annotations

import asyncio
import base64
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlparse, parse_qs, unquote, unquote_plus

from core.protocol_handler import (
    _clean_raw_source,
    _extract_bare_magnet_uri,
    is_torrent_or_magnet_url,
)
from plugins.plugin_base import (
    SpiderPlugin,
    PluginCapability,
    PluginResult,
    PluginContext,
    PluginError,
    PluginDependencyMissing,
    DownloadMode,
)
from utils.logger import get_logger
from utils.url_parser import extract_filename

log = get_logger(__name__)

DEFAULT_DHT_ROUTERS = (
    ("router.bittorrent.com", 6881),
    ("dht.transmissionbt.com", 6881),
    ("router.utorrent.com", 6881),
    ("dht.aelitis.com", 6881),
)

_DEFAULT_LT_STATE_LABELS = {
    0: "Queued for checking",
    1: "Checking files",
    2: "Downloading metadata",
    3: "Downloading",
    4: "Finished",
    5: "Seeding",
    6: "Allocating",
    7: "Checking resume data",
}


def _lt_state_info(lt) -> tuple[dict[int, str], set[int]]:
    """Return (state_code->label, finished_state_codes) using libtorrent's runtime enum."""
    states = getattr(getattr(lt, "torrent_status", None), "states", None)
    if states is None:
        return dict(_DEFAULT_LT_STATE_LABELS), {4, 5}

    labels: dict[int, str] = {}
    finished_codes: set[int] = set()
    state_map = (
        ("queued_for_checking", "Queued for checking"),
        ("checking_files", "Checking files"),
        ("downloading_metadata", "Downloading metadata"),
        ("downloading", "Downloading"),
        ("finished", "Finished"),
        ("seeding", "Seeding"),
        ("allocating", "Allocating"),
        ("checking_resume_data", "Checking resume data"),
    )
    for attr, text in state_map:
        enum_val = getattr(states, attr, None)
        if enum_val is not None:
            try:
                code = int(enum_val)
                labels[code] = text
                if attr in ("finished", "seeding"):
                    finished_codes.add(code)
            except Exception:
                pass

    return (labels or dict(_DEFAULT_LT_STATE_LABELS)), (finished_codes or {4, 5})


def parse_magnet_uri_basic(magnet_url: str) -> dict:
    """Parse a magnet: URI offline into name, info_hash, trackers, and web seeds."""
    cleaned = _clean_raw_source(magnet_url or "")
    from_hash = _extract_bare_magnet_uri(cleaned)
    if from_hash is not None:
        cleaned = from_hash
    parsed = urlparse(cleaned)
    params = parse_qs(parsed.query)
    xt = params.get("xt", [""])[0]
    info_hash = ""
    if "btih:" in xt.lower():
        raw_hash = xt.split("btih:", 1)[1].strip()
        if len(raw_hash) == 32:
            try:
                info_hash = base64.b32decode(raw_hash.upper()).hex()
            except Exception:
                info_hash = raw_hash.lower()
        else:
            info_hash = raw_hash.lower()
    elif "btmh:" in xt.lower():
        info_hash = xt.split("btmh:", 1)[1].strip().lower()

    dn = unquote_plus(params.get("dn", [""])[0]).strip()
    trackers = [unquote_plus(t) for t in params.get("tr", []) if t]
    web_seeds = [unquote_plus(w) for w in params.get("ws", []) if w]
    return {
        "xt": xt,
        "info_hash": info_hash,
        "dn": dn,
        "tr": trackers,
        "ws": web_seeds,
        "xs": params.get("xs", []),
    }


def _torrent_info_from_bytes(lt, torrent_data: bytes):
    """Construct a libtorrent.torrent_info from raw .torrent bytes without external bencode deps."""
    try:
        return lt.torrent_info(torrent_data)
    except Exception:
        decoded = lt.bdecode(torrent_data)
        return lt.torrent_info(decoded)


def _extract_torrent_info_dict(torrent_info, trackers: list | None = None) -> dict:
    """Convert a libtorrent.torrent_info object to a normalized metadata dictionary."""
    files_storage = torrent_info.files()
    file_list = []
    pad_flag = getattr(files_storage, "flag_pad_file", None)
    for i in range(files_storage.num_files()):
        fpath = files_storage.file_path(i)
        norm_path = fpath.replace("\\", "/")
        is_pad = False
        if pad_flag is not None and hasattr(files_storage, "file_flags"):
            try:
                is_pad = bool(files_storage.file_flags(i) & pad_flag)
            except Exception:
                is_pad = False
        if not is_pad and ("/.pad/" in norm_path or norm_path.startswith(".pad/")):
            is_pad = True
        if is_pad:
            continue
        file_list.append(
            {
                "index": i,
                "path": fpath,
                "size": int(files_storage.file_size(i)),
                "downloaded": 0,
                "priority": 4,
            }
        )

    info_hash = ""
    try:
        info_hashes = torrent_info.info_hashes()
        info_hash = str(info_hashes.get_best())
    except Exception:
        try:
            info_hash = str(torrent_info.info_hash())
        except Exception:
            info_hash = ""

    tracker_urls: list[str] = []
    if trackers:
        for tr in trackers:
            if isinstance(tr, dict) and tr.get("url"):
                tracker_urls.append(str(tr["url"]))
            elif hasattr(tr, "url"):
                tracker_urls.append(str(tr.url))
            elif isinstance(tr, str):
                tracker_urls.append(tr)
    else:
        try:
            for tr in torrent_info.trackers():
                url = tr.get("url") if isinstance(tr, dict) else getattr(tr, "url", str(tr))
                if url:
                    tracker_urls.append(str(url))
        except Exception:
            pass

    payload_size = (
        sum(f["size"] for f in file_list) if file_list else int(torrent_info.total_size())
    )
    return {
        "name": torrent_info.name(),
        "size": payload_size,
        "files": file_list,
        "info_hash": info_hash,
        "trackers": list(dict.fromkeys(tracker_urls)),
        "piece_length": int(getattr(torrent_info, "piece_length", lambda: 0)()),
        "num_pieces": int(getattr(torrent_info, "num_pieces", lambda: 0)()),
    }


@dataclass
class TorrentOptions:
    """BitTorrent-specific download options"""

    max_connections: int = 50
    max_upload_slots: int = 8
    download_rate_limit: int = 0  # KB/s, 0 = unlimited
    upload_rate_limit: int = 0  # KB/s, 0 = unlimited
    seed_ratio: float = 0.0  # 0 = don't seed after completion
    seed_time_limit: int = 0  # seconds, 0 = unlimited / don't seed if seed_ratio == 0
    sequential_download: bool = False
    prioritize_first_last: bool = True


class TorrentPlugin(SpiderPlugin):
    """BitTorrent protocol support plugin"""

    CAPABILITIES = PluginCapability.DIRECT_DOWNLOAD | PluginCapability.RESUMABLE

    _shared_session = None
    _session_lock = threading.Lock()

    def __init__(self):
        super().__init__()
        self._session = None

    @property
    def name(self) -> str:
        return "torrent"

    @property
    def description(self) -> str:
        return "BitTorrent protocol downloader with magnet link and peer management support"

    @property
    def version(self) -> str:
        return "1.0.0"

    @property
    def author(self) -> str:
        return "Spider Manager Team"

    @property
    def capabilities(self) -> PluginCapability:
        return self.CAPABILITIES

    @property
    def priority(self) -> int:
        return 55  # Higher than FTP, lower than yt-dlp

    def can_handle(self, url: str) -> bool:
        """Check if URL or local path is a torrent, magnet link, or bare info-hash."""
        if not url or not isinstance(url, str):
            return False
        try:
            return is_torrent_or_magnet_url(url)
        except Exception:
            return False

    @staticmethod
    def _normalize_source(url: str) -> str:
        u = _clean_raw_source(url)
        from_hash = _extract_bare_magnet_uri(u)
        if from_hash is not None:
            return from_hash
        if u.lower().startswith("magnet://?"):
            return "magnet:?" + u[len("magnet://?") :]
        return u

    async def process(self, url: str, ctx: PluginContext) -> PluginResult:
        """Process torrent/magnet URL and return download descriptor."""
        try:
            self._check_libtorrent()
            norm = self._normalize_source(url)
            log.debug("[Torrent] process() url=%r normalized=%r", url, norm)
            if norm.lower().startswith("magnet:"):
                return await self._process_magnet(norm, ctx)
            return await self._process_torrent_file(norm, ctx)
        except PluginError:
            raise
        except Exception as exc:
            log.error("[Torrent] Failed to process URL %s: %s", url, exc)
            raise PluginError(f"Torrent processing failed: {exc}") from exc

    def preload(self) -> None:
        """Import libtorrent eagerly at startup.

        Warming the import during plugin registration keeps the first
        native import off the download path.
        """
        self._import_libtorrent()

    @classmethod
    def prewarm_session(cls) -> None:
        """Create the shared libtorrent session before Qt initializes.

        lt.session() crashes with an access violation when first
        constructed after PyQt6/Qt6 libraries are loaded into the process.
        main() calls this before importing PyQt6 so the session already
        exists by the time any torrent download runs. Safe to call
        multiple times; all failures are ignored.
        """
        try:
            plugin = cls()
            lt = plugin._import_libtorrent()
            if lt is not None:
                plugin._get_or_create_session(lt)
        except Exception as exc:
            log.debug("[Torrent] Session prewarm failed: %s", exc)

    def _import_libtorrent(self):
        """Import libtorrent trying different possible package names."""
        try:
            import libtorrent as lt

            return lt
        except ImportError:
            pass
        try:
            import libtorrent_rasterbar as lt

            return lt
        except ImportError:
            return None

    def _check_libtorrent(self):
        """Check if libtorrent is available."""
        lt = self._import_libtorrent()
        if lt is None:
            raise PluginDependencyMissing(
                "libtorrent",
                install_hint="pip install python-libtorrent or pip install libtorrent",
            )

    def _get_or_create_session(self, lt, options: TorrentOptions | None = None):
        """Return a shared, DHT-bootstrapped libtorrent session."""
        with self._session_lock:
            if TorrentPlugin._shared_session is None:
                bootstrap_nodes = ",".join(f"{host}:{port}" for host, port in DEFAULT_DHT_ROUTERS)
                settings = {
                    "listen_interfaces": "0.0.0.0:6881,0.0.0.0:0",
                    "enable_dht": True,
                    "enable_lsd": True,
                    "enable_upnp": True,
                    "enable_natpmp": True,
                    "enable_ip_notifier": False,
                    "dht_bootstrap_nodes": bootstrap_nodes,
                }
                if options:
                    settings["connections_limit"] = max(1, int(options.max_connections))
                    settings["unchoke_slots_limit"] = max(1, int(options.max_upload_slots))

                settings_applied = False
                try:
                    session = lt.session(settings)
                    settings_applied = True
                except Exception:
                    session = lt.session()
                    try:
                        session.apply_settings(settings)
                        settings_applied = True
                    except Exception as exc:
                        log.debug("[Torrent] Failed applying some session settings: %s", exc)
                        # Retry without optional keys that older libtorrent builds may reject
                        minimal = {
                            k: v
                            for k, v in settings.items()
                            if k in ("listen_interfaces", "enable_dht", "dht_bootstrap_nodes")
                        }
                        try:
                            session.apply_settings(minimal)
                            settings_applied = True
                        except Exception:
                            pass

                if not settings_applied:
                    for host, port in DEFAULT_DHT_ROUTERS:
                        try:
                            session.add_dht_router(host, port)
                        except Exception:
                            pass
                    if hasattr(session, "start_dht"):
                        try:
                            session.start_dht()
                        except Exception:
                            pass

                if hasattr(session, "is_paused") and session.is_paused():
                    try:
                        session.resume()
                    except Exception:
                        pass
                TorrentPlugin._shared_session = session
            else:
                session = TorrentPlugin._shared_session
                if options:
                    try:
                        session.apply_settings(
                            {
                                "connections_limit": max(1, int(options.max_connections)),
                                "unchoke_slots_limit": max(1, int(options.max_upload_slots)),
                            }
                        )
                    except Exception:
                        pass
            self._session = session
            self._ensure_storage_alerts(lt, session)
            return session

    @staticmethod
    def _ensure_storage_alerts(lt, session) -> None:
        """Enable storage-category alerts (e.g. cache_flushed_alert) on the session.

        The default alert mask only delivers error notifications, which would
        prevent download_torrent() from observing disk-cache flush completion.
        """
        try:
            alert_category = getattr(lt, "alert_category", None)
            if alert_category is None or not hasattr(session, "apply_settings"):
                return
            storage_cat = int(getattr(alert_category, "storage", 8))
            error_cat = int(getattr(alert_category, "error", 1))
            try:
                current_mask = int(session.get_settings().get("alert_mask", 0) or 0)
            except Exception:
                current_mask = 0
            wanted = current_mask | storage_cat | error_cat
            if wanted != current_mask:
                session.apply_settings({"alert_mask": wanted})
        except Exception as exc:
            log.debug("[Torrent] Failed to enable storage alerts: %s", exc)

    async def _fetch_torrent_bytes(self, url: str, ctx: PluginContext) -> bytes:
        """Read .torrent bytes from local disk or HTTP(S)/torrent:// URL."""
        u = _clean_raw_source(url)
        if u.lower().startswith("file://"):
            parsed_file = urlparse(u)
            local_p = unquote(parsed_file.path or "")
            if (
                len(local_p) >= 3
                and local_p[0] == "/"
                and local_p[2] == ":"
                and local_p[1].isalpha()
            ):
                local_p = local_p[1:]
            u = local_p

        expanded = os.path.expanduser(u)
        if os.path.isfile(expanded):
            data = await asyncio.to_thread(Path(expanded).read_bytes)
            log.debug("[Torrent] Read .torrent from local file %s (%d bytes)", expanded, len(data))
            return data

        fetch_url = u
        was_torrent_scheme = False
        if fetch_url.lower().startswith(("torrent:http://", "torrent:https://")):
            fetch_url = fetch_url[len("torrent:") :]
        elif fetch_url.lower().startswith("torrent://"):
            fetch_url = "https://" + fetch_url[len("torrent://") :]
            was_torrent_scheme = True

        parsed = urlparse(fetch_url)
        if parsed.scheme.lower() not in ("http", "https"):
            raise PluginError(f"Unsupported torrent source: {url}")

        import aiohttp

        headers = dict(ctx.extra.get("headers") or {})
        proxy = getattr(ctx, "proxy", None) or None
        timeout = aiohttp.ClientTimeout(total=30)

        candidates = [fetch_url]
        if was_torrent_scheme:
            candidates.append("http://" + fetch_url[len("https://") :])

        log.debug(
            "[Torrent] Fetching .torrent over HTTP: %s (candidates=%s)", fetch_url, candidates
        )

        last_exc: Optional[Exception] = None
        for candidate in candidates:
            try:
                async with aiohttp.ClientSession(timeout=timeout) as http_session:
                    async with http_session.get(
                        candidate, headers=headers, proxy=proxy, allow_redirects=True
                    ) as resp:
                        log.debug("[Torrent] .torrent fetch %s -> HTTP %s", candidate, resp.status)
                        if resp.status < 400:
                            data = await resp.read()
                            log.debug("[Torrent] .torrent fetch OK: %d bytes", len(data))
                            return data
                        if resp.status in (403, 429):
                            try:
                                from plugins.wreq_client import WREQ_AVAILABLE, wreq_fetch_bytes

                                if WREQ_AVAILABLE:
                                    log.debug(
                                        "[Torrent] Retrying .torrent fetch via wreq: %s", candidate
                                    )
                                    return await wreq_fetch_bytes(
                                        candidate, headers=headers, proxy=proxy
                                    )
                            except Exception as wexc:
                                log.debug(
                                    "[Torrent] wreq fallback failed for %s: %s", candidate, wexc
                                )
                        last_exc = PluginError(f"Failed to fetch .torrent file: HTTP {resp.status}")
            except Exception as exc:
                last_exc = exc
                log.debug("[Torrent] .torrent fetch error for %s: %s", candidate, exc)
                try:
                    from plugins.wreq_client import WREQ_AVAILABLE, wreq_fetch_bytes

                    if WREQ_AVAILABLE:
                        log.debug("[Torrent] Retrying .torrent fetch via wreq: %s", candidate)
                        return await wreq_fetch_bytes(candidate, headers=headers, proxy=proxy)
                except Exception as wexc:
                    log.debug("[Torrent] wreq fallback failed for %s: %s", candidate, wexc)

        if isinstance(last_exc, PluginError):
            raise last_exc
        raise PluginError(f"Failed to fetch .torrent file: {last_exc}")

    @staticmethod
    def _ensure_handle_active(lt, handle):
        """Ensure handle is unpaused (libtorrent 2.x parse_magnet_uri sets paused=True by default) and announces to DHT/trackers."""
        if handle is None:
            return
        paused_flag = getattr(getattr(lt, "torrent_flags", None), "paused", None)
        auto_flag = getattr(getattr(lt, "torrent_flags", None), "auto_managed", None)
        if paused_flag is not None and hasattr(handle, "unset_flags"):
            try:
                handle.unset_flags(paused_flag)
            except Exception:
                pass
        if auto_flag is not None and hasattr(handle, "set_flags"):
            try:
                handle.set_flags(auto_flag)
            except Exception:
                pass
        for method_name in ("resume", "force_dht_announce", "force_reannounce"):
            fn = getattr(handle, method_name, None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass

    @staticmethod
    def _find_existing_handle(session, info_hashes=None):
        """Return an already-loaded valid handle matching info_hashes, if any."""
        if info_hashes is None or not hasattr(session, "find_torrent"):
            return None
        try:
            best = info_hashes.get_best() if hasattr(info_hashes, "get_best") else info_hashes
            if best:
                h = session.find_torrent(best)
                if h is not None and h.is_valid():
                    return h
        except Exception:
            pass
        return None

    async def _add_torrent_source(
        self,
        lt,
        session,
        url: str,
        save_path: str,
        ctx: PluginContext,
    ):
        """Add magnet URI, HTTP(S) .torrent, or local .torrent file to a libtorrent session."""
        norm = self._normalize_source(url)
        paused_flag = getattr(getattr(lt, "torrent_flags", None), "paused", None)
        auto_flag = getattr(getattr(lt, "torrent_flags", None), "auto_managed", None)
        selected_files = ctx.extra.get("selected_files") if ctx and ctx.extra else None

        if norm.lower().startswith("magnet:"):
            log.debug("[Torrent] Adding magnet to session: %s", norm[:120])
            try:
                params = lt.parse_magnet_uri(norm)
                existing = self._find_existing_handle(session, getattr(params, "info_hashes", None))
                if existing is not None:
                    log.debug("[Torrent] Magnet already in session, reusing handle")
                    self._ensure_handle_active(lt, existing)
                    return existing
                params.save_path = save_path
                if paused_flag is not None and hasattr(params, "flags"):
                    params.flags &= ~paused_flag
                if auto_flag is not None and hasattr(params, "flags"):
                    params.flags |= auto_flag
                handle = session.add_torrent(params)
            except Exception as exc:
                log.debug("[Torrent] parse_magnet_uri path failed (%s); using add_magnet_uri", exc)
                handle = lt.add_magnet_uri(session, norm, {"save_path": save_path})
            self._ensure_handle_active(lt, handle)
            return handle

        torrent_data = await self._fetch_torrent_bytes(norm, ctx)
        torrent_info = _torrent_info_from_bytes(lt, torrent_data)
        info_hashes = (
            torrent_info.info_hashes()
            if hasattr(torrent_info, "info_hashes")
            else torrent_info.info_hash()
        )
        log.debug(
            "[Torrent] Parsed .torrent: name=%r size=%s info_hash=%s",
            torrent_info.name(),
            torrent_info.total_size(),
            info_hashes,
        )
        existing = self._find_existing_handle(session, info_hashes)
        if existing is not None:
            log.debug("[Torrent] .torrent already in session, reusing handle")
            if selected_files is not None and hasattr(existing, "prioritize_files"):
                num_files = torrent_info.files().num_files()
                selected_set = {int(idx) for idx in selected_files}
                existing.prioritize_files([4 if i in selected_set else 0 for i in range(num_files)])
            self._ensure_handle_active(lt, existing)
            return existing

        try:
            atp = lt.add_torrent_params()
            atp.ti = torrent_info
            atp.save_path = save_path
            if selected_files is not None and hasattr(atp, "file_priorities"):
                num_files = torrent_info.files().num_files()
                selected_set = {int(idx) for idx in selected_files}
                atp.file_priorities = [4 if i in selected_set else 0 for i in range(num_files)]
            if paused_flag is not None and hasattr(atp, "flags"):
                atp.flags &= ~paused_flag
            if auto_flag is not None and hasattr(atp, "flags"):
                atp.flags |= auto_flag
            handle = session.add_torrent(atp)
        except Exception:
            handle = session.add_torrent({"save_path": save_path, "ti": torrent_info})
        self._ensure_handle_active(lt, handle)
        return handle

    async def _process_magnet(self, url: str, ctx: PluginContext) -> PluginResult:
        """Process magnet link (resolves metadata if peers respond quickly, falls back cleanly)."""
        try:
            lt = self._import_libtorrent()
            if lt is None:
                raise PluginDependencyMissing(
                    "libtorrent",
                    install_hint="pip install python-libtorrent or pip install libtorrent",
                )

            magnet_info = self._parse_magnet_link(url)
            log.debug(
                "[Torrent] Magnet parsed: dn=%r info_hash=%r trackers=%d web_seeds=%d",
                magnet_info.get("dn"),
                magnet_info.get("xt", "")[:40],
                len(magnet_info.get("tr") or []),
                len(magnet_info.get("ws") or []),
            )
            torrent_options = self._extract_torrent_options(ctx)
            ctx.extra["torrent_options"] = torrent_options

            quick_name = magnet_info.get("dn") or (
                f"magnet_{magnet_info['info_hash'][:12]}"
                if magnet_info.get("info_hash")
                else "torrent_download"
            )
            metadata = None
            timeout = float(ctx.extra.get("metadata_timeout", 20.0))
            if timeout > 0:
                try:
                    metadata = await self._get_magnet_metadata(url, ctx, timeout=timeout)
                except Exception as exc:
                    log.debug("[Torrent] Metadata probe timed out/deferred for %s: %s", url, exc)

            if metadata and metadata.get("name"):
                log.debug(
                    "[Torrent] Magnet metadata resolved: %r (%d files)",
                    metadata.get("name"),
                    len(metadata.get("files") or []),
                )
                result = PluginResult(
                    url=url,
                    filename=metadata["name"],
                    download_mode=DownloadMode.TORRENT,
                    size=int(metadata.get("size", 0)),
                    plugin_name=self.name,
                    title=metadata["name"],
                )
                files = metadata.get("files") or []
                if len(files) > 1:
                    result.is_playlist = True
                    result.playlist_title = metadata["name"]
                    for f in files:
                        result.playlist_items.append(
                            PluginResult(
                                url=url,
                                filename=Path(f["path"]).name,
                                download_mode=DownloadMode.TORRENT,
                                size=int(f.get("size", 0)),
                                plugin_name=self.name,
                            )
                        )
                return result

            log.debug("[Torrent] Magnet metadata unresolved; using quick name %r", quick_name)
            return PluginResult(
                url=url,
                filename=quick_name,
                download_mode=DownloadMode.TORRENT,
                size=0,
                plugin_name=self.name,
                title=quick_name,
            )
        except PluginError:
            raise
        except Exception as exc:
            log.error("[Torrent] Failed to process magnet link %s: %s", url, exc)
            raise PluginError(f"Magnet link processing failed: {exc}") from exc

    async def _process_torrent_file(self, url: str, ctx: PluginContext) -> PluginResult:
        """Process .torrent file URL or local file path."""
        try:
            lt = self._import_libtorrent()
            if lt is None:
                raise PluginDependencyMissing(
                    "libtorrent",
                    install_hint="pip install python-libtorrent or pip install libtorrent",
                )

            torrent_options = self._extract_torrent_options(ctx)
            ctx.extra["torrent_options"] = torrent_options

            metadata = {}
            try:
                metadata = await self._get_torrent_file_metadata(url, ctx)
            except Exception as exc:
                log.debug("[Torrent] Metadata fetch failed for %s: %s", url, exc)

            if metadata and metadata.get("name"):
                log.debug(
                    "[Torrent] .torrent metadata resolved: %r (%d files)",
                    metadata.get("name"),
                    len(metadata.get("files") or []),
                )
                result = PluginResult(
                    url=url,
                    filename=metadata["name"],
                    download_mode=DownloadMode.TORRENT,
                    size=int(metadata.get("size", 0)),
                    plugin_name=self.name,
                    title=metadata["name"],
                )
                files = metadata.get("files") or []
                if len(files) > 1:
                    result.is_playlist = True
                    result.playlist_title = metadata["name"]
                    for f in files:
                        result.playlist_items.append(
                            PluginResult(
                                url=url,
                                filename=Path(f["path"]).name,
                                download_mode=DownloadMode.TORRENT,
                                size=int(f.get("size", 0)),
                                plugin_name=self.name,
                            )
                        )
                return result

            filename = extract_filename(url)
            if not filename or filename == "download":
                filename = "torrent_download"
            if filename.lower().endswith(".torrent") and len(filename) > 8:
                filename = filename[:-8]

            return PluginResult(
                url=url,
                filename=filename,
                download_mode=DownloadMode.TORRENT,
                size=0,
                plugin_name=self.name,
                title=filename,
            )
        except PluginError:
            raise
        except Exception as exc:
            log.error("[Torrent] Failed to process torrent file %s: %s", url, exc)
            raise PluginError(f"Torrent file processing failed: {exc}") from exc

    def _parse_magnet_link(self, magnet_url: str) -> dict:
        """Parse magnet link components."""
        parsed = urlparse(magnet_url)
        params = parse_qs(parsed.query)
        return {
            "xt": params.get("xt", [""])[0],
            "dn": params.get("dn", [""])[0],
            "tr": params.get("tr", []),
            "ws": params.get("ws", []),
            "xs": params.get("xs", []),
        }

    def _extract_torrent_options(self, ctx: PluginContext) -> TorrentOptions:
        """Extract torrent options from context."""
        extra = ctx.extra or {}
        if isinstance(extra.get("torrent"), dict):
            nested = extra["torrent"]
        else:
            nested = {}

        def _get(k1: str, k2: str, default):
            if k1 in extra:
                return extra[k1]
            if k2 in extra:
                return extra[k2]
            if k2 in nested:
                return nested[k2]
            return default

        return TorrentOptions(
            max_connections=int(_get("torrent_max_connections", "max_connections", 50)),
            max_upload_slots=int(_get("torrent_max_upload_slots", "max_upload_slots", 8)),
            download_rate_limit=int(_get("torrent_download_limit", "download_limit", 0)),
            upload_rate_limit=int(_get("torrent_upload_limit", "upload_limit", 0)),
            seed_ratio=float(_get("torrent_seed_ratio", "seed_ratio", 0.0)),
            seed_time_limit=int(_get("torrent_seed_time", "seed_time", 0)),
            sequential_download=bool(_get("torrent_sequential", "sequential", False)),
            prioritize_first_last=bool(
                _get("torrent_prioritize_first_last", "prioritize_first_last", True)
            ),
        )

    async def get_metadata(self, url: str, ctx: PluginContext) -> dict:
        """Get torrent metadata: {name, size, files, info_hash, trackers}."""
        try:
            lt = self._import_libtorrent()
            if lt is None:
                return {"name": "", "size": 0, "files": [], "info_hash": "", "trackers": []}

            norm = self._normalize_source(url)
            log.debug("[Torrent] get_metadata() url=%r normalized=%r", url, norm)
            if norm.lower().startswith("magnet:"):
                return await self._get_magnet_metadata(norm, ctx)
            return await self._get_torrent_file_metadata(norm, ctx)
        except Exception as exc:
            log.error("[Torrent] Failed to get metadata for %s: %s", url, exc)
            return {"name": "", "size": 0, "files": [], "info_hash": "", "trackers": []}

    async def _get_magnet_metadata(
        self,
        url: str,
        ctx: PluginContext,
        timeout: float = 25.0,
    ) -> dict:
        """Fetch metadata from magnet link peers/DHT."""
        lt = self._import_libtorrent()
        if lt is None:
            return {"name": "", "size": 0, "files": [], "info_hash": "", "trackers": []}

        import tempfile

        session = self._get_or_create_session(lt)
        temp_dir = ctx.output_dir or tempfile.gettempdir()
        log.debug(
            "[Torrent] Resolving magnet metadata (timeout=%.1fs, save_path=%s)", timeout, temp_dir
        )
        handle = await self._add_torrent_source(lt, session, url, temp_dir, ctx)

        try:
            start_time = time.monotonic()
            last_log = start_time
            while not handle.has_metadata():
                await asyncio.sleep(0.5)
                now = time.monotonic()
                if now - start_time > timeout:
                    raise PluginError("Timeout waiting for torrent metadata")
                if now - last_log >= 5.0:
                    last_log = now
                    try:
                        st = handle.status()
                        log.debug(
                            "[Torrent] Still waiting for metadata: peers=%d seeds=%d state=%s",
                            int(getattr(st, "num_peers", 0)),
                            int(getattr(st, "num_seeds", 0)),
                            getattr(st, "state", "?"),
                        )
                    except Exception:
                        pass

            torrent_info = (
                handle.torrent_file()
                if hasattr(handle, "torrent_file")
                else handle.get_torrent_info()
            )
            meta = _extract_torrent_info_dict(torrent_info, trackers=list(handle.trackers()))
            log.debug(
                "[Torrent] Magnet metadata resolved in %.1fs: name=%r files=%d",
                time.monotonic() - start_time,
                meta.get("name"),
                len(meta.get("files") or []),
            )
            return meta
        finally:
            try:
                session.remove_torrent(handle)
            except Exception:
                pass

    async def _get_torrent_file_metadata(self, url: str, ctx: PluginContext) -> dict:
        """Fetch and parse .torrent file metadata."""
        lt = self._import_libtorrent()
        if lt is None:
            return {"name": "", "size": 0, "files": [], "info_hash": "", "trackers": []}

        torrent_data = await self._fetch_torrent_bytes(url, ctx)
        log.debug("[Torrent] Parsing .torrent metadata (%d bytes)", len(torrent_data))
        torrent_info = _torrent_info_from_bytes(lt, torrent_data)
        meta = _extract_torrent_info_dict(torrent_info)
        log.debug(
            "[Torrent] .torrent metadata: name=%r size=%d files=%d",
            meta.get("name"),
            meta.get("size", 0),
            len(meta.get("files") or []),
        )
        return meta

    async def download_torrent(
        self,
        url: str,
        save_path: Path,
        ctx: PluginContext,
        progress_callback: Optional[Callable[[dict], None]] = None,
        handle_callback: Optional[Callable[[object], None]] = None,
    ) -> Path:
        """Download torrent or magnet link using libtorrent."""
        lt = self._import_libtorrent()
        if lt is None:
            raise PluginDependencyMissing(
                "libtorrent",
                install_hint="pip install python-libtorrent or pip install libtorrent",
            )

        options = self._extract_torrent_options(ctx)
        log.debug(
            "[Torrent] download_torrent start: url=%r save_path=%s options=%s",
            url,
            save_path,
            options,
        )
        session = self._get_or_create_session(lt, options)
        os.makedirs(save_path, exist_ok=True)

        handle = await self._add_torrent_source(lt, session, url, str(save_path), ctx)
        log.debug("[Torrent] Handle added to session for %r", url)
        if handle_callback:
            handle_callback(handle)

        if options.download_rate_limit > 0:
            handle.set_download_limit(options.download_rate_limit * 1024)
        if options.upload_rate_limit > 0:
            handle.set_upload_limit(options.upload_rate_limit * 1024)

        selected_files = ctx.extra.get("selected_files")
        if selected_files is not None:
            log.debug("[Torrent] selected_files=%s", selected_files)
        priorities_applied = False
        cancelled = False

        try:
            metadata_announced = False
            last_debug_state = None
            while True:
                status = handle.status()

                if getattr(status, "errc", None) and status.errc.value() != 0:
                    raise PluginError(status.errc.message())

                has_meta = handle.has_metadata()
                torrent_name = ""
                info_hash = ""
                trackers: list[str] = []
                files_list: list[dict] = []

                if has_meta:
                    ti = (
                        handle.torrent_file()
                        if hasattr(handle, "torrent_file")
                        else handle.get_torrent_info()
                    )
                    torrent_name = ti.name()

                    if not priorities_applied:
                        fs = ti.files()
                        num_files = fs.num_files()
                        if selected_files is not None and num_files > 0:
                            selected_set = {int(idx) for idx in selected_files}
                            file_prios = [4 if i in selected_set else 0 for i in range(num_files)]
                            handle.prioritize_files(file_prios)

                        if options.prioritize_first_last:
                            self._prioritize_first_last(handle)
                        if options.sequential_download:
                            handle.set_sequential_download(True)
                        priorities_applied = True

                    if not metadata_announced or progress_callback:
                        meta_dict = _extract_torrent_info_dict(ti, trackers=list(handle.trackers()))
                        info_hash = meta_dict["info_hash"]
                        trackers = meta_dict["trackers"]
                        try:
                            f_prog = handle.file_progress()
                        except Exception:
                            f_prog = []
                        try:
                            f_prios = handle.get_file_priorities()
                        except Exception:
                            f_prios = []
                        for f in meta_dict["files"]:
                            raw_idx = int(f["index"])
                            dl_b = int(f_prog[raw_idx]) if raw_idx < len(f_prog) else 0
                            prio = int(f_prios[raw_idx]) if raw_idx < len(f_prios) else 4
                            files_list.append(
                                {
                                    **f,
                                    "downloaded": dl_b,
                                    "priority": prio,
                                }
                            )
                        metadata_announced = True

                state_labels, finished_codes = _lt_state_info(lt)
                state_code = int(status.state)
                if getattr(status, "paused", False):
                    state_label = "Paused"
                else:
                    state_label = state_labels.get(state_code, "Downloading")
                is_finished = bool(
                    getattr(status, "is_seeding", False)
                    or getattr(status, "is_finished", False)
                    or state_code in finished_codes
                )

                dbg_key = (has_meta, state_label, is_finished)
                if dbg_key != last_debug_state:
                    last_debug_state = dbg_key
                    log.debug(
                        "[Torrent] status: meta=%s state=%r finished=%s peers=%d seeds=%d progress=%.1f%%",
                        has_meta,
                        state_label,
                        is_finished,
                        int(getattr(status, "num_peers", 0)),
                        int(getattr(status, "num_seeds", 0)),
                        float(getattr(status, "progress", 0.0)) * 100.0,
                    )

                all_dl = max(int(status.all_time_download), int(status.total_wanted_done))
                all_ul = int(status.all_time_upload)
                ratio = (all_ul / all_dl) if all_dl > 0 else 0.0

                if progress_callback:
                    progress_callback(
                        {
                            "name": torrent_name,
                            "info_hash": info_hash,
                            "trackers": trackers,
                            "files": files_list,
                            "has_metadata": has_meta,
                            "total": int(status.total_wanted),
                            "downloaded": int(status.total_wanted_done),
                            "download_rate": float(status.download_rate),
                            "upload_rate": float(status.upload_rate),
                            "all_time_upload": all_ul,
                            "ratio": ratio,
                            "progress": float(status.progress * 100.0),
                            "num_peers": int(status.num_peers),
                            "num_seeds": int(status.num_seeds),
                            "status_text": state_label,
                        }
                    )

                if is_finished and has_meta:
                    should_seed = options.seed_ratio > 0 or options.seed_time_limit > 0
                    if not should_seed:
                        break
                    if options.seed_ratio > 0 and ratio >= options.seed_ratio:
                        log.info("[Torrent] Seed ratio reached: %.2f", ratio)
                        break
                    if (
                        options.seed_time_limit > 0
                        and getattr(status, "seeding_time", status.active_time)
                        >= options.seed_time_limit
                    ):
                        log.info("[Torrent] Seed time limit reached: %d s", options.seed_time_limit)
                        break

                await asyncio.sleep(0.5)

            await self._wait_disk_flush(session, handle, lt)

            log.info("[Torrent] Download completed: %s", url)
            return save_path

        except asyncio.CancelledError:
            cancelled = True
            log.debug("[Torrent] Download cancelled: %s", url)
            try:
                handle.pause()
            except Exception:
                pass
            raise
        except PluginError:
            raise
        except Exception as exc:
            log.error("[Torrent] Failed to download %s: %s", url, exc)
            raise PluginError(f"Torrent download failed: {exc}") from exc
        finally:
            if not cancelled:
                try:
                    session.remove_torrent(handle)
                except Exception:
                    pass

    @staticmethod
    async def _wait_disk_flush(session, handle, lt, timeout: float = 30.0) -> None:
        """Wait until libtorrent's disk writer has flushed all pending piece writes.

        torrent_status can report finished/seeding while write jobs are still
        queued in the disk thread; returning (or removing the handle) at that
        point lets callers observe files with zero-filled holes.
        """
        flush_cache = getattr(handle, "flush_cache", None)
        alert_cls = getattr(lt, "cache_flushed_alert", None)
        pop_alerts = getattr(session, "pop_alerts", None)
        if not callable(flush_cache) or alert_cls is None or not callable(pop_alerts):
            return
        try:
            pop_alerts()
        except Exception:
            pass
        try:
            flush_cache()
        except Exception as exc:
            log.debug("[Torrent] flush_cache failed: %s", exc)
            return

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                alerts = pop_alerts() or []
            except Exception:
                alerts = []
            for alert in alerts:
                if not isinstance(alert, alert_cls):
                    continue
                try:
                    if alert.handle == handle:
                        return
                except Exception:
                    continue
            await asyncio.sleep(0.05)
        log.warning("[Torrent] Timed out waiting for disk cache flush")

    @staticmethod
    def remove_handle(handle, delete_files: bool = False):
        """Remove an active handle from the shared libtorrent session."""
        session = TorrentPlugin._shared_session
        if session and handle:
            try:
                if delete_files:
                    lt = TorrentPlugin()._import_libtorrent()
                    opts = getattr(lt, "options_t", None)
                    flag = getattr(opts, "delete_files", 1) if opts else 1
                    session.remove_torrent(handle, flag)
                else:
                    session.remove_torrent(handle)
            except Exception:
                pass

    @staticmethod
    def shutdown_session():
        """Cleanly pause/clear and release the shared libtorrent session."""
        with TorrentPlugin._session_lock:
            session = TorrentPlugin._shared_session
            TorrentPlugin._shared_session = None
        if session is not None:
            try:
                session.pause()
            except Exception:
                pass
            try:
                for h in list(session.get_torrents()):
                    try:
                        session.remove_torrent(h)
                    except Exception:
                        pass
            except Exception:
                pass

    def _prioritize_first_last(self, handle):
        """Prioritize first and last pieces of each active file for fast media preview."""
        try:
            ti = (
                handle.torrent_file()
                if hasattr(handle, "torrent_file")
                else handle.get_torrent_info()
            )
            file_storage = ti.files()
            piece_len = ti.piece_length()
            num_pieces = ti.num_pieces()
            if piece_len <= 0 or num_pieces <= 0:
                return

            try:
                file_prios = list(handle.get_file_priorities())
            except Exception:
                file_prios = []

            for i in range(file_storage.num_files()):
                if i < len(file_prios) and int(file_prios[i]) == 0:
                    continue
                file_size = file_storage.file_size(i)
                offset = file_storage.file_offset(i) if hasattr(file_storage, "file_offset") else 0
                if file_size <= 0:
                    continue
                start_piece = max(0, min(num_pieces - 1, int(offset // piece_len)))
                end_piece = max(0, min(num_pieces - 1, int((offset + file_size - 1) // piece_len)))
                span = end_piece - start_piece + 1
                edge = max(1, min(10, int(span * 0.05)))
                for p in range(start_piece, min(end_piece + 1, start_piece + edge)):
                    handle.piece_priority(p, 7)
                for p in range(max(start_piece, end_piece - edge + 1), end_piece + 1):
                    handle.piece_priority(p, 7)
        except Exception as exc:
            log.warning("[Torrent] Failed to set piece priorities: %s", exc)
