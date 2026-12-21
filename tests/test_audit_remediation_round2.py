"""
Regression tests covering SM-10 through SM-14 from audit_fix.md (13 Dec 2026).
"""

import asyncio
import base64
import hashlib
import json
import os
import shutil
import subprocess
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import web

from config.constants import DownloadState
from core.download_engine import (
    AuthenticationRequiredError,
    DownloadEngine,
    DownloadTask,
)
from core.github_adapter import (
    GitHubAdapterError,
    build_github_headers,
    classify_github_http_error,
    classify_github_url,
    parse_lfs_pointer,
    resolve_lfs_download,
)
from core.history_manager import HistoryEntry, HistoryManager
from core.protocol_handler import (
    SandboxResourceError,
    is_sandbox_url,
    normalize_url,
)
from plugins.browser_extension import (
    MAX_BLOB_CHUNK_BYTES,
    MAX_BLOB_TOTAL_BYTES,
    BrowserExtensionPlugin,
    ExtensionIPCHandler,
)
from utils.logger import _RedactingFormatter
from utils.persistence import task_to_dict
from utils.security import (
    format_cookie_header,
    redact_ipc_message,
    select_cookies_for_url,
)


def _run_coro(coro):
    return asyncio.run(coro)


class _DummyQueue:
    def __init__(self):
        self.created = []
        self.added = []

    def create_task(self, **kwargs):
        task = DownloadTask(
            id=f"task-{len(self.created) + 1}",
            url=kwargs.get("url", ""),
            filename=kwargs.get("filename", "download"),
            save_path=kwargs.get("save_path", "/tmp"),
            referrer=kwargs.get("referrer", ""),
            headers=kwargs.get("headers") or {},
        )
        self.created.append(task)
        return task

    async def add(self, task):
        self.added.append(task)


# ──────────────────────────────────────────────────────────────────────────────
# SM-13: Credential isolation, cross-origin redirects & secret redaction
# ──────────────────────────────────────────────────────────────────────────────


def test_rfc6265_cookie_scoping_and_specificity():
    cookies = [
        {
            "name": "hostonly",
            "value": "v_host",
            "domain": "api.example.com",
            "path": "/",
            "hostOnly": True,
            "secure": True,
        },
        {
            "name": "wildcard",
            "value": "v_sub",
            "domain": ".example.com",
            "path": "/",
            "secure": False,
        },
        {"name": "other", "value": "v_evil", "domain": "evil.com", "path": "/", "secure": False},
        {
            "name": "expired",
            "value": "v_exp",
            "domain": "example.com",
            "path": "/",
            "expirationDate": 1000,
        },
        {"name": "pref", "value": "root", "domain": "example.com", "path": "/"},
        {"name": "pref", "value": "app", "domain": "example.com", "path": "/app"},
        {"name": "badpath", "value": "no", "domain": "example.com", "path": "/app"},
    ]

    # Exact hostOver match over HTTPS includes /app specificity and skips evil/expired/http-only mismatches
    matched_https = select_cookies_for_url(
        cookies, "https://api.example.com/app/file.zip", now=2000.0
    )
    names_vals = {c["name"]: c["value"] for c in matched_https}
    assert names_vals["hostonly"] == "v_host"
    assert names_vals["wildcard"] == "v_sub"
    assert "other" not in names_vals
    assert "expired" not in names_vals

    # hostOnly must NOT leak to sibling subdomain; secure must NOT be sent over http://
    matched_sibling_http = select_cookies_for_url(
        cookies, "http://cdn.example.com/app/file.zip", now=2000.0
    )
    sib_names = {c["name"]: c["value"] for c in matched_sibling_http}
    assert "hostonly" not in sib_names
    assert sib_names["wildcard"] == "v_sub"

    # Path prefix boundary: /application MUST NOT match cookie path=/app
    matched_boundary = select_cookies_for_url(
        cookies, "https://example.com/application/report.pdf", now=2000.0
    )
    assert all(c["name"] != "badpath" for c in matched_boundary)
    # Specificity: more specific path wins when both match /app/sub
    header = format_cookie_header(cookies, "https://example.com/app/sub", now=2000.0)
    assert "pref=app" in header and "pref=root" not in header


def test_cross_origin_redirect_strips_credentials_and_rescopes_cookies(tmp_path):
    async def scenario():
        cdn_received = []
        origin_received = []

        async def handle_cdn(request):
            cdn_received.append(dict(request.headers))
            return web.Response(
                body=b"CDN_PAYLOAD_BYTES",
                headers={"Content-Length": "17", "Accept-Ranges": "bytes"},
            )

        cdn_app = web.Application()
        cdn_app.router.add_get("/asset.bin", handle_cdn)
        cdn_runner = web.AppRunner(cdn_app)
        await cdn_runner.setup()
        cdn_site = web.TCPSite(cdn_runner, "127.0.0.1", 0)
        await cdn_site.start()
        cdn_port = cdn_site._server.sockets[0].getsockname()[1]

        async def handle_origin(request):
            origin_received.append(dict(request.headers))
            raise web.HTTPFound(location=f"http://127.0.0.1:{cdn_port}/asset.bin")

        origin_app = web.Application()
        origin_app.router.add_get("/protected.bin", handle_origin)
        origin_runner = web.AppRunner(origin_app)
        await origin_runner.setup()
        origin_site = web.TCPSite(origin_runner, "127.0.0.1", 0)
        await origin_site.start()
        origin_port = origin_site._server.sockets[0].getsockname()[1]

        engine = DownloadEngine()
        try:
            task = DownloadTask(
                id="redirect-test-1",
                url=f"http://127.0.0.1:{origin_port}/protected.bin",
                filename="asset.bin",
                save_path=str(tmp_path),
                headers={"Authorization": "Bearer super_secret_token", "User-Agent": "TestUA/1.0"},
                cookie_records=[
                    {
                        "name": "origin_sess",
                        "value": "secret_sess_1",
                        "domain": "127.0.0.1",
                        "path": "/protected.bin",
                    },
                    {
                        "name": "cdn_tok",
                        "value": "cdn_ok",
                        "domain": "127.0.0.1",
                        "path": "/asset.bin",
                    },
                ],
            )
            await engine.start(task)
            assert task.state == DownloadState.COMPLETED
            assert (tmp_path / "asset.bin").read_bytes() == b"CDN_PAYLOAD_BYTES"

            assert len(origin_received) >= 1
            assert origin_received[0].get("Authorization") == "Bearer super_secret_token"
            assert "origin_sess=secret_sess_1" in origin_received[0].get("Cookie", "")

            assert len(cdn_received) >= 1
            for hdrs in cdn_received:
                assert "Authorization" not in hdrs
                assert "origin_sess" not in hdrs.get("Cookie", "")
                assert "cdn_tok=cdn_ok" in hdrs.get("Cookie", "")
        finally:
            await engine.close()
            await origin_runner.cleanup()
            await cdn_runner.cleanup()

    _run_coro(scenario())


