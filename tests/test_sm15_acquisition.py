"""
SM-15 Regression Matrix & Provider-Neutral Acquisition Layer Tests.

Covers:
  - Input classification & provenance preservation
  - Generic HTTP(S) resolver for PDF/DOCX/XLSX/PPTX/CSV/TXT/JSON/ZIP & unknown extensions
  - Content-Disposition UTF-8 (RFC 5987), missing/mismatched MIME, chunked/unknown length, large files
  - Redirect chains, signed/expiring URLs, cross-origin credential stripping
  - Logged-out (401), insufficient permission (403), expired (410/404), rate-limited (429)
  - HTTP 200 HTML login/preview/error pages detected rather than saved as documents (while .html succeeds)
  - GitHub & ChatGPT-authorized reference adapters + list_files() + error/timeout/malformed responses
  - Dynamic registration of a brand-new custom adapter flowing through QueueManager -> Engine -> Checksum -> History
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from urllib.parse import quote

import aiohttp
import pytest
from aiohttp import web

from config.constants import DownloadState
from core.acquisition import (
    AcquisitionContext,
    AcquisitionError,
    AcquisitionInput,
    AcquisitionItem,
    AcquisitionResult,
    FailureCategory,
    HTMLInsteadOfFileError,
    InputKind,
    ProviderAdapter,
    ProviderAdapterRegistry,
    classify_html_response_error,
    classify_input,
    get_acquisition_registry,
    is_retryable_error,
    register_default_adapters,
)
from core.download_engine import DownloadEngine, DownloadTask
from core.history_manager import HistoryEntry, HistoryManager
from core.queue_manager import QueueManager


def _run(coro):
    return asyncio.run(coro)


def test_sm15_input_classifier_and_provenance():
    sb = classify_input("sandbox:/mnt/data/out.pdf", AcquisitionContext(provenance="clipboard"))
    assert sb.kind == InputKind.UNSUPPORTED_INTERNAL
    assert sb.provenance == "clipboard"

    ch = classify_input("chrome://downloads", AcquisitionContext(provenance="manual"))
    assert ch.kind == InputKind.UNSUPPORTED_INTERNAL

    bl = classify_input(
        "blob:https://app.example.com/uuid-123",
        AcquisitionContext(provenance="browser_extension"),
    )
    assert bl.kind == InputKind.BROWSER_BLOB
    assert bl.provenance == "browser_extension"

    gh = classify_input("https://github.com/octo/repo/blob/main/file.pdf")
    assert gh.kind == InputKind.REPOSITORY_LINK

    cg = classify_input("https://chatgpt.com/backend-api/estuary/content?id=file_1")
    assert cg.kind == InputKind.SHARE_VIEW_LINK

    mg = classify_input("magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567")
    assert mg.kind == InputKind.PROTOCOL_URI

    hm = classify_input("https://example.com/docs/guide.html")
    assert hm.kind == InputKind.HTML_PAGE

    dr = classify_input("https://cdn.example.com/files/report.pdf")
    assert dr.kind == InputKind.DIRECT_URL
    assert dr.original_url if hasattr(dr, "original_url") else dr.raw_url


@pytest.mark.parametrize(
    ("ext", "mime", "payload"),
    [
        ("pdf", "application/pdf", b"%PDF-1.7 sample pdf payload"),
        (
            "docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            b"PK\x03\x04docx-bytes",
        ),
        (
            "xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            b"PK\x03\x04xlsx-bytes",
        ),
        (
            "pptx",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            b"PK\x03\x04pptx-bytes",
        ),
        ("csv", "text/csv", b"col1,col2\n1,2\n"),
        ("txt", "text/plain", b"plain text report"),
        ("json", "application/json", b'{"ok":true}'),
        ("zip", "application/zip", b"PK\x03\x04zip-archive"),
        ("noext", "application/octet-stream", b"\x00\x01\x02\x03binary-unknown-ext"),
    ],
)
def test_sm15_generic_direct_document_types_without_custom_adapter(tmp_path, ext, mime, payload):
    async def scenario():
        app = web.Application()
        route_path = "/download" if ext == "noext" else f"/file.{ext}"

        async def handle_file(request: web.Request) -> web.Response:
            return web.Response(
                body=payload,
                headers={"Content-Type": mime, "Content-Length": str(len(payload))},
            )

        app.router.add_get(route_path, handle_file)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        engine = DownloadEngine(segments=1)
        try:
            target_url = f"http://127.0.0.1:{port}{route_path}"
            acq = await engine.acquire(target_url, verify_remote=True)
            assert acq.adapter_id == "generic"

            fname = acq.filename if ext != "noext" else "export.bin"
            task = ProviderAdapterRegistry.to_download_task(acq, str(tmp_path))
            task.filename = fname
            await engine.start(task)
            assert task.state == DownloadState.COMPLETED
            assert (tmp_path / fname).read_bytes() == payload
        finally:
            await engine.close()
            await runner.cleanup()

    _run(scenario())


def test_sm15_rfc5987_filename_chunked_missing_mime_and_large_stream(tmp_path):
    async def scenario():
        large_blob = os.urandom(2 * 1024 * 1024 + 31337)
        expected_sha = hashlib.sha256(large_blob).hexdigest()
        utf8_name = "raport-finančný-2026.pdf"

        app = web.Application()

        async def handle_utf8_cd(_request: web.Request) -> web.StreamResponse:
            resp = web.StreamResponse(
                status=200,
                headers={
                    # Missing Content-Type & no Content-Length (chunked)
                    "Content-Disposition": (
                        f"attachment; filename=\"fallback.pdf\"; filename*=UTF-8''{quote(utf8_name)}"
                    ),
                },
            )
            await resp.prepare(_request)
            await resp.write(b"%PDF-1.4\nchunk1\n")
            await resp.write(b"chunk2\n")
            await resp.write_eof()
            return resp

        async def handle_large(request: web.Request) -> web.Response:
            rng = request.headers.get("Range")
            if rng and rng.startswith("bytes="):
                spec = rng[6:]
                s_str, e_str = spec.split("-", 1)
                start = int(s_str)
                end = int(e_str) if e_str else len(large_blob) - 1
                end = min(end, len(large_blob) - 1)
                chunk = large_blob[start : end + 1]
                return web.Response(
                    status=206,
                    body=chunk,
                    headers={
                        "Content-Type": "application/octet-stream",
                        "Content-Range": f"bytes {start}-{end}/{len(large_blob)}",
                        "Accept-Ranges": "bytes",
                        "Content-Length": str(len(chunk)),
                    },
                )
            return web.Response(
                body=large_blob,
                headers={
                    "Content-Type": "application/octet-stream",
                    "Accept-Ranges": "bytes",
                    "Content-Length": str(len(large_blob)),
                },
            )

        app.router.add_get("/utf8-chunked", handle_utf8_cd)
        app.router.add_get("/large.bin", handle_large)

        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        engine = DownloadEngine(segments=2)
        try:
            # 1. Chunked / unknown length / missing MIME / UTF-8 RFC 5987 Content-Disposition
            meta = await engine.probe(f"http://127.0.0.1:{port}/utf8-chunked")
            assert meta["filename"] == utf8_name
            t1 = DownloadTask(
                id="sm15-chunked",
                url=f"http://127.0.0.1:{port}/utf8-chunked",
                filename=meta["filename"],
                save_path=str(tmp_path),
                total_size=meta["size"],
                accepts_ranges=meta["accepts_ranges"],
            )
            await engine.start(t1)
            assert t1.state == DownloadState.COMPLETED
            assert (tmp_path / utf8_name).read_bytes() == b"%PDF-1.4\nchunk1\nchunk2\n"

            # 2. Multi-segment large file + SHA-256 verification
            t2 = DownloadTask(
                id="sm15-large",
                url=f"http://127.0.0.1:{port}/large.bin",
                filename="large.bin",
                save_path=str(tmp_path),
                total_size=len(large_blob),
                accepts_ranges=True,
                expected_checksum=f"sha256:{expected_sha}",
            )
            await engine.start(t2)
            assert t2.state == DownloadState.COMPLETED
            assert hashlib.sha256((tmp_path / "large.bin").read_bytes()).hexdigest() == expected_sha
        finally:
            await engine.close()
            await runner.cleanup()

    _run(scenario())


def test_sm15_html_instead_of_file_detection_and_legit_html_passthrough(tmp_path):
    async def scenario():
        app = web.Application()

        async def handle_login_html(_request: web.Request) -> web.Response:
            return web.Response(
                text="<!DOCTYPE html><html><head><title>Sign in to Portal</title></head>"
                "<body><form action='/login'>Please Sign In</form></body></html>",
                content_type="text/html",
            )

        async def handle_ambiguous_html(_request: web.Request) -> web.Response:
            # HTTP 200 with octet-stream MIME, yet actual body is an HTML preview/error page
            return web.Response(
                body=b"  \n<html><head><title>Document Preview Error</title></head>"
                b"<body>Unable to preview</body></html>",
                content_type="application/octet-stream",
            )

        async def handle_legit_html(_request: web.Request) -> web.Response:
            return web.Response(
                text="<!doctype html><html><title>Documentation</title><body>Hello</body></html>",
                content_type="text/html",
            )

        app.router.add_get("/files/quarterly-report.pdf", handle_login_html)
        app.router.add_get("/files/archive.zip", handle_ambiguous_html)
        app.router.add_get("/docs/manual.html", handle_legit_html)

        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        engine = DownloadEngine(segments=1)
        try:
            # 1. Probe detects HTTP 200 HTML login page for .pdf -> SIGN_IN_REQUIRED
            with pytest.raises(HTMLInsteadOfFileError) as exc_info:
                await engine.probe(f"http://127.0.0.1:{port}/files/quarterly-report.pdf")
            assert exc_info.value.category == FailureCategory.SIGN_IN_REQUIRED
            assert not is_retryable_error(exc_info.value)

            # 2. Direct download without prior probe also aborts and leaves zero saved .zip
            bad_zip = DownloadTask(
                id="sm15-html-zip",
                url=f"http://127.0.0.1:{port}/files/archive.zip",
                filename="archive.zip",
                save_path=str(tmp_path),
            )
            await engine.start(bad_zip)
            assert bad_zip.state == DownloadState.ERROR
            assert bad_zip.failure_category == FailureCategory.HTML_INSTEAD_OF_FILE.value
            assert not (tmp_path / "archive.zip").exists()

            # 3. Deliberate .html download succeeds normally!
            ok_html = DownloadTask(
                id="sm15-ok-html",
                url=f"http://127.0.0.1:{port}/docs/manual.html",
                filename="manual.html",
                save_path=str(tmp_path),
            )
            await engine.start(ok_html)
            assert ok_html.state == DownloadState.COMPLETED
            assert (tmp_path / "manual.html").exists()
        finally:
            await engine.close()
            await runner.cleanup()

    _run(scenario())


def test_sm15_status_taxonomy_redirects_and_cross_origin_stripping(tmp_path):
    async def scenario():
        app_cdn = web.Application()
        seen_cdn_headers = []

        async def handle_cdn_file(request: web.Request) -> web.Response:
            seen_cdn_headers.append({k.lower(): v for k, v in request.headers.items()})
            return web.Response(
                body=b"%PDF-1.7 signed-cdn-bytes",
                headers={"Content-Type": "application/pdf"},
            )

        app_cdn.router.add_get("/signed/doc.pdf", handle_cdn_file)
        cdn_runner = web.AppRunner(app_cdn)
        await cdn_runner.setup()
        cdn_site = web.TCPSite(cdn_runner, "127.0.0.1", 0)
        await cdn_site.start()
        cdn_port = cdn_site._server.sockets[0].getsockname()[1]

        app = web.Application()

        async def handle_redir(_request: web.Request) -> web.Response:
            raise web.HTTPFound(location=f"http://127.0.0.1:{cdn_port}/signed/doc.pdf?sig=ok123")

        async def handle_401(_request: web.Request) -> web.Response:
            return web.Response(status=401, text="Unauthorized")

        async def handle_403(_request: web.Request) -> web.Response:
            return web.Response(status=403, text="Forbidden")

        async def handle_410(_request: web.Request) -> web.Response:
            return web.Response(status=410, text="Link expired")

        async def handle_429(_request: web.Request) -> web.Response:
            return web.Response(status=429, headers={"Retry-After": "12"}, text="Slow down")

        app.router.add_get("/redir/doc.pdf", handle_redir)
        app.router.add_get("/auth/doc.pdf", handle_401)
        app.router.add_get("/perm/doc.pdf", handle_403)
        app.router.add_get("/gone/doc.pdf", handle_410)
        app.router.add_get("/limit/doc.pdf", handle_429)

        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        reg = ProviderAdapterRegistry()
        register_default_adapters(reg)

        async with aiohttp.ClientSession() as session:
            # 1. Cross-origin redirect strips Authorization & origin cookies
            ctx = AcquisitionContext(
                headers={"Authorization": "Bearer super_secret_tok"},
                cookie_records=[
                    {
                        "name": "sid",
                        "value": "secret_sid",
                        "domain": "127.0.0.1",
                        "path": "/redir",
                    }
                ],
            )
            res = await reg.resolve(f"http://127.0.0.1:{port}/redir/doc.pdf", ctx, session=session)
            assert res.resolved_url.endswith("/signed/doc.pdf?sig=ok123")
            assert len(seen_cdn_headers) == 1
            assert "authorization" not in seen_cdn_headers[0]
            assert "cookie" not in seen_cdn_headers[0]

            # 2. Failure taxonomy checks
            with pytest.raises(AcquisitionError) as e401:
                await reg.resolve(f"http://127.0.0.1:{port}/auth/doc.pdf", session=session)
            assert e401.value.category == FailureCategory.SIGN_IN_REQUIRED
            assert not e401.value.retryable

            with pytest.raises(AcquisitionError) as e403:
                await reg.resolve(f"http://127.0.0.1:{port}/perm/doc.pdf", session=session)
            assert e403.value.category == FailureCategory.PERMISSION_DENIED
            assert not e403.value.retryable

            with pytest.raises(AcquisitionError) as e410:
                await reg.resolve(f"http://127.0.0.1:{port}/gone/doc.pdf", session=session)
            assert e410.value.category == FailureCategory.EXPIRED_LINK
            assert not e410.value.retryable

            with pytest.raises(AcquisitionError) as e429:
                await reg.resolve(f"http://127.0.0.1:{port}/limit/doc.pdf", session=session)
            assert e429.value.category == FailureCategory.RATE_LIMITED
            assert e429.value.retryable
            assert e429.value.retry_after == 12.0

        await runner.cleanup()
        await cdn_runner.cleanup()

    _run(scenario())


def test_sm15_reference_adapters_github_chatgpt_and_blob():
    async def scenario():
        reg = ProviderAdapterRegistry()
        register_default_adapters(reg)

        # ChatGPT sandbox: -> UNSUPPORTED_LINK, no network calls
        with pytest.raises(AcquisitionError) as sb_err:
            await reg.resolve("sandbox:/mnt/data/output.xlsx")
        assert sb_err.value.category == FailureCategory.UNSUPPORTED_LINK
        assert not sb_err.value.retryable

        # Unauthenticated ChatGPT attachment URL -> SIGN_IN_REQUIRED
        with pytest.raises(AcquisitionError) as cg_unauth:
            await reg.resolve("https://chatgpt.com/backend-api/estuary/content?id=file_xyz")
        assert cg_unauth.value.category == FailureCategory.SIGN_IN_REQUIRED
        assert not cg_unauth.value.retryable

        # Signed ChatGPT CDN attachment URL -> resolves cleanly
        signed = await reg.resolve(
            "https://files.oaiusercontent.com/file-123/report.pdf?sig=valid_sig_abc"
        )
        assert signed.adapter_id == "chatgpt_authorized"
        assert signed.required_auth_scope == "signed_url"

        # GitHub /blob/ -> raw, /tree/ -> EXPORT_REQUIRED with ZIP suggestion
        gh_blob = await reg.resolve("https://github.com/octocat/Hello-World/blob/main/README.md")
        assert gh_blob.adapter_id == "github"
        assert (
            gh_blob.resolved_url
            == "https://raw.githubusercontent.com/octocat/Hello-World/main/README.md"
        )

        with pytest.raises(AcquisitionError) as gh_tree:
            await reg.resolve("https://github.com/octocat/Hello-World/tree/main/docs")
        assert gh_tree.value.category == FailureCategory.EXPORT_REQUIRED
        assert gh_tree.value.suggestion_url.endswith("/archive/main.zip")

        # Raw blob: without staged_blob_path -> UNSUPPORTED_BLOB_SIZE
        with pytest.raises(AcquisitionError) as blob_err:
            await reg.resolve("blob:https://example.com/1234")
        assert blob_err.value.category == FailureCategory.UNSUPPORTED_BLOB_SIZE

        # GitHub release list_files() with mocked API + malformed / rate-limited checks
        app = web.Application()
        mode = {"state": "ok"}

        async def handle_rel(_request: web.Request) -> web.Response:
            if mode["state"] == "rate":
                return web.Response(
                    status=403,
                    headers={"X-RateLimit-Remaining": "0"},
                    text="API rate limit exceeded",
                )
            if mode["state"] == "badjson":
                return web.Response(status=200, text="{broken-json")
            return web.Response(
                text=json.dumps(
                    {
                        "assets": [
                            {
                                "id": 1,
                                "name": "app-1.0.zip",
                                "size": 4096,
                                "content_type": "application/zip",
                                "browser_download_url": "https://github.com/o/r/releases/download/v1/app-1.0.zip",
                            }
                        ]
                    }
                ),
                content_type="application/json",
            )

        app.router.add_get("/repos/octo/repo/releases/tags/v1", handle_rel)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        gh_adapter = reg.get_adapter("github")
        assert gh_adapter is not None
        from core.github_adapter import GitHubURLResolution

        fake_res = GitHubURLResolution(
            original_url="https://github.com/octo/repo/releases/tag/v1",
            kind="release_tag",
            resolved_url=f"http://127.0.0.1:{port}/repos/octo/repo/releases/tags/v1",
            suggestion_url=f"http://127.0.0.1:{port}/repos/octo/repo/releases/tags/v1",
            is_direct_downloadable=False,
        )
        import core.acquisition as acq_mod

        orig_classify = acq_mod.classify_github_url
        try:
            acq_mod.classify_github_url = lambda *_a, **_kw: fake_res  # type: ignore[assignment]
            async with aiohttp.ClientSession() as session:
                items = await reg.list_files(
                    "https://github.com/octo/repo/releases/tag/v1",
                    AcquisitionContext(extra={"session": session}),
                )
                assert len(items) == 1
                assert items[0].name == "app-1.0.zip"
                assert items[0].size == 4096

                mode["state"] = "rate"
                with pytest.raises(AcquisitionError) as rate_exc:
                    await reg.list_files(
                        "https://github.com/octo/repo/releases/tag/v1",
                        AcquisitionContext(extra={"session": session}),
                    )
                assert rate_exc.value.category == FailureCategory.RATE_LIMITED

                mode["state"] = "badjson"
                with pytest.raises(AcquisitionError) as bad_exc:
                    await reg.list_files(
                        "https://github.com/octo/repo/releases/tag/v1",
                        AcquisitionContext(extra={"session": session}),
                    )
                assert bad_exc.value.category == FailureCategory.PROVIDER_UNAVAILABLE
        finally:
            acq_mod.classify_github_url = orig_classify  # type: ignore[assignment]
            await runner.cleanup()

    _run(scenario())


def test_sm15_custom_adapter_extensibility_and_queue_engine_history_parity(tmp_path):
    """
    Acceptance criterion test:
    Adding a brand-new mock platform adapter requires ONLY registering a ProviderAdapter
    and executes identically through QueueManager, DownloadEngine, Checksum verification,
    and HistoryManager with no engine/queue changes.
    """

    class MockCloudDriveAdapter(ProviderAdapter):
        adapter_id = "mock_cloud_drive"
        version = "1.0.0"
        priority = 25
        capabilities = frozenset({"resolve", "list_files"})

        def __init__(self, base_url: str) -> None:
            self.base_url = base_url
            self.cleaned_up = False

        def can_handle(
            self,
            input_data: AcquisitionInput,
            context: AcquisitionContext | None = None,
        ) -> bool:
            return input_data.host == "mockdrive.example.test"

        async def resolve(
            self,
            input_data: AcquisitionInput,
            context: AcquisitionContext | None = None,
        ) -> AcquisitionResult:
            cleaned_flag = {"done": False}

            def _cleanup() -> None:
                cleaned_flag["done"] = True
                self.cleaned_up = True

            doc_id = input_data.raw_url.rstrip("/").rsplit("/", 1)[-1]
            return AcquisitionResult(
                kind="url",
                adapter_id=self.adapter_id,
                original_url=input_data.raw_url,
                resolved_url=f"{self.base_url}/export/{doc_id}.xlsx",
                filename=f"{doc_id}.xlsx",
                provenance=input_data.provenance,
                cleanup_callback=_cleanup,
            )

        async def list_files(
            self,
            input_data: AcquisitionInput,
            context: AcquisitionContext | None = None,
        ) -> list[AcquisitionItem]:
            return [
                AcquisitionItem(
                    name="budget.xlsx",
                    url=f"{self.base_url}/export/budget.xlsx",
                    mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            ]

    async def scenario():
        xlsx_bytes = b"PK\x03\x04mock-cloud-drive-spreadsheet-data"
        pdf_bytes = b"%PDF-1.7\ngeneric-direct-file-data"
        xlsx_sha = hashlib.sha256(xlsx_bytes).hexdigest()
        pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()

        app = web.Application()

        async def serve_xlsx(_request: web.Request) -> web.Response:
            return web.Response(
                body=xlsx_bytes,
                headers={
                    "Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    "Content-Length": str(len(xlsx_bytes)),
                },
            )

        async def serve_pdf(_request: web.Request) -> web.Response:
            return web.Response(
                body=pdf_bytes,
                headers={"Content-Type": "application/pdf", "Content-Length": str(len(pdf_bytes))},
            )

        app.router.add_get("/export/budget.xlsx", serve_xlsx)
        app.router.add_get("/public/paper.pdf", serve_pdf)

        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        reg = get_acquisition_registry()
        custom = MockCloudDriveAdapter(f"http://127.0.0.1:{port}")
        reg.register(custom)

        engine = DownloadEngine(segments=1)
        queue = QueueManager(engine, max_concurrent=2)
        hm = HistoryManager(db_path=str(tmp_path / "hist.db"))
        try:
            # 1. Resolve via custom adapter AND via default generic adapter
            res_cloud = await engine.acquire("https://mockdrive.example.test/view/budget")
            res_generic = await engine.acquire(f"http://127.0.0.1:{port}/public/paper.pdf")
            assert res_cloud.adapter_id == "mock_cloud_drive"
            assert res_generic.adapter_id == "generic"

            items = await reg.list_files("https://mockdrive.example.test/view/budget")
            assert len(items) == 1 and items[0].name == "budget.xlsx"

            res_cloud.expected_checksum = f"sha256:{xlsx_sha}"
            res_generic.expected_checksum = f"sha256:{pdf_sha}"

            t_cloud = reg.to_download_task(res_cloud, str(tmp_path), category="Documents")
            t_generic = reg.to_download_task(res_generic, str(tmp_path), category="Documents")

            await queue.add(t_cloud)
            await queue.add(t_generic)

            # Wait for QueueManager dispatch completion
            for _ in range(100):
                if (
                    t_cloud.state == DownloadState.COMPLETED
                    and t_generic.state == DownloadState.COMPLETED
                ):
                    break
                await asyncio.sleep(0.02)

            assert t_cloud.state == DownloadState.COMPLETED
            assert t_generic.state == DownloadState.COMPLETED
            assert (tmp_path / "budget.xlsx").read_bytes() == xlsx_bytes
            assert (tmp_path / "paper.pdf").read_bytes() == pdf_bytes

            await res_cloud.cleanup()
            assert custom.cleaned_up is True

            # Record both identically into HistoryManager
            for task in (t_cloud, t_generic):
                await hm.add_entry(
                    HistoryEntry(
                        id=task.id,
                        url=task.url,
                        filename=task.filename,
                        save_path=task.save_path,
                        total_size=task.total_size,
                        downloaded=task.downloaded,
                        state=task.state,
                        category=task.category,
                        download_mode=task.download_mode,
                        speed=0.0,
                        peak_speed=0.0,
                        eta=0,
                        error="",
                        retry_count=0,
                        created_at=task.created_at,
                        started_at=task.started_at,
                        completed_at=task.completed_at,
                        tags=[],
                        referrer=task.referrer,
                        headers=dict(task.headers),
                    )
                )
            entries = await hm.get_all_entries()
            assert {e.filename for e in entries} == {"budget.xlsx", "paper.pdf"}
        finally:
            reg.unregister(custom.adapter_id)
            await queue.shutdown()
            await engine.close()
            await hm.close()
            await runner.cleanup()

    _run(scenario())


def test_sm15_classify_html_helper_edge_cases():
    # Binary magic bytes must never be misclassified even without Content-Type
    assert (
        classify_html_response_error(
            "https://example.com/file.bin",
            200,
            {},
            b"%PDF-1.7 binary bytes",
            expected_filename="file.bin",
        )
        is None
    )
    # Expired HTML page mapped to EXPIRED_LINK
    expired = classify_html_response_error(
        "https://example.com/share/doc.docx",
        200,
        {"Content-Type": "text/html"},
        b"<!DOCTYPE html><html><title>Link Expired</title><body>No longer available</body></html>",
        expected_filename="doc.docx",
    )
    assert expired is not None
    assert expired.category == FailureCategory.EXPIRED_LINK
