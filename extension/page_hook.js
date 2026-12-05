// ─── Spider Manager · Main-World Network & MediaSource Hook ──────────────────
// Runs in the page's MAIN world at document_start so it intercepts real player
// fetch(), XMLHttpRequest, and MediaSource calls (even on strict CSP pages),
// captures HLS/DASH manifest text directly from the player's response, and
// forwards discoveries to the isolated-world content script via postMessage.
// ─────────────────────────────────────────────────────────────────────────────

(function () {
    "use strict";

    if (window.__spiderPageHookInstalled) return;
    window.__spiderPageHookInstalled = true;

    const MSG_SOURCE = "spider-page-hook";

    function detectType(url = "", contentType = "") {
        const u = String(url || "").trim().toLowerCase();
        const ct = String(contentType || "").toLowerCase().split(";")[0].trim();
        if (!u && !ct) return "";

        if (u.startsWith("blob:")) return "blob";
        if (u.startsWith("magnet:")) return "magnet";
        if (u.startsWith("ftp://") || u.startsWith("ftps://")) return "ftp";

        const pathOnly = u.split("?")[0].split("#")[0];
        if (pathOnly.endsWith(".torrent") || ct === "application/x-bittorrent") return "torrent";

        if (
            u.includes(".m3u8") ||
            u.includes(".m3u") ||
            u.includes("/hls/") ||
            u.includes("format=m3u8") ||
            u.includes("type=m3u8") ||
            ct === "application/vnd.apple.mpegurl" ||
            ct === "application/x-mpegurl" ||
            ct.includes("mpegurl")
        ) {
            return "hls";
        }

        if (
            u.includes(".mpd") ||
            u.includes("/dash/") ||
            u.includes("format=mpd") ||
            ct === "application/dash+xml" ||
            ct.includes("dash+xml")
        ) {
            return "dash";
        }

        if (ct.startsWith("video/") || ct.startsWith("audio/")) {
            return "media";
        }
        if (/\.(mp4|webm|mkv|mov|flv|m4v|mp3|m4a|aac|ogg|opus|flac)(\?|$)/i.test(pathOnly)) {
            return "media";
        }

        return "";
    }

    function isSegmentUrl(url = "") {
        const u = String(url || "").toLowerCase();
        const pathOnly = u.split("?")[0].split("#")[0];
        if (/\.(ts|m4s|cmfv|cmfa)(\?|$)/i.test(pathOnly)) return true;
        return /(\/seg[-_]?\d+|segment[-_]?\d+|chunk[-_]?\d+|frag[-_]?\d+)\.(ts|m4s|mp4|webm)/i.test(u);
    }

    function emitToContent(payload) {
        try {
            window.postMessage(
                {
                    __spiderExtension: true,
                    source: MSG_SOURCE,
                    pageUrl: window.location.href,
                    ...payload,
                },
                "*"
            );
        } catch {
            // Ignore cross-window errors
        }
    }

    // ── MediaSource / URL.createObjectURL hook ─────────────────────────────────
    const NativeMediaSource = window.MediaSource;
    if (NativeMediaSource && NativeMediaSource.prototype) {
        const origAddSourceBuffer = NativeMediaSource.prototype.addSourceBuffer;
        if (typeof origAddSourceBuffer === "function") {
            NativeMediaSource.prototype.addSourceBuffer = function (mimeType) {
                this.__spider_mime = mimeType;
                return origAddSourceBuffer.apply(this, arguments);
            };
        }
    }

    if (typeof URL !== "undefined" && typeof URL.createObjectURL === "function") {
        const origCreateObjectURL = URL.createObjectURL;
        URL.createObjectURL = function (obj) {
            const blobUrl = origCreateObjectURL.apply(URL, arguments);
            try {
                if (
                    (NativeMediaSource && obj instanceof NativeMediaSource) ||
                    (obj && typeof obj === "object" && obj.constructor?.name === "MediaSource")
                ) {
                    window.__spider_last_blob_url = blobUrl;
                }
            } catch {
                // Ignore
            }
            return blobUrl;
        };
    }

    // ── fetch() hook ───────────────────────────────────────────────────────────
    if (typeof window.fetch === "function") {
        const origFetch = window.fetch;
        window.fetch = function (...args) {
            let reqUrl = "";
            try {
                reqUrl =
                    typeof args[0] === "string"
                        ? args[0]
                        : args[0] instanceof Request
                          ? args[0].url
                          : String(args[0]?.url || "");
            } catch {
                reqUrl = "";
            }

            const fetchPromise = origFetch.apply(this, args);

            fetchPromise
                .then((response) => {
                    try {
                        if (!response || !response.ok) return;
                        const finalUrl = response.url || reqUrl;
                        if (!finalUrl || isSegmentUrl(finalUrl)) return;

                        const contentType = (response.headers?.get("content-type") || "")
                            .split(";")[0]
                            .trim();
                        const streamType = detectType(finalUrl, contentType);
                        if (!streamType) return;

                        const blobUrl = window.__spider_last_blob_url || "";

                        if (streamType === "hls" || streamType === "dash") {
                            try {
                                response
                                    .clone()
                                    .text()
                                    .then((text) => {
                                        if (!text || text.length > 2_000_000) return;
                                        const trimmed = text.trim();
                                        const looksLikeHls = trimmed.startsWith("#EXTM3U");
                                        const looksLikeDash =
                                            trimmed.includes("<MPD") ||
                                            trimmed.includes("<AdaptationSet");
                                        if (looksLikeHls || looksLikeDash) {
                                            emitToContent({
                                                type: "STREAM_MANIFEST_DETECTED",
                                                manifestUrl: finalUrl,
                                                manifestText: text,
                                                streamType: looksLikeHls ? "hls" : "dash",
                                                contentType,
                                                blobUrl,
                                            });
                                        } else {
                                            emitToContent({
                                                type: "STREAM_MANIFEST_DETECTED",
                                                manifestUrl: finalUrl,
                                                streamType,
                                                contentType,
                                                blobUrl,
                                            });
                                        }
                                    })
                                    .catch(() => {
                                        emitToContent({
                                            type: "STREAM_MANIFEST_DETECTED",
                                            manifestUrl: finalUrl,
                                            streamType,
                                            contentType,
                                            blobUrl,
                                        });
                                    });
                            } catch {
                                emitToContent({
                                    type: "STREAM_MANIFEST_DETECTED",
                                    manifestUrl: finalUrl,
                                    streamType,
                                    contentType,
                                    blobUrl,
                                });
                            }
                        } else if (streamType === "media") {
                            const contentLength =
                                parseInt(response.headers?.get("content-length") || "0", 10) || 0;
                            if (contentLength === 0 || contentLength >= 32_768) {
                                emitToContent({
                                    type: "MEDIA_URL_DETECTED",
                                    mediaUrl: finalUrl,
                                    contentType,
                                    contentLength,
                                    blobUrl,
                                });
                            }
                        }
                    } catch {
                        // Never break page fetch
                    }
                })
                .catch(() => {});

            return fetchPromise;
        };
    }

    // ── XMLHttpRequest hook ────────────────────────────────────────────────────
    if (typeof XMLHttpRequest !== "undefined" && XMLHttpRequest.prototype) {
        const origOpen = XMLHttpRequest.prototype.open;
        const origSend = XMLHttpRequest.prototype.send;

        XMLHttpRequest.prototype.open = function (method, url) {
            try {
                this.__spider_url = url ? new URL(String(url), window.location.href).toString() : "";
            } catch {
                this.__spider_url = String(url || "");
            }
            return origOpen.apply(this, arguments);
        };

        XMLHttpRequest.prototype.send = function () {
            try {
                if (!this.__spider_hooked) {
                    this.__spider_hooked = true;
                    this.addEventListener("load", function () {
                        try {
                            if (this.status < 200 || this.status >= 400) return;
                            const finalUrl = this.responseURL || this.__spider_url || "";
                            if (!finalUrl || isSegmentUrl(finalUrl)) return;

                            const contentType = (this.getResponseHeader("content-type") || "")
                                .split(";")[0]
                                .trim();
                            const streamType = detectType(finalUrl, contentType);
                            if (!streamType) return;

                            const blobUrl = window.__spider_last_blob_url || "";

                            if (streamType === "hls" || streamType === "dash") {
                                let manifestText = "";
                                if (this.responseType === "" || this.responseType === "text") {
                                    manifestText = this.responseText || "";
                                }
                                const trimmed = manifestText.trim();
                                const detectedType = trimmed.startsWith("#EXTM3U")
                                    ? "hls"
                                    : trimmed.includes("<MPD") || trimmed.includes("<AdaptationSet")
                                      ? "dash"
                                      : streamType;
                                emitToContent({
                                    type: "STREAM_MANIFEST_DETECTED",
                                    manifestUrl: finalUrl,
                                    manifestText:
                                        manifestText.length <= 2_000_000 ? manifestText : "",
                                    streamType: detectedType,
                                    contentType,
                                    blobUrl,
                                });
                            } else if (streamType === "media") {
                                const contentLength =
                                    parseInt(this.getResponseHeader("content-length") || "0", 10) ||
                                    0;
                                if (contentLength === 0 || contentLength >= 32_768) {
                                    emitToContent({
                                        type: "MEDIA_URL_DETECTED",
                                        mediaUrl: finalUrl,
                                        contentType,
                                        contentLength,
                                        blobUrl,
                                    });
                                }
                            }
                        } catch {
                            // Never break page XHR
                        }
                    });
                }
            } catch {
                // Ignore
            }
            return origSend.apply(this, arguments);
        };
    }
})();
