"""
BrowserExtensionPlugin - Handles communication with the browser extension.
"""

import json
import struct
import sys
import asyncio
import socket
import os
import time
from typing import Optional

try:
    import win32pipe
    import win32file
    import pywintypes
except ImportError:
    win32pipe = None
    win32file = None
    pywintypes = None

from plugins.plugin_base import (
    SpiderPlugin,
    PluginResult,
    PluginContext,
    PluginCapability,
    PluginError,
)
from utils.logger import get_logger

log = get_logger(__name__)


class BrowserExtensionPlugin(SpiderPlugin):
    HOST_NAME = "com.spidermanager.bridge"
    IPC_PORT = 19999
    PIPE_NAME = r"\\.\pipe\spider_manager_ipc"

    @property
    def name(self) -> str:
        return "browser-extension"

    @property
    def description(self) -> str:
        return "Handles automatic browser capture via Chrome/Firefox extension."

    @property
    def priority(self) -> int:
        return 10

    @property
    def capabilities(self) -> PluginCapability:
        return PluginCapability.NONE

    def can_handle(self, url: str) -> bool:
        """
        Browser extension plugin handles all URL types for interception.
        The actual processing is delegated to the appropriate plugin via the registry.
        """
        if not url:
            return False
        from core.protocol_handler import is_torrent_or_magnet_url

        if is_torrent_or_magnet_url(url):
            return True
        url_lower = url.strip().lower()
        return url_lower.startswith(("http://", "https://", "ftp://", "ftps://", "ed2k://"))

    async def process(self, url: str, ctx: PluginContext) -> PluginResult:
        raise PluginError("BrowserExtensionPlugin does not support direct processing.")

    @staticmethod
    def send_message(message: dict):
        encoded_message = json.dumps(message).encode("utf-8")
        sys.stdout.buffer.write(struct.pack("I", len(encoded_message)))
        sys.stdout.buffer.write(encoded_message)
        sys.stdout.buffer.flush()

    @staticmethod
    def read_message() -> Optional[dict]:
        text_length_bytes = sys.stdin.buffer.read(4)
        if not text_length_bytes:
            return None
        text_length = struct.unpack("I", text_length_bytes)[0]
        message_bytes = sys.stdin.buffer.read(text_length)
        if not message_bytes:
            return None
        return json.loads(message_bytes.decode("utf-8"))

    @classmethod
    def run_as_host(cls):
        """Entry point for the native messaging host."""
        log_dir = os.path.expanduser("~/.spider_manager")
        os.makedirs(log_dir, exist_ok=True)
        sys.stderr = open(
            os.path.join(log_dir, "host.log"), "a", encoding="utf-8", errors="replace"
        )
        sys.stderr.write(f"\n=== Native Host Started at {time.time()} ===\n")
        sys.stderr.flush()

        try:
            while True:
                message = cls.read_message()
                if message is None:
                    sys.stderr.write("No more messages, exiting\n")
                    sys.stderr.flush()
                    break

                sys.stderr.write(f"Received from browser: {message}\n")
                sys.stderr.flush()

                reply = {"status": "received", "url": message.get("url")}
                sys.stderr.write(f"Connecting to app on 127.0.0.1:{cls.IPC_PORT}\n")
                sys.stderr.flush()
                try:
                    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                        s.settimeout(10.0)
                        s.connect(("127.0.0.1", cls.IPC_PORT))
                        s.sendall(json.dumps(message).encode("utf-8"))
                        try:
                            s.shutdown(socket.SHUT_WR)
                        except OSError:
                            pass
                        chunks = []
                        while True:
                            try:
                                chunk = s.recv(4096)
                            except socket.timeout:
                                break
                            if not chunk:
                                break
                            chunks.append(chunk)
                        if chunks:
                            raw_reply = b"".join(chunks).decode("utf-8", errors="replace").strip()
                            if raw_reply:
                                sys.stderr.write(f"Reply from app: {raw_reply}\n")
                                sys.stderr.flush()
                                parsed_reply = json.loads(raw_reply)
                                if isinstance(parsed_reply, dict):
                                    reply = parsed_reply
                        sys.stderr.write(f"Successfully forwarded to app on port {cls.IPC_PORT}\n")
                except ConnectionRefusedError:
                    sys.stderr.write(
                        f"ERROR: Connection refused - Spider Manager not running on port {cls.IPC_PORT}\n"
                    )
                    sys.stderr.write(
                        "Please start Spider Manager application to enable download interception.\n"
                    )
                except socket.timeout:
                    sys.stderr.write(
                        f"ERROR: No reply from app within 10s on port {cls.IPC_PORT} "
                        "(app may be busy or the message was dropped)\n"
                    )
                except OSError as e:
                    sys.stderr.write(
                        f"ERROR: Network error connecting to port {cls.IPC_PORT}: {e}\n"
                    )
                except Exception as e:
                    sys.stderr.write(f"ERROR: Unexpected socket error: {e}\n")

                sys.stderr.flush()
                cls.send_message(reply)
        except Exception as e:
            sys.stderr.write(f"Native Messaging Host error: {e}\n")
            sys.stderr.flush()
        finally:
            sys.stderr.write("=== Native Host Stopped ===\n")
            sys.stderr.flush()


