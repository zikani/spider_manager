// ─── Spider Manager · Background Service Worker v2.0 ─────────────────────────
//
// v2 improvements:
//   • Full HLS/DASH/blob download pipeline
//   • Intercepts ALL browser downloads (not just media extensions)
//   • Smart stream-type detection with Content-Type awareness
//   • Blob URL capture via tab scripting
//   • Quality selector sends correct variant URL to native app
//   • Download-mode flag on every payload (direct/stream_hls/stream_dash/blob)
//   • GET_QUALITIES returns formats for direct files too (size / type badge)
//   • Context menu extended: image, audio, video, link, page
//   • Queue priority lanes: high / normal / low
//   • Download history with retry count and error messages
//   • Stale header map pruning on startup and every 5 minutes
//   • Per-item retry with exponential back-off
//   • onInstalled / onStartup unified setup
// ─────────────────────────────────────────────────────────────────────────────

"use strict";

// ─── Constants ────────────────────────────────────────────────────────────────

const HOST_NAME             = "com.spidermanager.bridge";
const MAX_DETECTED_MEDIA    = 200;
const MAX_HEADERS_AGE       = 300_000;      // 5 min
const MAX_RETRY_ATTEMPTS    = 3;
const RETRY_BASE_DELAY      = 1_500;        // ms  (doubles each retry)
const MAX_HISTORY           = 200;
const PRUNE_INTERVAL        = 300_000;      // 5 min
const MAX_QUEUE_SIZE        = 500;

// File extensions that indicate a downloadable media file
const MEDIA_EXTENSIONS = new Set([
    ".mp4", ".mp3", ".mkv", ".webm", ".m3u8", ".m3u", ".mpd",
    ".ts",  ".flv", ".avi", ".mov",  ".wmv",  ".aac", ".ogg",
    ".opus",".flac",".wav", ".m4a",  ".m4v",  ".3gp", ".f4v",
    ".f4m", ".divx",".rm",  ".rmvb", ".vob",  ".ogv",
    ".torrent",  // BitTorrent files
]);

// Content-Type → stream type mapping
const STREAM_CONTENT_TYPES = {
    "application/vnd.apple.mpegurl":  "hls",
    "application/x-mpegurl":          "hls",
    "application/dash+xml":           "dash",
    "video/mp2t":                     "hls",
    "application/f4m+xml":            "hds",
    "application/vnd.ms-sstr+xml":    "smooth",
    "application/x-bittorrent":       "torrent",
};

// ─── State & MV3 Session Persistence ──────────────────────────────────────────

const SESSION_STATE_KEY    = "spider_extension_state_v1";
let   detectedMedia        = [];
const requestHeadersMap    = new Map();    // url → { requestHeaders, responseHeaders, method, statusCode, contentType, timestamp }
const hlsStreams           = new Map();    // manifestUrl → parsed HLS info
const videoStreams         = new Map();    // url → platform / DASH info
const inFlightManifests    = new Map();    // manifestUrl → Promise<info|null>
let   downloadQueue        = [];
let   downloadHistory      = [];
let   queueRunning         = false;
let   _hydratePromise      = null;
let   _persistTimer        = null;

async function ensureHydrated() {
    if (_hydratePromise) return _hydratePromise;
    _hydratePromise = (async () => {
        try {
            if (!chrome?.storage?.session) return;
            const data = await chrome.storage.session.get(SESSION_STATE_KEY);
            const saved = data?.[SESSION_STATE_KEY];
            if (!saved || typeof saved !== "object") return;

            if (Array.isArray(saved.detectedMedia) && detectedMedia.length === 0) {
                detectedMedia = saved.detectedMedia.slice(-MAX_DETECTED_MEDIA);
            }
            if (Array.isArray(saved.hlsStreams)) {
                for (const [k, v] of saved.hlsStreams) {
                    if (k && v && !hlsStreams.has(k)) hlsStreams.set(k, v);
                }
            }
            if (Array.isArray(saved.videoStreams)) {
                for (const [k, v] of saved.videoStreams) {
                    if (k && v && !videoStreams.has(k)) videoStreams.set(k, v);
                }
            }
        } catch (err) {
            console.warn("[Spider] Session hydration failed:", err);
        }
    })();
    return _hydratePromise;
}

function persistState() {
    if (!chrome?.storage?.session) return;
    clearTimeout(_persistTimer);
    _persistTimer = setTimeout(() => {
        try {
            const payload = {
                detectedMedia: detectedMedia.slice(-MAX_DETECTED_MEDIA),
                hlsStreams:    Array.from(hlsStreams.entries()).slice(-60),
                videoStreams:  Array.from(videoStreams.entries()).slice(-60),
            };
            chrome.storage.session.set({ [SESSION_STATE_KEY]: payload }).catch(() => {});
        } catch {}
    }, 100);
}

function notifyMediaUpdated(tabId = null) {
    try {
        chrome.runtime.sendMessage({ type: "MEDIA_UPDATED", tabId }).catch(() => {});
    } catch {}
}

ensureHydrated();

// ─── Utility ──────────────────────────────────────────────────────────────────

const sleep = ms => new Promise(r => setTimeout(r, ms));

function generateId() {
    return `${Date.now()}-${Math.random().toString(36).slice(2, 9)}`;
}

function urlExtension(url = "") {
    try {
        const path = new URL(url).pathname.toLowerCase();
        const dot  = path.lastIndexOf(".");
        return dot >= 0 ? path.slice(dot) : "";
    } catch {
        return "";
    }
}

function isSegmentFragmentUrl(url = "") {
    const ext = urlExtension(url);
    if (ext === ".ts" || ext === ".m4s" || ext === ".cmfv" || ext === ".cmfa") return true;
    const u = url.toLowerCase();
    return /(\/seg[-_]?\d+|segment[-_]?\d+|chunk[-_]?\d+|frag[-_]?\d+)\.(ts|m4s|mp4|webm)/i.test(u);
}