def test_secret_redaction_across_logs_persistence_history_and_ipc(tmp_path):
    secret_url = "https://alice:hunter2@files.example.com/doc.pdf?X-Amz-Signature=sig123456&token=tok999&keep=yes"
    task = DownloadTask(
        id="redact-test-1",
        url=secret_url,
        filename="doc.pdf",
        save_path=str(tmp_path),
        referrer="https://portal.example.com/?access_token=ref_tok_888",
        headers={
            "Authorization": "Bearer top_secret_jwt",
            "Cookie": "sessionid=supersecretcookie",
            "User-Agent": "Spider/2.0",
        },
        error="HTTP failure with Cookie: sessionid=supersecretcookie and https://u:pw@host/x?sig=abc",
    )

    # 1. Task headers in memory must stay intact, while serialized queue JSON must redact
    serialized = task_to_dict(task)
    dump = json.dumps(serialized)
    assert "hunter2" not in dump
    assert "sig123456" not in dump
    assert "tok999" not in dump
    assert "ref_tok_888" not in dump
    assert "top_secret_jwt" not in dump
    assert "supersecretcookie" not in dump
    assert task.headers["Authorization"] == "Bearer top_secret_jwt"

    # 2. Redacting log formatter
    import logging

    fmt = _RedactingFormatter("%(message)s")
    rec = logging.LogRecord(
        "test", logging.INFO, "", 0, "Cookie: s=xyz Bearer abc123 %s", (secret_url,), None
    )
    rendered = fmt.format(rec)
    assert "xyz" not in rendered
    assert "abc123" not in rendered
    assert "hunter2" not in rendered
    assert "sig123456" not in rendered

    # 3. History DB + CSV/JSON exports redact secrets
    async def check_history():
        from dataclasses import asdict

        db_path = tmp_path / "history.db"
        hm = HistoryManager(db_path=str(db_path))
        try:
            hist_entry = HistoryEntry(
                id="hist-redact-1",
                url=secret_url,
                filename="doc.pdf",
                save_path=str(tmp_path),
                total_size=100,
                downloaded=100,
                state="completed",
                category="Documents",
                download_mode="direct",
                speed=0.0,
                peak_speed=0.0,
                eta=0,
                error=task.error,
                retry_count=0,
                created_at=1000.0,
                started_at=1001.0,
                completed_at=1002.0,
                tags=[],
                referrer=task.referrer,
                headers=dict(task.headers),
            )
            await hm.add_entry(hist_entry)
            entries = await hm.get_all_entries()
            assert len(entries) == 1
            entry_blob = json.dumps(asdict(entries[0]))
            for secret in (
                "hunter2",
                "sig123456",
                "tok999",
                "top_secret_jwt",
                "supersecretcookie",
                "ref_tok_888",
            ):
                assert secret not in entry_blob

            csv_path = tmp_path / "hist.csv"
            json_path = tmp_path / "hist.json"
            hm.export_to_csv(str(csv_path))
            hm.export_to_json(str(json_path))
            for exported in (
                csv_path.read_text(encoding="utf-8"),
                json_path.read_text(encoding="utf-8"),
            ):
                for secret in (
                    "hunter2",
                    "sig123456",
                    "tok999",
                    "top_secret_jwt",
                    "supersecretcookie",
                ):
                    assert secret not in exported
        finally:
            await hm.close()

    _run_coro(check_history())

    # 4. IPC log summary redacts raw cookie values & signed tokens
    ipc_summary = redact_ipc_message(
        {
            "url": secret_url,
            "cookieString": "session=raw_secret_val",
            "cookies": [
                {"name": "session", "value": "raw_secret_val", "domain": "files.example.com"}
            ],
            "requestHeaders": {"Authorization": "Bearer raw_bearer_val"},
            "data": "A" * 5000,
        }
    )
    assert "raw_secret_val" not in ipc_summary
    assert "raw_bearer_val" not in ipc_summary
    assert "hunter2" not in ipc_summary


