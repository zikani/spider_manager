"""
Spider Manager — aria2-compatible JSON-RPC 2.0 Server
Provides a lightweight local JSON-RPC endpoint (default 127.0.0.1:6800/jsonrpc)
compatible with aria2 clients (Ghost Downloader / Motrix / browser RPC tools).
"""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlparse

from config.constants import DownloadState
from utils.file_utils import sanitize_filename
from utils.logger import get_logger
from utils.url_parser import extract_filename

log = get_logger(__name__)

_STATE_TO_ARIA2 = {
    DownloadState.DOWNLOADING: "active",
    DownloadState.MERGING: "active",
    DownloadState.QUEUED: "waiting",
    DownloadState.PAUSED: "paused",
    DownloadState.COMPLETED: "complete",
    DownloadState.ERROR: "error",
    DownloadState.CANCELLED: "removed",
}


class Aria2RPCServer:
    """Async HTTP JSON-RPC 2.0 server backed by QueueManager."""

    def __init__(
        self,
        queue_manager,
        host: str = "127.0.0.1",
        port: int = 6800,
        secret: str = "",
        on_task_added: Optional[Callable[[Any], None]] = None,
    ):
        self.queue_manager = queue_manager
        self.host = host
        self.port = int(port)
        self.secret = secret or ""
        self.on_task_added = on_task_added
        self._server: Optional[asyncio.AbstractServer] = None
        self.running = False

    async def start(self) -> None:
        if self.running:
            return
        self._server = await asyncio.start_server(self._handle_connection, self.host, self.port)
        sockets = self._server.sockets or []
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

    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5.0)
        except Exception:
            writer.close()
            return

        try:
            head_text = raw_head.decode("utf-8", errors="replace")
            lines = head_text.split("\r\n")
            req_line = lines[0].split(" ", 2)
            method = req_line[0].upper() if req_line else "GET"
            target = req_line[1] if len(req_line) > 1 else "/"

            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            if method == "OPTIONS":
                await self._send_response(writer, 204, b"")
                return

            content_len = int(headers.get("content-length", "0") or 0)
            body = b""
            if content_len > 0:
                if content_len > 4 * 1024 * 1024:
                    await self._send_json(writer, 413, {"error": "Payload too large"})
                    return
                body = await asyncio.wait_for(reader.readexactly(content_len), timeout=5.0)

            parsed = urlparse(target)
            if parsed.path not in ("/jsonrpc", "/rpc", "/"):
                await self._send_json(writer, 404, {"error": "Not found"})
                return

            if method == "GET":
                qs = parse_qs(parsed.query)
                rpc_method = (qs.get("method") or [""])[0]
                rpc_id = (qs.get("id") or ["1"])[0]
                raw_params = (qs.get("params") or ["W10="])[0]
                try:
                    params = json.loads(base64.b64decode(raw_params).decode("utf-8"))
                except Exception:
                    params = []
                payload: Any = {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "method": rpc_method,
                    "params": params,
                }
            else:
                payload = json.loads(body.decode("utf-8")) if body else {}

            if isinstance(payload, list):
                results = [await self._dispatch_one(item) for item in payload]
                await self._send_json(writer, 200, results)
            else:
                res = await self._dispatch_one(payload)
                await self._send_json(writer, 200, res)
        except Exception as exc:
            await self._send_json(
                writer,
                400,
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}},
            )

    async def _send_response(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        body: bytes,
        content_type: str = "application/json; charset=utf-8",
    ) -> None:
        reason = {
            200: "OK",
            204: "No Content",
            400: "Bad Request",
            404: "Not Found",
            413: "Too Large",
        }.get(status, "OK")
        hdr = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Access-Control-Allow-Origin: *\r\n"
            "Access-Control-Allow-Methods: GET, POST, OPTIONS\r\n"
            "Access-Control-Allow-Headers: Content-Type, Authorization\r\n"
            "Connection: close\r\n\r\n"
        ).encode("utf-8")
        writer.write(hdr + body)
        try:
            await writer.drain()
        finally:
            writer.close()

    async def _send_json(self, writer: asyncio.StreamWriter, status: int, data: Any) -> None:
        await self._send_response(writer, status, json.dumps(data).encode("utf-8"))

    async def _dispatch_one(self, req: Any) -> dict:
        if not isinstance(req, dict):
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request"},
            }
        req_id = req.get("id")
        method = str(req.get("method") or "")
        params = list(req.get("params") or [])

        if self.secret and method != "system.multicall":
            expected_tok = f"token:{self.secret}"
            if not params or params[0] != expected_tok:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": 1, "message": "Unauthorized"},
                }
            params = params[1:]

        try:
            result = await self._invoke_method(method, params)
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except KeyError as exc:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": 1, "message": str(exc)}}
        except Exception as exc:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": str(exc)}}

    async def _invoke_method(self, method: str, params: list[Any]) -> Any:
        if method == "aria2.getVersion":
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
            uris = params[0] if params else []
            if not uris or not isinstance(uris, list):
                raise ValueError("uris must be a non-empty list")
            url = str(uris[0]).strip()
            opts = params[1] if len(params) > 1 and isinstance(params[1], dict) else {}

            from config import settings as app_settings

            save_dir = str(opts.get("dir") or app_settings.get_download_directory())
            filename = sanitize_filename(
                str(opts.get("out") or extract_filename(url) or "download")
            )
            headers: dict[str, str] = {}
            raw_headers = opts.get("header") or []
            if isinstance(raw_headers, str):
                raw_headers = [raw_headers]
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
            await self.queue_manager.add(task)
            if self.on_task_added:
                self.on_task_added(task)
            return task.id

        if method in ("aria2.pause", "aria2.forcePause"):
            gid = str(params[0])
            await self.queue_manager.pause(gid)
            return gid

        if method == "aria2.unpause":
            gid = str(params[0])
            await self.queue_manager.resume(gid)
            return gid

        if method in ("aria2.remove", "aria2.forceRemove"):
            gid = str(params[0])
            await self.queue_manager.cancel(gid)
            return gid

        if method == "aria2.removeDownloadResult":
            gid = str(params[0])
            self.queue_manager.remove(gid)
            return "OK"

        if method == "aria2.pauseAll":
            await self.queue_manager.pause_all()
            return "OK"

        if method == "aria2.unpauseAll":
            await self.queue_manager.resume_all()
            return "OK"

        if method == "aria2.tellStatus":
            gid = str(params[0])
            task = self.queue_manager._find(gid)
            if task is None:
                raise KeyError(f"GID {gid} is not found")
            return self._task_to_aria2(task)

        if method == "aria2.tellActive":
            return [self._task_to_aria2(t) for t in self.queue_manager._active.values()]

        if method == "aria2.tellWaiting":
            offset = int(params[0]) if len(params) > 0 else 0
            num = int(params[1]) if len(params) > 1 else 100
            items = list(self.queue_manager._queue)[offset : offset + num]
            return [self._task_to_aria2(t) for t in items]

        if method == "aria2.tellStopped":
            offset = int(params[0]) if len(params) > 0 else 0
            num = int(params[1]) if len(params) > 1 else 100
            items = list(self.queue_manager._completed)[offset : offset + num]
            return [self._task_to_aria2(t) for t in items]

        if method == "system.multicall":
            calls = params[0] if params else []
            out = []
            for call in calls:
                m = call.get("methodName", "")
                p = list(call.get("params") or [])
                if self.secret:
                    tok = f"token:{self.secret}"
                    if not p or p[0] != tok:
                        out.append({"faultCode": 1, "faultString": "Unauthorized"})
                        continue
                    p = p[1:]
                try:
                    out.append([await self._invoke_method(m, p)])
                except Exception as exc:
                    out.append({"faultCode": -32602, "faultString": str(exc)})
            return out

        raise ValueError(f"Unsupported method: {method}")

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
