"""
Spider Manager — Hardened aria2-compatible JSON-RPC 2.0 Server
Provides a local loopback JSON-RPC endpoint (default 127.0.0.1:6800/jsonrpc)
requiring a high-entropy Bearer secret, strict Host/Origin validation,
explicit CORS allowlisting, allowed-directory enforcement, and schema checks.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import secrets
from pathlib import Path
from typing import Any, Callable, Iterable, Optional
from urllib.parse import urlparse

from config.constants import DownloadState
from utils.file_utils import sanitize_filename
from utils.logger import get_logger
from utils.url_parser import extract_filename

log = get_logger(__name__)

MIN_RPC_SECRET_LENGTH = 16
MAX_BODY_BYTES = 4 * 1024 * 1024
MAX_BATCH_SIZE = 50
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_ALLOWED_URI_SCHEMES = frozenset({"http", "https", "ftp", "ftps", "magnet", "torrent", "ed2k"})

_STATE_TO_ARIA2 = {
    DownloadState.DOWNLOADING: "active",
    DownloadState.MERGING: "active",
    DownloadState.VERIFYING: "active",
    DownloadState.QUEUED: "waiting",
    DownloadState.PAUSED: "paused",
    DownloadState.COMPLETED: "complete",
    DownloadState.ERROR: "error",
    DownloadState.CANCELLED: "removed",
}


def generate_rpc_secret() -> str:
    """Generate a high-entropy URL-safe secret token."""
    return secrets.token_urlsafe(24)


def is_strong_rpc_secret(secret: str | None) -> bool:
    """Return True if ``secret`` is non-empty and meets minimum length/diversity."""
    if not isinstance(secret, str):
        return False
    s = secret.strip()
    if len(s) < MIN_RPC_SECRET_LENGTH:
        return False
    if len(set(s)) < 6:
        return False
    return True


def _is_int_strict(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _rpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


class Aria2RPCServer:
    """Async HTTP JSON-RPC 2.0 server backed by QueueManager."""

    def __init__(
        self,
        queue_manager,
        host: str = "127.0.0.1",
        port: int = 6800,
        secret: str = "",
        allowed_origins: Optional[Iterable[str]] = None,
        allowed_dirs: Optional[Iterable[str | Path]] = None,
        on_task_added: Optional[Callable[[Any], None]] = None,
    ):
        clean_host = (host or "127.0.0.1").strip()
        if clean_host not in _LOOPBACK_HOSTS:
            raise ValueError(f"Aria2RPCServer only allows loopback hosts, got {host!r}")

        self.queue_manager = queue_manager
        self.host = clean_host
        self.port = int(port)
        self.secret = (secret or "").strip()
        self.allowed_origins: frozenset[str] = frozenset(
            o.strip() for o in (allowed_origins or []) if isinstance(o, str) and o.strip()
        )
        self.allowed_dirs: tuple[Path, ...] = self._resolve_allowed_dirs(allowed_dirs)
        self.on_task_added = on_task_added
        self._server: Optional[asyncio.AbstractServer] = None
        self.running = False

    @staticmethod
    def _resolve_allowed_dirs(allowed_dirs: Optional[Iterable[str | Path]]) -> tuple[Path, ...]:
        if allowed_dirs is None:
            from config import settings as app_settings

            candidates: Iterable[str | Path] = [app_settings.get_download_directory()]
        else:
            candidates = allowed_dirs
        resolved: list[Path] = []
        for entry in candidates:
            raw = str(entry or "").strip()
            if not raw or "\x00" in raw:
                continue
            resolved.append(Path(raw).expanduser().resolve(strict=False))
        return tuple(resolved)

    async def start(self) -> None:
        if self.running:
            return
        if self.host not in _LOOPBACK_HOSTS:
            raise ValueError(f"Refusing to bind non-loopback host: {self.host!r}")
        if not is_strong_rpc_secret(self.secret):
            raise ValueError(
                f"Aria2RPCServer requires a high-entropy secret (at least {MIN_RPC_SECRET_LENGTH} chars)"
            )
        if not self.allowed_dirs:
            self.allowed_dirs = self._resolve_allowed_dirs(None)
        self._server = await asyncio.start_server(self._handle_connection, self.host, self.port)
        sockets = list(self._server.sockets or [])
        if sockets:
            self.port = int(sockets[0].getsockname()[1])
        self.running = True
        log.info("aria2 JSON-RPC server listening on http://%s:%d/jsonrpc", self.host, self.port)

    async def stop(self) -> None:
        self.running = False
        if self._server is not None:
            self._server.close()
            try:
                await self._server.wait_closed()
            except Exception:
                pass
            self._server = None

    def _is_valid_host_header(self, host_header: str) -> bool:
        raw = (host_header or "").strip().lower()
        if not raw:
            return False
        if raw.startswith("["):
            if "]" not in raw:
                return False
            hostname, rest = raw[1:].split("]", 1)
            port_part = rest[1:] if rest.startswith(":") else ""
        else:
            if ":" in raw:
                hostname, port_part = raw.rsplit(":", 1)
            else:
                hostname, port_part = raw, ""
        if hostname not in _LOOPBACK_HOSTS:
            return False
        if port_part and self.port > 0 and port_part != str(self.port):
            return False
        return True

    def _validate_origin(self, origin_header: Optional[str]) -> tuple[bool, Optional[str]]:
        if origin_header is None:
            return True, None
        origin = origin_header.strip()
        if not origin or origin.lower() == "null":
            return False, None
        if origin not in self.allowed_origins:
            return False, None
        return True, origin

    def _is_authorized(self, headers: dict[str, str]) -> bool:
        auth = (headers.get("authorization") or "").strip()
        if not auth:
            return False
        parts = auth.split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return False
        supplied = parts[1].strip()
        if not supplied:
            return False
        return hmac.compare_digest(supplied.encode("utf-8"), self.secret.encode("utf-8"))

    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        cors_origin: Optional[str] = None
        try:
            raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5.0)
        except Exception:
            writer.close()
            return

        try:
            head_text = raw_head.decode("utf-8", errors="replace")
            lines = head_text.split("\r\n")
            req_line = lines[0].split(" ")
            if len(req_line) < 2:
                await self._send_json(writer, 400, _rpc_error(None, -32600, "Malformed request"))
                return
            method = req_line[0].upper()
            target = req_line[1]

            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            if not self._is_valid_host_header(headers.get("host", "")):
                await self._send_json(writer, 403, {"error": "Forbidden host"})
                return

            origin_ok, cors_origin = self._validate_origin(headers.get("origin"))
            if not origin_ok:
                await self._send_json(writer, 403, {"error": "Untrusted origin"})
                return

            if method == "OPTIONS":
                await self._send_response(writer, 204, b"", cors_origin=cors_origin)
                return

            if method != "POST":
                await self._send_response(
                    writer,
                    405,
                    json.dumps({"error": "Method not allowed"}).encode("utf-8"),
                    cors_origin=cors_origin,
                    extra_headers={"Allow": "POST, OPTIONS"},
                )
                return

            parsed = urlparse(target)
            if parsed.path not in ("/jsonrpc", "/rpc", "/"):
                await self._send_json(writer, 404, {"error": "Not found"}, cors_origin=cors_origin)
                return

            if not self._is_authorized(headers):
                await self._send_json(
                    writer,
                    401,
                    _rpc_error(None, -32001, "Unauthorized"),
                    cors_origin=cors_origin,
                )
                return

            if "transfer-encoding" in headers:
                await self._send_json(
                    writer,
                    400,
                    _rpc_error(None, -32600, "Unsupported Transfer-Encoding"),
                    cors_origin=cors_origin,
                )
                return

            raw_len = headers.get("content-length")
            if raw_len is None:
                await self._send_json(
                    writer,
                    400,
                    _rpc_error(None, -32600, "Missing Content-Length"),
                    cors_origin=cors_origin,
                )
                return
            if not raw_len.isdigit():
                await self._send_json(
                    writer,
                    400,
                    _rpc_error(None, -32600, "Invalid Content-Length"),
                    cors_origin=cors_origin,
                )
                return
            content_len = int(raw_len)
            if content_len > MAX_BODY_BYTES:
                await self._send_json(
                    writer,
                    413,
                    {"error": "Payload too large"},
                    cors_origin=cors_origin,
                )
                return

            ctype = (headers.get("content-type") or "").split(";", 1)[0].strip().lower()
            if ctype and ctype not in ("application/json", "application/json-rpc"):
                await self._send_json(
                    writer,
                    415,
                    {"error": "Unsupported Media Type"},
                    cors_origin=cors_origin,
                )
                return

            body = (
                await asyncio.wait_for(reader.readexactly(content_len), timeout=5.0)
                if content_len > 0
                else b""
            )
            if not body:
                await self._send_json(
                    writer,
                    400,
                    _rpc_error(None, -32600, "Empty request body"),
                    cors_origin=cors_origin,
                )
                return

            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                await self._send_json(
                    writer,
                    400,
                    _rpc_error(None, -32700, f"Parse error: {exc}"),
                    cors_origin=cors_origin,
                )
                return

            if isinstance(payload, list):
                if not payload:
                    await self._send_json(
                        writer,
                        400,
                        _rpc_error(None, -32600, "Invalid Request: empty batch"),
                        cors_origin=cors_origin,
                    )
                    return
                if len(payload) > MAX_BATCH_SIZE:
                    await self._send_json(
                        writer,
                        400,
                        _rpc_error(None, -32600, f"Batch size exceeds limit ({MAX_BATCH_SIZE})"),
                        cors_origin=cors_origin,
                    )
                    return
                results = [await self._dispatch_one(item) for item in payload]
                await self._send_json(writer, 200, results, cors_origin=cors_origin)
            elif isinstance(payload, dict):
                res = await self._dispatch_one(payload)
                await self._send_json(writer, 200, res, cors_origin=cors_origin)
            else:
                await self._send_json(
                    writer,
                    400,
                    _rpc_error(None, -32600, "Invalid Request"),
                    cors_origin=cors_origin,
                )
        except Exception as exc:
            await self._send_json(
                writer,
                400,
                _rpc_error(None, -32700, str(exc)),
                cors_origin=cors_origin,
            )

    async def _send_response(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        body: bytes,
        content_type: str = "application/json; charset=utf-8",
        cors_origin: Optional[str] = None,
        extra_headers: Optional[dict[str, str]] = None,
    ) -> None:
        reason = {
            200: "OK",
            204: "No Content",
            400: "Bad Request",
            401: "Unauthorized",
            403: "Forbidden",
            404: "Not Found",
            405: "Method Not Allowed",
            413: "Payload Too Large",
            415: "Unsupported Media Type",
        }.get(status, "OK")
        header_lines = [
            f"HTTP/1.1 {status} {reason}",
            f"Content-Type: {content_type}",
            f"Content-Length: {len(body)}",
        ]
        if cors_origin:
            header_lines.extend(
                [
                    f"Access-Control-Allow-Origin: {cors_origin}",
                    "Vary: Origin",
                    "Access-Control-Allow-Methods: POST, OPTIONS",
                    "Access-Control-Allow-Headers: Content-Type, Authorization",
                ]
            )
        if extra_headers:
            for k, v in extra_headers.items():
                header_lines.append(f"{k}: {v}")
        header_lines.append("Connection: close")
        hdr = ("\r\n".join(header_lines) + "\r\n\r\n").encode("utf-8")
        writer.write(hdr + body)
        try:
            await writer.drain()
        finally:
            writer.close()

    async def _send_json(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        data: Any,
        cors_origin: Optional[str] = None,
    ) -> None:
        await self._send_response(
            writer,
            status,
            json.dumps(data).encode("utf-8"),
            cors_origin=cors_origin,
        )

    async def _dispatch_one(self, req: Any) -> dict[str, Any]:
        if not isinstance(req, dict):
            return _rpc_error(None, -32600, "Invalid Request")

        raw_id = req.get("id")
        if raw_id is not None and (
            isinstance(raw_id, (bool, dict, list)) or not isinstance(raw_id, (str, int, float))
        ):
            return _rpc_error(None, -32600, "Invalid Request: invalid id")
        req_id = raw_id

        if req.get("jsonrpc") != "2.0":
            return _rpc_error(req_id, -32600, "Invalid Request: jsonrpc must be '2.0'")

        raw_method = req.get("method")
        if not isinstance(raw_method, str) or not raw_method.strip():
            return _rpc_error(req_id, -32600, "Invalid Request: method must be a non-empty string")
        method = raw_method.strip()

        if "params" in req:
            raw_params = req["params"]
            if not isinstance(raw_params, list):
                return _rpc_error(req_id, -32602, "Invalid params: params must be an array")
            params = list(raw_params)
        else:
            params = []

        try:
            result = await self._invoke_method(method, params)
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except _RPCMethodNotFoundError as exc:
            return _rpc_error(req_id, -32601, str(exc))
        except KeyError as exc:
            return _rpc_error(req_id, 1, str(exc))
        except (ValueError, PermissionError, TypeError) as exc:
            return _rpc_error(req_id, -32602, str(exc))
        except Exception as exc:
            return _rpc_error(req_id, -32603, str(exc))

    def _validate_and_resolve_dir(self, raw_dir: Any) -> str:
        if not self.allowed_dirs:
            raise PermissionError("No allowed download directories are configured")

        if raw_dir is None or str(raw_dir).strip() == "":
            return str(self.allowed_dirs[0])

        raw_str = str(raw_dir).strip()
        if "\x00" in raw_str:
            raise ValueError("Invalid directory path")

        candidate = Path(raw_str).expanduser().resolve(strict=False)
        for root in self.allowed_dirs:
            try:
                if candidate == root or candidate.is_relative_to(root):
                    return str(candidate)
            except Exception:
                continue
        raise PermissionError(f"Requested directory {raw_str!r} is outside allowed directories")

    async def _invoke_method(self, method: str, params: list[Any]) -> Any:
        if method == "aria2.getVersion":
            if params:
                raise ValueError("aria2.getVersion takes no arguments")
            return {
                "version": "1.37.0",
                "enabledFeatures": [
                    "Async DNS",
                    "BitTorrent",
                    "GZip",
                    "HTTPS",
                    "Message Digest",
                    "FTP",
                    "eD2k",
                ],
            }

        if method == "aria2.getGlobalStat":
            if params:
                raise ValueError("aria2.getGlobalStat takes no arguments")
            stats = self.queue_manager.get_stats()
            return {
                "downloadSpeed": str(int(stats.get("total_speed", 0))),
                "uploadSpeed": "0",
                "numActive": str(int(stats.get("active", 0))),
                "numWaiting": str(int(stats.get("queued", 0))),
                "numStopped": str(int(stats.get("completed", 0)) + int(stats.get("failed", 0))),
                "numStoppedTotal": str(
                    int(stats.get("completed", 0)) + int(stats.get("failed", 0))
                ),
            }

        if method == "aria2.addUri":
            if len(params) < 1 or len(params) > 2:
                raise ValueError("aria2.addUri requires 1 or 2 parameters")
            uris = params[0]
            if not isinstance(uris, list) or not uris or len(uris) > 16:
                raise ValueError("uris must be a non-empty list of 1..16 URIs")
            if not all(isinstance(u, str) and u.strip() for u in uris):
                raise ValueError("All entries in uris must be non-empty strings")
            url = uris[0].strip()
            parsed_url = urlparse(url)
            if parsed_url.scheme.lower() not in _ALLOWED_URI_SCHEMES:
                raise ValueError(f"Unsupported URI scheme: {parsed_url.scheme!r}")

            opts: dict[str, Any] = {}
            if len(params) == 2:
                if not isinstance(params[1], dict):
                    raise ValueError("aria2.addUri options must be an object")
                opts = params[1]

            explicit_dir = opts.get("dir")
            save_dir = self._validate_and_resolve_dir(explicit_dir)
            filename = sanitize_filename(
                str(opts.get("out") or extract_filename(url) or "download")
            )
            headers: dict[str, str] = {}
            raw_headers = opts.get("header") or []
            if isinstance(raw_headers, str):
                raw_headers = [raw_headers]
            elif not isinstance(raw_headers, list):
                raise ValueError("header option must be a string or list of strings")
            for hline in raw_headers:
                if ":" in str(hline):
                    hk, hv = str(hline).split(":", 1)
                    headers[hk.strip()] = hv.strip()
            referer = str(opts.get("referer") or "")

            task = self.queue_manager.create_task(
                url=url,
                filename=filename,
                save_path=save_dir,
                referrer=referer,
                headers=headers,
            )
            # Re-verify task.save_path if auto-categorization adjusted it
            task.save_path = self._validate_and_resolve_dir(
                save_dir if explicit_dir is not None else task.save_path
            )
            await self.queue_manager.add(task)
            if self.on_task_added:
                self.on_task_added(task)
            return task.id

        if method in ("aria2.pause", "aria2.forcePause"):
            gid = self._require_gid(params, method)
            await self.queue_manager.pause(gid)
            return gid

        if method == "aria2.unpause":
            gid = self._require_gid(params, method)
            await self.queue_manager.resume(gid)
            return gid

        if method in ("aria2.remove", "aria2.forceRemove"):
            gid = self._require_gid(params, method)
            await self.queue_manager.cancel(gid)
            return gid

        if method == "aria2.removeDownloadResult":
            gid = self._require_gid(params, method)
            self.queue_manager.remove(gid)
            return "OK"

        if method == "aria2.pauseAll":
            if params:
                raise ValueError("aria2.pauseAll takes no arguments")
            await self.queue_manager.pause_all()
            return "OK"

        if method == "aria2.unpauseAll":
            if params:
                raise ValueError("aria2.unpauseAll takes no arguments")
            await self.queue_manager.resume_all()
            return "OK"

        if method == "aria2.tellStatus":
            gid = self._require_gid(params, method)
            task = self.queue_manager._find(gid)
            if task is None:
                raise KeyError(f"GID {gid} is not found")
            return self._task_to_aria2(task)

        if method == "aria2.tellActive":
            if params:
                raise ValueError("aria2.tellActive takes no arguments")
            return [self._task_to_aria2(t) for t in self.queue_manager._active.values()]

        if method in ("aria2.tellWaiting", "aria2.tellStopped"):
            if len(params) > 2:
                raise ValueError(f"{method} accepts at most 2 parameters (offset, num)")
            offset = 0
            num = 100
            if len(params) >= 1:
                if not _is_int_strict(params[0]) or params[0] < 0:
                    raise ValueError("offset must be a non-negative integer")
                offset = params[0]
            if len(params) == 2:
                if not _is_int_strict(params[1]) or params[1] < 1 or params[1] > 1000:
                    raise ValueError("num must be an integer between 1 and 1000")
                num = params[1]
            src = (
                self.queue_manager._queue
                if method == "aria2.tellWaiting"
                else self.queue_manager._completed
            )
            items = list(src)[offset : offset + num]
            return [self._task_to_aria2(t) for t in items]

        if method == "system.multicall":
            if len(params) != 1 or not isinstance(params[0], list):
                raise ValueError("system.multicall requires a single array of call objects")
            calls = params[0]
            if not calls:
                raise ValueError("system.multicall calls array must not be empty")
            if len(calls) > MAX_BATCH_SIZE:
                raise ValueError(f"system.multicall exceeds max calls ({MAX_BATCH_SIZE})")
            out: list[Any] = []
            for call in calls:
                if not isinstance(call, dict):
                    out.append({"faultCode": -32600, "faultString": "Invalid call entry"})
                    continue
                m = call.get("methodName")
                if not isinstance(m, str) or not m.strip():
                    out.append({"faultCode": -32600, "faultString": "Missing methodName"})
                    continue
                m = m.strip()
                if m == "system.multicall":
                    out.append({"faultCode": -32600, "faultString": "Nested multicall disallowed"})
                    continue
                if "params" in call:
                    if not isinstance(call["params"], list):
                        out.append({"faultCode": -32602, "faultString": "params must be an array"})
                        continue
                    p = list(call["params"])
                else:
                    p = []
                try:
                    out.append([await self._invoke_method(m, p)])
                except _RPCMethodNotFoundError as exc:
                    out.append({"faultCode": -32601, "faultString": str(exc)})
                except KeyError as exc:
                    out.append({"faultCode": 1, "faultString": str(exc)})
                except (ValueError, PermissionError, TypeError) as exc:
                    out.append({"faultCode": -32602, "faultString": str(exc)})
                except Exception as exc:
                    out.append({"faultCode": -32603, "faultString": str(exc)})
            return out

        raise _RPCMethodNotFoundError(f"Method not found: {method}")

    @staticmethod
    def _require_gid(params: list[Any], method: str) -> str:
        if len(params) != 1 or not isinstance(params[0], str) or not params[0].strip():
            raise ValueError(f"{method} requires a single non-empty string GID")
        return params[0].strip()

    @staticmethod
    def _task_to_aria2(task) -> dict:
        return {
            "gid": task.id,
            "status": _STATE_TO_ARIA2.get(task.state, "waiting"),
            "totalLength": str(int(task.total_size or 0)),
            "completedLength": str(int(task.downloaded or 0)),
            "uploadLength": str(int(getattr(task, "torrent_uploaded", 0) or 0)),
            "downloadSpeed": str(int(task.speed or 0)),
            "uploadSpeed": str(int(getattr(task, "torrent_upload_rate", 0) or 0)),
            "dir": task.save_path,
            "files": [
                {
                    "index": "1",
                    "path": task.full_path,
                    "length": str(int(task.total_size or 0)),
                    "completedLength": str(int(task.downloaded or 0)),
                    "selected": "true",
                    "uris": [{"uri": task.url, "status": "used"}],
                }
            ],
            "errorMessage": task.error or "",
        }


class _RPCMethodNotFoundError(Exception):
    pass