def test_ipc_drops_response_headers_and_scopes_cookies_by_origin(tmp_path):
    captured = []
    handler = ExtensionIPCHandler(
        _DummyQueue(),
        dialog_callback=lambda info: captured.append(info),
        staging_dir=str(tmp_path),
    )

    msg = {
        "type": "DOWNLOAD",
        "url": "https://cdn.example.com/private/report.pdf",
        "filename": "report.pdf",
        "requestHeaders": {
            "User-Agent": "Chrome/125",
            "response-set-cookie": "spoof=bad",
            "response-status": "200",
        },
        "responseHeaders": {"set-cookie": "evil=1"},
        "cookies": [
            {
                "name": "cdn_ok",
                "value": "123",
                "domain": "cdn.example.com",
                "path": "/private",
                "secure": True,
            },
            {
                "name": "chatgpt_sess",
                "value": "leak",
                "domain": "chatgpt.com",
                "path": "/",
                "secure": True,
            },
        ],
    }

    async def send():
        reader = asyncio.StreamReader()
        reader.feed_data(json.dumps(msg).encode("utf-8"))
        reader.feed_eof()
        written = bytearray()

        class _Writer:
            def write(self, b):
                written.extend(b)

            async def drain(self):
                pass

            def close(self):
                pass

            async def wait_closed(self):
                pass

        await handler.handle_client(reader, _Writer())
        await asyncio.sleep(0)
        return json.loads(written.decode("utf-8"))

    resp = _run_coro(send())
    assert resp["status"] == "received"
    assert len(captured) == 1
    info = captured[0]
    assert "cdn_ok=123" in info["headers"]["Cookie"]
    assert "chatgpt_sess" not in info["headers"]["Cookie"]
    assert not any(k.lower().startswith("response-") for k in info["headers"])
    assert len(info["cookie_records"]) == 1
    assert info["cookie_records"][0]["name"] == "cdn_ok"


# ──────────────────────────────────────────────────────────────────────────────
# SM-11: ChatGPT sandbox: rejection & fast 401 auth failure
# ──────────────────────────────────────────────────────────────────────────────


def test_sandbox_url_rejected_early_across_layers(tmp_path):
    sb_url = "sandbox:/mnt/data/example.pdf"
    assert is_sandbox_url(sb_url)
    assert is_sandbox_url("  SANDBOX:/mnt/data/report.csv ")

    with pytest.raises(SandboxResourceError):
        normalize_url(sb_url)

    assert BrowserExtensionPlugin().can_handle(sb_url) is False

    # IPC handler rejects cleanly without scheduling download
    captured = []
    handler = ExtensionIPCHandler(
        _DummyQueue(),
        dialog_callback=lambda info: captured.append(info),
        staging_dir=str(tmp_path),
    )

    async def send_sb():
        reader = asyncio.StreamReader()
        reader.feed_data(json.dumps({"type": "DOWNLOAD", "url": sb_url}).encode("utf-8"))
        reader.feed_eof()
        out = bytearray()

        class _W:
            def write(self, b):
                out.extend(b)

            async def drain(self):
                pass

            def close(self):
                pass

            async def wait_closed(self):
                pass

        await handler.handle_client(reader, _W())
        await asyncio.sleep(0)
        return json.loads(out.decode("utf-8"))

    ipc_resp = _run_coro(send_sb())
    assert ipc_resp["status"] == "rejected"
    assert ipc_resp["retryable"] is False
    assert "sandbox" in ipc_resp["error"].lower()
    assert "sandbox:" in ipc_resp["message"].lower()
    assert captured == []

    # Engine probe & start reject with zero network calls
    engine = DownloadEngine()

    async def check_engine():
        try:
            with patch("aiohttp.ClientSession.request") as mock_req:
                with pytest.raises(SandboxResourceError):
                    await engine.probe(sb_url)
                mock_req.assert_not_called()

            task = DownloadTask(
                id="sb-1", url=sb_url, filename="example.pdf", save_path=str(tmp_path)
            )
            await engine.start(task)
            assert task.state == DownloadState.ERROR
            assert "sandbox" in task.error.lower()
        finally:
            await engine.close()

    _run_coro(check_engine())


def test_http_401_fails_fast_without_retries(tmp_path):
    async def scenario():
        hits = 0

        async def handle_401(_req):
            nonlocal hits
            hits += 1
            return web.Response(status=401, text="Authentication required")

        app = web.Application()
        app.router.add_get("/secret.bin", handle_401)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        engine = DownloadEngine()
        try:
            with pytest.raises(AuthenticationRequiredError):
                await engine.probe(f"http://127.0.0.1:{port}/secret.bin")
            assert hits == 1

            hits = 0
            task = DownloadTask(
                id="auth-401-1",
                url=f"http://127.0.0.1:{port}/secret.bin",
                filename="secret.bin",
                save_path=str(tmp_path),
                segments=[],
            )
            await engine.start(task)
            assert task.state == DownloadState.ERROR
            assert "401" in task.error or "authentication" in task.error.lower()
            assert hits <= 2
        finally:
            await engine.close()
            await runner.cleanup()

    _run_coro(scenario())


# ──────────────────────────────────────────────────────────────────────────────
# SM-12: Optional GitHub provider adapter & LFS Batch resolution
# ──────────────────────────────────────────────────────────────────────────────