function inferResolutionFromText(text = "") {
    if (!text) return "";
    const str = String(text);
    const dimMatch = str.match(/(\d{3,4})\s*[x×]\s*(\d{3,4})/i);
    if (dimMatch) {
        const w = parseInt(dimMatch[1], 10);
        const h = parseInt(dimMatch[2], 10);
        if (w > 0 && h > 0) {
            const val = h > w ? w : h;
            if (val >= 144 && val <= 4320) return `${val}p`;
        }
    }
    const pMatch = str.match(/(?:^|[\/_\-=.?,\s\[(\b])(4320|2160|1440|1080|720|540|480|360|240|144)p?(?:[\/_\-=.?&#,\s\])\b]|$)/i);
    if (pMatch) return `${pMatch[1]}p`;
    if (/\b4k\b|uhd/i.test(str)) return "2160p";
    if (/\bfhd\b/i.test(str)) return "1080p";
    if (/\bhd\b/i.test(str)) return "720p";
    return "";
}

function inferResolutionFromUrl(url = "") {
    if (!url) return "";
    try {
        const u = new URL(url);
        const combined = `${u.pathname}${u.search}`;
        return inferResolutionFromText(combined);
    } catch {
        return inferResolutionFromText(url);
    }
}

function isMediaUrl(url = "", contentType = "") {
    if (!url) return false;
    const urlLower = url.toLowerCase();

    // Content-Type check first (critical for disguised or extensionless stream URLs)
    const ct = (contentType || "").toLowerCase().split(";")[0].trim();
    if (ct.startsWith("video/") || ct.startsWith("audio/")) return true;
    if (Object.keys(STREAM_CONTENT_TYPES).includes(ct)) return true;
    if (["mpegurl", "dash+xml", "f4m+xml", "ms-sstr+xml", "bittorrent"].some(p => ct.includes(p))) return true;

    // Ignore browser internal & static non-media asset extensions when Content-Type wasn't media
    const ext = urlExtension(url);
    if ([".js", ".mjs", ".css", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".woff", ".woff2", ".ttf", ".json"].includes(ext)) {
        return false;
    }

    // FTP/FTPS, Magnet, Blob
    if (urlLower.startsWith("ftp://") || urlLower.startsWith("ftps://")) return true;
    if (urlLower.startsWith("magnet:")) return true;
    if (urlLower.startsWith("blob:")) return true;

    // Extension check
    if (MEDIA_EXTENSIONS.has(ext)) return true;

    // Explicit streaming manifest & media URL indicators
    const streamPatterns = [
        ".m3u8", ".m3u", ".mpd", ".f4m", ".ism", ".ismc", ".isml",
        "/hls/", "hls/stream", "hls/live", "hls/vod", "hls/master",
        "format=m3u8", "type=m3u8", "format=mpd",
        "/dash/", "dash/manifest", "dash/stream",
        "/smooth/", "smooth/streaming",
        "/hds/", "hds/f4m",
        "videoplayback", "googlevideo.com",
        "master.m3u8", "playlist.m3u8", "index.m3u8", "manifest.m3u8", "manifest.mpd",
    ];
    if (streamPatterns.some(p => urlLower.includes(p))) return true;

    return false;
}

function parseMagnetMeta(url = "") {
    const out = { dn: "", infoHash: "", trackerCount: 0, trackers: [] };
    if (!url || !String(url).toLowerCase().startsWith("magnet:")) return out;
    try {
        const qIdx = url.indexOf("?");
        const query = qIdx >= 0 ? url.slice(qIdx + 1) : "";
        const params = new URLSearchParams(query);
        const xt = params.get("xt") || "";
        const m = xt.match(/urn:(?:btih|btmh):([a-zA-Z0-9]+)/i);
        if (m) out.infoHash = m[1].toLowerCase();
        out.dn = (params.get("dn") || "").trim();
        out.trackers = params.getAll("tr").filter(Boolean);
        out.trackerCount = out.trackers.length;
    } catch {}
    return out;
}

// ─── Stream type detection ────────────────────────────────────────────────────

function detectStreamType(url = "", contentType = "") {
    if (!url) return "";
    const urlLower = url.trim().toLowerCase();
    const pathOnly = urlLower.split("?")[0].split("#")[0];

    if (urlLower.startsWith("blob:")) return "blob";

    // FTP/FTPS
    if (urlLower.startsWith("ftp://") || urlLower.startsWith("ftps://")) return "ftp";

    // Magnet links
    if (urlLower.startsWith("magnet:")) return "magnet";

    // Torrent files (with or without query params)
    if (urlLower.startsWith("torrent:") || pathOnly.endsWith(".torrent")) return "torrent";

    // HLS (enhanced detection)
    if (urlLower.includes(".m3u8") || urlLower.includes(".m3u") ||
        urlLower.includes("/hls/")  || urlLower.includes("hls/stream") ||
        urlLower.includes("hls/live") || urlLower.includes("hls/vod") ||
        urlLower.includes("hls/master") || urlLower.includes("master.m3u8") ||
        urlLower.includes("playlist.m3u8") || urlLower.includes("index.m3u8")) return "hls";

    // DASH (enhanced detection)
    if (urlLower.includes(".mpd") || urlLower.includes("/dash/") ||
        urlLower.includes("dash/manifest") || urlLower.includes("dash/stream")) return "dash";

    // HDS (HTTP Dynamic Streaming)
    if (urlLower.includes(".f4m") || urlLower.includes("/hds/") ||
        urlLower.includes("hds/f4m")) return "hds";

    // Smooth Streaming
    if (urlLower.includes(".ism") || urlLower.includes("/smooth/") ||
        urlLower.includes("smooth/streaming") || urlLower.includes("ms-sstr")) return "smooth";

    // Content-Type fallback
    const ct = (contentType || "").toLowerCase().split(";")[0].trim();
    return STREAM_CONTENT_TYPES[ct] || "";
}

function streamTypeToDownloadMode(streamType) {
    return {
        hls:     "stream_hls",
        dash:    "stream_dash",
        hds:     "stream_hls",
        smooth:  "stream_hls",
        blob:    "blob",
        ftp:     "direct",
        magnet:  "torrent",
        torrent: "torrent",
    }[streamType] || "direct";
}

// ─── Codec simplifier ─────────────────────────────────────────────────────────

function simplifyCodec(raw = "") {
    const map = {
        avc1: "H.264", hvc1: "H.265", hev1: "H.265",
        vp09: "VP9",   vp8:  "VP8",   av01: "AV1",
        mp4a: "AAC",   opus: "Opus",  ec_3: "EC-3", ac_3: "AC-3",
        mp3:  "MP3",   flac: "FLAC",  vp6f: "VP6",
    };
    return raw.split(",")
        .map(c => map[c.split(".")[0].toLowerCase()] || c.split(".")[0])
        .filter((v, i, a) => a.indexOf(v) === i)
        .join(" + ") || raw;
}

// ─── Safe manifest text fetcher & parsers ─────────────────────────────────────

function sanitizeFetchHeaders(reqHeaders = {}) {
    const safe = {};
    const forbidden = new Set([
        "cookie", "referer", "origin", "host", "user-agent",
        "content-length", "connection", "accept-encoding",
    ]);
    for (const [k, v] of Object.entries(reqHeaders || {})) {
        const kl = k.toLowerCase();
        if (forbidden.has(kl) || kl.startsWith("sec-") || kl.startsWith("proxy-")) continue;
        safe[k] = v;
    }
    return safe;
}

async function fetchManifestText(url, reqHeaders = {}, tabId = null) {
    try {
        const res = await fetch(url, {
            headers: sanitizeFetchHeaders(reqHeaders),
            credentials: "include",
        });
        if (res.ok) {
            return await res.text();
        }
    } catch {}

    if (tabId != null && tabId >= 0) {
        try {
            const resp = await chrome.tabs.sendMessage(tabId, { type: "FETCH_TEXT", url });
            if (resp?.ok && typeof resp.text === "string" && resp.text.length > 0) {
                return resp.text;
            }
        } catch {}
    }
    return null;
}

function parseHLSPlaylistText(url, text) {
    if (!text || typeof text !== "string") return null;
    const lines = text.split(/\r?\n/).map(l => l.trim()).filter(Boolean);
    if (!lines.length) return null;

    const baseUrl = new URL(url);
    const isMaster = lines.some(l => l.startsWith("#EXT-X-STREAM-INF"));

    if (!isMaster) {
        const segmentUrls = [];
        let totalDuration = 0;

        for (const line of lines) {
            if (line.startsWith("#EXTINF:")) {
                const dur = parseFloat(line.slice(8));
                if (!isNaN(dur)) totalDuration += dur;
            } else if (!line.startsWith("#")) {
                try {
                    segmentUrls.push(
                        line.startsWith("http") ? line : new URL(line, baseUrl).toString()
                    );
                } catch {}
            }
        }
        const inferredRes = inferResolutionFromUrl(url) || "Source";
        return {
            url,
            type: "media",
            totalDuration,
            segmentCount: segmentUrls.length,
            variants: [{
                url,
                label:        inferredRes,
                resolution:   inferredRes,
                height:       parseInt(inferredRes, 10) || 0,
                bandwidth:    0,
                type:         "hls",
                segmentCount: segmentUrls.length,
                totalDuration,
            }],
        };
    }

    // Master playlist — parse all video variants and optional audio tracks
    const variants = [];
    const seenVariantKeys = new Set();
    let current = null;

    for (const line of lines) {
        if (line.startsWith("#EXT-X-STREAM-INF:")) {
            current = { type: "hls" };

            const bwMatch = line.match(/(?:AVERAGE-)?BANDWIDTH=(\d+)/i) || line.match(/BANDWIDTH=(\d+)/i);
            if (bwMatch) {
                current.bandwidth     = parseInt(bwMatch[1], 10);
                current.bandwidthMbps = (current.bandwidth / 1_000_000).toFixed(2);
            }

            const resMatch = line.match(/RESOLUTION=(\d+)\s*x\s*(\d+)/i);
            if (resMatch) {
                current.width      = parseInt(resMatch[1], 10);
                current.height     = parseInt(resMatch[2], 10);
                const labelHeight  = current.height > current.width ? current.width : current.height;
                current.resolution = `${labelHeight}p`;
            }

            const fpsMatch = line.match(/FRAME-RATE=([\d.]+)/i);
            if (fpsMatch) current.fps = String(Math.round(parseFloat(fpsMatch[1])));

            const codecMatch = line.match(/CODECS="([^"]+)"/i);
            if (codecMatch) current.codec = simplifyCodec(codecMatch[1]);

            const nameMatch = line.match(/NAME="([^"]+)"/i) || line.match(/VIDEO="([^"]+)"/i);
            if (nameMatch) current.name = nameMatch[1];

        } else if (current && !line.startsWith("#")) {
            try {
                current.url = line.startsWith("http")
                    ? line
                    : new URL(line, baseUrl).toString();
            } catch {
                current = null;
                continue;
            }

            if (!current.resolution) {
                const fromName = inferResolutionFromText(current.name || "");
                const fromUrl  = inferResolutionFromUrl(current.url);
                const inferred = fromName || fromUrl;
                if (inferred) {
                    current.resolution = inferred;
                    current.height = parseInt(inferred, 10) || 0;
                }
            }

            current.label = current.resolution
                ? `${current.resolution}${current.fps ? ` · ${current.fps}fps` : ""}`
                : (current.name || (current.bandwidthMbps ? `${current.bandwidthMbps} Mbps` : "Auto"));

            const dedupeKey = `${current.url}|${current.resolution || ""}|${current.bandwidth || 0}`;
            if (!seenVariantKeys.has(dedupeKey)) {
                seenVariantKeys.add(dedupeKey);
                variants.push(current);
            }
            current = null;
        }
    }

    // Also collect external audio renditions if listed
    for (const line of lines) {
        if (!line.startsWith("#EXT-X-MEDIA:")) continue;
        if (!/TYPE=AUDIO/i.test(line)) continue;
        const uriMatch = line.match(/URI="([^"]+)"/i);
        if (!uriMatch) continue;
        try {
            const audioUrl = new URL(uriMatch[1], baseUrl).toString();
            const langMatch = line.match(/LANGUAGE="([^"]+)"/i);
            const nameMatch = line.match(/NAME="([^"]+)"/i);
            const lang = langMatch?.[1] || "";
            const name = nameMatch?.[1] || (lang ? `Audio (${lang})` : "Audio");
            variants.push({
                url:        audioUrl,
                type:       "audio",
                resolution: "audio",
                lang,
                label:      name,
                bandwidth:  0,
            });
        } catch {}
    }

    variants.sort((a, b) => {
        const isAudioA = a.type === "audio";
        const isAudioB = b.type === "audio";
        if (isAudioA !== isAudioB) return isAudioA ? 1 : -1;
        const hA = parseInt(a.resolution, 10) || a.height || 0;
        const hB = parseInt(b.resolution, 10) || b.height || 0;
        if (hB !== hA) return hB - hA;
        return (b.bandwidth || 0) - (a.bandwidth || 0);
    });

    return { url, type: "master", variants };
}

async function parseHLSPlaylist(url, reqHeaders = {}, tabId = null, preloadedText = null) {
    if (preloadedText) {
        try {
            return parseHLSPlaylistText(url, preloadedText);
        } catch (err) {
            console.error("[Spider] Inline HLS parse failed:", err);
        }
    }
    if (inFlightManifests.has(url)) {
        return inFlightManifests.get(url);
    }
    const promise = (async () => {
        try {
            const text = await fetchManifestText(url, reqHeaders, tabId);
            if (!text) return null;
            return parseHLSPlaylistText(url, text);
        } catch (err) {
            console.error("[Spider] HLS parse failed:", err);
            return null;
        } finally {
            inFlightManifests.delete(url);
        }
    })();
    inFlightManifests.set(url, promise);
    return promise;
}

// ─── DASH manifest parser ─────────────────────────────────────────────────────

function parseXmlAttributes(attrText = "") {
    const attrs = {};
    const re = /([a-zA-Z0-9_:-]+)\s*=\s*["']([^"']*)["']/g;
    let m;
    while ((m = re.exec(attrText)) !== null) {
        attrs[m[1]] = m[2];
    }
    return attrs;
}

function parseDASHManifestText(url, text) {
    if (!text || (!text.includes("<AdaptationSet") && !text.includes("<Representation"))) {
        return null;
    }

    const variants = [];
    const globalBaseMatch = text.match(/<BaseURL[^>]*>([^<]+)<\/BaseURL>/i);
    const globalBase = globalBaseMatch ? globalBaseMatch[1].trim() : "";

    const adaptRe = /<AdaptationSet\b([^>]*)>([\s\S]*?)<\/AdaptationSet>/gi;
    let adaptMatch;
    while ((adaptMatch = adaptRe.exec(text)) !== null) {
        const setAttrs = parseXmlAttributes(adaptMatch[1]);
        const setBody = adaptMatch[2];
        const mimeType = setAttrs.mimeType || "";
        const isVideo = mimeType.includes("video") || /<Representation\b[^>]*width=/i.test(setBody);
        const isAudio = mimeType.includes("audio");
        const lang = setAttrs.lang || "";
        if (!isVideo && !isAudio) continue;

        const repRe = /<Representation\b([^>]*)(?:\/>|>([\s\S]*?)<\/Representation>)/gi;
        let repMatch;
        while ((repMatch = repRe.exec(setBody)) !== null) {
            const repAttrs = parseXmlAttributes(repMatch[1]);
            const repBody = repMatch[2] || "";
            const width = parseInt(repAttrs.width || "0", 10);
            const height = parseInt(repAttrs.height || "0", 10);
            const bandwidth = parseInt(repAttrs.bandwidth || "0", 10);
            const codecs = repAttrs.codecs || setAttrs.codecs || "";
            const repId = repAttrs.id || "";
            const fps = repAttrs.frameRate || setAttrs.frameRate || "";

            const repBaseMatch = repBody.match(/<BaseURL[^>]*>([^<]+)<\/BaseURL>/i)
                || setBody.match(/<BaseURL[^>]*>([^<]+)<\/BaseURL>/i);
            const baseVal = repBaseMatch ? repBaseMatch[1].trim() : globalBase;
            let segUrl = url;
            if (baseVal) {
                try { segUrl = new URL(baseVal, url).toString(); } catch {}
            }

            variants.push({
                url:           segUrl,
                manifestUrl:   url,
                bandwidth,
                bandwidthMbps: (bandwidth / 1_000_000).toFixed(2),
                resolution:    height ? `${height}p` : (isAudio ? "audio" : "unknown"),
                width,
                height,
                fps,
                codec:         simplifyCodec(codecs),
                type:          isAudio ? "audio" : "dash",
                lang,
                label:         height
                    ? `${height}p · ${(bandwidth / 1_000_000).toFixed(1)} Mbps${fps ? ` · ${fps}fps` : ""}`
                    : isAudio
                        ? `Audio ${lang ? `(${lang}) ` : ""}· ${(bandwidth / 1000).toFixed(0)} kbps`
                        : (repId || "DASH"),
                repId,
            });
        }
    }

    variants.sort((a, b) => {
        const isAudioA = a.type === "audio";
        const isAudioB = b.type === "audio";
        if (isAudioA !== isAudioB) return isAudioA ? 1 : -1;
        const hA = parseInt(a.resolution, 10) || a.height || 0;
        const hB = parseInt(b.resolution, 10) || b.height || 0;
        if (hB !== hA) return hB - hA;
        return (b.bandwidth || 0) - (a.bandwidth || 0);
    });
    return { url, type: "dash", variants };
}

async function parseDASHManifest(url, reqHeaders = {}, tabId = null, preloadedText = null) {
    if (preloadedText) {
        try {
            return parseDASHManifestText(url, preloadedText);
        } catch (err) {
            console.error("[Spider] Inline DASH parse failed:", err);
        }
    }
    if (inFlightManifests.has(url)) {
        return inFlightManifests.get(url);
    }
    const promise = (async () => {
        try {
            const text = await fetchManifestText(url, reqHeaders, tabId);
            if (!text) return null;
            return parseDASHManifestText(url, text);
        } catch (err) {
            console.error("[Spider] DASH parse failed:", err);
            return null;
        } finally {
            inFlightManifests.delete(url);
        }
    })();
    inFlightManifests.set(url, promise);
    return promise;
}

// ─── Platform-specific stream detection ─────────────────────────────────────────────

function detectYouTubeStream(url) {
    if (!url.includes("youtube.com") && !url.includes("youtu.be")) return null;
    try {
        const u       = new URL(url);
        const videoId = u.searchParams.get("v") ||
                        u.pathname.split("/").filter(Boolean).pop();
        if (!videoId || videoId.length !== 11) return null;
        return {
            platform: "youtube",
            videoId,
            url,
            type: "adaptive",
            // yt-dlp handles the actual download — qualities are informational
            qualities: [
                { label: "4K",    resolution: "2160p", itag: 313 },
                { label: "1440p", resolution: "1440p", itag: 271 },
                { label: "1080p", resolution: "1080p", itag: 137 },
                { label: "720p",  resolution: "720p",  itag: 136 },
                { label: "480p",  resolution: "480p",  itag: 135 },
                { label: "360p",  resolution: "360p",  itag: 134 },
                { label: "240p",  resolution: "240p",  itag: 133 },
            ],
        };
    } catch { return null; }
}

function detectNetflixStream(url) {
    if (!url.includes("netflix.com")) return null;
    try {
        const u = new URL(url);
        // Netflix URLs are like: https://www.netflix.com/watch/12345678
        const watchId = u.pathname.split("/").filter(Boolean).pop();
        if (!watchId || isNaN(watchId)) return null;
        return {
            platform: "netflix",
            videoId: watchId,
            url,
            type: "adaptive",
            qualities: [
                { label: "4K",    resolution: "2160p" },
                { label: "1080p", resolution: "1080p" },
                { label: "720p",  resolution: "720p" },
                { label: "480p",  resolution: "480p" },
            ],
        };
    } catch { return null; }
}

function detectHuluStream(url) {
    if (!url.includes("hulu.com")) return null;
    try {
        const u = new URL(url);
        // Hulu URLs are like: https://www.hulu.com/watch/12345678
        const watchId = u.pathname.split("/").filter(Boolean).pop();
        if (!watchId) return null;
        return {
            platform: "hulu",
            videoId: watchId,
            url,
            type: "adaptive",
            qualities: [
                { label: "4K",    resolution: "2160p" },
                { label: "1080p", resolution: "1080p" },
                { label: "720p",  resolution: "720p" },
                { label: "480p",  resolution: "480p" },
            ],
        };
    } catch { return null; }
}

function detectAmazonPrimeStream(url) {
    if (!url.includes("amazon.com") && !url.includes("primevideo.com")) return null;
    try {
        const u = new URL(url);
        // Amazon Prime URLs are like: https://www.amazon.com/dp/BXXXXXXXXX or https://www.amazon.com/gp/video/detail/BXXXXXXXXX
        const asin = u.searchParams.get("asin") ||
                    u.pathname.split("/").filter(Boolean).pop();
        if (!asin || !asin.startsWith("B")) return null;
        return {
            platform: "amazon",
            videoId: asin,
            url,
            type: "adaptive",
            qualities: [
                { label: "4K",    resolution: "2160p" },
                { label: "1080p", resolution: "1080p" },
                { label: "720p",  resolution: "720p" },
                { label: "480p",  resolution: "480p" },
            ],
        };
    } catch { return null; }
}

function detectDisneyPlusStream(url) {
    if (!url.includes("disneyplus.com") && !url.includes("disneyplus.com")) return null;
    try {
        const u = new URL(url);
        // Disney+ URLs are like: https://www.disneyplus.com/video/12345678-1234-1234-1234-123456789012
        const videoId = u.pathname.split("/").filter(Boolean).pop();
        if (!videoId) return null;
        return {
            platform: "disney",
            videoId,
            url,
            type: "adaptive",
            qualities: [
                { label: "4K",    resolution: "2160p" },
                { label: "1080p", resolution: "1080p" },
                { label: "720p",  resolution: "720p" },
                { label: "480p",  resolution: "480p" },
            ],
        };
    } catch { return null; }
}

function detectHBOStream(url) {
    if (!url.includes("hbomax.com") && !url.includes("hbonow.com") && !url.includes("hbo.com")) return null;
    try {
        const u = new URL(url);
        const videoId = u.pathname.split("/").filter(Boolean).pop();
        if (!videoId) return null;
        return {
            platform: "hbo",
            videoId,
            url,
            type: "adaptive",
            qualities: [
                { label: "4K",    resolution: "2160p" },
                { label: "1080p", resolution: "1080p" },
                { label: "720p",  resolution: "720p" },
                { label: "480p",  resolution: "480p" },
            ],
        };
    } catch { return null; }
}

function detectAppleTVStream(url) {
    if (!url.includes("tv.apple.com")) return null;
    try {
        const u = new URL(url);
        const videoId = u.pathname.split("/").filter(Boolean).pop();
        if (!videoId) return null;
        return {
            platform: "appletv",
            videoId,
            url,
            type: "adaptive",
            qualities: [
                { label: "4K",    resolution: "2160p" },
                { label: "1080p", resolution: "1080p" },
                { label: "720p",  resolution: "720p" },
                { label: "480p",  resolution: "480p" },
            ],
        };
    } catch { return null; }
}

function detectParamountStream(url) {
    if (!url.includes("paramountplus.com")) return null;
    try {
        const u = new URL(url);
        const videoId = u.pathname.split("/").filter(Boolean).pop();
        if (!videoId) return null;
        return {
            platform: "paramount",
            videoId,
            url,
            type: "adaptive",
            qualities: [
                { label: "4K",    resolution: "2160p" },
                { label: "1080p", resolution: "1080p" },
                { label: "720p",  resolution: "720p" },
                { label: "480p",  resolution: "480p" },
            ],
        };
    } catch { return null; }
}

function detectPeacockStream(url) {
    if (!url.includes("peacocktv.com")) return null;
    try {
        const u = new URL(url);
        const videoId = u.pathname.split("/").filter(Boolean).pop();
        if (!videoId) return null;
        return {
            platform: "peacock",
            videoId,
            url,
            type: "adaptive",
            qualities: [
                { label: "4K",    resolution: "2160p" },
                { label: "1080p", resolution: "1080p" },
                { label: "720p",  resolution: "720p" },
                { label: "480p",  resolution: "480p" },
            ],
        };
    } catch { return null; }
}

function detectHanimeStream(url) {
    if (!url.includes("hanime.tv")) return null;
    try {
        const u = new URL(url);
        // hanime.tv URLs are like: https://hanime.tv/videos/hentai/VIDEO_ID
        const pathParts = u.pathname.split("/").filter(Boolean);
        const videoId = pathParts.length > 1 ? pathParts[pathParts.length - 1] : "";
        if (!videoId) return null;
        return {
            platform: "hanime",
            videoId,
            url,
            type: "adaptive",
            qualities: [
                { label: "1080p", resolution: "1080p" },
                { label: "720p",  resolution: "720p" },
                { label: "480p",  resolution: "480p" },
                { label: "360p",  resolution: "360p" },
            ],
        };
    } catch { return null; }
}

function detectGenericStreamingSite(url) {
    // Generic detection for other streaming platforms
    const streamingDomains = [
        "crunchyroll.com", "funimation.com", "viki.com",
        "twitch.tv", "dailymotion.com", "vimeo.com",
        "metacafe.com", "veoh.com", "blip.tv",
        "break.com", "funnyordie.com", "vid.me",
        "liveleak.com", "archive.org", "tiktok.com",
        "facebook.com", "instagram.com", "twitter.com", "x.com",
        "reddit.com", "imgur.com", "giphy.com",
        "soundcloud.com", "mixcloud.com", "bandcamp.com",
        "spotify.com", "apple.com", "music.amazon.com",
        "pandora.com", "iheart.com", "tunein.com",
        "audible.com", "librivox.org", "archive.org",
        "hanime.tv", "9anime", "kissanime", "gogoanime", "animeseed",
        "anime", "hentai", "pornhub", "xvideos", "xhamster"
    ];
    
    const urlLower = url.toLowerCase();
    for (const domain of streamingDomains) {
        if (urlLower.includes(domain)) {
            return {
                platform: domain.split(".")[0],
                videoId: "",  // Generic detection doesn't extract specific IDs
                url,
                type: "adaptive",
                qualities: [
                    { label: "1080p", resolution: "1080p" },
                    { label: "720p",  resolution: "720p" },
                    { label: "480p",  resolution: "480p" },
                ],
            };
        }
    }
    return null;
}

// Unified platform detection function
function detectPlatformStream(url) {
    return detectYouTubeStream(url) ||
           detectNetflixStream(url) ||
           detectHuluStream(url) ||
           detectAmazonPrimeStream(url) ||
           detectDisneyPlusStream(url) ||
           detectHBOStream(url) ||
           detectAppleTVStream(url) ||
           detectParamountStream(url) ||
           detectPeacockStream(url) ||
           detectHanimeStream(url) ||
           detectGenericStreamingSite(url);
}

// ─── Cookie extraction ────────────────────────────────────────────────────────

async function getCookiesForUrl(url) {
    if (!url || url.startsWith("blob:")) return { cookieString: "", cookies: [] };
    try {
        const cookies = await chrome.cookies.getAll({ url });
        return {
            cookieString: cookies.map(c => `${c.name}=${c.value}`).join("; "),
            cookies: cookies.map(({ name, value, domain, path, secure, httpOnly }) =>
                ({ name, value, domain, path, secure, httpOnly })),
        };
    } catch (err) {
        console.error("[Spider] Cookie extraction failed:", err);
        return { cookieString: "", cookies: [] };
    }
}

// ─── Header map management ────────────────────────────────────────────────────

function pruneOldHeaders() {
    const cutoff = Date.now() - MAX_HEADERS_AGE;
    for (const [key, val] of requestHeadersMap.entries()) {
        if (val.timestamp < cutoff) requestHeadersMap.delete(key);
    }
}

// Prune on startup and periodically
pruneOldHeaders();
setInterval(pruneOldHeaders, PRUNE_INTERVAL);

// ─── Queue management ──────────────────────────────────────────────────────────

const PRIORITY_ORDER = { high: 0, normal: 1, low: 2 };

function addToQueue(payload, priority = "normal") {
    if (downloadQueue.length >= MAX_QUEUE_SIZE) {
        // Drop lowest-priority item to make room
        const idx = downloadQueue.findLastIndex(i => i.priority === "low");
        if (idx >= 0) downloadQueue.splice(idx, 1);
        else {
            console.warn("[Spider] Queue full, dropping item");
            return null;
        }
    }

    const item = {
        id:        generateId(),
        payload,
        priority,
        attempts:  0,
        status:    "queued",
        timestamp: Date.now(),
    };
    downloadQueue.push(item);
    downloadQueue.sort(
        (a, b) => (PRIORITY_ORDER[a.priority] ?? 1) - (PRIORITY_ORDER[b.priority] ?? 1)
    );
    if (!queueRunning) processQueue();
    return item.id;
}

async function processQueue() {
    if (queueRunning) return;
    queueRunning = true;

    while (true) {
        const item = downloadQueue.find(i => i.status === "queued");
        if (!item) break;

        item.status = "processing";
        try {
            await sendToApp(item.payload);
            item.status = "completed";
            addToHistory(item, "success");
        } catch (err) {
            item.attempts++;
            const maxAttempts = item.payload._isBlob ? 1 : MAX_RETRY_ATTEMPTS;
            if (item.attempts < maxAttempts) {
                item.status = "queued";
                const delay = RETRY_BASE_DELAY * Math.pow(2, item.attempts - 1);
                console.warn(`[Spider] Retry ${item.attempts}/${maxAttempts} in ${delay}ms…`);
                await sleep(delay);
            } else {
                item.status = "failed";
                addToHistory(item, "failed", err);
                console.error("[Spider] Download permanently failed:", err.message);
            }
        }

        // Remove finished items
        downloadQueue = downloadQueue.filter(
            i => i.status === "queued" || i.status === "processing"
        );
    }

    queueRunning = false;
}

function addToHistory(item, status, error = null) {
    downloadHistory.push({
        id:           item.id,
        url:          item.payload.url,
        filename:     item.payload.filename,
        streamType:   item.payload.streamType,
        downloadMode: item.payload.downloadMode,
        status,
        attempts:     item.attempts,
        timestamp:    Date.now(),
        error:        error?.message ?? null,
    });
    if (downloadHistory.length > MAX_HISTORY) downloadHistory.shift();
}

function getQueueStatus() {
    return {
        queue:       downloadQueue.map(({ id, payload, priority, status, attempts, timestamp }) =>
            ({ id, url: payload.url, filename: payload.filename, priority, status, attempts, timestamp })),
        history:     downloadHistory,
        queueLength: downloadQueue.filter(i => i.status === "queued").length,
        running:     queueRunning,
    };
}

// ─── Native app bridge ────────────────────────────────────────────────────────

function upsertDetectedMedia(item) {
    if (!item?.url) return;
    const inferredRes = item.resolution || inferResolutionFromText(item.qualityLabel || "") || inferResolutionFromUrl(item.url);
    const idx = detectedMedia.findIndex(m => m.url === item.url);
    if (idx >= 0) {
        const prev = detectedMedia[idx];
        detectedMedia[idx] = {
            ...prev,
            ...item,
            contentType:   item.contentType || prev.contentType || "",
            contentLength: item.contentLength || prev.contentLength || 0,
            streamType:    item.streamType || prev.streamType || "",
            hlsInfo:       item.hlsInfo || prev.hlsInfo,
            videoInfo:     item.videoInfo || prev.videoInfo,
            magnetMeta:    item.magnetMeta || prev.magnetMeta || null,
            title:         item.title || prev.title || "",
            resolution:    inferredRes || prev.resolution || "",
            qualityLabel:  item.qualityLabel || prev.qualityLabel || "",
            width:         item.width || prev.width || 0,
            height:        item.height || prev.height || 0,
            tabId:         item.tabId ?? prev.tabId,
            tabUrl:        item.tabUrl || prev.tabUrl || "",
            referrer:      item.referrer || prev.referrer || "",
            initiator:     item.initiator || prev.initiator || "",
            blobUrl:       item.blobUrl || prev.blobUrl || "",
            timestamp:     Date.now(),
        };
    } else {
        if (detectedMedia.length >= MAX_DETECTED_MEDIA) detectedMedia.shift();
        detectedMedia.push({
            ...item,
            resolution:   inferredRes || "",
            qualityLabel: item.qualityLabel || "",
            timestamp:    item.timestamp || Date.now(),
        });
    }
    persistState();
}

async function sendToApp(payload) {
    const urlForCtx = payload.originalUrl || payload.referrer || payload.url;
    const isNonHttpUrl = u => !u || u.startsWith("blob:") || u.startsWith("magnet:") || u.startsWith("torrent:");

    // Attach cookies (skip blob:/magnet:/torrent: URLs; merge stream URL + page URL cookies)
    const cookieUrl = (!isNonHttpUrl(payload.url)) ? payload.url : urlForCtx;
    if (cookieUrl && !isNonHttpUrl(cookieUrl)) {
        const cookieData = await getCookiesForUrl(cookieUrl);
        let mergedCookieStr = cookieData.cookieString;
        let mergedCookies = cookieData.cookies;
        if (urlForCtx && urlForCtx !== cookieUrl && !isNonHttpUrl(urlForCtx)) {
            const pageCookies = await getCookiesForUrl(urlForCtx);
            if (pageCookies.cookieString) {
                mergedCookieStr = mergedCookieStr
                    ? `${mergedCookieStr}; ${pageCookies.cookieString}`
                    : pageCookies.cookieString;
                mergedCookies = [...mergedCookies, ...pageCookies.cookies];
            }
        }
        payload.cookies = mergedCookies;
        payload.cookieString = mergedCookieStr;

        const headersInfo = requestHeadersMap.get(payload.url) || requestHeadersMap.get(urlForCtx);
        if (headersInfo) {
            payload.requestHeaders  = headersInfo.requestHeaders  || {};
            payload.responseHeaders = headersInfo.responseHeaders || {};
            payload.method          = headersInfo.method;
            payload.statusCode      = headersInfo.statusCode;
            payload.contentType     = payload.contentType || headersInfo.contentType;
        }
    }

    if (!payload.referrer && payload.originalUrl && !isNonHttpUrl(payload.originalUrl)) {
        payload.referrer = payload.originalUrl;
    }

    // Attach stream manifests if known
    const hlsInfo   = hlsStreams.get(payload.url) || (payload.manifestUrl && hlsStreams.get(payload.manifestUrl));
    if (hlsInfo)   payload.hlsInfo   = hlsInfo;
    const videoInfo = videoStreams.get(payload.url) || (payload.manifestUrl && videoStreams.get(payload.manifestUrl));
    if (videoInfo) payload.videoInfo = videoInfo;

    // Always send stream type and download mode
    if (!payload.streamType) {
        payload.streamType = detectStreamType(payload.url, payload.contentType);
    }
    if (!payload.downloadMode) {
        payload.downloadMode = streamTypeToDownloadMode(payload.streamType);
    }

    return new Promise((resolve, reject) => {
        try {
            const port    = chrome.runtime.connectNative(HOST_NAME);
            let   settled = false;

            port.onMessage.addListener(msg => {
                settled = true;
                resolve(msg);
                port.disconnect();
            });

            port.onDisconnect.addListener(() => {
                if (!settled) {
                    const err = chrome.runtime.lastError;
                    reject(new Error(err?.message || "Native port disconnected"));
                }
            });

            port.postMessage(payload);
        } catch (err) {
            reject(err);
        }
    });
}

// ─── Blob URL capture ─────────────────────────────────────────────────────────

async function captureBlobUrl(tabId, blobUrl, meta = {}) {
    /**
     * Blob URLs cannot be fetched from outside the tab.
     * We inject a content script that reads the blob and posts it as a
     * base64-encoded data URL to the background, then we forward it to the app.
     * For very large blobs (video) this is impractical — instead we tell the
     * native app to use yt-dlp on the page URL.
     */
    try {
        const tab = await chrome.tabs.get(tabId);
        const pageUrl = tab.url;

        console.log(`[Spider] Blob URL on page ${pageUrl} — forwarding page URL to yt-dlp`);

        addToQueue({
            url:           pageUrl,
            filename:      meta.filename || "blob_video.mp4",
            originalUrl:   pageUrl,
            streamType:    "blob",
            downloadMode:  "blob",
            blobUrl:       blobUrl,
            pageTitle:     tab.title || "",
            fallbackYtdlp: true,
            _isBlob:       true,
        }, "normal");

    } catch (err) {
        console.error("[Spider] Blob capture failed:", err);
    }
}

// ─── Quality builder ──────────────────────────────────────────────────────────

function formatHLSVariants(storedUrl, info) {
    return info.variants.map(v => {
        const res = v.resolution || inferResolutionFromText(v.label || "") || inferResolutionFromUrl(v.url) || "Source";
        const isAudio = v.type === "audio";
        return {
            url:           v.url,
            manifestUrl:   storedUrl,
            resolution:    res,
            height:        v.height || parseInt(res, 10) || 0,
            bandwidthMbps: v.bandwidthMbps,
            label:         v.label || res || (v.bandwidthMbps ? `${v.bandwidthMbps} Mbps` : "Source"),
            codec:         v.codec   || "Unknown",
            fps:           v.fps     || "N/A",
            type:          isAudio ? "Audio" : "HLS",
            lang:          v.lang || "",
            segmentCount:  v.segmentCount,
            totalDuration: v.totalDuration,
        };
    });
}

function buildQualities(url, itemHint = null, tabId = null, pageUrl = "") {
    /**
     * Returns a normalised quality array for a given URL.
     * Checks (in order): Torrent/Magnet → HLS map → DASH map → item metadata → Platform → detected media list → direct fallback.
     */
    const st = detectStreamType(url || "");
    if (st === "magnet" || st === "torrent") {
        const meta = st === "magnet" ? parseMagnetMeta(url) : {};
        return [{
            url,
            label: meta.dn || "Torrent Swarm",
            resolution: "BitTorrent",
            type: st.toUpperCase(),
        }];
    }

    // 1. HLS
    for (const [storedUrl, info] of hlsStreams.entries()) {
        if (urlsMatch(url, storedUrl) && info?.variants?.length) {
            return formatHLSVariants(storedUrl, info);
        }
    }

    // 2. DASH
    for (const [storedUrl, info] of videoStreams.entries()) {
        if (urlsMatch(url, storedUrl) && (info?.type === "dash") && info?.variants?.length) {
            return info.variants.map(v => ({
                url:           v.url,
                manifestUrl:   storedUrl,
                resolution:    v.resolution,
                height:        v.height || parseInt(v.resolution, 10) || 0,
                bandwidthMbps: v.bandwidthMbps,
                label:         v.label || v.resolution,
                codec:         v.codec   || "Unknown",
                fps:           v.fps     || "N/A",
                type:          v.type === "audio" ? "Audio" : "DASH",
                lang:          v.lang || "",
            }));
        }
    }

    // 3. Item-attached HLS/DASH variants
    if (itemHint?.hlsInfo?.variants?.length) {
        return formatHLSVariants(itemHint.url || url, itemHint.hlsInfo);
    }
    if (itemHint?.videoInfo?.variants?.length) {
        return itemHint.videoInfo.variants.map(v => ({
            url:           v.url,
            manifestUrl:   itemHint.url || url,
            resolution:    v.resolution,
            height:        v.height || parseInt(v.resolution, 10) || 0,
            bandwidthMbps: v.bandwidthMbps,
            label:         v.label || v.resolution,
            codec:         v.codec || "Unknown",
            fps:           v.fps || "N/A",
            type:          v.type === "audio" ? "Audio" : "DASH",
            lang:          v.lang || "",
        }));
    }

    // 4. Detected media items
    for (const media of detectedMedia) {
        if (urlsMatch(url, media.url) || (url?.startsWith("blob:") && media.blobUrl === url)) {
            if (media.hlsInfo?.variants?.length) {
                return formatHLSVariants(media.url, media.hlsInfo);
            }
            if (media.videoInfo?.variants?.length) {
                return media.videoInfo.variants.map(v => ({
                    url:          v.url,
                    manifestUrl:  media.url,
                    resolution:   v.resolution,
                    height:       v.height || parseInt(v.resolution, 10) || 0,
                    bandwidthMbps: v.bandwidthMbps,
                    label:        v.label || v.resolution,
                    codec:        v.codec || "Unknown",
                    type:         v.type === "audio" ? "Audio" : "DASH",
                }));
            }
            const inferredRes = media.resolution
                || (media.height ? `${media.height}p` : "")
                || inferResolutionFromText(media.qualityLabel || "")
                || inferResolutionFromUrl(media.url);
            return [{
                url:         media.url || url,
                label:       media.qualityLabel || inferredRes || "Original",
                resolution:  inferredRes || "Source",
                height:      media.height || parseInt(inferredRes, 10) || 0,
                contentType: media.contentType,
                size:        parseInt(media.contentLength || "0", 10),
                type:        media.streamType ? media.streamType.toUpperCase() : "Direct",
            }];
        }
    }

    // 5. Tab/page fallback when invoked from a blob: or page URL with detected HLS/DASH stream
    if (tabId != null || pageUrl) {
        const tabStreams = detectedMedia.filter(m => {
            if (isSegmentFragmentUrl(m.url)) return false;
            if (tabId != null && m.tabId === tabId) return true;
            if (pageUrl && (m.tabUrl === pageUrl || m.referrer === pageUrl)) return true;
            return false;
        });
        const bestStream = tabStreams.find(m => m.hlsInfo?.variants?.length > 1 || hlsStreams.get(m.url)?.variants?.length > 1)
            || tabStreams.find(m => m.videoInfo?.variants?.length > 1 || videoStreams.get(m.url)?.variants?.length > 1)
            || tabStreams.find(m => m.streamType === "hls" || m.streamType === "dash");
        if (bestStream && !urlsMatch(url, bestStream.url)) {
            return buildQualities(bestStream.url, bestStream);
        }
    }

    // 6. Platform streaming (informational — yt-dlp does the actual download)
    for (const [storedUrl, info] of videoStreams.entries()) {
        if (info?.platform && (urlsMatch(url, storedUrl) || (info.videoId && url.includes(info.videoId)))) {
            const platformName = info.platform.charAt(0).toUpperCase() + info.platform.slice(1);
            return info.qualities.map(q => ({
                url:        url,
                resolution: q.resolution,
                label:      q.label,
                itag:       q.itag || "",
                fps:        "N/A",
                codec:      "H.264+AAC",
                type:       platformName,
            }));
        }
    }

    // 7. Direct download fallback (still infer resolution from URL/item if available)
    const fallbackRes = itemHint?.resolution
        || (itemHint?.height ? `${itemHint.height}p` : "")
        || inferResolutionFromText(itemHint?.qualityLabel || "")
        || inferResolutionFromUrl(url);
    return [{
        url,
        label:      itemHint?.qualityLabel || fallbackRes || "Original",
        resolution: fallbackRes || "Source",
        height:     itemHint?.height || parseInt(fallbackRes, 10) || 0,
        contentType: itemHint?.contentType || "",
        size:       parseInt(itemHint?.contentLength || "0", 10),
        type:       st ? st.toUpperCase() : "Direct Download",
    }];
}

/** Loose URL matching — handles query params and same-path variants safely */
function urlsMatch(a = "", b = "") {
    if (!a || !b) return false;
    if (a === b) return true;
    try {
        const aU = new URL(a);
        const bU = new URL(b);
        if (aU.hostname !== bU.hostname) return false;
        if (aU.pathname === bU.pathname) return true;
        return false;
    } catch { return false; }
}

function sortQualities(qualities) {
    return [...qualities].sort((a, b) => {
        const isAudioA = /audio/i.test(a.type || "");
        const isAudioB = /audio/i.test(b.type || "");
        if (isAudioA !== isAudioB) return isAudioA ? 1 : -1;
        const hA = parseInt(a.resolution, 10) || a.height || 0;
        const hB = parseInt(b.resolution, 10) || b.height || 0;
        if (hB !== hA) return hB - hA;
        return (parseFloat(b.bandwidthMbps) || 0) - (parseFloat(a.bandwidthMbps) || 0);
    });
}

// ─── Message router ───────────────────────────────────────────────────────────

function filterScopedMedia(tabId = null, tabUrl = "") {
    let tabOrigin = "";
    try { if (tabUrl) tabOrigin = new URL(tabUrl).origin; } catch {}

    const matchesTab = item => {
        if (isSegmentFragmentUrl(item.url)) return false;
        if (tabId != null && item.tabId != null) {
            return item.tabId === tabId;
        }
        if (tabUrl && (item.tabUrl === tabUrl || item.referrer === tabUrl)) return true;
        if (tabOrigin && item.referrer) {
            try { if (new URL(item.referrer).origin === tabOrigin) return true; } catch {}
        }
        if (tabOrigin && item.initiator) {
            try { if (new URL(item.initiator).origin === tabOrigin) return true; } catch {}
        }
        if (tabOrigin && !item.tabId) {
            try { if (new URL(item.url).origin === tabOrigin) return true; } catch {}
        }
        return false;
    };

    const scoped = detectedMedia.filter(matchesTab);
    let sourceList = scoped.length
        ? scoped
        : detectedMedia.filter(m => !isSegmentFragmentUrl(m.url) && (tabId == null || m.tabId == null || m.tabId === tabId));

    // Drop raw unmapped blob: items if real HTTP(S) media/streams exist
    const hasHttpMedia = sourceList.some(m => /^https?:/i.test(m.url || ""));
    if (hasHttpMedia) {
        sourceList = sourceList.filter(m => !String(m.url || "").startsWith("blob:"));
    }

    // Collect child variant URLs from any master HLS/DASH playlists in sourceList
    const masterVariantUrls = new Set();
    for (const item of sourceList) {
        const hInfo = item.hlsInfo || hlsStreams.get(item.url);
        if (hInfo?.type === "master" && Array.isArray(hInfo.variants) && hInfo.variants.length > 1) {
            for (const v of hInfo.variants) {
                if (v.url && v.url !== item.url) masterVariantUrls.add(v.url);
            }
        }
        const dInfo = item.videoInfo || videoStreams.get(item.url);
        if (dInfo?.type === "dash" && Array.isArray(dInfo.variants) && dInfo.variants.length > 1) {
            for (const v of dInfo.variants) {
                if (v.url && v.url !== item.url) masterVariantUrls.add(v.url);
            }
        }
    }

    // Hide redundant single-quality child playlists already represented inside a master playlist
    if (masterVariantUrls.size > 0) {
        sourceList = sourceList.filter(item => {
            if (!masterVariantUrls.has(item.url)) return true;
            const hInfo = item.hlsInfo || hlsStreams.get(item.url);
            return Boolean(hInfo?.type === "master" && hInfo?.variants?.length > 1);
        });
    }

    return sourceList;
}

async function hydratePendingManifests(items, tabId = null) {
    const tasks = [];
    for (const item of items) {
        const url = item?.url || "";
        if (!url || !/^https?:/i.test(url)) continue;
        const st = (item.streamType || detectStreamType(url, item.contentType || "")).toLowerCase();

        if (st === "hls" && !hlsStreams.has(url) && !item.hlsInfo?.variants?.length) {
            const reqHdrs = requestHeadersMap.get(url)?.requestHeaders || {};
            tasks.push(
                parseHLSPlaylist(url, reqHdrs, item.tabId ?? tabId).then(info => {
                    if (info) {
                        hlsStreams.set(url, info);
                        upsertDetectedMedia({ url, hlsInfo: info, streamType: "hls" });
                    }
                }).catch(() => {})
            );
        } else if (st === "dash" && !videoStreams.has(url) && !item.videoInfo?.variants?.length) {
            const reqHdrs = requestHeadersMap.get(url)?.requestHeaders || {};
            tasks.push(
                parseDASHManifest(url, reqHdrs, item.tabId ?? tabId).then(info => {
                    if (info) {
                        videoStreams.set(url, info);
                        upsertDetectedMedia({ url, videoInfo: info, streamType: "dash" });
                    }
                }).catch(() => {})
            );
        }
    }
    if (tasks.length) {
        await Promise.race([
            Promise.allSettled(tasks),
            sleep(2500),
        ]);
    }
}

function getMediaForTab(tabId = null, tabUrl = "") {
    const sourceList = filterScopedMedia(tabId, tabUrl);
    const rank = m => {
        const hInfo = m.hlsInfo || hlsStreams.get(m.url);
        const vInfo = m.videoInfo || videoStreams.get(m.url);
        if ((hInfo?.variants?.length || 0) > 1 || (vInfo?.variants?.length || 0) > 1) return 4;
        const st = (m.streamType || "").toLowerCase();
        if (st === "hls" || st === "dash") return 3;
        if (st === "magnet" || st === "torrent") return 2;
        if (vInfo || hInfo || (m.contentType || "").startsWith("video/")) return 2;
        if ((m.contentType || "").startsWith("audio/")) return 1;
        return 0;
    };

    const sorted = [...sourceList].sort((a, b) => (rank(b) - rank(a)) || ((b.timestamp || 0) - (a.timestamp || 0)));
    return sorted.map(item => {
        const hlsInfo = item.hlsInfo || hlsStreams.get(item.url) || null;
        const videoInfo = item.videoInfo || videoStreams.get(item.url) || null;
        return {
            ...item,
            hlsInfo,
            videoInfo,
            qualities: sortQualities(buildQualities(item.url, { ...item, hlsInfo, videoInfo }, tabId, tabUrl)),
        };
    });
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {

    if (msg.type === "GET_MEDIA") {
        (async () => {
            await ensureHydrated();
            let tabId = msg.tabId ?? null;
            let tabUrl = msg.tabUrl || "";
            let tabTitle = msg.tabTitle || "";

            if (!tabId && !tabUrl) {
                const tabs = await new Promise(res =>
                    chrome.tabs.query({ active: true, currentWindow: true }, res)
                );
                const t = tabs?.[0];
                tabId = t?.id ?? null;
                tabUrl = t?.url || "";
                tabTitle = t?.title || "";
            }

            const scoped = filterScopedMedia(tabId, tabUrl);
            await hydratePendingManifests(scoped, tabId);

            const media = getMediaForTab(tabId, tabUrl);
            const pageStream = tabUrl ? detectPlatformStream(tabUrl) : null;
            sendResponse({ media, pageStream, tabUrl, tabTitle });
        })();
        return true;
    }

    if (msg.type === "STREAM_MANIFEST_DETECTED") {
        (async () => {
            await ensureHydrated();
            const manifestUrl = msg.manifestUrl;
            const streamType = msg.streamType || detectStreamType(manifestUrl, msg.contentType || "");
            const tabId = sender?.tab?.id ?? msg.tabId ?? null;
            const pageUrl = msg.pageUrl || sender?.tab?.url || "";
            if (manifestUrl) {
                upsertDetectedMedia({
                    url: manifestUrl,
                    type: "stream",
                    streamType,
                    contentType: msg.contentType || (streamType === "hls" ? "application/vnd.apple.mpegurl" : "application/dash+xml"),
                    tabId,
                    tabUrl: pageUrl,
                    referrer: pageUrl,
                    title: msg.pageTitle || sender?.tab?.title || "",
                    blobUrl: msg.blobUrl || "",
                });

                const existingHls = hlsStreams.get(manifestUrl);
                const shouldParseHls = streamType === "hls" && (!existingHls?.variants?.length || msg.manifestText);
                const existingDash = videoStreams.get(manifestUrl);
                const shouldParseDash = streamType === "dash" && (!existingDash?.variants?.length || msg.manifestText);

                if (shouldParseHls) {
                    const info = await parseHLSPlaylist(
                        manifestUrl,
                        requestHeadersMap.get(manifestUrl)?.requestHeaders || {},
                        tabId,
                        msg.manifestText || null
                    );
                    if (info) {
                        hlsStreams.set(manifestUrl, info);
                        upsertDetectedMedia({ url: manifestUrl, hlsInfo: info, streamType: "hls", tabId, tabUrl: pageUrl });
                        notifyMediaUpdated(tabId);
                    }
                } else if (shouldParseDash) {
                    const info = await parseDASHManifest(
                        manifestUrl,
                        requestHeadersMap.get(manifestUrl)?.requestHeaders || {},
                        tabId,
                        msg.manifestText || null
                    );
                    if (info) {
                        videoStreams.set(manifestUrl, info);
                        upsertDetectedMedia({ url: manifestUrl, videoInfo: info, streamType: "dash", tabId, tabUrl: pageUrl });
                        notifyMediaUpdated(tabId);
                    }
                } else {
                    notifyMediaUpdated(tabId);
                }
            }
            sendResponse({ ok: true });
        })();
        return true;
    }

    if (msg.type === "MEDIA_URL_DETECTED") {
        (async () => {
            await ensureHydrated();
            const mediaUrl = msg.mediaUrl || msg.url;
            const tabId = sender?.tab?.id ?? msg.tabId ?? null;
            const pageUrl = msg.pageUrl || sender?.tab?.url || "";
            if (mediaUrl && !isSegmentFragmentUrl(mediaUrl)) {
                const st = msg.streamType || detectStreamType(mediaUrl, msg.contentType || "");
                upsertDetectedMedia({
                    url: mediaUrl,
                    type: st ? "stream" : "media",
                    streamType: st,
                    contentType: msg.contentType || "",
                    contentLength: msg.contentLength || 0,
                    title: msg.pageTitle || sender?.tab?.title || "",
                    tabId,
                    tabUrl: pageUrl,
                    referrer: pageUrl,
                    blobUrl: msg.blobUrl || "",
                });
                notifyMediaUpdated(tabId);
            }
            sendResponse({ ok: true });
        })();
        return true;
    }

    if (msg.type === "PAGE_MEDIA_DETECTED") {
        (async () => {
            await ensureHydrated();
            const tabId = sender?.tab?.id ?? msg.tabId ?? null;
            const pageUrl = msg.pageUrl || sender?.tab?.url || "";
            const pageTitle = msg.pageTitle || sender?.tab?.title || "";
            const addedItems = [];
            for (const item of (msg.items || [])) {
                if (!item?.url) continue;
                if (isSegmentFragmentUrl(item.url)) continue;
                const st = item.streamType || detectStreamType(item.url, item.contentType || "");
                const magnetMeta = st === "magnet" ? (item.magnetMeta || parseMagnetMeta(item.url)) : null;
                const normalized = {
                    url: item.url,
                    type: item.type || (st === "magnet" || st === "torrent" ? "torrent" : (st ? "stream" : "media")),
                    streamType: st,
                    contentType: item.contentType || (st === "torrent" ? "application/x-bittorrent" : ""),
                    contentLength: item.contentLength || 0,
                    title: item.title || magnetMeta?.dn || pageTitle,
                    resolution: item.resolution || "",
                    qualityLabel: item.qualityLabel || "",
                    width: item.width || 0,
                    height: item.height || 0,
                    tabId,
                    tabUrl: pageUrl,
                    referrer: pageUrl,
                    blobUrl: item.blobUrl || "",
                    ...(magnetMeta ? { magnetMeta } : {}),
                };
                upsertDetectedMedia(normalized);
                addedItems.push(normalized);
            }
            await hydratePendingManifests(addedItems, tabId);
            notifyMediaUpdated(tabId);
            sendResponse({ ok: true });
        })();
        return true;
    }

    if (msg.type === "DOWNLOAD") {
        const payload = { ...(msg.payload || {}) };
        const streamType = detectStreamType(payload.url, payload.contentType);
        payload.streamType = payload.streamType || streamType || "";
        if (payload.streamType === "magnet" && !payload.magnetMeta) {
            payload.magnetMeta = parseMagnetMeta(payload.url);
        }
        if (payload.streamType === "magnet" && (!payload.filename || payload.filename === "download") && payload.magnetMeta?.dn) {
            payload.filename = sanitizeFilenameBasic(payload.magnetMeta.dn);
        }
        if (!payload.downloadMode || (payload.downloadMode === "direct" && (payload.streamType === "magnet" || payload.streamType === "torrent"))) {
            payload.downloadMode = payload.streamType === "youtube"
                ? "ytdlp"
                : streamTypeToDownloadMode(payload.streamType);
        }

        // Blob URLs need tab context
        if (payload.url?.startsWith("blob:") && (sender.tab?.id || payload.tabId)) {
            captureBlobUrl(sender.tab?.id || payload.tabId, payload.url, payload);
            sendResponse({ status: "queued_blob" });
            return;
        }

        const queueId = addToQueue(payload, "normal");
        sendResponse({ status: "queued", queueId });
        return;
    }

    if (msg.type === "DOWNLOAD_HIGH") {
        const payload = { ...(msg.payload || {}) };
        const streamType = detectStreamType(payload.url, payload.contentType);
        payload.streamType = payload.streamType || streamType || "";
        if (payload.streamType === "magnet" && !payload.magnetMeta) {
            payload.magnetMeta = parseMagnetMeta(payload.url);
        }
        if (payload.streamType === "magnet" && (!payload.filename || payload.filename === "download") && payload.magnetMeta?.dn) {
            payload.filename = sanitizeFilenameBasic(payload.magnetMeta.dn);
        }
        if (!payload.downloadMode || (payload.downloadMode === "direct" && (payload.streamType === "magnet" || payload.streamType === "torrent"))) {
            payload.downloadMode = payload.streamType === "youtube"
                ? "ytdlp"
                : streamTypeToDownloadMode(payload.streamType);
        }
        const queueId = addToQueue(payload, "high");
        sendResponse({ status: "queued", queueId, priority: "high" });
        return;
    }

    if (msg.type === "GET_QUALITIES") {
        (async () => {
            await ensureHydrated();
            const targetUrl = msg.url || "";
            const tabId = sender?.tab?.id ?? msg.tabId ?? null;
            const pageUrl = msg.pageUrl || sender?.tab?.url || "";
            const st = detectStreamType(targetUrl);
            if ((st === "hls" || st === "dash") && !hlsStreams.has(targetUrl) && !videoStreams.has(targetUrl)) {
                await hydratePendingManifests([{ url: targetUrl, streamType: st, tabId }], tabId);
            }
            const raw    = buildQualities(targetUrl, null, tabId, pageUrl);
            const sorted = sortQualities(raw);
            sendResponse({ qualities: sorted, url: targetUrl });
        })();
        return true;
    }

    if (msg.type === "GET_QUEUE_STATUS") {
        sendResponse(getQueueStatus());
        return;
    }

    if (msg.type === "CLEAR_HISTORY") {
        downloadHistory = [];
        sendResponse({ ok: true });
        return;
    }

    if (msg.type === "CANCEL_ITEM") {
        const idx = downloadQueue.findIndex(i => i.id === msg.id);
        if (idx >= 0) {
            downloadQueue.splice(idx, 1);
            sendResponse({ ok: true });
        } else {
            sendResponse({ ok: false, error: "not found" });
        }
        return;
    }

    if (msg.type === "GET_STREAM_INFO") {
        const info = hlsStreams.get(msg.url) || videoStreams.get(msg.url) || null;
        sendResponse({ info });
        return;
    }
});

// ─── Toolbar click ────────────────────────────────────────────────────────────

chrome.action.onClicked.addListener(tab => {
    if (tab.url) {
        const payload = {
            url:      tab.url,
            filename: sanitizeFilenameBasic(tab.title || "download"),
        };
        
        // Detect platform streaming URLs and mark them for yt-dlp
        const platformInfo = detectPlatformStream(tab.url);
        if (platformInfo) {
            payload.streamType = platformInfo.platform;
            payload.downloadMode = "ytdlp";
            payload.videoInfo = platformInfo;
        }
        
        // Detect FTP, magnet, and torrent URLs
        const streamType = detectStreamType(tab.url);
        if (streamType) {
            payload.streamType = streamType;
            payload.downloadMode = streamTypeToDownloadMode(streamType);
        }
        
        addToQueue(payload, "high");
    }
});

// ─── Context menu setup ───────────────────────────────────────────────────────

function setupContextMenus() {
    chrome.contextMenus.removeAll(() => {
        chrome.contextMenus.create({
            id:       "spider-download-link",
            title:    "Download link with Spider Manager",
            contexts: ["link"],
        });
        chrome.contextMenus.create({
            id:       "spider-download-media",
            title:    "Download media with Spider Manager",
            contexts: ["image", "video", "audio"],
        });
        chrome.contextMenus.create({
            id:       "spider-download-page",
            title:    "Download page video with Spider Manager",
            contexts: ["page"],
        });
    });
}

chrome.runtime.onInstalled.addListener(setupContextMenus);
chrome.runtime.onStartup.addListener(setupContextMenus);

chrome.contextMenus.onClicked.addListener((info, tab) => {
    const url = info.linkUrl || info.srcUrl || info.pageUrl;
    if (!url) return;

    if (url.startsWith("blob:") && tab?.id) {
        captureBlobUrl(tab.id, url, { filename: "media.mp4" });
        return;
    }

    const payload = {
        url,
        filename:    sanitizeFilenameBasic(tab?.title || "download"),
        originalUrl: tab?.url,
    };
    
    // Detect platform streaming URLs and mark them for yt-dlp
    const platformInfo = detectPlatformStream(url);
    if (platformInfo) {
        payload.streamType = platformInfo.platform;
        payload.downloadMode = "ytdlp";
        payload.videoInfo = platformInfo;
    }
    
    // Detect FTP, magnet, and torrent URLs
    const streamType = detectStreamType(url);
    if (streamType) {
        payload.streamType = streamType;
        payload.downloadMode = streamTypeToDownloadMode(streamType);
        if (streamType === "magnet") {
            payload.magnetMeta = parseMagnetMeta(url);
            if (payload.magnetMeta.dn) {
                payload.filename = sanitizeFilenameBasic(payload.magnetMeta.dn);
            }
        }
    }

    addToQueue(payload, "high");
});

// ─── Request header capture ───────────────────────────────────────────────────

const onBeforeSendHeadersListener = details => {
    if (details.type === "image" || details.type === "stylesheet" || details.type === "font" || details.type === "script") {
        return;
    }
    const shouldTrack = isMediaUrl(details.url) || details.type === "media" || details.type === "xmlhttprequest" || details.type === "other";
    if (!shouldTrack) return;

    const headers = {};
    for (const h of (details.requestHeaders || [])) {
        headers[h.name.toLowerCase()] = h.value;
    }

    requestHeadersMap.set(details.url, {
        requestHeaders:  headers,
        method:          details.method,
        responseHeaders: null,
        statusCode:      null,
        contentType:     "",
        tabId:           details.tabId,
        initiator:       details.initiator || details.documentUrl || "",
        timestamp:       Date.now(),
    });

    if (requestHeadersMap.size > 500) pruneOldHeaders();
};

try {
    chrome.webRequest.onBeforeSendHeaders.addListener(
        onBeforeSendHeadersListener,
        { urls: ["<all_urls>"] },
        ["requestHeaders", "extraHeaders"]
    );
} catch {
    chrome.webRequest.onBeforeSendHeaders.addListener(
        onBeforeSendHeadersListener,
        { urls: ["<all_urls>"] },
        ["requestHeaders"]
    );
}

// ─── Response header capture + stream detection ───────────────────────────────

chrome.webRequest.onHeadersReceived.addListener(
    async details => {
        await ensureHydrated();
        const url = details.url;
        const respHeaders = {};
        for (const h of (details.responseHeaders || [])) {
            respHeaders[h.name.toLowerCase()] = h.value;
        }

        const contentType = (respHeaders["content-type"] || "").split(";")[0].trim();
        if (!isMediaUrl(url, contentType)) return;
        if (isSegmentFragmentUrl(url)) return;

        const entry = requestHeadersMap.get(url);

        if (entry) {
            entry.responseHeaders = respHeaders;
            entry.statusCode      = details.statusCode;
            entry.contentType     = contentType;
        }

        const contentLength = parseInt(respHeaders["content-length"] || "0", 10) || 0;
        // Skip tiny probing blobs/beacons (< 32 KB) when not a playlist manifest
        const streamType = detectStreamType(url, contentType);
        if (!streamType && contentLength > 0 && contentLength < 32_768 && (contentType.startsWith("video/") || contentType.startsWith("audio/"))) {
            return;
        }

        let tabUrl = "";
        let tabTitle = "";
        if (details.tabId >= 0) {
            try {
                const tab = await chrome.tabs.get(details.tabId);
                tabUrl = tab?.url || "";
                tabTitle = tab?.title || "";
            } catch {}
        }

        const initiator = details.initiator || details.documentUrl || entry?.initiator || "";

        // Build base media item & store immediately so it isn't lost while manifest parses
        const mediaItem = {
            url,
            type:          streamType ? "stream" : "media",
            contentType,
            contentLength,
            timestamp:     Date.now(),
            streamType,
            tabId:         details.tabId >= 0 ? details.tabId : null,
            tabUrl,
            title:         tabTitle,
            referrer:      entry?.requestHeaders?.referer || tabUrl || initiator || "",
            initiator,
        };
        upsertDetectedMedia(mediaItem);

        // Notify content script about detected video/audio media (skip background .torrent files)
        const isVideoAudioStream = (mediaItem.streamType && mediaItem.streamType !== "torrent" && mediaItem.streamType !== "magnet");
        if (isVideoAudioStream || contentType.startsWith("video/") || contentType.startsWith("audio/")) {
            try {
                const targetTabId = details.tabId >= 0 ? details.tabId : null;
                if (targetTabId !== null) {
                    chrome.tabs.sendMessage(targetTabId, {
                        type: "MEDIA_URL_DETECTED",
                        mediaUrl: url,
                        streamType: mediaItem.streamType,
                        contentType: contentType
                    }).catch(() => {});
                }
            } catch (e) {}
        }

        // ── Parse HLS ─────────────────────────────────────────────────────────
        const urlLower = url.toLowerCase();
        if (streamType === "hls" || urlLower.includes(".m3u8") || urlLower.includes(".m3u") ||
            contentType === "application/vnd.apple.mpegurl" ||
            contentType === "application/x-mpegurl") {

            const reqHdrs = entry?.requestHeaders || {};
            const existing = hlsStreams.get(url);
            const hlsInfo = (existing && existing.variants?.length > 1)
                ? existing
                : await parseHLSPlaylist(url, reqHdrs, details.tabId >= 0 ? details.tabId : null);
            if (hlsInfo) {
                mediaItem.hlsInfo  = hlsInfo;
                mediaItem.streamType = "hls";
                hlsStreams.set(url, hlsInfo);
                console.log(`[Spider] HLS detected: ${url} (${hlsInfo.variants?.length} variants)`);
                
                if (details.tabId >= 0) {
                    chrome.tabs.sendMessage(details.tabId, {
                        type: "STREAM_MANIFEST_DETECTED",
                        manifestUrl: url,
                        streamType: "hls"
                    }).catch(() => {});
                }
            }
        }

        // ── Parse DASH ────────────────────────────────────────────────────────
        else if (streamType === "dash" || urlLower.includes(".mpd") || urlLower.includes("/dash/") ||
                 contentType === "application/dash+xml") {

            const reqHdrs  = entry?.requestHeaders || {};
            const existingDash = videoStreams.get(url);
            const dashInfo = (existingDash && existingDash.type === "dash" && existingDash.variants?.length > 1)
                ? existingDash
                : await parseDASHManifest(url, reqHdrs, details.tabId >= 0 ? details.tabId : null);
            if (dashInfo) {
                mediaItem.videoInfo  = dashInfo;
                mediaItem.streamType = "dash";
                videoStreams.set(url, dashInfo);
                console.log(`[Spider] DASH detected: ${url} (${dashInfo.variants?.length} representations)`);
                
                if (details.tabId >= 0) {
                    chrome.tabs.sendMessage(details.tabId, {
                        type: "STREAM_MANIFEST_DETECTED",
                        manifestUrl: url,
                        streamType: "dash"
                    }).catch(() => {});
                }
            }
        }

        // ── Detect platform streaming (only for non-manifest page URLs) ──────────
        else if (!streamType && !contentType.startsWith("video/") && !contentType.startsWith("audio/")) {
            const platformInfo = detectPlatformStream(url);
            if (platformInfo) {
                mediaItem.videoInfo = platformInfo;
                videoStreams.set(url, platformInfo);
            }
        }

        upsertDetectedMedia(mediaItem);
        notifyMediaUpdated(mediaItem.tabId);
    },
    { urls: ["<all_urls>"] },
    ["responseHeaders"]
);

// ─── Download intercept (IDM-style) ───────────────────────────────────────────

chrome.downloads.onDeterminingFilename.addListener((item, suggest) => {
    let suggested = false;
    const safeSuggest = () => { if (!suggested) { suggested = true; suggest(); } };

    const url = item.url || "";
    if (!url.startsWith("http")) { safeSuggest(); return; }

    // Only intercept if it looks like media
    const ext        = urlExtension(url);
    const isMime     = (item.mime || "").startsWith("video/") ||
                       (item.mime || "").startsWith("audio/");
    const isMediaExt = MEDIA_EXTENSIONS.has(ext);

    // Intercept all media and all streaming URLs regardless of MIME
    const streamType = detectStreamType(url, item.mime || "");
    if (!isMime && !isMediaExt && !streamType) { safeSuggest(); return; }

    try {
        addToQueue({
            url:          url,
            filename:     item.filename || "",
            referrer:     item.referrer || "",
            streamType:   streamType || "",
            downloadMode: streamTypeToDownloadMode(streamType),
        }, "high");

        chrome.downloads.cancel(item.id).catch(() => {});
        // Don't call suggest() — we've taken over the download
        return;

    } catch (e) {
        console.error("[Spider] Intercept failed:", e.message);
        if (e.message?.includes("forbidden") || e.message?.includes("host not found")) {
            console.warn("[Spider] Check native host manifest for correct extension ID");
        }
        safeSuggest();
    }
});

// ─── Helpers ──────────────────────────────────────────────────────────────────

function sanitizeFilenameBasic(name = "") {
    return name.replace(/[<>:"/\\|?*\x00-\x1f]/g, "").replace(/\s+/g, " ").trim().slice(0, 200);
}