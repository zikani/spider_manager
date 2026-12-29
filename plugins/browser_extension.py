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
from typing import Any, Optional

import base64
import hashlib
import tempfile
import uuid

from plugins.plugin_base import (
    SpiderPlugin,
    PluginResult,
    PluginContext,
    PluginCapability,
    PluginError,
)
from utils.logger import get_logger
from utils.security import (
    format_cookie_header,
    redact_ipc_message,
    redact_text,
    redact_url,
    sanitize_outbound_headers,
    select_cookies_for_url,
)

try:
    import win32pipe
    import win32file
    import pywintypes
except ImportError:
    win32pipe = None
    win32file = None
    pywintypes = None

log = get_logger(__name__)

MAX_BLOB_CHUNK_BYTES = 512 * 1024  # 512 KiB ceiling per decoded chunk
MAX_BLOB_TOTAL_BYTES = 64 * 1024 * 1024  # 64 MiB ceiling per staged browser blob
_TRANSFER_ID_RE_STR = r"^[A-Za-z0-9_-]{8,64}$"

DEPLOYED_IPC_PORT = 19999
DEV_IPC_PORT = 19998
IPC_PORT_ENV_VAR = "SPIDER_MANAGER_IPC_PORT"


def is_deployed_runtime() -> bool:
    """True when running from a frozen/packaged build (PyInstaller/Nuitka)."""
    if getattr(sys, "frozen", False) or hasattr(sys, "_MEIPASS"):
        return True
    main_mod = sys.modules.get("__main__")
    return bool(main_mod is not None and getattr(main_mod, "__compiled__", False))


def resolve_ipc_port() -> int:
    """Pick the extension IPC port for this runtime.

    Deployed builds keep the historical 19999 so existing installs and the
    browser host manifest keep working; source/dev runs use 19998 so a dev
    instance can coexist with a deployed one on the same machine.
    SPIDER_MANAGER_IPC_PORT overrides both.
    """
    raw = os.environ.get(IPC_PORT_ENV_VAR, "").strip()
    if raw:
        try:
            port = int(raw)
            if 1 <= port <= 65535:
                return port
        except ValueError:
            pass
    return DEPLOYED_IPC_PORT if is_deployed_runtime() else DEV_IPC_PORT