def test_github_url_classification_and_token_origin_isolation():
    blob = classify_github_url(
        "https://github.com/octocat/Hello-World/blob/feature%2Ftest/docs/My%20Spec%231.pdf"
    )
    assert blob is not None
    assert blob.kind == "blob"
    assert blob.is_direct_downloadable is True
    assert (
        blob.resolved_url
        == "https://raw.githubusercontent.com/octocat/Hello-World/feature%2Ftest/docs/My%20Spec%231.pdf"
    )
    assert blob.suggested_filename == "My Spec#1.pdf"

    tree = classify_github_url("https://github.com/octocat/Hello-World/tree/main/src")
    assert tree is not None
    assert tree.kind == "tree"
    assert tree.is_direct_downloadable is False
    assert tree.suggestion_url == "https://github.com/octocat/Hello-World/archive/main.zip"

    repo = classify_github_url("https://github.com/octocat/Hello-World")
    assert repo is not None
    assert repo.kind == "repo"
    assert repo.is_direct_downloadable is False
    assert repo.suggestion_url == "https://github.com/octocat/Hello-World/archive/HEAD.zip"

    rel = classify_github_url(
        "https://github.com/octocat/Hello-World/releases/download/v1.0/app.zip"
    )
    assert rel is not None
    assert rel.kind == "release_asset"
    assert rel.suggested_filename == "app.zip"

    # Least-privilege token isolation across origin hops
    hdrs = build_github_headers(
        {"Authorization": "Bearer ghp_testtoken123", "User-Agent": "Spider/2.0"},
        "https://raw.githubusercontent.com/octocat/Hello-World/main/file.bin",
    )
    assert hdrs.get("Authorization") == "Bearer ghp_testtoken123"

    cdn_hdrs = build_github_headers(
        hdrs,
        "https://objects.githubusercontent.com/github-production-release-asset/123?X-Amz-Signature=ok",
    )
    assert "Authorization" not in cdn_hdrs

    err_rate = classify_github_http_error(
        403,
        {"X-RateLimit-Remaining": "0"},
        "rate limit exceeded",
        "https://api.github.com/repos/a/b",
    )
    assert isinstance(err_rate, GitHubAdapterError)
    assert err_rate.code == "github_rate_limited"

    err_401 = classify_github_http_error(401, {}, "Bad credentials", "https://github.com/a/b")
    assert isinstance(err_401, GitHubAdapterError)
    assert err_401.code == "github_auth_required"


def test_github_lfs_resolution_and_failure_cleanup(tmp_path):
    real_payload = b"REAL_LFS_BINARY_CONTENT_" * 400
    real_sha = hashlib.sha256(real_payload).hexdigest()
    pointer_text = (
        "version https://git-lfs.github.com/spec/v1\n"
        f"oid sha256:{real_sha}\n"
        f"size {len(real_payload)}\n"
    ).encode("utf-8")

    parsed = parse_lfs_pointer(pointer_text)
    assert parsed == {"oid": real_sha, "size": len(real_payload)}

    async def scenario():
        lfs_fail_mode = False

        async def handle_lfs_batch(request):
            if lfs_fail_mode:
                return web.Response(status=404, text="Not Found")
            port = request.url.port
            return web.json_response(
                {
                    "transfer": "basic",
                    "objects": [
                        {
                            "oid": real_sha,
                            "size": len(real_payload),
                            "actions": {
                                "download": {
                                    "href": f"http://127.0.0.1:{port}/lfs-object/{real_sha}",
                                    "header": {"X-LFS-Token": "scoped_temp"},
                                }
                            },
                        }
                    ],
                }
            )

        async def handle_pointer(request):
            return web.Response(
                body=pointer_text,
                headers={"Content-Length": str(len(pointer_text)), "Accept-Ranges": "bytes"},
            )

        async def handle_lfs_obj(request):
            return web.Response(
                body=real_payload,
                headers={"Content-Length": str(len(real_payload)), "Accept-Ranges": "bytes"},
            )

        app = web.Application()
        app.router.add_get("/pointer/model.bin", handle_pointer)
        app.router.add_post("/octo/repo.git/info/lfs/objects/batch", handle_lfs_batch)
        app.router.add_get(f"/lfs-object/{real_sha}", handle_lfs_obj)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        engine = DownloadEngine()
        try:

            async def _local_lfs_resolver(
                session, *, owner="", repo="", oid="", size=0, headers=None, proxy=None, web_host=""
            ):
                return await resolve_lfs_download(
                    session,
                    owner="octo",
                    repo="repo",
                    oid=oid,
                    size=size,
                    headers=headers,
                    proxy=proxy,
                    web_host=f"http://127.0.0.1:{port}",
                )

            with patch(
                "core.download_engine.resolve_lfs_download", side_effect=_local_lfs_resolver
            ):
                # 1. Success path: pointer resolved and replaced with verified real binary
                ok_task = DownloadTask(
                    id="lfs-ok-1",
                    url=f"http://127.0.0.1:{port}/pointer/model.bin",
                    original_url="https://github.com/octo/repo/blob/main/model.bin",
                    filename="model.bin",
                    save_path=str(tmp_path),
                )
                await engine.start(ok_task)
                assert ok_task.state == DownloadState.COMPLETED
                out_file = tmp_path / "model.bin"
                assert out_file.read_bytes() == real_payload

                # 2. Failure path: LFS resolution fails -> pointer file deleted and error surfaced
                lfs_fail_mode = True
                fail_task = DownloadTask(
                    id="lfs-fail-1",
                    url=f"http://127.0.0.1:{port}/pointer/model.bin",
                    original_url="https://github.com/octo/repo/blob/main/model_fail.bin",
                    filename="model_fail.bin",
                    save_path=str(tmp_path),
                )
                await engine.start(fail_task)
                assert fail_task.state == DownloadState.ERROR
                assert not (tmp_path / "model_fail.bin").exists()
        finally:
            await engine.close()
            await runner.cleanup()

    _run_coro(scenario())


# ──────────────────────────────────────────────────────────────────────────────
# SM-14: Bounded chunked blob transfers & gated yt-dlp fallback
# ──────────────────────────────────────────────────────────────────────────────


