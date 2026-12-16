// ─── Spider Manager · Main-World Network & MediaSource Hook ──────────────────
// Runs in the page's MAIN world at document_start so it intercepts real player
// fetch(), XMLHttpRequest, MediaSource, and JSON player configs (even on strict
// CSP / anti-capture pages) with native function masking, extracts multi-quality
// video variants + subtitles + manifests, and forwards discoveries cleanly.
// ─────────────────────────────────────────────────────────────────────────────

(function () {
    "use strict";

    const HOOK_KEY = Symbol.for("__spider.pageHook.installed");
    if (window[HOOK_KEY] || window.__spiderPageHookInstalled) return;
    try {
        Object.defineProperty(window, HOOK_KEY, { value: true, enumerable: false, configurable: false });
        Object.defineProperty(window, "__spiderPageHookInstalled", { value: true, enumerable: false, configurable: true });
    } catch {
        window.__spiderPageHookInstalled = true;
    }

    const MSG_SOURCE = "spider-page-hook";
    const nativeToStringMap = new WeakMap();
    const xhrStateMap = new WeakMap();
    const msMimeMap = new WeakMap();
    const emittedUrls = new Set();
    let lastBlobUrl = "";

    // ── Stealthy Function.prototype.toString masking (anti-capture evasion) ────
    const origFnToString = Function.prototype.toString;
    function maskNativeFn(wrapperFn, origFn, fallbackName) {
        if (typeof wrapperFn !== "function") return wrapperFn;
        try {
            let nativeStr = "";
            if (typeof origFn === "function") {
                try {
                    nativeStr = origFnToString.call(origFn);
                } catch {
                    nativeStr = "";
                }
            }
            if (!nativeStr) {
                const name = fallbackName || origFn?.name || "";
                nativeStr = `function ${name}() { [native code] }`;
            }
            nativeToStringMap.set(wrapperFn, nativeStr);
            if (origFn && typeof origFn.name === "string") {
                try {
                    Object.defineProperty(wrapperFn, "name", {
                        value: origFn.name,
                        configurable: true,
                    });
                } catch {}
            }
            if (origFn && typeof origFn.length === "number") {
                try {
                    Object.defineProperty(wrapperFn, "length", {
                        value: origFn.length,
                        configurable: true,
                    });
                } catch {}
            }
        } catch {}
        return wrapperFn;
    }

    try {
        const ORIG_TO_STRING_NAME = origFnToString.call(origFnToString);
        const maskedToString = function toString() {
            if (typeof this === "function" && nativeToStringMap.has(this)) {
                return nativeToStringMap.get(this);
            }
            return origFnToString.call(this);
        };
        nativeToStringMap.set(maskedToString, ORIG_TO_STRING_NAME);
        Function.prototype.toString = maskedToString;
    } catch {
        // Ignore if Function.prototype.toString is non-writable
    }

    // ── URL / MIME classification ─────────────────────────────────────────────
    function detectType(url = "", contentType = "") {
        const u = String(url || "").trim().toLowerCase();
        const ct = String(contentType || "").toLowerCase().split(";")[0].trim();
        if (!u && !ct) return "";

        if (u.startsWith("blob:")) return "blob";
        if (u.startsWith("magnet:")) return "magnet";
        if (u.startsWith("ftp://") || u.startsWith("ftps://")) return "ftp";

        const pathOnly = u.split("?")[0].split("#")[0];
        if (pathOnly.endsWith(".torrent") || ct === "application/x-bittorrent") return "torrent";

        // Subtitles first (never misclassify .vtt/.srt segments as TS segments)
        if (
            /\.(vtt|srt|ass|ssa|ttml|dfxp|sbv|srv1|srv2|srv3)(\?|$)/i.test(pathOnly) ||
            ct === "text/vtt" ||
            ct === "application/x-subrip" ||
            ct === "application/ttml+xml" ||
            ct === "application/ttaf+xml" ||
            ct === "text/srt" ||
            (u.includes("api/timedtext") && (u.includes("fmt=") || u.includes("lang=")))
        ) {
            return "subtitle";
        }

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
            u.includes(".ism/manifest") ||
            ct === "application/dash+xml" ||
            ct.includes("dash+xml") ||
            ct === "application/vnd.ms-sstr+xml"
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

    function detectSubtitleFormat(url = "", contentType = "") {
        const pathOnly = String(url || "").toLowerCase().split("?")[0].split("#")[0];
        const m = pathOnly.match(/\.(vtt|srt|ass|ssa|ttml|dfxp|sbv|srv1|srv2|srv3)$/);
        if (m) return m[1];
        const ct = String(contentType || "").toLowerCase();
        if (ct.includes("vtt")) return "vtt";
        if (ct.includes("subrip") || ct.includes("srt")) return "srt";
        if (ct.includes("ttml") || ct.includes("ttaf")) return "ttml";
        if (String(url).includes("fmt=vtt")) return "vtt";
        if (String(url).includes("fmt=srv")) return "vtt";
        return "vtt";
    }

    function inferSubtitleMeta(url = "", contentType = "", extra = {}) {
        let lang = String(extra.lang || extra.srclang || extra.language || "").trim();
        let label = String(extra.label || extra.name || "").trim();
        try {
            const u = new URL(url, window.location.href);
            if (!lang) {
                lang =
                    u.searchParams.get("tlang") ||
                    u.searchParams.get("lang") ||
                    u.searchParams.get("srclang") ||
                    u.searchParams.get("language") ||
                    "";
            }
            if (!label) {
                label = u.searchParams.get("name") || "";
            }
            if (!lang) {
                const seg = (u.pathname.split("/").pop() || "").toLowerCase();
                const m = seg.match(/[._-]([a-z]{2,3}(?:-[a-z]{2,4})?)\.(?:vtt|srt|ass|ssa|ttml)$/i);
                if (m) lang = m[1];
            }
        } catch {}
        return {
            format: detectSubtitleFormat(url, contentType),
            lang: lang || "und",
            label: label || (lang ? lang.toUpperCase() : "Subtitle"),
        };
    }

    function isSegmentUrl(url = "") {
        const u = String(url || "").toLowerCase();
        const pathOnly = u.split("?")[0].split("#")[0];
        if (/\.(ts|m4s|cmfv|cmfa)(\?|$)/i.test(pathOnly)) return true;
        return /(\/seg[-_]?\d+|segment[-_]?\d+|chunk[-_]?\d+|frag[-_]?\d+)\.(ts|m4s|mp4|webm)/i.test(u);
    }

    function inferResolutionFromUrl(url = "") {
        const m = String(url || "").match(/(?:^|[^0-9])(4320|2160|1440|1080|720|540|480|360|240|144)p?(?:[^0-9]|$)/i);
        return m ? `${m[1]}p` : "";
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

    function emitUrlDiscovery(rawUrl, contentType = "", contentLength = 0, extra = {}) {
        if (!rawUrl || typeof rawUrl !== "string") return;
        let finalUrl = rawUrl.trim();
        if (!finalUrl || finalUrl.startsWith("data:") || finalUrl.startsWith("javascript:")) return;
        try {
            if (!/^(https?|blob|magnet|torrent|ftps?):/i.test(finalUrl)) {
                finalUrl = new URL(finalUrl, window.location.href).toString();
            }
        } catch {}
        if (isSegmentUrl(finalUrl)) return;

        const streamType = extra.streamType || detectType(finalUrl, contentType);
        if (!streamType) return;

        const dedupeKey = `${streamType}:${finalUrl}`;
        if (emittedUrls.has(dedupeKey) && !extra.force) return;
        emittedUrls.add(dedupeKey);

        const blobUrl = extra.blobUrl || lastBlobUrl || "";
        if (streamType === "hls" || streamType === "dash") {
            emitToContent({
                type: "STREAM_MANIFEST_DETECTED",
                manifestUrl: finalUrl,
                manifestText: extra.manifestText || "",
                streamType,
                contentType,
                blobUrl,
            });
        } else if (streamType === "subtitle") {
            const subMeta = inferSubtitleMeta(finalUrl, contentType, extra);
            emitToContent({
                type: "SUBTITLE_DETECTED",
                subtitleUrl: finalUrl,
                format: subMeta.format,
                lang: subMeta.lang,
                label: subMeta.label,
                contentType,
            });
        } else if (streamType === "media") {
            if (contentLength === 0 || contentLength >= 32_768) {
                emitToContent({
                    type: "MEDIA_URL_DETECTED",
                    mediaUrl: finalUrl,
                    contentType,
                    contentLength,
                    blobUrl,
                    resolution: extra.resolution || inferResolutionFromUrl(finalUrl),
                    qualityLabel: extra.qualityLabel || "",
                    width: extra.width || 0,
                    height: extra.height || 0,
                    bandwidth: extra.bandwidth || 0,
                    groupKey: extra.groupKey || "",
                });
            }
        }
    }

    // ── Player JSON / Config deep media & subtitle scanner ────────────────────
    function extractResolutionLabel(obj) {
        if (!obj || typeof obj !== "object") return { resolution: "", qualityLabel: "", width: 0, height: 0 };
        const h = Number(obj.height || obj.res || 0) || 0;
        const w = Number(obj.width || 0) || 0;
        const rawLabel = String(
            obj.qualityLabel || obj.label || obj.quality || obj.resolution || ""
        ).trim();
        let resolution = "";
        if (h >= 144 && h <= 4320) {
            resolution = `${h}p`;
        } else if (rawLabel) {
            const m = rawLabel.match(/(4320|2160|1440|1080|720|540|480|360|240|144)p?/i);
            if (m) resolution = `${m[1]}p`;
        }
        return { resolution, qualityLabel: rawLabel || resolution, width: w, height: h };
    }

    function scanParsedObject(node, sourceUrl, depth = 0, stats = { visited: 0 }) {
        if (!node || typeof node !== "object" || depth > 8 || stats.visited > 2500) return;
        stats.visited++;

        if (Array.isArray(node)) {
            for (let i = 0; i < node.length && stats.visited <= 2500; i++) {
                scanParsedObject(node[i], sourceUrl, depth + 1, stats);
            }
            return;
        }

        // 1. Subtitle / caption track objects ({ kind: "captions", file/src/url/baseUrl })
        const kind = String(node.kind || node.type || "").toLowerCase();
        const candidateUrl = node.baseUrl || node.url || node.src || node.file || node.hlsManifestUrl || node.dashManifestUrl || "";
        const isSubtitleObj =
            kind.includes("sub") ||
            kind.includes("caption") ||
            (typeof node.vssId === "string" && typeof node.baseUrl === "string") ||
            (typeof node.srclang === "string" && typeof candidateUrl === "string");

        if (isSubtitleObj && typeof candidateUrl === "string" && candidateUrl.startsWith("http")) {
            const nameVal =
                typeof node.name === "object" && node.name !== null
                    ? node.name.simpleText || node.name.runs?.[0]?.text || ""
                    : node.label || node.name || "";
            emitUrlDiscovery(candidateUrl, node.mimeType || "", 0, {
                streamType: "subtitle",
                lang: node.languageCode || node.srclang || node.lang || "",
                label: nameVal,
            });
        }

        // 2. Check explicit manifest or video fields on this object
        const resInfo = extractResolutionLabel(node);
        const bw = Number(node.bitrate || node.bandwidth || 0) || 0;

        for (const [k, v] of Object.entries(node)) {
            if (typeof v === "string") {
                const trimmed = v.trim();
                if (!trimmed || trimmed.length > 4096) continue;
                if (trimmed.startsWith("http://") || trimmed.startsWith("https://") || trimmed.startsWith("/")) {
                    const detected = detectType(trimmed, node.mimeType || node.type || "");
                    if (detected === "hls" || detected === "dash" || detected === "subtitle") {
                        emitUrlDiscovery(trimmed, node.mimeType || "", 0, {
                            streamType: detected,
                            lang: node.languageCode || node.srclang || node.lang || "",
                            label: node.label || "",
                        });
                    } else if (
                        detected === "media" ||
                        (trimmed.includes("videoplayback") && !trimmed.includes("mime=text"))
                    ) {
                        emitUrlDiscovery(trimmed, node.mimeType || "video/mp4", Number(node.contentLength || node.size || 0) || 0, {
                            streamType: "media",
                            resolution: resInfo.resolution,
                            qualityLabel: resInfo.qualityLabel,
                            width: resInfo.width,
                            height: resInfo.height,
                            bandwidth: bw,
                            groupKey: sourceUrl,
                        });
                    } else if (/hls/i.test(k) && trimmed.startsWith("http")) {
                        emitUrlDiscovery(trimmed, "application/vnd.apple.mpegurl", 0, { streamType: "hls" });
                    } else if (/dash/i.test(k) && trimmed.startsWith("http")) {
                        emitUrlDiscovery(trimmed, "application/dash+xml", 0, { streamType: "dash" });
                    }
                }
            } else if (v && typeof v === "object") {
                scanParsedObject(v, sourceUrl, depth + 1, stats);
            }
        }
    }

    function scanJsonPayloadForMedia(text, sourceUrl) {
        if (!text || text.length > 1_500_000) return;
        const quickSignal = /(?:\.m3u8|\.mpd|\.vtt|\.srt|\.ass|\.ttml|\.mp4|streamingData|hlsManifestUrl|dashManifestUrl|captionTracks|timedtext|videoplayback)/i;
        if (!quickSignal.test(text)) return;

        let parsed = null;
        try {
            parsed = JSON.parse(text);
        } catch {
            parsed = null;
        }
        if (parsed && typeof parsed === "object") {
            scanParsedObject(parsed, sourceUrl, 0, { visited: 0 });
            return;
        }

        // Fallback regex scan on JS/JSON-like snippets for unescaped or slash-escaped URLs
        const normalized = text.replace(/\\\//g, "/").replace(/\\u0026/g, "&");
        const urlRe = /https?:\/\/[^\s"'<>\\`]+?\.(?:m3u8|mpd|vtt|srt|ass|ssa|ttml|mp4|webm|m4a)(?:\?[^\s"'<>\\`]*)?/gi;
        let match;
        let count = 0;
        while ((match = urlRe.exec(normalized)) !== null && count < 40) {
            count++;
            emitUrlDiscovery(match[0], "", 0, { groupKey: sourceUrl });
        }
    }

    // ── MediaSource / URL.createObjectURL hook ─────────────────────────────────
    const NativeMediaSource = window.MediaSource;
    if (NativeMediaSource && NativeMediaSource.prototype) {
        const origAddSourceBuffer = NativeMediaSource.prototype.addSourceBuffer;
        if (typeof origAddSourceBuffer === "function") {
            NativeMediaSource.prototype.addSourceBuffer = maskNativeFn(
                function addSourceBuffer(mimeType) {
                    try {
                        msMimeMap.set(this, mimeType);
                    } catch {}
                    return origAddSourceBuffer.apply(this, arguments);
                },
                origAddSourceBuffer,
                "addSourceBuffer"
            );
        }
    }

    if (typeof URL !== "undefined" && typeof URL.createObjectURL === "function") {
        const origCreateObjectURL = URL.createObjectURL;
        URL.createObjectURL = maskNativeFn(
            function createObjectURL(obj) {
                const blobUrl = origCreateObjectURL.apply(URL, arguments);
                try {
                    if (
                        (NativeMediaSource && obj instanceof NativeMediaSource) ||
                        (obj && typeof obj === "object" && obj.constructor?.name === "MediaSource")
                    ) {
                        lastBlobUrl = blobUrl;
                    }
                } catch {
                    // Ignore
                }
                return blobUrl;
            },
            origCreateObjectURL,
            "createObjectURL"
        );
    }

    // ── HTMLMediaElement src property setter hook ─────────────────────────────
    try {
        if (typeof HTMLMediaElement !== "undefined" && HTMLMediaElement.prototype) {
            const srcDesc = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, "src");
            if (srcDesc && typeof srcDesc.set === "function" && srcDesc.configurable) {
                const origSetSrc = srcDesc.set;
                const wrappedSetter = maskNativeFn(
                    function set(value) {
                        try {
                            if (typeof value === "string" && value && !value.startsWith("data:")) {
                                emitUrlDiscovery(value, "video/mp4", 0, { groupKey: "dom-src" });
                            }
                        } catch {}
                        return origSetSrc.call(this, value);
                    },
                    origSetSrc,
                    "set src"
                );
                Object.defineProperty(HTMLMediaElement.prototype, "src", {
                    get: srcDesc.get,
                    set: wrappedSetter,
                    enumerable: srcDesc.enumerable,
                    configurable: true,
                });
            }
        }
    } catch {
        // Non-configurable in restricted environments
    }

    // ── fetch() hook ───────────────────────────────────────────────────────────
    if (typeof window.fetch === "function") {
        const origFetch = window.fetch;
        window.fetch = maskNativeFn(
            function fetch(...args) {
                let reqUrl = "";
                try {
                    reqUrl =
                        typeof args[0] === "string"
                            ? args[0]
                            : args[0] && typeof args[0] === "object" && typeof args[0].url === "string"
                              ? args[0].url
                              : String(args[0] || "");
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
                                .trim()
                                .toLowerCase();
                            const streamType = detectType(finalUrl, contentType);
                            const blobUrl = lastBlobUrl || "";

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
                                            emitToContent({
                                                type: "STREAM_MANIFEST_DETECTED",
                                                manifestUrl: finalUrl,
                                                manifestText: looksLikeHls || looksLikeDash ? text : "",
                                                streamType: looksLikeHls ? "hls" : looksLikeDash ? "dash" : streamType,
                                                contentType,
                                                blobUrl,
                                            });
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
                            } else if (streamType === "subtitle") {
                                emitUrlDiscovery(finalUrl, contentType, 0, { streamType: "subtitle" });
                            } else if (streamType === "media") {
                                const contentLength =
                                    parseInt(response.headers?.get("content-length") || "0", 10) || 0;
                                emitUrlDiscovery(finalUrl, contentType, contentLength, {
                                    streamType: "media",
                                    blobUrl,
                                    force: true,
                                });
                            } else if (
                                contentType.includes("json") ||
                                contentType.includes("javascript") ||
                                (contentType === "text/plain" && /player|config|video|stream|media|api/i.test(finalUrl))
                            ) {
                                try {
                                    response
                                        .clone()
                                        .text()
                                        .then((text) => scanJsonPayloadForMedia(text, finalUrl))
                                        .catch(() => {});
                                } catch {}
                            }
                        } catch {
                            // Never break page fetch
                        }
                    })
                    .catch(() => {});

                return fetchPromise;
            },
            origFetch,
            "fetch"
        );
    }

    // ── XMLHttpRequest hook ────────────────────────────────────────────────────
    if (typeof XMLHttpRequest !== "undefined" && XMLHttpRequest.prototype) {
        const origOpen = XMLHttpRequest.prototype.open;
        const origSend = XMLHttpRequest.prototype.send;

        XMLHttpRequest.prototype.open = maskNativeFn(
            function open(method, url) {
                try {
                    const resolved = url ? new URL(String(url), window.location.href).toString() : "";
                    const prev = xhrStateMap.get(this) || {};
                    xhrStateMap.set(this, { ...prev, url: resolved });
                } catch {
                    const prev = xhrStateMap.get(this) || {};
                    xhrStateMap.set(this, { ...prev, url: String(url || "") });
                }
                return origOpen.apply(this, arguments);
            },
            origOpen,
            "open"
        );

        XMLHttpRequest.prototype.send = maskNativeFn(
            function send() {
                try {
                    const state = xhrStateMap.get(this) || {};
                    if (!state.hooked) {
                        state.hooked = true;
                        xhrStateMap.set(this, state);
                        this.addEventListener("load", function () {
                            try {
                                if (this.status < 200 || this.status >= 400) return;
                                const curState = xhrStateMap.get(this) || {};
                                const finalUrl = this.responseURL || curState.url || "";
                                if (!finalUrl || isSegmentUrl(finalUrl)) return;

                                const contentType = (this.getResponseHeader("content-type") || "")
                                    .split(";")[0]
                                    .trim()
                                    .toLowerCase();
                                const streamType = detectType(finalUrl, contentType);
                                const blobUrl = lastBlobUrl || "";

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
                                } else if (streamType === "subtitle") {
                                    emitUrlDiscovery(finalUrl, contentType, 0, { streamType: "subtitle" });
                                } else if (streamType === "media") {
                                    const contentLength =
                                        parseInt(this.getResponseHeader("content-length") || "0", 10) ||
                                        0;
                                    emitUrlDiscovery(finalUrl, contentType, contentLength, {
                                        streamType: "media",
                                        blobUrl,
                                        force: true,
                                    });
                                } else if (
                                    (this.responseType === "" || this.responseType === "text") &&
                                    (contentType.includes("json") ||
                                        contentType.includes("javascript") ||
                                        (contentType === "text/plain" && /player|config|video|stream|media|api/i.test(finalUrl)))
                                ) {
                                    scanJsonPayloadForMedia(this.responseText || "", finalUrl);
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
            },
            origSend,
            "send"
        );
    }

    // ── PerformanceObserver resource scanner (workers / early preload / beacons)
    function inspectResourceEntry(entry) {
        try {
            const resUrl = entry && entry.name;
            if (!resUrl || !/^https?:/i.test(resUrl) || isSegmentUrl(resUrl)) return;
            const pathOnly = resUrl.toLowerCase().split("?")[0].split("#")[0];
            if (/\.(js|css|png|jpg|jpeg|gif|webp|svg|ico|woff2?|ttf|otf|eot)(\?|$)/i.test(pathOnly)) return;
            const st = detectType(resUrl, "");
            if (st === "hls" || st === "dash" || st === "subtitle" || st === "media" || /videoplayback/i.test(resUrl)) {
                emitUrlDiscovery(resUrl, "", Number(entry.encodedBodySize || entry.transferSize || 0) || 0, {
                    streamType: st || (/videoplayback/i.test(resUrl) ? "media" : ""),
                });
            }
        } catch {}
    }

    try {
        if (typeof performance !== "undefined" && typeof performance.getEntriesByType === "function") {
            for (const entry of performance.getEntriesByType("resource")) {
                inspectResourceEntry(entry);
            }
        }
        if (typeof PerformanceObserver === "function") {
            const obs = new PerformanceObserver((list) => {
                for (const entry of list.getEntries()) {
                    inspectResourceEntry(entry);
                }
            });
            obs.observe({ type: "resource", buffered: true });
        }
    } catch {}
})();