class ExtensionIPCHandler:
    """Server inside the main app to receive messages from the native host."""

    def __init__(self, queue_manager, dialog_callback=None):
        self.queue_manager = queue_manager
        self.server = None
        self.dialog_callback = dialog_callback
        self.detected_streams = {}
        self.running = False

    @staticmethod
    def is_streaming_url(url: str) -> bool:
        """Detect if URL is a streaming media URL (HLS, DASH, etc.)."""
        if not url:
            return False
        url_lower = url.lower()
        streaming_indicators = [
            ".m3u8",
            ".m3u",
            ".mpd",
            ".f4m",
            "blob:",
            "manifest",
            "master.m3u8",
            "playlist.m3u8",
            "googlevideo.com",
            "videoplayback",
        ]
        return any(indicator in url_lower for indicator in streaming_indicators)

    async def start(self):
        try:
            self.server = await asyncio.start_server(
                self.handle_client, "127.0.0.1", BrowserExtensionPlugin.IPC_PORT
            )
            self.running = True
            log.info(f"Extension IPC Server started on port {BrowserExtensionPlugin.IPC_PORT}")
        except OSError as e:
            self.running = False
            log.error(f"Failed to start IPC server on port {BrowserExtensionPlugin.IPC_PORT}: {e}")
            log.error("Browser extension download interception will not work.")
            log.error("Check if another application is using this port.")
            raise

    async def stop(self):
        self.running = False
        if self.server is not None:
            try:
                self.server.close()
                await self.server.wait_closed()
            except Exception:
                pass
            self.server = None

    async def handle_client(self, reader, writer):
        try:
            # The native host sends the full JSON then half-closes; read until EOF
            # so large messages (cookies + headers) aren't truncated at 8 KB.
            chunks = []
            total = 0
            while total < 8 * 1024 * 1024:
                chunk = await reader.read(8192)
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            data = b"".join(chunks)
            if not data:
                log.debug("No data received from extension client")
                return

            try:
                message = json.loads(data.decode("utf-8"))
                log.debug(f"Received message from extension: {message}")
            except json.JSONDecodeError as e:
                log.error(f"Invalid JSON received from extension: {e}")
                return

            msg_type = message.get("type")
            log.info(
                f"IPC message from extension: type={msg_type!r} "
                f"url={str(message.get('url'))[:160]!r} bytes={len(data)}"
            )

            if msg_type == "GET_QUALITIES":
                response = await self._handle_get_qualities(message.get("url"))
                await self._send_response(writer, response)
                return

            if msg_type == "GET_QUEUE_STATUS":
                response = self._handle_get_queue_status()
                await self._send_response(writer, response)
                return

            if msg_type == "CLEAR_HISTORY":
                response = {"ok": True}
                await self._send_response(writer, response)
                return

            if msg_type == "CANCEL_ITEM":
                response = await self._handle_cancel_item(message.get("id"))
                await self._send_response(writer, response)
                return

            if msg_type == "GET_STREAM_INFO":
                url = message.get("url")
                info = self.detected_streams.get(url)
                response = {"info": info}
                await self._send_response(writer, response)
                return

            if msg_type == "STREAM_MANIFEST_DETECTED":
                self._handle_stream_manifest_detected(message)
                await self._send_response(writer, {"ok": True})
                return

            if (
                msg_type in ("DOWNLOAD", "DOWNLOAD_HIGH")
                or message.get("action") == "download"
                or "url" in message
            ):
                url = message.get("url")

                if url and url.startswith("blob:"):
                    original_url = message.get("originalUrl") or message.get("pageTitle") or ""
                    if original_url and original_url.startswith(("http://", "https://")):
                        log.info(f"Blob URL detected, using page URL for yt-dlp: {original_url}")
                        url = original_url
                        message["fallbackYtdlp"] = True
                    else:
                        log.error(f"Blob URL without valid page URL fallback: {url}")
                        return

                if not url or not isinstance(url, str):
                    log.error(f"Invalid URL received from extension: {url}")
                    return

                # Decode HTML entities (e.g., &amp; -> &) and clean whitespace/quotes
                from core.protocol_handler import (
                    is_torrent_or_magnet_url,
                    normalize_url,
                    _clean_raw_source,
                    _extract_bare_magnet_uri,
                )
                import html

                url = _clean_raw_source(html.unescape(url))
                log.info(f"IPC download URL after clean/unescape: {url[:200]!r}")

                from_hash = _extract_bare_magnet_uri(url)
                if from_hash is not None:
                    url = from_hash

                # Accept HTTP, HTTPS, FTP, FTPS, magnet, torrent, ed2k URLs, local/file:// .torrent files, and bare info-hashes
                url_lower = url.lower()
                is_torrent_source = is_torrent_or_magnet_url(url)
                valid_schemes = (
                    "http://",
                    "https://",
                    "ftp://",
                    "ftps://",
                    "magnet:",
                    "torrent:",
                    "ed2k://",
                )
                if not (url_lower.startswith(valid_schemes) or is_torrent_source):
                    log.error(f"Invalid URL scheme received from extension: {url}")
                    return

                from utils.url_parser import safe_filename_from_url, is_valid_url
                from config.settings import get_download_directory
                from plugins.torrent_plugin import parse_magnet_uri_basic

                # Normalize HTTP/HTTPS/torrent/magnet/ed2k URLs; allow FTP/FTPS through without HTTP-only rejection
                if url_lower.startswith(("http://", "https://")):
                    if not is_valid_url(url):
                        log.error(f"URL validation failed: {url}")
                        return
                    url = normalize_url(url)
                    url_lower = url.lower()
                elif is_torrent_source or url_lower.startswith("ed2k://"):
                    try:
                        url = normalize_url(url)
                        url_lower = url.lower()
                    except Exception:
                        pass

                referrer = message.get("referrer", "")
                cookie_string = message.get("cookieString")
                stream_type = message.get("streamType", "")
                download_mode = message.get("downloadMode", "")
                blob_url = message.get("blobUrl", "")
                content_type = message.get("contentType", "")
                fallback_ytdlp = message.get("fallbackYtdlp", False)
                priority = "high" if msg_type == "DOWNLOAD_HIGH" else "normal"

                is_torrent = (
                    is_torrent_source
                    or is_torrent_or_magnet_url(url)
                    or stream_type in ("magnet", "torrent")
                    or "bittorrent" in content_type.lower()
                )
                magnet_meta = parse_magnet_uri_basic(url) if url_lower.startswith("magnet:") else {}
                ed2k_meta = {}
                if url_lower.startswith("ed2k://"):
                    try:
                        from plugins.ed2k_plugin import parse_ed2k_uri

                        ed2k_meta = parse_ed2k_uri(url)
                    except Exception:
                        ed2k_meta = {}

                filename = message.get("filename") or ""
                if (
                    not filename or filename in ("download", "torrent_download")
                ) and magnet_meta.get("dn"):
                    filename = magnet_meta["dn"]
                if (not filename or filename == "download") and ed2k_meta.get("filename"):
                    filename = ed2k_meta["filename"]
                if not filename:
                    filename = (
                        f"magnet_{magnet_meta['info_hash'][:12]}"
                        if magnet_meta.get("info_hash")
                        else safe_filename_from_url(url)
                    )
                if is_torrent and not stream_type:
                    stream_type = "magnet" if url_lower.startswith("magnet:") else "torrent"
                if is_torrent and (not download_mode or download_mode == "direct"):
                    download_mode = "torrent"
                elif url_lower.startswith("ed2k://") and (
                    not download_mode or download_mode == "direct"
                ):
                    download_mode = "ed2k"

                headers = {}
                if cookie_string:
                    headers["Cookie"] = cookie_string
                if referrer:
                    headers["Referer"] = referrer

                request_headers = message.get("requestHeaders", {})
                if request_headers:
                    important_headers = [
                        "user-agent",
                        "accept",
                        "accept-language",
                        "accept-encoding",
                        "authorization",
                        "x-requested-with",
                        "origin",
                        "sec-fetch-*",
                    ]
                    for key, value in request_headers.items():
                        if (
                            any(pattern in key.lower() for pattern in important_headers)
                            or key.lower() not in headers
                        ):
                            headers[key] = value

                response_headers = message.get("responseHeaders", {})
                if response_headers:
                    auth_headers = ["www-authenticate", "set-cookie", "authorization"]
                    for key, value in response_headers.items():
                        if any(pattern in key.lower() for pattern in auth_headers):
                            headers[f"response-{key}"] = value

                is_streaming = stream_type in ("hls", "dash", "blob") or self.is_streaming_url(url)

                hls_info = message.get("hlsInfo")
                video_info = message.get("videoInfo")
                manifest_url = message.get("manifestUrl") or message.get("streamManifestUrl") or ""
                if not manifest_url and isinstance(hls_info, dict):
                    manifest_url = hls_info.get("url") or ""
                if (
                    not manifest_url
                    and isinstance(video_info, dict)
                    and video_info.get("type") == "dash"
                ):
                    manifest_url = video_info.get("url") or ""

                use_ytdlp = (
                    fallback_ytdlp
                    or download_mode in ("blob", "ytdlp")
                    or stream_type in ("blob",)
                    or (
                        stream_type in ("hls", "dash")
                        and download_mode in ("stream_hls", "stream_dash", "ytdlp")
                    )
                )

                source_user_agent = str(
                    headers.get("User-Agent")
                    or headers.get("user-agent")
                    or message.get("userAgent")
                    or ""
                )

                download_info = {
                    "url": url,
                    "filename": filename,
                    "referrer": referrer,
                    "cookie_string": cookie_string,
                    "source_user_agent": source_user_agent,
                    "save_path": get_download_directory(),
                    "headers": headers,
                    "request_headers": request_headers,
                    "response_headers": response_headers,
                    "method": message.get("method", "GET"),
                    "status_code": message.get("statusCode"),
                    "is_streaming": is_streaming,
                    "is_torrent": is_torrent,
                    "stream_type": stream_type,
                    "download_mode": download_mode,
                    "blob_url": blob_url,
                    "content_type": content_type,
                    "priority": priority,
                    "use_ytdlp": use_ytdlp,
                    "selected_quality": message.get("selectedQuality") or "",
                    "selected_format_id": message.get("selectedFormatId")
                    or message.get("formatId")
                    or "",
                    "stream_manifest_url": manifest_url,
                    "page_title": message.get("pageTitle") or "",
                    "magnet_meta": magnet_meta,
                }

                if hls_info:
                    download_info["hls_info"] = hls_info
                    download_info["is_streaming"] = True
                    self.detected_streams[url] = {"type": "hls", "info": hls_info}
                    log.info(
                        f"HLS stream detected with {len(hls_info.get('variants', []))} variants"
                    )
                    for variant in hls_info.get("variants", []):
                        log.debug(
                            f"  Variant: {variant.get('resolution', 'unknown')} @ {variant.get('bandwidthMbps', 'N/A')} Mbps"
                        )

                if video_info:
                    download_info["video_info"] = video_info
                    platform = video_info.get("platform", "unknown")
                    video_stream_type = video_info.get("type", "unknown")
                    download_info["is_streaming"] = True
                    self.detected_streams[url] = {"type": video_stream_type, "info": video_info}
                    log.info(
                        f"Video stream detected on platform: {platform}, type: {video_stream_type}"
                    )
                    if "qualities" in video_info:
                        log.info(
                            f"  Available qualities: {[q.get('label') for q in video_info['qualities']]}"
                        )

                if self.dialog_callback:
                    log.info(f"Triggering download dialog for: {filename} (priority: {priority})")
                    # Send response FIRST, then schedule callback to avoid task re-entry
                    await self._send_response(writer, {"status": "received", "url": url})
                    try:
                        writer.close()
                    except Exception:
                        pass
                    # Schedule callback on the event loop after this task yields
                    loop = asyncio.get_running_loop()
                    loop.call_soon(self.dialog_callback, download_info)
                    return
                else:
                    try:
                        task = self.queue_manager.create_task(
                            url=url,
                            filename=filename,
                            save_path=get_download_directory(),
                            referrer=referrer,
                            headers=headers,
                        )
                        task.source_user_agent = source_user_agent
                        await self.queue_manager.add(task)
                        log.info(
                            f"Download added from browser (no dialog): {url} -> {filename} (priority: {priority})"
                        )
                        log.debug(
                            f"Captured headers: {len(headers)} request headers, {len(response_headers)} response headers"
                        )
                    except Exception as e:
                        log.error(f"Failed to create download task: {e}")

                await self._send_response(writer, {"status": "received", "url": url})
                return
            else:
                log.warning(f"Unknown message format from extension: {message}")
                await self._send_response(writer, {"error": "unknown_message_type"})

        except Exception as e:
            log.error(f"Error handling extension IPC client: {e}")
        finally:
            # Writer is already closed in the dialog callback path
            # Only close here if not already closed
            try:
                if not writer.is_closing():
                    writer.close()
            except Exception as e:
                log.debug(f"Error closing client connection: {e}")

    async def _send_response(self, writer, response: dict):
        """Send a JSON response to the extension."""
        try:
            data = json.dumps(response).encode("utf-8")
            writer.write(data)
            await writer.drain()
        except Exception as e:
            log.error(f"Error sending response to extension: {e}")

    async def _handle_get_qualities(self, url: str) -> dict:
        """Return available stream qualities for a URL."""
        if not url:
            return {"qualities": []}

        cached = self.detected_streams.get(url)
        if isinstance(cached, dict) and not cached.get("info") and cached.get("manifest_url"):
            cached = self.detected_streams.get(cached["manifest_url"]) or cached

        if isinstance(cached, dict):
            info = cached.get("info") or {}
            stream_type = cached.get("type")

            if stream_type == "hls" and isinstance(info, dict) and info.get("variants"):
                qualities = []
                for v in info.get("variants", []):
                    qualities.append(
                        {
                            "url": v.get("url", url),
                            "resolution": v.get("resolution", "Source"),
                            "bandwidthMbps": v.get("bandwidthMbps"),
                            "label": v.get("label", v.get("resolution", "Source")),
                            "codec": v.get("codec", "Unknown"),
                            "fps": v.get("fps", "N/A"),
                            "type": "HLS",
                            "segmentCount": v.get("segmentCount"),
                            "totalDuration": v.get("totalDuration"),
                        }
                    )
                return {"qualities": qualities, "url": url}

            elif stream_type == "dash" and isinstance(info, dict) and info.get("variants"):
                qualities = []
                for v in info.get("variants", []):
                    qualities.append(
                        {
                            "url": v.get("url", url),
                            "resolution": v.get("resolution", "unknown"),
                            "bandwidthMbps": v.get("bandwidthMbps"),
                            "label": v.get("label", v.get("resolution", "unknown")),
                            "codec": v.get("codec", "Unknown"),
                            "fps": v.get("fps", "N/A"),
                            "type": v.get("type", "DASH"),
                            "lang": v.get("lang", ""),
                        }
                    )
                return {"qualities": qualities, "url": url}

            elif stream_type == "adaptive" and isinstance(info, dict) and info.get("qualities"):
                qualities = []
                for q in info.get("qualities", []):
                    qualities.append(
                        {
                            "url": url,
                            "resolution": q.get("resolution"),
                            "label": q.get("label"),
                            "itag": q.get("itag"),
                            "fps": "N/A",
                            "codec": "H.264+AAC",
                            "type": "YouTube",
                        }
                    )
                return {"qualities": qualities, "url": url}

        if ".m3u8" in url.lower() and url.lower().startswith(("http://", "https://")):
            probed = await self._probe_hls_qualities(url)
            if probed:
                self.detected_streams[url] = {
                    "type": "hls",
                    "info": {"url": url, "type": "master", "variants": probed},
                }
                return {"qualities": probed, "url": url}

        return {
            "qualities": [
                {
                    "url": url,
                    "label": "Original",
                    "resolution": "Source",
                    "type": "Direct Download",
                }
            ],
            "url": url,
        }

    async def _probe_hls_qualities(self, url: str) -> list:
        """Fetch and parse an HLS playlist on demand using m3u8."""
        try:
            import re
            import aiohttp
            import m3u8

            timeout = aiohttp.ClientTimeout(total=5)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url) as resp:
                    if resp.status != 200:
                        return []
                    text = await resp.text()
            playlist = m3u8.loads(text, uri=url)
            if not playlist.is_variant or not playlist.playlists:
                return []

            qualities = []
            for pl in playlist.playlists:
                si = pl.stream_info
                res = ""
                if si and si.resolution:
                    w, h = si.resolution
                    val = w if h > w else h
                    res = f"{val}p"
                if not res:
                    m = re.search(
                        r"(?:^|[\/_\-=.?])(4320|2160|1440|1080|720|540|480|360|240|144)p?(?:[\/_\-=.?&#]|$)",
                        pl.uri or "",
                        re.IGNORECASE,
                    )
                    if m:
                        res = f"{m.group(1)}p"
                bw = int(si.bandwidth or 0) if si else 0
                bw_mbps = f"{bw / 1_000_000:.2f}" if bw else None
                fps = str(round(si.frame_rate)) if si and si.frame_rate else "N/A"
                qualities.append(
                    {
                        "url": pl.absolute_uri or pl.uri,
                        "manifestUrl": url,
                        "resolution": res or "Source",
                        "bandwidthMbps": bw_mbps,
                        "label": res or (f"{bw_mbps} Mbps" if bw_mbps else "Source"),
                        "codec": (si.codecs if si and si.codecs else "Unknown"),
                        "fps": fps,
                        "type": "HLS",
                    }
                )
            qualities.sort(
                key=lambda q: int(str(q.get("resolution", "0")).rstrip("p") or 0),
                reverse=True,
            )
            return qualities
        except Exception as e:
            log.debug(f"On-demand HLS quality probe failed for {url}: {e}")
            return []

    def _handle_get_queue_status(self) -> dict:
        """Return current queue and history status."""
        try:
            queue = []
            tasks = self.queue_manager.all_tasks
            for task in tasks:
                state_str = getattr(task.state, "value", str(task.state))
                created = task.created_at
                if hasattr(created, "timestamp"):
                    ts_ms = int(created.timestamp() * 1000)
                elif isinstance(created, (int, float)):
                    ts_ms = int(created * 1000)
                else:
                    ts_ms = 0
                queue.append(
                    {
                        "id": task.id,
                        "url": task.url,
                        "filename": task.filename,
                        "status": state_str,
                        "priority": "normal",
                        "attempts": 0,
                        "timestamp": ts_ms,
                    }
                )

            return {
                "queue": queue,
                "history": [],
                "queueLength": len(
                    [t for t in tasks if getattr(t.state, "value", str(t.state)) == "queued"]
                ),
                "running": True,
            }
        except Exception as e:
            log.error(f"Error getting queue status: {e}")
            return {"queue": [], "history": [], "queueLength": 0, "running": False}

    async def _handle_cancel_item(self, item_id: str) -> dict:
        """Cancel a queued download by ID."""
        try:
            for task in self.queue_manager.all_tasks:
                if task.id == item_id:
                    state_str = getattr(task.state, "value", str(task.state))
                    if state_str in ("queued", "downloading"):
                        await self.queue_manager.cancel(task.id)
                        return {"ok": True}
                    else:
                        return {"ok": False, "error": "task_not_cancellable"}
            return {"ok": False, "error": "not_found"}
        except Exception as e:
            log.error(f"Error canceling item: {e}")
            return {"ok": False, "error": str(e)}

    def _handle_stream_manifest_detected(self, message: dict):
        """Cache stream manifest info from content.js MSE patching."""
        manifest_url = message.get("manifestUrl")
        blob_url = message.get("blobUrl")
        stream_type = message.get("streamType")
        page_url = message.get("pageUrl")

        if manifest_url and stream_type:
            if blob_url:
                self.detected_streams[blob_url] = {
                    "type": stream_type,
                    "manifest_url": manifest_url,
                    "page_url": page_url,
                }
            self.detected_streams[manifest_url] = {
                "type": stream_type,
                "blob_url": blob_url,
                "page_url": page_url,
            }
            log.info(f"Cached stream manifest: {stream_type} - {manifest_url}")


if __name__ == "__main__":
    BrowserExtensionPlugin.run_as_host()