def test_blob_chunked_ipc_end_to_end_and_error_cases(tmp_path):
    staging = tmp_path / "staging"
    out_dir = tmp_path / "downloads"
    captured = []
    q = _DummyQueue()
    handler = ExtensionIPCHandler(
        q,
        dialog_callback=lambda info: captured.append(info),
        staging_dir=str(staging),
    )

    async def send_ipc(msg):
        reader = asyncio.StreamReader()
        reader.feed_data(json.dumps(msg).encode("utf-8"))
        reader.feed_eof()
        buf = bytearray()

        class _W:
            def write(self, b):
                buf.extend(b)

            async def drain(self):
                pass

            def close(self):
                pass

            async def wait_closed(self):
                pass

        await handler.handle_client(reader, _W())
        await asyncio.sleep(0)
        return json.loads(buf.decode("utf-8"))

    async def scenario():
        # 1. Valid multi-chunk generated PDF/ZIP blob
        payload = b"%PDF-1.7\nGenerated report content " * 4000  # ~136 KB
        sha_hex = hashlib.sha256(payload).hexdigest()
        tid = "tid_valid_123456"

        r_start = await send_ipc(
            {
                "type": "BLOB_START",
                "transferId": tid,
                "filename": "report.pdf",
                "mimeType": "application/pdf",
                "totalSize": len(payload),
                "pageUrl": "https://chatgpt.com/c/1",
                "blobUrl": "blob:https://chatgpt.com/abc",
                "tabId": 77,
            }
        )
        assert r_start["ok"] is True

        chunk_sz = 50_000
        for seq, start_idx in enumerate(range(0, len(payload), chunk_sz)):
            piece = payload[start_idx : start_idx + chunk_sz]
            r_chunk = await send_ipc(
                {
                    "type": "BLOB_CHUNK",
                    "transferId": tid,
                    "seq": seq,
                    "data": base64.b64encode(piece).decode("ascii"),
                }
            )
            assert r_chunk["ok"] is True

        r_fin = await send_ipc(
            {"type": "BLOB_FINISH", "transferId": tid, "sha256": f"sha256:{sha_hex}"}
        )
        assert r_fin["ok"] is True
        assert len(captured) == 1
        info = captured[0]
        assert info["download_mode"] == "blob_staged"
        assert os.path.isfile(info["staged_blob_path"])

        # Complete via DownloadEngine
        engine = DownloadEngine()
        try:
            task = DownloadTask(
                id="blob-staged-1",
                url=info["url"],
                filename="report.pdf",
                save_path=str(out_dir),
                download_mode="blob_staged",
                staged_blob_path=info["staged_blob_path"],
                expected_checksum=info["expected_checksum"],
                total_size=info["total_size"],
            )
            await engine.start(task)
            assert task.state == DownloadState.COMPLETED
            assert (out_dir / "report.pdf").read_bytes() == payload
            assert not os.path.exists(info["staged_blob_path"])
        finally:
            await engine.close()

        # 2. Reject oversized > 64 MiB at start
        r_big = await send_ipc(
            {
                "type": "BLOB_START",
                "transferId": "tid_too_big_1234",
                "filename": "huge.zip",
                "totalSize": MAX_BLOB_TOTAL_BYTES + 1,
            }
        )
        assert r_big["ok"] is False
        assert r_big["error"] == "blob_too_large"

        # 3. Reject > 512 KiB chunk + clean up temp .part
        tid_chunk_big = "tid_big_chunk_12"
        assert (
            await send_ipc(
                {
                    "type": "BLOB_START",
                    "transferId": tid_chunk_big,
                    "totalSize": MAX_BLOB_CHUNK_BYTES + 100,
                }
            )
        )["ok"] is True
        r_ov = await send_ipc(
            {
                "type": "BLOB_CHUNK",
                "transferId": tid_chunk_big,
                "seq": 0,
                "data": base64.b64encode(b"x" * (MAX_BLOB_CHUNK_BYTES + 10)).decode("ascii"),
            }
        )
        assert r_ov["ok"] is False
        assert r_ov["error"] == "chunk_too_large"
        assert not (staging / f"blob_{tid_chunk_big}.part").exists()

        # 4. Out-of-order seq & malformed base64 clean up temp .part
        tid_seq = "tid_bad_seq_1234"
        await send_ipc({"type": "BLOB_START", "transferId": tid_seq, "totalSize": 10})
        r_seq = await send_ipc(
            {
                "type": "BLOB_CHUNK",
                "transferId": tid_seq,
                "seq": 2,
                "data": base64.b64encode(b"hi").decode(),
            }
        )
        assert r_seq["error"] == "out_of_order_chunk"
        assert not (staging / f"blob_{tid_seq}.part").exists()

        # 5. TAB_CLOSED cleans up active staging file
        tid_tab = "tid_tab_close_12"
        await send_ipc(
            {"type": "BLOB_START", "transferId": tid_tab, "totalSize": 100, "tabId": 909}
        )
        assert (staging / f"blob_{tid_tab}.part").exists()
        r_tab = await send_ipc({"type": "TAB_CLOSED", "tabId": 909})
        assert r_tab["aborted"] == 1
        assert not (staging / f"blob_{tid_tab}.part").exists()

    _run_coro(scenario())


def test_blob_ytdlp_fallback_strictly_gated(tmp_path):
    engine = DownloadEngine()

    async def scenario():
        try:
            task = DownloadTask(
                id="blob-gate-1",
                url="blob:https://chatgpt.com/report-1",
                original_url="https://chatgpt.com/c/abc-123",
                referrer="https://chatgpt.com/c/abc-123",
                filename="report.pdf",
                save_path=str(tmp_path),
                download_mode="blob",
            )
            with patch.object(engine, "_run_ytdlp", new=AsyncMock()) as mock_ytdlp:
                await engine.start(task)
                mock_ytdlp.assert_not_called()
            assert task.state == DownloadState.ERROR
            assert "chunked" in task.error.lower()

            # Streaming media page IS allowed to fall back when supported
            media_task = DownloadTask(
                id="blob-gate-2",
                url="blob:https://www.youtube.com/stream-1",
                original_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                referrer="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                filename="video.mp4",
                save_path=str(tmp_path),
                download_mode="blob",
            )
            with patch.object(engine, "_run_ytdlp", new=AsyncMock()) as mock_ytdlp:
                await engine.start(media_task)
                mock_ytdlp.assert_awaited_once()
        finally:
            await engine.close()

    _run_coro(scenario())