class BrowserExtensionPlugin(SpiderPlugin):
    HOST_NAME = "com.spidermanager.bridge"
    IPC_PORT = resolve_ipc_port()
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
        Browser extension plugin handles supported network/torrent URL types.
        Explicitly rejects ChatGPT sandbox: references and internal browser schemes.
        """
        if not url:
            return False
        from core.protocol_handler import is_sandbox_url, is_torrent_or_magnet_url

        if is_sandbox_url(url):
            return False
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

                safe_msg_log = redact_ipc_message(message)
                sys.stderr.write(f"Received from browser: {safe_msg_log}\n")
                sys.stderr.flush()

                reply = {"status": "received", "url": redact_url(str(message.get("url") or ""))}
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
                                sys.stderr.write(f"Reply from app: {redact_text(raw_reply)}\n")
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
                    reply = {"status": "error", "error": "app_not_running", "retryable": False}
                except socket.timeout:
                    sys.stderr.write(
                        f"ERROR: No reply from app within 10s on port {cls.IPC_PORT} "
                        "(app may be busy or the message was dropped)\n"
                    )
                    reply = {"status": "error", "error": "ipc_timeout", "retryable": False}
                except OSError as e:
                    sys.stderr.write(
                        f"ERROR: Network error connecting to port {cls.IPC_PORT}: {redact_text(str(e))}\n"
                    )
                    reply = {"status": "error", "error": "ipc_network_error", "retryable": False}
                except Exception as e:
                    sys.stderr.write(f"ERROR: Unexpected socket error: {redact_text(str(e))}\n")
                    reply = {"status": "error", "error": "ipc_unexpected_error", "retryable": False}

                sys.stderr.flush()
                cls.send_message(reply)
        except Exception as e:
            sys.stderr.write(f"Native Messaging Host error: {redact_text(str(e))}\n")
            sys.stderr.flush()
        finally:
            sys.stderr.write("=== Native Host Stopped ===\n")
            sys.stderr.flush()


class ExtensionIPCHandler:
    """Server inside the main app to receive messages from the native host."""

    def __init__(
        self,
        queue_manager,
        dialog_callback=None,
        staging_dir: Optional[str] = None,
        batch_callback=None,
    ):
        self.queue_manager = queue_manager
        self.server = None
        self.dialog_callback = dialog_callback
        self.batch_callback = batch_callback
        self.detected_streams: dict[str, Any] = {}
        self.running = False
        self._blob_transfers: dict[str, dict] = {}
        self._blob_temp_dir = staging_dir or os.path.join(
            tempfile.gettempdir(), "spider_manager_blobs"
        )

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

    @staticmethod
    def _probe_existing_server_sync() -> bool:
        """Check whether the IPC port is already served by another Spider Manager instance."""
        try:
            with socket.create_connection(
                ("127.0.0.1", BrowserExtensionPlugin.IPC_PORT), timeout=3.0
            ) as s:
                s.settimeout(3.0)
                s.sendall(json.dumps({"type": "GET_QUEUE_STATUS"}).encode("utf-8"))
                s.shutdown(socket.SHUT_WR)
                data = s.recv(65536)
            if not data:
                return False
            payload = json.loads(data.decode("utf-8", errors="replace"))
            return isinstance(payload, dict) and ("queue" in payload or "running" in payload)
        except Exception:
            return False

    async def _probe_existing_server(self) -> bool:
        return await asyncio.to_thread(self._probe_existing_server_sync)

    async def start(self):
        try:
            self.server = await asyncio.start_server(
                self.handle_client, "127.0.0.1", BrowserExtensionPlugin.IPC_PORT
            )
            self.running = True
            log.info(f"Extension IPC Server started on port {BrowserExtensionPlugin.IPC_PORT}")
        except OSError as e:
            if (
                getattr(e, "errno", None) in (98, 10048)
                or "address already in use" in str(e).lower()
            ):
                if await self._probe_existing_server():
                    log.warning(
                        f"Port {BrowserExtensionPlugin.IPC_PORT} is already served by another "
                        "Spider Manager instance; browser extension traffic will go to that "
                        "instance. Close the other instance to use this one."
                    )
                    self.running = False
                    return
            self.running = False
            log.error(f"Failed to start IPC server on port {BrowserExtensionPlugin.IPC_PORT}: {e}")
            log.error("Browser extension download interception will not work.")
            log.error("Check if another application is using this port.")
            raise

    async def stop(self):
        self.running = False
        for tid in list(self._blob_transfers.keys()):
            self._abort_blob_transfer(tid)
        if self.server is not None:
            try:
                self.server.close()
                await self.server.wait_closed()
            except Exception:
                pass
            self.server = None

    @staticmethod
    def _is_valid_transfer_id(tid: object) -> bool:
        import re

        return isinstance(tid, str) and bool(re.match(_TRANSFER_ID_RE_STR, tid))

    def _abort_blob_transfer(self, transfer_id: str) -> None:
        entry = self._blob_transfers.pop(transfer_id, None)
        if not entry:
            return
        fh = entry.get("file")
        if fh is not None:
            try:
                fh.close()
            except Exception:
                pass
        path = entry.get("temp_path") or ""
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass

    def _handle_blob_start(self, message: dict) -> dict:
        from utils.file_utils import sanitize_filename

        transfer_id = message.get("transferId") or str(uuid.uuid4())
        if not self._is_valid_transfer_id(transfer_id):
            return {"ok": False, "error": "invalid_transfer_id"}
        if transfer_id in self._blob_transfers:
            return {"ok": False, "error": "duplicate_transfer_id"}

        try:
            total_size = int(message.get("totalSize") or 0)
        except (TypeError, ValueError):
            return {"ok": False, "error": "invalid_total_size"}

        if total_size < 0:
            return {"ok": False, "error": "invalid_total_size"}
        if total_size > MAX_BLOB_TOTAL_BYTES:
            return {
                "ok": False,
                "error": "blob_too_large",
                "retryable": False,
                "maxTotalBytes": MAX_BLOB_TOTAL_BYTES,
                "message": (
                    f"Generated file size ({total_size:,} B) exceeds the bounded browser-transfer "
                    f"limit ({MAX_BLOB_TOTAL_BYTES:,} B). Save the file directly in your browser."
                ),
            }

        os.makedirs(self._blob_temp_dir, exist_ok=True)
        raw_name = str(message.get("filename") or "download.bin")
        filename = sanitize_filename(raw_name) or "download.bin"
        temp_path = os.path.join(self._blob_temp_dir, f"blob_{transfer_id}.part")
        try:
            fh = open(temp_path, "wb")
        except OSError as exc:
            return {"ok": False, "error": "staging_open_failed", "message": str(exc)}

        self._blob_transfers[transfer_id] = {
            "transfer_id": transfer_id,
            "filename": filename,
            "mime_type": str(message.get("mimeType") or "application/octet-stream"),
            "total_size": total_size,
            "received_bytes": 0,
            "next_seq": 0,
            "sha256": hashlib.sha256(),
            "expected_sha256": str(message.get("expectedSha256") or "").lower().strip(),
            "temp_path": temp_path,
            "file": fh,
            "page_url": str(message.get("pageUrl") or message.get("originalUrl") or ""),
            "blob_url": str(message.get("blobUrl") or ""),
            "tab_id": message.get("tabId"),
            "created_at": time.time(),
        }
        return {
            "ok": True,
            "transferId": transfer_id,
            "maxChunkBytes": MAX_BLOB_CHUNK_BYTES,
            "maxTotalBytes": MAX_BLOB_TOTAL_BYTES,
        }

    def _handle_blob_chunk(self, message: dict) -> dict:
        transfer_id = message.get("transferId")
        if not self._is_valid_transfer_id(transfer_id) or transfer_id not in self._blob_transfers:
            return {"ok": False, "error": "unknown_transfer_id"}

        entry = self._blob_transfers[transfer_id]
        try:
            raw_seq = message.get("seq")
            if raw_seq is None:
                raise ValueError("missing seq")
            seq = int(raw_seq)
        except (TypeError, ValueError):
            self._abort_blob_transfer(transfer_id)
            return {"ok": False, "error": "invalid_chunk_sequence"}

        if seq != entry["next_seq"]:
            self._abort_blob_transfer(transfer_id)
            return {
                "ok": False,
                "error": "out_of_order_chunk",
                "expectedSeq": entry["next_seq"],
                "gotSeq": seq,
            }

        raw_b64 = message.get("data")
        if not isinstance(raw_b64, str) or not raw_b64:
            self._abort_blob_transfer(transfer_id)
            return {"ok": False, "error": "empty_or_invalid_chunk"}

        try:
            raw_bytes = base64.b64decode(raw_b64, validate=True)
        except Exception:
            self._abort_blob_transfer(transfer_id)
            return {"ok": False, "error": "malformed_chunk_encoding"}

        if len(raw_bytes) > MAX_BLOB_CHUNK_BYTES:
            self._abort_blob_transfer(transfer_id)
            return {
                "ok": False,
                "error": "chunk_too_large",
                "maxChunkBytes": MAX_BLOB_CHUNK_BYTES,
            }

        new_total = entry["received_bytes"] + len(raw_bytes)
        declared_total = entry["total_size"]
        if new_total > MAX_BLOB_TOTAL_BYTES or (declared_total > 0 and new_total > declared_total):
            self._abort_blob_transfer(transfer_id)
            return {
                "ok": False,
                "error": "blob_size_exceeded",
                "maxTotalBytes": MAX_BLOB_TOTAL_BYTES,
            }

        try:
            entry["file"].write(raw_bytes)
        except OSError as exc:
            self._abort_blob_transfer(transfer_id)
            return {"ok": False, "error": "staging_write_failed", "message": str(exc)}

        entry["sha256"].update(raw_bytes)
        entry["received_bytes"] = new_total
        entry["next_seq"] += 1
        return {"ok": True, "transferId": transfer_id, "seq": seq, "receivedBytes": new_total}

    async def _handle_blob_finish(self, message: dict, writer) -> dict:
        from config.settings import get_download_directory

        transfer_id = message.get("transferId")
        if not self._is_valid_transfer_id(transfer_id) or transfer_id not in self._blob_transfers:
            return {"ok": False, "error": "unknown_transfer_id"}

        entry = self._blob_transfers.pop(transfer_id)
        try:
            entry["file"].flush()
            entry["file"].close()
        except Exception:
            pass

        temp_path = entry["temp_path"]
        received = entry["received_bytes"]
        declared = entry["total_size"]
        if declared > 0 and received != declared:
            try:
                os.remove(temp_path)
            except OSError:
                pass
            return {
                "ok": False,
                "error": "blob_size_mismatch",
                "expected": declared,
                "received": received,
            }

        actual_sha = entry["sha256"].hexdigest().lower()
        expected_sha = (
            str(message.get("sha256") or entry.get("expected_sha256") or "").lower().strip()
        )
        if expected_sha.startswith("sha256:"):
            expected_sha = expected_sha.split(":", 1)[1].strip()
        if expected_sha and actual_sha != expected_sha:
            try:
                os.remove(temp_path)
            except OSError:
                pass
            return {
                "ok": False,
                "error": "checksum_mismatch",
                "expected": expected_sha,
                "actual": actual_sha,
            }

        page_url = entry["page_url"]
        blob_url = entry["blob_url"] or page_url
        filename = entry["filename"]
        save_dir = get_download_directory()
        checksum_spec = f"sha256:{actual_sha}"

        download_info = {
            "url": blob_url,
            "filename": filename,
            "referrer": page_url,
            "cookie_string": "",
            "cookie_records": [],
            "source_user_agent": "",
            "save_path": save_dir,
            "headers": {},
            "request_headers": {},
            "response_headers": {},
            "method": "BLOB",
            "status_code": 200,
            "is_streaming": False,
            "is_torrent": False,
            "stream_type": "blob",
            "download_mode": "blob_staged",
            "blob_url": blob_url,
            "staged_blob_path": temp_path,
            "total_size": received,
            "expected_checksum": checksum_spec,
            "content_type": entry["mime_type"],
            "priority": "high",
            "use_ytdlp": False,
            "page_title": filename,
        }

        if self.dialog_callback:
            loop = asyncio.get_running_loop()
            loop.call_soon(self.dialog_callback, download_info)
        else:
            task = self.queue_manager.create_task(
                url=blob_url,
                filename=filename,
                save_path=save_dir,
                referrer=page_url,
                headers={},
            )
            task.download_mode = "blob_staged"
            task.staged_blob_path = temp_path
            task.total_size = received
            task.expected_checksum = checksum_spec
            await self.queue_manager.add(task)

        return {
            "status": "received",
            "ok": True,
            "transferId": transfer_id,
            "bytes": received,
            "sha256": actual_sha,
        }

    def _handle_blob_abort(self, message: dict) -> dict:
        transfer_id = message.get("transferId")
        tab_id = message.get("tabId")
        aborted = 0
        if transfer_id and transfer_id in self._blob_transfers:
            self._abort_blob_transfer(transfer_id)
            aborted += 1
        elif tab_id is not None:
            for tid in [k for k, v in self._blob_transfers.items() if v.get("tab_id") == tab_id]:
                self._abort_blob_transfer(tid)
                aborted += 1
        return {"ok": True, "aborted": aborted}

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
                log.debug(f"Received message from extension: {redact_ipc_message(message)}")
            except json.JSONDecodeError as e:
                log.error(f"Invalid JSON received from extension: {e}")
                return

            msg_type = message.get("type")
            log.info(
                f"IPC message from extension: type={msg_type!r} "
                f"url={redact_url(str(message.get('url') or ''))[:160]!r} bytes={len(data)}"
            )

            if msg_type == "GET_QUALITIES":
                response = await self._handle_get_qualities(message)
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

            if msg_type == "BLOB_START":
                response = self._handle_blob_start(message)
                await self._send_response(writer, response)
                return

            if msg_type == "BLOB_CHUNK":
                response = self._handle_blob_chunk(message)
                await self._send_response(writer, response)
                return

            if msg_type == "BLOB_FINISH":
                response = await self._handle_blob_finish(message, writer)
                await self._send_response(writer, response)
                return

            if msg_type in ("BLOB_ABORT", "TAB_CLOSED"):
                response = self._handle_blob_abort(message)
                await self._send_response(writer, response)
                return

            if msg_type == "DOWNLOAD_BATCH":
                from core.protocol_handler import (
                    SandboxResourceError,
                    _clean_raw_source,
                    is_sandbox_url,
                    is_torrent_or_magnet_url,
                    normalize_url,
                )
                import html

                raw_urls = message.get("urls")
                if not isinstance(raw_urls, list):
                    await self._send_response(
                        writer,
                        {"status": "rejected", "error": "invalid_batch_urls", "retryable": False},
                    )
                    return

                clean_urls: list[str] = []
                seen_urls: set[str] = set()
                for entry in raw_urls[:500]:
                    raw = entry.get("url") if isinstance(entry, dict) else entry
                    if not isinstance(raw, str):
                        continue
                    candidate = _clean_raw_source(html.unescape(raw))
                    if not candidate or is_sandbox_url(candidate):
                        continue
                    low = candidate.lower()
                    if not (
                        low.startswith(
                            ("http://", "https://", "ftp://", "ftps://", "magnet:", "torrent:")
                        )
                        or is_torrent_or_magnet_url(candidate)
                    ):
                        continue
                    if low.startswith(("http://", "https://")):
                        try:
                            candidate = normalize_url(candidate)
                        except (SandboxResourceError, ValueError):
                            continue
                    if candidate not in seen_urls:
                        seen_urls.add(candidate)
                        clean_urls.append(candidate)

                if not clean_urls:
                    await self._send_response(
                        writer,
                        {
                            "status": "rejected",
                            "error": "no_valid_batch_urls",
                            "retryable": False,
                        },
                    )
                    return

                await self._send_response(
                    writer, {"status": "received", "ok": True, "count": len(clean_urls)}
                )
                if self.batch_callback:
                    try:
                        writer.close()
                    except Exception:
                        pass
                    loop = asyncio.get_running_loop()
                    loop.call_soon(
                        self.batch_callback,
                        {
                            "urls": clean_urls,
                            "page_url": str(message.get("pageUrl") or ""),
                            "page_title": str(message.get("pageTitle") or ""),
                        },
                    )
                return

            if (
                msg_type in ("DOWNLOAD", "DOWNLOAD_HIGH")
                or message.get("action") == "download"
                or "url" in message
            ):
                from core.protocol_handler import (
                    SandboxResourceError,
                    _clean_raw_source,
                    _extract_bare_magnet_uri,
                    is_sandbox_url,
                    is_torrent_or_magnet_url,
                    normalize_url,
                    sandbox_explanation_message,
                )
                import html

                raw_url = message.get("url")
                if isinstance(raw_url, str) and is_sandbox_url(raw_url):
                    reason = sandbox_explanation_message(raw_url)
                    log.warning("Rejected sandbox URL from extension: %s", redact_url(raw_url))
                    await self._send_response(
                        writer,
                        {
                            "status": "rejected",
                            "error": "unsupported_sandbox_resource",
                            "retryable": False,
                            "message": reason,
                        },
                    )
                    return

                url = raw_url
                if url and isinstance(url, str) and url.startswith("blob:"):
                    original_url = message.get("originalUrl") or message.get("pageTitle") or ""
                    if (
                        message.get("fallbackYtdlp")
                        and original_url
                        and original_url.startswith(("http://", "https://"))
                    ):
                        log.info(
                            f"Blob URL detected with explicit media fallback, using page URL: {redact_url(original_url)}"
                        )
                        url = original_url
                        message["fallbackYtdlp"] = True
                    else:
                        await self._send_response(
                            writer,
                            {
                                "status": "rejected",
                                "error": "blob_requires_chunked_transfer",
                                "retryable": False,
                                "message": "Blob URL must be transferred using chunked browser capture.",
                            },
                        )
                        return

                if not url or not isinstance(url, str):
                    log.error(f"Invalid URL received from extension: {url}")
                    await self._send_response(
                        writer, {"status": "rejected", "error": "invalid_url", "retryable": False}
                    )
                    return

                url = _clean_raw_source(html.unescape(url))
                if is_sandbox_url(url):
                    reason = sandbox_explanation_message(url)
                    await self._send_response(
                        writer,
                        {
                            "status": "rejected",
                            "error": "unsupported_sandbox_resource",
                            "retryable": False,
                            "message": reason,
                        },
                    )
                    return

                log.info(f"IPC download URL after clean/unescape: {redact_url(url)[:200]!r}")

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
                    log.error(f"Invalid URL scheme received from extension: {redact_url(url)}")
                    await self._send_response(
                        writer,
                        {
                            "status": "rejected",
                            "error": "unsupported_url_scheme",
                            "retryable": False,
                            "message": "Unsupported URL scheme",
                        },
                    )
                    return

                from utils.url_parser import safe_filename_from_url, is_valid_url
                from config.settings import get_download_directory
                from plugins.torrent_plugin import parse_magnet_uri_basic

                # Normalize HTTP/HTTPS/torrent/magnet/ed2k URLs
                if url_lower.startswith(("http://", "https://")):
                    if not is_valid_url(url):
                        log.error(f"URL validation failed: {redact_url(url)}")
                        await self._send_response(
                            writer,
                            {
                                "status": "rejected",
                                "error": "invalid_url",
                                "retryable": False,
                            },
                        )
                        return
                    try:
                        url = normalize_url(url)
                    except SandboxResourceError as s_err:
                        await self._send_response(
                            writer,
                            {
                                "status": "rejected",
                                "error": "unsupported_sandbox_resource",
                                "retryable": False,
                                "message": str(s_err),
                            },
                        )
                        return
                    url_lower = url.lower()
                elif is_torrent_source or url_lower.startswith("ed2k://"):
                    try:
                        url = normalize_url(url)
                        url_lower = url.lower()
                    except Exception:
                        pass

                referrer = message.get("referrer", "")
                raw_cookies = message.get("cookies")
                structured_cookies = (
                    [dict(c) for c in raw_cookies if isinstance(c, dict) and c.get("name")]
                    if isinstance(raw_cookies, list)
                    else []
                )
                # Scope cookies strictly to destination URL (RFC-6265 domain/path/secure/expiry)
                cookie_string = ""
                if structured_cookies and url_lower.startswith(("http://", "https://")):
                    structured_cookies = select_cookies_for_url(structured_cookies, url)
                    cookie_string = format_cookie_header(structured_cookies, url)
                elif not structured_cookies and message.get("cookieString"):
                    # Legacy caller passed flat cookieString without structured records
                    cookie_string = str(message.get("cookieString") or "")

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

                headers: dict[str, str] = {}
                if cookie_string:
                    headers["Cookie"] = cookie_string
                if referrer:
                    headers["Referer"] = referrer

                request_headers = sanitize_outbound_headers(message.get("requestHeaders", {}))
                if request_headers:
                    important_headers = [
                        "user-agent",
                        "accept",
                        "accept-language",
                        "accept-encoding",
                        "authorization",
                        "x-requested-with",
                        "origin",
                        "sec-fetch-",
                    ]
                    for key, value in request_headers.items():
                        kl = key.lower()
                        # Never overwrite scoped Cookie header with an unscoped one
                        if kl == "cookie" and cookie_string:
                            continue
                        if any(
                            kl.startswith(pattern) or kl == pattern for pattern in important_headers
                        ) or kl not in {hk.lower() for hk in headers}:
                            headers[key] = value

                # Never forward response-* headers as outbound request headers!
                response_headers = message.get("responseHeaders", {})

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

                try:
                    total_size = max(0, int(message.get("fileSize") or 0))
                except (TypeError, ValueError):
                    total_size = 0

                raw_subtitles = message.get("subtitles")
                normalized_subtitles: list[dict[str, Any]] = []
                if isinstance(raw_subtitles, list):
                    for s in raw_subtitles:
                        if isinstance(s, dict) and s.get("url"):
                            s_url = str(s["url"]).strip()
                            if s_url.lower().startswith(("http://", "https://")):
                                normalized_subtitles.append(
                                    {
                                        "lang": str(s.get("lang") or "und"),
                                        "label": str(
                                            s.get("label") or s.get("lang") or "Subtitles"
                                        ),
                                        "url": s_url,
                                        "format": str(
                                            s.get("format") or s.get("ext") or "vtt"
                                        ).lower(),
                                        "auto": bool(s.get("auto", False)),
                                    }
                                )
                cached_stream_entry = self.detected_streams.get(manifest_url or url)
                if isinstance(cached_stream_entry, dict):
                    c_info = cached_stream_entry.get("info")
                    if isinstance(c_info, dict) and isinstance(c_info.get("subtitles"), list):
                        existing_sub_urls = {sub["url"] for sub in normalized_subtitles}
                        for cs in c_info["subtitles"]:
                            if (
                                isinstance(cs, dict)
                                and cs.get("url")
                                and cs["url"] not in existing_sub_urls
                            ):
                                normalized_subtitles.append(cs)
                                existing_sub_urls.add(cs["url"])

                raw_sub_langs = message.get("subtitleLangs") or message.get("subtitle_langs")
                subtitle_langs = (
                    [str(x).strip() for x in raw_sub_langs if str(x).strip()]
                    if isinstance(raw_sub_langs, list)
                    else []
                )
                embed_subtitles = bool(
                    message.get("embedSubtitles", message.get("embed_subtitles", False))
                )

                download_info = {
                    "url": url,
                    "filename": filename,
                    "referrer": referrer,
                    "cookie_string": cookie_string,
                    "cookie_records": structured_cookies,
                    "source_user_agent": source_user_agent,
                    "save_path": get_download_directory(),
                    "headers": headers,
                    "request_headers": request_headers,
                    "response_headers": {},
                    "method": message.get("method", "GET"),
                    "status_code": message.get("statusCode"),
                    "total_size": total_size,
                    "is_streaming": is_streaming,
                    "is_torrent": is_torrent,
                    "stream_type": stream_type,
                    "download_mode": download_mode,
                    "blob_url": blob_url,
                    "content_type": content_type,
                    "priority": priority,
                    "use_ytdlp": use_ytdlp,
                    "selected_quality": message.get("selectedQuality")
                    or message.get("selected_quality")
                    or "",
                    "selected_format_id": message.get("selectedFormatId")
                    or message.get("formatId")
                    or message.get("selected_format_id")
                    or "",
                    "stream_manifest_url": manifest_url,
                    "page_title": message.get("pageTitle") or "",
                    "magnet_meta": magnet_meta,
                    "subtitles": normalized_subtitles,
                    "subtitle_langs": subtitle_langs,
                    "embed_subtitles": embed_subtitles,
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
                        task.cookie_records = structured_cookies
                        task.selected_format_id = download_info["selected_format_id"]
                        task.embed_subtitles = embed_subtitles
                        task.subtitle_langs = subtitle_langs
                        if hasattr(task, "subtitles"):
                            task.subtitles = normalized_subtitles
                        await self.queue_manager.add(task)
                        log.info(
                            f"Download added from browser (no dialog): {redact_url(url)} -> {filename} (priority: {priority})"
                        )
                        log.debug(
                            f"Captured headers: {len(headers)} request headers, "
                            f"{len(response_headers or {})} response headers ignored"
                        )
                    except Exception as e:
                        log.error(f"Failed to create download task: {redact_text(str(e))}")
                        await self._send_response(
                            writer,
                            {
                                "status": "error",
                                "error": "task_creation_failed",
                                "retryable": False,
                            },
                        )
                        return

                await self._send_response(writer, {"status": "received", "url": url})
                return
            else:
                log.warning(f"Unknown message format from extension: {redact_ipc_message(message)}")
                await self._send_response(writer, {"error": "unknown_message_type"})

        except Exception as e:
            log.error(f"Error handling extension IPC client: {redact_text(str(e))}")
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

    @staticmethod
    def _build_probe_headers(
        url: str, message: dict | None = None
    ) -> tuple[dict[str, str], str, str]:
        """Build origin-scoped request headers + cookie string + UA for extension probing."""
        if not isinstance(message, dict) or not url:
            return {}, "", ""
        headers: dict[str, str] = {}
        referrer = str(message.get("referrer") or message.get("pageUrl") or "")
        if referrer:
            headers["Referer"] = referrer
        raw_cookies = message.get("cookies")
        structured = (
            [dict(c) for c in raw_cookies if isinstance(c, dict) and c.get("name")]
            if isinstance(raw_cookies, list)
            else []
        )
        cookie_string = ""
        if structured and url.lower().startswith(("http://", "https://")):
            scoped = select_cookies_for_url(structured, url)
            cookie_string = format_cookie_header(scoped, url)
        elif message.get("cookieString"):
            cookie_string = str(message.get("cookieString") or "")
        if cookie_string:
            headers["Cookie"] = cookie_string
        req_headers = sanitize_outbound_headers(message.get("requestHeaders", {}))
        for k, v in req_headers.items():
            kl = k.lower()
            if kl == "cookie" and cookie_string:
                continue
            if kl not in {hk.lower() for hk in headers}:
                headers[k] = v
        ua = str(
            headers.get("User-Agent") or headers.get("user-agent") or message.get("userAgent") or ""
        )
        return headers, cookie_string, ua

    async def _fetch_text_for_probe(
        self, url: str, headers: dict[str, str] | None = None, user_agent: str = ""
    ) -> str:
        """Fetch manifest/text preferring wreq impersonation with aiohttp fallback."""
        try:
            from plugins.wreq_client import WREQ_AVAILABLE, wreq_fetch_text

            if WREQ_AVAILABLE:
                return await wreq_fetch_text(
                    url,
                    headers=headers or None,
                    timeout=5.0,
                    user_agent=user_agent,
                )
        except Exception as exc:
            log.debug(f"wreq manifest probe fallback for {redact_url(url)}: {exc}")
        try:
            import aiohttp

            timeout = aiohttp.ClientTimeout(total=5)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url, headers=headers or None) as resp:
                    if resp.status != 200:
                        return ""
                    return await resp.text()
        except Exception as exc:
            log.debug(f"aiohttp manifest probe failed for {redact_url(url)}: {exc}")
            return ""

    async def _handle_get_qualities(self, url_or_msg: Any) -> dict:
        """Return available stream qualities and subtitle tracks for a URL or IPC message."""
        msg = url_or_msg if isinstance(url_or_msg, dict) else {}
        url = str(
            msg.get("url") or (url_or_msg if isinstance(url_or_msg, str) else "") or ""
        ).strip()
        page_url = str(msg.get("pageUrl") or "").strip()
        if not url and page_url:
            url = page_url
        if not url:
            return {"qualities": [], "subtitles": []}

        cached = self.detected_streams.get(url)
        if isinstance(cached, dict) and not cached.get("info") and cached.get("manifest_url"):
            cached = self.detected_streams.get(cached["manifest_url"]) or cached

        if isinstance(cached, dict):
            info = cached.get("info") or {}
            stream_type = cached.get("type")
            cached_subs = info.get("subtitles", []) if isinstance(info, dict) else []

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
                return {"qualities": qualities, "subtitles": cached_subs, "url": url}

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
                return {"qualities": qualities, "subtitles": cached_subs, "url": url}

            elif stream_type == "adaptive" and isinstance(info, dict) and info.get("qualities"):
                qualities = []
                for q in info.get("qualities", []):
                    qualities.append(
                        {
                            "url": url,
                            "resolution": q.get("resolution"),
                            "label": q.get("label"),
                            "formatId": q.get("formatId") or q.get("itag") or "",
                            "itag": q.get("itag"),
                            "fps": q.get("fps", "N/A"),
                            "codec": q.get("codec", "H.264+AAC"),
                            "size": q.get("size", 0),
                            "type": q.get("type", "Stream"),
                        }
                    )
                return {
                    "qualities": qualities,
                    "subtitles": cached_subs,
                    "url": url,
                    "title": info.get("title", ""),
                }

        probe_headers, cookie_str, src_ua = self._build_probe_headers(url, msg)
        url_lower = url.lower()

        if ".m3u8" in url_lower and url_lower.startswith(("http://", "https://")):
            probed, subs = await self._probe_hls_details(
                url, headers=probe_headers, user_agent=src_ua
            )
            if probed or subs:
                self.detected_streams[url] = {
                    "type": "hls",
                    "info": {"url": url, "type": "master", "variants": probed, "subtitles": subs},
                }
                return {"qualities": probed, "subtitles": subs, "url": url}

        if ".mpd" in url_lower and url_lower.startswith(("http://", "https://")):
            probed_dash, dash_subs = await self._probe_dash_details(
                url, headers=probe_headers, user_agent=src_ua
            )
            if probed_dash or dash_subs:
                self.detected_streams[url] = {
                    "type": "dash",
                    "info": {
                        "url": url,
                        "type": "dash",
                        "variants": probed_dash,
                        "subtitles": dash_subs,
                    },
                }
                return {"qualities": probed_dash, "subtitles": dash_subs, "url": url}

        # Live yt-dlp / multi-format probe for streaming pages or non-binary HTTP URLs
        binary_exts = (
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
            ".apk",
            ".pdf",
            ".bin",
            ".torrent",
        )
        path_lower = url_lower.split("?", 1)[0]
        if url_lower.startswith(("http://", "https://")) and not path_lower.endswith(binary_exts):
            ytdlp_probe = await self._probe_ytdlp_qualities(
                url,
                headers=probe_headers,
                cookie_string=cookie_str,
                user_agent=src_ua,
                referrer=str(msg.get("referrer") or page_url or ""),
            )
            if ytdlp_probe and (ytdlp_probe["qualities"] or ytdlp_probe["subtitles"]):
                self.detected_streams[url] = {
                    "type": "adaptive",
                    "info": {
                        "url": url,
                        "title": ytdlp_probe["title"],
                        "qualities": ytdlp_probe["qualities"],
                        "subtitles": ytdlp_probe["subtitles"],
                    },
                }
                return {
                    "qualities": ytdlp_probe["qualities"],
                    "subtitles": ytdlp_probe["subtitles"],
                    "title": ytdlp_probe["title"],
                    "url": url,
                }

        return {
            "qualities": [
                {
                    "url": url,
                    "label": "Original",
                    "resolution": "Source",
                    "type": "Direct Download",
                }
            ],
            "subtitles": [],
            "url": url,
        }

    async def _probe_ytdlp_qualities(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        cookie_string: str = "",
        user_agent: str = "",
        referrer: str = "",
    ) -> dict[str, Any] | None:
        """Probe full formats & subtitle tracks via YtDlpPlugin under a bounded timeout."""
        try:
            from plugins.yt_dlp_plugin import YtDlpPlugin

            plugin = YtDlpPlugin()
            if not plugin.can_handle(url):
                return None
            ctx = PluginContext.from_settings()
            ctx.source_user_agent = user_agent or ctx.source_user_agent
            if cookie_string:
                ctx.user_cookie = cookie_string
            ctx.extra = {
                **(ctx.extra or {}),
                "headers": dict(headers or {}),
                "referrer": referrer,
            }
            probed = await asyncio.wait_for(plugin.probe_media_info(url, ctx), timeout=5.5)
            qualities: list[dict[str, Any]] = []
            for fmt in probed.get("formats") or []:
                res = (
                    f"{fmt.height}p" if fmt.height else ("audio" if fmt.is_audio_only else "Source")
                )
                codec_parts = [p for p in (fmt.vcodec, fmt.acodec) if p and p != "none"]
                codec_str = "+".join(codec_parts) if codec_parts else "Unknown"
                ftype = (
                    "HLS"
                    if fmt.is_hls
                    else (
                        "DASH"
                        if fmt.is_dash
                        else ("Audio" if fmt.is_audio_only else fmt.ext.upper())
                    )
                )
                qualities.append(
                    {
                        "url": url,
                        "manifestUrl": fmt.manifest_url or url,
                        "formatId": fmt.format_id,
                        "resolution": res,
                        "label": fmt.label,
                        "codec": codec_str,
                        "fps": str(round(fmt.fps)) if fmt.fps else "N/A",
                        "size": int(fmt.filesize or 0),
                        "bandwidthMbps": (
                            f"{fmt.bandwidth_bps / 1_000_000:.2f}" if fmt.bandwidth_bps else None
                        ),
                        "type": ftype,
                        "ext": fmt.ext,
                        "isAudioOnly": bool(fmt.is_audio_only),
                        "isVideoOnly": bool(fmt.is_video_only),
                    }
                )
            return {
                "title": probed.get("title") or "",
                "qualities": qualities,
                "subtitles": probed.get("subtitles") or [],
            }
        except Exception as exc:
            log.debug(f"On-demand yt-dlp quality probe failed for {redact_url(url)}: {exc}")
            return None

    async def _probe_hls_details(
        self, url: str, *, headers: dict[str, str] | None = None, user_agent: str = ""
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Fetch and parse an HLS master playlist for video variants + subtitle tracks."""
        try:
            import re
            from urllib.parse import urljoin
            import m3u8

            text = await self._fetch_text_for_probe(url, headers=headers, user_agent=user_agent)
            if not text:
                return [], []
            playlist = m3u8.loads(text, uri=url)

            subtitles: list[dict[str, Any]] = []
            seen_subs: set[str] = set()
            for media in getattr(playlist, "media", []) or []:
                mtype = str(getattr(media, "type", "") or "").upper()
                if mtype not in ("SUBTITLES", "CLOSED-CAPTIONS"):
                    continue
                sub_uri = str(getattr(media, "uri", "") or "").strip()
                if not sub_uri:
                    continue
                abs_sub = sub_uri if sub_uri.startswith("http") else urljoin(url, sub_uri)
                if abs_sub in seen_subs:
                    continue
                seen_subs.add(abs_sub)
                lang = str(getattr(media, "language", "") or "und")
                label = str(getattr(media, "name", "") or lang)
                subtitles.append(
                    {
                        "lang": lang,
                        "label": label,
                        "url": abs_sub,
                        "format": "vtt" if ".vtt" in abs_sub.lower() else "hls",
                        "auto": False,
                    }
                )

            qualities: list[dict[str, Any]] = []
            if playlist.is_variant and playlist.playlists:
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
                            "url": pl.absolute_uri or urljoin(url, pl.uri or ""),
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
            return qualities, subtitles
        except Exception as e:
            log.debug(f"On-demand HLS quality probe failed for {redact_url(url)}: {e}")
            return [], []

    async def _probe_hls_qualities(self, url: str) -> list:
        """Backward-compatible wrapper returning HLS variants list."""
        qualities, _subs = await self._probe_hls_details(url)
        return qualities

    async def _probe_dash_details(
        self, url: str, *, headers: dict[str, str] | None = None, user_agent: str = ""
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Fetch and parse a DASH MPD manifest for video/audio variants + subtitle tracks."""
        try:
            import xml.etree.ElementTree as ET
            from urllib.parse import urljoin

            text = await self._fetch_text_for_probe(url, headers=headers, user_agent=user_agent)
            if not text:
                return [], []
            root = ET.fromstring(text)
            qualities: list[dict[str, Any]] = []
            subtitles: list[dict[str, Any]] = []
            seen_subs: set[str] = set()

            for elem in root.iter():
                if not elem.tag.endswith("AdaptationSet"):
                    continue
                mime = (elem.get("mimeType") or "").lower()
                ctype = (elem.get("contentType") or "").lower()
                lang = elem.get("lang") or "und"
                is_sub = (
                    ctype == "text"
                    or "vtt" in mime
                    or "ttml" in mime
                    or "srt" in mime
                    or mime.startswith("text/")
                )
                for rep in elem:
                    if not rep.tag.endswith("Representation"):
                        continue
                    rep_mime = (rep.get("mimeType") or mime).lower()
                    bw = int(rep.get("bandwidth") or 0)
                    bw_mbps = f"{bw / 1_000_000:.2f}" if bw else None
                    base_url_el = next(
                        (c for c in rep if c.tag.endswith("BaseURL") and c.text), None
                    )
                    rep_url = (
                        urljoin(url, (base_url_el.text or "").strip())
                        if base_url_el is not None
                        else url
                    )

                    if is_sub or "vtt" in rep_mime or "ttml" in rep_mime:
                        if rep_url not in seen_subs and base_url_el is not None:
                            seen_subs.add(rep_url)
                            fmt = (
                                "ttml"
                                if "ttml" in rep_mime
                                else ("srt" if "srt" in rep_mime else "vtt")
                            )
                            subtitles.append(
                                {
                                    "lang": lang,
                                    "label": rep.get("id") or lang,
                                    "url": rep_url,
                                    "format": fmt,
                                    "auto": False,
                                }
                            )
                        continue

                    h = int(rep.get("height") or 0)
                    is_audio = ctype == "audio" or "audio" in rep_mime
                    res = f"{h}p" if h else ("audio" if is_audio else "Source")
                    label = (
                        res
                        if h
                        else (
                            f"Audio ({lang})"
                            if is_audio
                            else (f"{bw_mbps} Mbps" if bw_mbps else "DASH")
                        )
                    )
                    qualities.append(
                        {
                            "url": url,
                            "manifestUrl": url,
                            "formatId": rep.get("id") or "",
                            "resolution": res,
                            "bandwidthMbps": bw_mbps,
                            "label": label,
                            "codec": rep.get("codecs") or "Unknown",
                            "fps": rep.get("frameRate") or "N/A",
                            "type": "DASH Audio" if is_audio else "DASH",
                            "isAudioOnly": is_audio,
                            "lang": lang,
                        }
                    )
            qualities.sort(
                key=lambda q: int(str(q.get("resolution", "0")).rstrip("p") or 0),
                reverse=True,
            )
            return qualities, subtitles
        except Exception as e:
            log.debug(f"On-demand DASH quality probe failed for {redact_url(url)}: {e}")
            return [], []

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