# ──────────────────────────────────────────────────────────────────────────────
# SM-10 + SM-11 + SM-13 + SM-14 in Browser Extension (Node VM)
# ──────────────────────────────────────────────────────────────────────────────


def test_extension_sm10_sm11_sm13_sm14_in_node_vm(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    script = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

const root = process.cwd();
const bgCode = fs.readFileSync(path.join(root, "extension", "background.js"), "utf8");
const contentCode = fs.readFileSync(path.join(root, "extension", "content.js"), "utf8");
const popupCode = fs.readFileSync(path.join(root, "extension", "popup.js"), "utf8");

function makeExtensionHarness(initialPolicy = null, initialCookies = {}) {
    const msgListeners = [];
    const redirectListeners = [];
    const sendHeaderListeners = [];
    const determineListeners = [];
    const tabRemovedListeners = [];
    const nativeSent = [];
    const cancelledIds = [];
    const tabMessagesSent = [];
    const localStore = initialPolicy ? { spider_intercept_policy_v1: initialPolicy } : {};
    const sessionStore = {};
    let nativeMode = "accept"; // "accept" | "reject" | "error"
    let failOnThirdCall = false;

    const chrome = {
        runtime: {
            lastError: null,
            onMessage: { addListener: fn => msgListeners.push(fn) },
            onInstalled: { addListener: () => {} },
            onStartup: { addListener: () => {} },
            sendMessage: async () => ({}),
            connectNative: () => {
                let onMsg = null;
                let onDisc = null;
                return {
                    onMessage: { addListener: fn => { onMsg = fn; } },
                    onDisconnect: { addListener: fn => { onDisc = fn; } },
                    disconnect: () => {},
                    postMessage: msg => {
                        nativeSent.push(msg);
                        setTimeout(() => {
                            if (nativeMode === "error") {
                                chrome.runtime.lastError = { message: "Specified native messaging host not found." };
                                if (onDisc) onDisc();
                                chrome.runtime.lastError = null;
                            } else if (nativeMode === "reject") {
                                if (onMsg) onMsg({ status: "rejected", retryable: false, error: "host_declined" });
                            } else {
                                if (onMsg) onMsg({ status: "received", ok: true });
                            }
                        }, 5);
                    },
                };
            },
        },
        action: { onClicked: { addListener: () => {} } },
        contextMenus: { removeAll: cb => cb && cb(), create: () => {}, onClicked: { addListener: () => {} } },
        webRequest: {
            onBeforeSendHeaders: { addListener: fn => sendHeaderListeners.push(fn) },
            onBeforeRedirect: { addListener: fn => redirectListeners.push(fn) },
            onHeadersReceived: { addListener: () => {} },
        },
        downloads: {
            onDeterminingFilename: { addListener: fn => determineListeners.push(fn) },
            cancel: async id => { cancelledIds.push(id); },
        },
        tabs: {
            query: (_q, cb) => cb([{ id: 7, url: "https://app.example.com/export", title: "Export" }]),
            get: async id => ({ id, url: "https://app.example.com/export", title: "Export" }),
            onRemoved: { addListener: fn => tabRemovedListeners.push(fn) },
            sendMessage: (tabId, payload, cb) => {
                tabMessagesSent.push({ tabId, payload });
                if (cb) cb({ ok: true, status: "received" });
                return Promise.resolve({ ok: true, status: "received" });
            },
        },
        storage: {
            local: {
                get: async key => ({ [key]: localStore[key] }),
                set: async obj => Object.assign(localStore, obj),
            },
            session: {
                get: async key => ({ [key]: sessionStore[key] }),
                set: async obj => Object.assign(sessionStore, obj),
            },
        },
        cookies: {
            getAll: async ({ url }) => {
                const origin = new URL(url).origin;
                return initialCookies[origin] || [];
            },
        },
    };

    const ctx = vm.createContext({
        chrome,
        URL,
        URLSearchParams,
        console,
        setTimeout,
        clearTimeout,
        setInterval: () => 0,
        fetch: async () => ({ ok: false, status: 404, text: async () => "" }),
    });
    vm.runInContext(bgCode, ctx);

    const runDetermine = (item) => new Promise(resolve => {
        let settled = false;
        const fn = determineListeners[0];
        fn(item, () => {
            if (!settled) { settled = true; resolve({ action: "suggest" }); }
        });
        // Check if cancelled within 150ms
        setTimeout(() => {
            if (!settled) { settled = true; resolve({ action: "resolved_no_suggest" }); }
        }, 120);
    });

    const dispatchMsg = (msg, sender = {}) => new Promise(resolve => {
        for (const fn of msgListeners) {
            let responded = false;
            const res = fn(msg, sender, payload => {
                if (!responded) { responded = true; resolve(payload); }
            });
            if (res) break;
        }
    });

    return {
        chrome,
        ctx,
        nativeSent,
        cancelledIds,
        tabRemovedListeners,
        sendHeaderListeners,
        redirectListeners,
        localStore,
        setNativeMode: m => { nativeMode = m; },
        runDetermine,
        dispatchMsg,
    };
}

(async () => {
    // 1. Default policy: auto-intercept enabled (generic PDF and media both intercepted & cancelled after accept)
    const h1 = makeExtensionHarness(null);
    const pdfRes = await h1.runDetermine({ id: 101, url: "https://files.example.com/a.pdf", filename: "a.pdf", mime: "application/pdf" });
    assert.strictEqual(pdfRes.action, "resolved_no_suggest", "Generic PDF must be intercepted by default (auto-intercept)");
    assert.deepStrictEqual(h1.cancelledIds, [101]);
    assert.strictEqual(h1.nativeSent.length, 1);

    const mp4Res = await h1.runDetermine({ id: 102, url: "https://media.example.com/clip.mp4", filename: "clip.mp4", mime: "video/mp4" });
    assert.strictEqual(mp4Res.action, "resolved_no_suggest");
    assert.deepStrictEqual(h1.cancelledIds, [101, 102]);
    assert.strictEqual(h1.nativeSent.length, 2);

    // 2. Opt-in enabled: handles PDF, DOCX, XLSX, ZIP, JSON, TXT, Content-Disposition unknown MIME, media MIME, extensionless, redirects
    const h2 = makeExtensionHarness({
        interceptGenericDownloads: true,
        excludedDomains: ["blocked.internal"],
        excludedExtensions: ["dmg"],
    });
    const cases = [
        { id: 201, url: "https://ex.com/doc.pdf", filename: "doc.pdf", mime: "application/pdf" },
        { id: 202, url: "https://ex.com/sheet.xlsx", filename: "sheet.xlsx", mime: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" },
        { id: 203, url: "https://ex.com/word.docx", filename: "word.docx", mime: "application/octet-stream" },
        { id: 204, url: "https://ex.com/bundle.zip", filename: "bundle.zip", mime: "application/zip" },
        { id: 205, url: "https://ex.com/data.json", filename: "data.json", mime: "application/json" },
        { id: 206, url: "https://ex.com/notes.txt", filename: "notes.txt", mime: "text/plain" },
        { id: 207, url: "https://ex.com/dl?id=42", filename: "cd_report.pdf", mime: "application/octet-stream" },
        { id: 208, url: "https://ex.com/stream", filename: "", mime: "video/webm" },
        { id: 209, url: "https://ex.com/download-token-1", filename: "", mime: "" },
    ];
    for (const c of cases) {
        const res = await h2.runDetermine(c);
        assert.strictEqual(res.action, "resolved_no_suggest", `Expected interception for ${c.url}`);
        assert.ok(h2.cancelledIds.includes(c.id), `Expected cancel after accept for ${c.id}`);
    }

    // Domain exclusion, extension exclusion, duplicate loop guard, and disallowed schemes
    const excludedDom = await h2.runDetermine({ id: 210, url: "https://sub.blocked.internal/ok.pdf", filename: "ok.pdf", mime: "application/pdf" });
    assert.strictEqual(excludedDom.action, "suggest");

    const excludedExt = await h2.runDetermine({ id: 211, url: "https://ex.com/installer.dmg", filename: "installer.dmg", mime: "application/octet-stream" });
    assert.strictEqual(excludedExt.action, "suggest");

    const dupLoop = await h2.runDetermine({ id: 212, url: "https://ex.com/doc.pdf", filename: "doc.pdf", mime: "application/pdf" });
    assert.strictEqual(dupLoop.action, "suggest", "Duplicate loop must fall back cleanly");

    for (const badScheme of ["sandbox:/mnt/data/a.pdf", "data:text/plain,hi", "chrome://settings"]) {
        const badRes = await h2.runDetermine({ id: 213, url: badScheme, filename: "a.pdf" });
        assert.strictEqual(badRes.action, "suggest", `Disallowed scheme ${badScheme} must not intercept`);
    }

    // 3. Safe cancel timing: if native host rejects or disconnects, cancel is NEVER called and suggest() IS called
    const hFail = makeExtensionHarness({ interceptGenericDownloads: true });
    hFail.setNativeMode("error");
    const errRes = await hFail.runDetermine({ id: 301, url: "https://ex.com/important.pdf", filename: "important.pdf", mime: "application/pdf" });
    assert.strictEqual(errRes.action, "suggest");
    assert.deepStrictEqual(hFail.cancelledIds, [], "Must NOT cancel Chrome download when native host disconnects");

    hFail.setNativeMode("reject");
    const rejRes = await hFail.runDetermine({ id: 302, url: "https://ex.com/rejected.pdf", filename: "rejected.pdf", mime: "application/pdf" });
    assert.strictEqual(rejRes.action, "suggest");
    assert.deepStrictEqual(hFail.cancelledIds, [], "Must NOT cancel Chrome download when native host rejects");

    // 4. SM-13: Same-origin cookie & header scoping + canonical/redirect lookup
    const hCred = makeExtensionHarness(null, {
        "https://cdn.example.com": [{ name: "cdn_ck", value: "v1", domain: "cdn.example.com", path: "/", secure: true }],
        "https://app.example.com": [{ name: "app_ck", value: "SECRET_APP", domain: "app.example.com", path: "/", secure: true }],
    });
    hCred.sendHeaderListeners[0]({
        url: "https://cdn.example.com/start?x=1#frag",
        method: "GET",
        type: "xmlhttprequest",
        requestHeaders: [{ name: "X-CDN-Token", value: "cdn_hdr" }],
    });
    hCred.redirectListeners[0]({
        url: "https://cdn.example.com/start?x=1#frag",
        redirectUrl: "https://cdn.example.com/final.zip",
    });
    await hCred.ctx.sendToApp({
        url: "https://cdn.example.com/final.zip",
        referrer: "https://app.example.com/page",
        originalUrl: "https://app.example.com/page",
    });
    const sentCredPayload = hCred.nativeSent.pop();
    assert.strictEqual(sentCredPayload.cookieString, "cdn_ck=v1");
    assert.ok(!sentCredPayload.cookieString.includes("SECRET_APP"), "Cross-origin page cookies must NEVER leak");
    assert.strictEqual(sentCredPayload.requestHeaders["x-cdn-token"], "cdn_hdr");

    // 5. SM-11: popup.js rejects sandbox: manual URL submission
    const toastEl = { textContent: "", className: "" };
    const manualInput = { value: "sandbox:/mnt/data/example.pdf", addEventListener: () => {} };
    let popupSentCount = 0;
    const popupDom = {
        "toast": toastEl,
        "manual-url-input": manualInput,
        "download-manual-url": { addEventListener: () => {} },
        "download-page": { addEventListener: () => {} },
        "refresh-media": { addEventListener: () => {} },
    };
    const popupCtx = vm.createContext({
        chrome: {
            runtime: { sendMessage: () => { popupSentCount++; }, onMessage: { addListener: () => {} } },
            tabs: { query: (_q, cb) => cb([]) },
        },
        URL,
        URLSearchParams,
        console,
        setTimeout,
        clearTimeout,
        window: {},
        document: {
            addEventListener: () => {},
            getElementById: id => popupDom[id] || { addEventListener: () => {}, classList: { add: () => {}, remove: () => {} } },
            createElement: () => ({}),
        },
    });
    vm.runInContext(popupCode, popupCtx);
    popupCtx.submitManualUrl();
    assert.strictEqual(popupSentCount, 0);
    assert.ok(toastEl.textContent.toLowerCase().includes("sandbox:"), "Popup must warn cleanly on sandbox: URL");

    // 6. SM-14: content.js chunked blob transfer -> background.js -> native host IPC
    const hBlob = makeExtensionHarness(null);
    const pdfBlobBytes = Buffer.from("%PDF-1.7\n" + "B".repeat(300 * 1024)); // > 256 KiB -> forces 2 chunks!
    const contentCtx = vm.createContext({
        window: { location: { href: "https://chatgpt.com/c/123", hostname: "chatgpt.com" }, addEventListener: () => {} },
        document: {
            title: "Generated PDF",
            body: {},
            documentElement: {},
            querySelector: () => null,
            querySelectorAll: () => [],
            addEventListener: () => {},
        },
        MutationObserver: function() { return { observe: () => {} }; },
        btoa: str => Buffer.from(str, "binary").toString("base64"),
        Uint8Array,
        URL,
        URLSearchParams,
        console,
        setTimeout,
        clearTimeout,
        setInterval: () => 0,
        fetch: async () => ({
            ok: true,
            blob: async () => ({
                size: pdfBlobBytes.length,
                type: "application/pdf",
                arrayBuffer: async () => pdfBlobBytes.buffer.slice(pdfBlobBytes.byteOffset, pdfBlobBytes.byteOffset + pdfBlobBytes.byteLength),
            }),
        }),
        chrome: {
            runtime: {
                lastError: null,
                onMessage: { addListener: () => {} },
                sendMessage: (msg, cb) => {
                    hBlob.dispatchMsg(msg, { tab: { id: 88, url: "https://chatgpt.com/c/123" } }).then(resp => cb && cb(resp));
                },
            },
        },
    });
    vm.runInContext(contentCode, contentCtx);
    const transferResult = await contentCtx.transferBlobInChunks("blob:https://chatgpt.com/abc", { filename: "export.pdf" });
    assert.strictEqual(transferResult.ok, true);
    const types = hBlob.nativeSent.map(m => m.type);
    assert.strictEqual(types[0], "BLOB_START");
    assert.strictEqual(types[1], "BLOB_CHUNK");
    assert.strictEqual(types[2], "BLOB_CHUNK");
    assert.strictEqual(types[3], "BLOB_FINISH");
    assert.strictEqual(hBlob.nativeSent[1].seq, 0);
    assert.strictEqual(hBlob.nativeSent[2].seq, 1);

    // Oversized blob > 64 MiB rejected in content.js with zero chunks sent
    const hTooBig = makeExtensionHarness(null);
    contentCtx.__tooBigTest = true;
    const tooBigCtx = vm.createContext({
        window: { location: { href: "https://chatgpt.com/c/123", hostname: "chatgpt.com" }, addEventListener: () => {} },
        document: { title: "Huge", body: {}, documentElement: {}, querySelector: () => null, querySelectorAll: () => [], addEventListener: () => {} },
        MutationObserver: function() { return { observe: () => {} }; },
        btoa: str => Buffer.from(str, "binary").toString("base64"),
        Uint8Array, URL, URLSearchParams, console, setTimeout, clearTimeout, setInterval: () => 0,
        fetch: async () => ({ ok: true, blob: async () => ({ size: 65 * 1024 * 1024, type: "application/zip" }) }),
        chrome: { runtime: { lastError: null, onMessage: { addListener: () => {} }, sendMessage: () => { throw new Error("should not send"); } } },
    });
    vm.runInContext(contentCode, tooBigCtx);
    const bigRes = await tooBigCtx.transferBlobInChunks("blob:https://chatgpt.com/huge", { filename: "huge.zip" });
    assert.strictEqual(bigRes.ok, false);
    assert.strictEqual(bigRes.error, "blob_too_large");

    // Tab close cleanup emits TAB_CLOSED
    await hBlob.dispatchMsg({ type: "BLOB_TRANSFER_START", transferId: "tid_tab_close_99", totalSize: 100, filename: "x.pdf" }, { tab: { id: 55 } });
    hBlob.tabRemovedListeners[0](55);
    await new Promise(r => setTimeout(r, 20));
    assert.ok(hBlob.nativeSent.some(m => m.type === "TAB_CLOSED" && m.transferId === "tid_tab_close_99"));

    console.log("ALL_JS_TESTS_PASSED");
    process.exit(0);
})().catch(err => {
    console.error(err);
    process.exit(1);
});
"""
    script_path = tmp_path / "ext_round2_test.js"
    script_path.write_text(script, encoding="utf-8")
    proc = subprocess.run(
        [node, str(script_path)],
        cwd=os.path.abspath(os.path.join(os.path.dirname(__file__), "..")),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"stderr: {proc.stderr}\nstdout: {proc.stdout}"
    assert "ALL_JS_TESTS_PASSED" in proc.stdout
