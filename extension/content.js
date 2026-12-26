// ─── Spider Manager · Content Script v2.0 ────────────────────────────────────
//
// v2 improvements:
//   • Intercepts <video> and <audio> elements including dynamically inserted ones
//   • Detects HLS/DASH/blob src and forwards stream type to download
//   • Patches MediaSource API to capture blob: → real manifest URL mappings
//   • Patches fetch() and XMLHttpRequest to detect streaming manifests in-page
//   • Video overlay works on shadow DOM and iframe-embedded players
//   • Quality dropdown shows real HLS variants when available
//   • "Download Best" picks highest bandwidth non-audio variant
//   • Blob URL downloads route to yt-dlp via page URL fallback
//   • Platform-specific title extractors (YouTube, Vimeo, Twitch, etc.)
//   • Overlay repositions on scroll + resize with IntersectionObserver
//   • Keyboard-accessible dropdown with full ARIA
//   • XSS-safe: all user content is escaped before insertion
// ─────────────────────────────────────────────────────────────────────────────

"use strict";

// ─── State ────────────────────────────────────────────────────────────────────
const overlayButtons = [];          // { button, video, cleanup }
let   pageTitle      = "";
const blobManifestMap = new Map();  // blob: URL → real manifest URL (from MSE intercept)
const detectedSubtitles = new Map(); // subtitle URL → { url, lang, label, format }
let   floatingButton = null;
let   floatingButtonTimeout = null;

// ─── Constants ────────────────────────────────────────────────────────────────
const SPIDER_STYLE_ID      = "spider-overlay-styles";
const BTN_CLASS            = "spider-download-overlay-btn";
const DROPDOWN_CLASS       = "spider-quality-dropdown";
const HIDE_DELAY           = 3_000;
const DROPDOWN_GAP         = 6;
const VP_PAD               = 8;
const BLOB_CHUNK_BYTES     = 256 * 1024;       // 256 KiB per chunk (base64 stays well under 512 KiB IPC cap)
const BLOB_MAX_TOTAL_BYTES = 64 * 1024 * 1024; // 64 MiB ceiling
const activeBlobTransfers  = new Map();        // transferId → { aborted: boolean }

function isSandboxUrl(url = "") {
    return String(url || "").trim().toLowerCase().startsWith("sandbox:");
}

// ─── Security helpers ─────────────────────────────────────────────────────────
function escapeHTML(str) {
    return String(str ?? "")
        .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}
const escapeAttr = escapeHTML;

// ─── Stream & magnet detection ───────────────────────────────────────────────
function parseMagnetUri(url = "") {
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

function detectStreamType(url = "") {
    if (!url) return "";
    const u = url.trim().toLowerCase();
    const pathOnly = u.split("?")[0].split("#")[0];
    if (u.startsWith("blob:"))                                          return "blob";
    if (u.startsWith("ftp://") || u.startsWith("ftps://"))              return "ftp";
    if (u.startsWith("magnet:"))                                        return "magnet";
    if (u.startsWith("torrent:") || pathOnly.endsWith(".torrent"))      return "torrent";
    if (/\.(vtt|srt|ass|ssa|ttml|dfxp|sbv|srv1|srv2|srv3)(\?|$)/i.test(pathOnly) ||
        (u.includes("api/timedtext") && (u.includes("fmt=") || u.includes("lang=")))) {
        return "subtitle";
    }
    if (u.includes(".m3u8") || u.includes(".m3u") || u.includes("/hls/")) return "hls";
    if (u.includes(".mpd")  || u.includes("/dash/") || u.includes(".ism/manifest")) return "dash";
    return "";
}

// ─── Streaming link detection ───────────────────────────────────────────────────
function detectStreamingLinks() {
    /**
     * Scan the page for streaming media links (HLS, DASH, FTP, torrent, magnet)
     * and add download indicators. This runs periodically to catch dynamically added links.
     */
    const links = document.querySelectorAll('a[href]');
    let foundCount = 0;
    
    links.forEach(link => {
        const href = link.href;
        if (!href) return;
        
        const streamType = detectStreamType(href);
        // Detect all streaming types: HLS, DASH, FTP, torrent, magnet
        if (streamType === 'ftp' || streamType === 'torrent' || streamType === 'magnet' ||
            streamType === 'hls' || streamType === 'dash') {
            // Skip if already marked
            if (link.dataset.spiderMarked) return;
            
            link.dataset.spiderMarked = "true";
            foundCount++;
            
            // Add visual indicator
            const indicator = document.createElement('span');
            indicator.className = 'spider-link-indicator';
            indicator.setAttribute('data-stream-type', streamType);
            indicator.innerHTML = ` [${streamType.toUpperCase()}]`;
            indicator.style.cssText = `
                font-size: 10px;
                font-weight: 700;
                padding: 1px 4px;
                border-radius: 3px;
                margin-left: 4px;
                text-transform: uppercase;
                ${streamType === 'ftp' ? 'background: #0ea5e9; color: white;' : ''}
                ${streamType === 'torrent' ? 'background: #8b5cf6; color: white;' : ''}
                ${streamType === 'magnet' ? 'background: #f59e0b; color: white;' : ''}
                ${streamType === 'hls' ? 'background: #ef4444; color: white;' : ''}
                ${streamType === 'dash' ? 'background: #10b981; color: white;' : ''}
            `;
            
            // Add click handler to intercept download
            link.addEventListener('click', (e) => {
                e.preventDefault();
                downloadUrl(href, window.location.href, streamType);
            });
            
            link.appendChild(indicator);
        }
    });
    
    if (foundCount > 0) {
        console.log(`[Spider] Detected ${foundCount} streaming links (HLS/DASH/FTP/torrent/magnet)`);
    }
}

// ─── MediaSource API patching (blob: → manifest URL mapping) ──────────────────
/**
 * When a page uses Media Source Extensions (MSE), the <video> src is a blob: URL
 * but the real stream manifest was fetched separately via fetch() or XHR.
 * We intercept addSourceBuffer calls to get the MIME type,
 * and intercept fetch()/XHR to catch .m3u8/.mpd URLs loaded by the player.
 */
(function patchMediaSource() {
    const NativeMediaSource = window.MediaSource;
    if (!NativeMediaSource) return;

    const origAddSource = NativeMediaSource.prototype.addSourceBuffer;
    NativeMediaSource.prototype.addSourceBuffer = function (mimeType) {
        // Store that this MediaSource handles this codec
        this.__spider_mime = mimeType;
        return origAddSource.call(this, mimeType);
    };

    const origCreateObjectURL = URL.createObjectURL;
    URL.createObjectURL = function (obj) {
        const blobUrl = origCreateObjectURL.call(URL, obj);
        if (obj instanceof MediaSource) {
            // We can't easily map the blob URL to a stream URL here,
            // so we rely on the fetch/XHR intercept below
            window.__spider_last_blob_url = blobUrl;
        }
        return blobUrl;
    };
})();

// ─── Bridge from MAIN-world page_hook.js ─────────────────────────────────────
window.addEventListener("message", event => {
    if (event.source !== window) return;
    const data = event.data;
    if (!data || data.__spiderExtension !== true || data.source !== "spider-page-hook") return;

    try {
        if (data.type === "STREAM_MANIFEST_DETECTED" && data.manifestUrl) {
            if (data.blobUrl) blobManifestMap.set(data.blobUrl, data.manifestUrl);
            chrome.runtime.sendMessage({
                type:         "STREAM_MANIFEST_DETECTED",
                manifestUrl:  data.manifestUrl,
                manifestText: data.manifestText || "",
                blobUrl:      data.blobUrl || "",
                streamType:   data.streamType || detectStreamType(data.manifestUrl),
                contentType:  data.contentType || "",
                pageUrl:      data.pageUrl || window.location.href,
                pageTitle:    extractPageTitle() || document.title || "",
            }).catch(() => {});

            if (window.location.hostname.includes("hanime.tv")) {
                createFloatingDownloadButton(data.manifestUrl, data.streamType || "hls");
            }
        } else if (data.type === "MEDIA_URL_DETECTED" && data.mediaUrl) {
            chrome.runtime.sendMessage({
                type:          "MEDIA_URL_DETECTED",
                mediaUrl:      data.mediaUrl,
                contentType:   data.contentType || "",
                contentLength: data.contentLength || 0,
                blobUrl:       data.blobUrl || "",
                streamType:    detectStreamType(data.mediaUrl),
                resolution:    data.resolution || "",
                qualityLabel:  data.qualityLabel || "",
                width:         data.width || 0,
                height:        data.height || 0,
                bandwidth:     data.bandwidth || 0,
                groupKey:      data.groupKey || "",
                pageUrl:       data.pageUrl || window.location.href,
                pageTitle:     extractPageTitle() || document.title || "",
            }).catch(() => {});
        } else if (data.type === "SUBTITLE_DETECTED" && data.subtitleUrl) {
            const subObj = {
                url: data.subtitleUrl,
                lang: data.lang || "und",
                label: data.label || data.lang || "Subtitle",
                format: data.format || "vtt",
                contentType: data.contentType || "text/vtt",
            };
            detectedSubtitles.set(data.subtitleUrl, subObj);
            chrome.runtime.sendMessage({
                type: "SUBTITLE_DETECTED",
                ...subObj,
                pageUrl: data.pageUrl || window.location.href,
                pageTitle: extractPageTitle() || document.title || "",
            }).catch(() => {});
        }
    } catch {}
});

// ─── Platform-specific title extraction ───────────────────────────────────────
function extractPageTitle() {
    const host = window.location.hostname;

    const selectors = [];

    if (host.includes("youtube.com") || host.includes("youtu.be")) {
        selectors.push(
            "h1.ytd-video-primary-info-renderer yt-formatted-string",
            "yt-formatted-string.ytd-video-primary-info-renderer",
            "#title h1 yt-formatted-string",
            "h1.title"
        );
    } else if (host.includes("vimeo.com")) {
        selectors.push(
            '[class*="clip_info-wrapper"] h1',
            ".clip_info h1",
            "h1"
        );
    } else if (host.includes("twitch.tv")) {
        selectors.push(
            '[data-a-target="stream-title"]',
            ".channel-info-content h1"
        );
    } else if (host.includes("dailymotion.com")) {
        selectors.push("h1.video-title");
    } else if (host.includes("reddit.com")) {
        selectors.push('h1[id*="post-title"]', "shreddit-post h1");
    } else if (host.includes("twitter.com") || host.includes("x.com")) {
        selectors.push('[data-testid="tweetText"]');
    } else if (host.includes("tiktok.com")) {
        selectors.push("h1", '[data-e2e="video-desc"]');
    }

    // Common OG / Twitter meta tags
    selectors.push(
        'meta[property="og:title"]',
        'meta[name="twitter:title"]',
        'meta[name="title"]'
    );

    for (const sel of selectors) {
        const el = document.querySelector(sel);
        if (el) {
            const text = (el.content || el.textContent || "").trim();
            if (text) return text;
        }
    }

    // Clean up document.title
    return document.title
        .replace(/ [-–|] (YouTube|Vimeo|Dailymotion|Twitch|TikTok|Twitter|X\.com)$/i, "")
        .trim();
}

function sanitizeFilename(name) {
    return name
        .replace(/[<>:"/\\|?*\x00-\x1f]/g, "")
        .replace(/\s+/g, " ")
        .trim()
        .slice(0, 200) || "video";
}

function getSmartFilename(url, streamType) {
    if (streamType === "magnet") {
        const meta = parseMagnetUri(url);
        if (meta.dn) return sanitizeFilename(meta.dn);
        if (meta.infoHash) return `magnet_${meta.infoHash.slice(0, 12)}`;
        return sanitizeFilename(extractPageTitle() || pageTitle || "magnet_download");
    }
    if (streamType === "torrent") {
        try {
            const pathPart = new URL(url, window.location.href).pathname;
            const last = decodeURIComponent(pathPart.split("/").filter(Boolean).pop() || "");
            if (last && last.toLowerCase().endsWith(".torrent")) {
                return sanitizeFilename(last);
            }
        } catch {}
        return sanitizeFilename(extractPageTitle() || pageTitle || "torrent_download") + ".torrent";
    }

    const title = extractPageTitle() || pageTitle || "download";
    let ext = ".mp4";

    if (streamType === "subtitle") {
        let subExt = ".vtt";
        const pathOnly = String(url || "").toLowerCase().split("?")[0].split("#")[0];
        const em = pathOnly.match(/\.(vtt|srt|ass|ssa|ttml|dfxp|sbv|srv1|srv2|srv3)$/);
        if (em) subExt = `.${em[1]}`;
        return sanitizeFilename(title) + subExt;
    }

    if (streamType === "ftp") {
        // Try to guess extension from URL
        if (/\.mp4(\?|$)/i.test(url))   ext = ".mp4";
        else if (/\.mp3(\?|$)/i.test(url))   ext = ".mp3";
        else if (/\.zip(\?|$)/i.test(url))   ext = ".zip";
        else if (/\.rar(\?|$)/i.test(url))   ext = ".rar";
        else if (/\.7z(\?|$)/i.test(url))    ext = ".7z";
        else ext = ".bin";
    } else if (!streamType || streamType === "direct") {
        if (/\.mp3(\?|$)/i.test(url))   ext = ".mp3";
        else if (/\.webm(\?|$)/i.test(url)) ext = ".webm";
        else if (/\.mkv(\?|$)/i.test(url))  ext = ".mkv";
        else if (/\.aac(\?|$)/i.test(url))  ext = ".aac";
        else if (/\.opus(\?|$)/i.test(url)) ext = ".opus";
        else if (/\.flac(\?|$)/i.test(url)) ext = ".flac";
    }
    // HLS/DASH/blob always become .mp4 (remuxed)
    return sanitizeFilename(title) + ext;
}

function formatFileSize(bytes) {
    if (!bytes || bytes <= 0) return "";
    const k = 1024, sizes = ["B", "KB", "MB", "GB", "TB"];
    const i = Math.floor(Math.log(bytes) / Math.log(k));
    return `${(bytes / k ** i).toFixed(1)} ${sizes[i]}`;
}

// ─── Get effective video source URL & multi-source variants ─────────────────
function resolveAbsoluteUrl(rawUrl = "") {
    const trimmed = String(rawUrl || "").trim();
    if (!trimmed) return "";
    if (/^(https?|blob|magnet|torrent|ftps?):/i.test(trimmed)) return trimmed;
    try {
        return new URL(trimmed, window.location.href).toString();
    } catch {
        return trimmed;
    }
}

function getAllVideoSources(video) {
    const sources = [];
    const seen = new Set();
    const addSource = (rawUrl, el = null, defaultType = "") => {
        const resolved = resolveAbsoluteUrl(rawUrl);
        if (!resolved || seen.has(resolved)) return;
        seen.add(resolved);
        let finalUrl = resolved;
        let blobUrl = "";
        if (resolved.startsWith("blob:") && blobManifestMap.has(resolved)) {
            blobUrl = resolved;
            finalUrl = blobManifestMap.get(resolved);
        } else if (resolved.startsWith("blob:")) {
            blobUrl = resolved;
        }
        const meta = el ? extractAttrResolution(el) : { resolution: "", qualityLabel: "" };
        const st = detectStreamType(finalUrl);
        sources.push({
            url: finalUrl,
            blobUrl,
            type: (el && el.getAttribute?.("type")) || defaultType || "",
            streamType: st,
            resolution: meta.resolution || "",
            qualityLabel: meta.qualityLabel || "",
        });
    };

    if (video) {
        if (video.currentSrc) addSource(video.currentSrc, video);
        if (video.src) addSource(video.src, video);
        for (const attr of ["data-src", "data-hls", "data-stream", "data-video-src", "data-url"]) {
            const val = video.getAttribute?.(attr);
            if (val) addSource(val, video);
        }
        video.querySelectorAll?.("source").forEach(s => {
            const sUrl = s.src || s.getAttribute("src") || s.getAttribute("data-src") || "";
            if (sUrl) addSource(sUrl, s, s.type || "video/mp4");
        });
    }
    return sources;
}

function getVideoSubtitles(video) {
    const subs = [];
    const seen = new Set();
    const addSub = (url, meta = {}) => {
        const abs = resolveAbsoluteUrl(url);
        if (!abs || seen.has(abs) || isSandboxUrl(abs)) return;
        seen.add(abs);
        const pathOnly = abs.toLowerCase().split("?")[0].split("#")[0];
        const m = pathOnly.match(/\.(vtt|srt|ass|ssa|ttml|dfxp|sbv|srv1|srv2|srv3)$/);
        subs.push({
            url: abs,
            lang: meta.lang || "und",
            label: meta.label || meta.lang || "Subtitle",
            format: meta.format || (m ? m[1] : "vtt"),
        });
    };
    if (video) {
        video.querySelectorAll?.("track").forEach(tr => {
            const kind = (tr.getAttribute("kind") || tr.kind || "subtitles").toLowerCase();
            if (kind && !["subtitles", "captions", "descriptions"].includes(kind)) return;
            const src = tr.src || tr.getAttribute("src") || tr.getAttribute("data-src") || "";
            if (src) {
                addSub(src, {
                    lang: tr.srclang || tr.getAttribute("srclang") || "",
                    label: tr.label || tr.getAttribute("label") || "",
                });
            }
        });
    }
    for (const s of detectedSubtitles.values()) {
        addSub(s.url, s);
    }
    return subs;
}

function getVideoSrc(video) {
    const all = getAllVideoSources(video);
    if (all.length > 0) {
        const primary = all.find(s => !s.url.startsWith("blob:")) || all[0];
        return {
            url: primary.url,
            isMapped: Boolean(primary.blobUrl && primary.url !== primary.blobUrl),
            blobUrl: primary.blobUrl,
        };
    }
    const src = video?.src || video?.currentSrc || "";
    return { url: src, isMapped: false, blobUrl: src.startsWith("blob:") ? src : "" };
}

// ─── CSS ──────────────────────────────────────────────────────────────────────
function addOverlayButtonStyles() {
    if (document.getElementById(SPIDER_STYLE_ID)) return;
    const style = document.createElement("style");
    style.id = SPIDER_STYLE_ID;
    style.textContent = `
        .${BTN_CLASS} {
            position: fixed;
            display: flex;
            align-items: stretch;
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            font-size: 13px;
            font-weight: 600;
            z-index: 2147483646;
            opacity: 0;
            transform: translateY(-8px);
            transition: opacity .25s ease, transform .25s ease;
            pointer-events: none;
            border-radius: 6px;
            box-shadow: 0 4px 16px rgba(0,0,0,.55);
            overflow: visible;
        }
        .${BTN_CLASS}.visible {
            opacity: 1;
            transform: translateY(0);
            pointer-events: auto;
        }

        /* Stream type badge on button */
        .${BTN_CLASS}[data-stream-type="hls"]  .spider-btn-main { background: #065f46; }
        .${BTN_CLASS}[data-stream-type="hls"]  .spider-btn-main:hover { background: #047857; }
        .${BTN_CLASS}[data-stream-type="dash"] .spider-btn-main { background: #6d28d9; }
        .${BTN_CLASS}[data-stream-type="dash"] .spider-btn-main:hover { background: #7c3aed; }
        .${BTN_CLASS}[data-stream-type="blob"] .spider-btn-main { background: #9f1239; }
        .${BTN_CLASS}[data-stream-type="blob"] .spider-btn-main:hover { background: #be123c; }

        .spider-btn-main {
            display: flex;
            align-items: center;
            gap: 7px;
            padding: 7px 13px;
            background: #1d4ed8;
            border-radius: 6px 0 0 6px;
            border: none;
            color: white;
            font: inherit;
            font-size: 13px;
            font-weight: 600;
            cursor: pointer;
            white-space: nowrap;
            transition: background .15s;
            line-height: 1;
        }
        .spider-btn-main:hover  { background: #1e40af; }
        .spider-btn-main:active { background: #1e3a8a; }
        .spider-btn-main:focus-visible { outline: 2px solid #93c5fd; outline-offset: -2px; }

        .spider-stream-badge {
            font-size: 9px;
            font-weight: 700;
            letter-spacing: .05em;
            padding: 2px 4px;
            border-radius: 3px;
            background: rgba(255,255,255,.2);
            text-transform: uppercase;
        }

        .spider-btn-main .spider-btn-spinner {
            width: 14px; height: 14px;
            border: 2px solid rgba(255,255,255,.3);
            border-top-color: white;
            border-radius: 50%;
            animation: spiderSpin .6s linear infinite;
            flex-shrink: 0;
        }

        .spider-btn-caret {
            display: flex;
            align-items: center;
            justify-content: center;
            width: 26px;
            padding: 0;
            background: #1a46c4;
            border: none;
            border-left: 1px solid rgba(255,255,255,.18);
            border-radius: 0 6px 6px 0;
            color: white;
            cursor: pointer;
            transition: background .15s;
        }
        .spider-btn-caret:hover  { background: #1e3a8a; }
        .spider-btn-caret:active { background: #1b3070; }
        .spider-btn-caret:focus-visible { outline: 2px solid #93c5fd; outline-offset: -2px; }
        .spider-btn-caret svg { transition: transform .2s ease; }
        .spider-btn-caret.open svg { transform: rotate(180deg); }

        .spider-close-btn {
            display: flex; align-items: center; justify-content: center;
            width: 18px; height: 18px;
            margin-left: 6px;
            background: rgba(255,255,255,.18);
            border: none; border-radius: 50%;
            color: white; font-size: 14px; line-height: 1;
            cursor: pointer; flex-shrink: 0; padding: 0;
            transition: background .15s;
            align-self: center;
        }
        .spider-close-btn:hover { background: rgba(255,255,255,.38); }

        /* ── Dropdown ─── */
        .${DROPDOWN_CLASS} {
            position: fixed;
            background: #16161f;
            border: 1px solid #3b82f6;
            border-radius: 8px;
            box-shadow: 0 8px 28px rgba(0,0,0,.65);
            z-index: 2147483647;
            min-width: 260px;
            max-height: 70vh;
            overflow-y: auto;
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            font-size: 13px;
            animation: spiderFadeIn .15s ease;
        }
        .${DROPDOWN_CLASS}::-webkit-scrollbar { width: 4px; }
        .${DROPDOWN_CLASS}::-webkit-scrollbar-thumb { background: #3b82f6; border-radius: 4px; }

        @keyframes spiderFadeIn  { from { opacity:0; transform:translateY(-4px); } to { opacity:1; transform:translateY(0); } }
        @keyframes spiderSpin    { to   { transform: rotate(360deg); } }

        .spider-quality-header {
            padding: 8px 12px;
            background: #1e1e2f;
            color: #64748b;
            font-size: 10px;
            font-weight: 700;
            letter-spacing: .07em;
            text-transform: uppercase;
            border-bottom: 1px solid #2d2d3f;
            position: sticky; top: 0;
            display: flex; justify-content: space-between; align-items: center;
        }
        .spider-stream-type-tag {
            font-size: 9px; font-weight: 700;
            padding: 2px 5px; border-radius: 3px;
            text-transform: uppercase;
        }
        .spider-stream-type-tag.hls  { background: #064e3b; color: #6ee7b7; }
        .spider-stream-type-tag.dash { background: #4c1d95; color: #c4b5fd; }
        .spider-stream-type-tag.blob { background: #881337; color: #fda4af; }
        .spider-stream-type-tag.direct { background: #1e293b; color: #94a3b8; }

        .spider-dropdown-state {
            padding: 14px 12px;
            color: #64748b;
            font-size: 12px;
            display: flex; align-items: center; gap: 8px;
        }
        .spider-spinner {
            width: 13px; height: 13px;
            border: 2px solid #334155;
            border-top-color: #3b82f6;
            border-radius: 50%;
            animation: spiderSpin .65s linear infinite;
            flex-shrink: 0;
        }

        .spider-quality-item {
            padding: 9px 12px;
            cursor: pointer;
            color: #cbd5e1;
            border-bottom: 1px solid #1e1e2f;
            transition: background .12s;
            outline: none;
        }
        .spider-quality-item:last-of-type { border-bottom: none; }
        .spider-quality-item:hover,
        .spider-quality-item:focus        { background: #1e3a8a; color: white; }
        .spider-quality-item:focus        { box-shadow: inset 0 0 0 1px #3b82f6; }
        .spider-quality-item.is-best      { border-left: 2px solid #22c55e; }
        .spider-quality-item.is-audio     { border-left: 2px solid #f59e0b; }

        .spider-quality-main {
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 3px;
        }
        .spider-quality-label { font-weight: 600; font-size: 13px; }

        .spider-badge {
            padding: 1px 6px; border-radius: 3px;
            font-size: 10px; font-weight: 600; white-space: nowrap;
        }
        .spider-badge-res  { background: #1d4ed8; color: #bfdbfe; }
        .spider-badge-best { background: #14532d; color: #86efac; }
        .spider-badge-row  { display: flex; align-items: center; gap: 4px; }

        .spider-quality-details {
            display: flex; flex-wrap: wrap; gap: 4px; margin-top: 3px;
        }
        .spider-tag {
            background: #1e293b; color: #94a3b8;
            padding: 1px 5px; border-radius: 3px;
            font-size: 10px; white-space: nowrap;
        }
        .spider-quality-item:hover .spider-tag,
        .spider-quality-item:focus .spider-tag { background: #1e40af; color: #bfdbfe; }

        .spider-dropdown-footer {
            padding: 6px 12px;
            background: #1e1e2f;
            border-top: 1px solid #2d2d3f;
            color: #475569; font-size: 10px;
            display: flex; justify-content: space-between; align-items: center;
            position: sticky; bottom: 0;
        }
        .spider-sub-section {
            padding: 8px 12px;
            background: #13131d;
            border-top: 1px solid #2d2d3f;
        }
        .spider-sub-header {
            display: flex; align-items: center; justify-content: space-between;
            gap: 8px; margin-bottom: 6px; font-size: 10px; font-weight: 700;
            color: #94a3b8; text-transform: uppercase; letter-spacing: .05em;
        }
        .spider-sub-toggle {
            display: inline-flex; align-items: center; gap: 5px;
            color: #cbd5e1; font-size: 11px; font-weight: 500;
            text-transform: none; cursor: pointer;
        }
        .spider-sub-toggle input {
            margin: 0; vertical-align: middle; flex-shrink: 0;
        }
        .spider-sub-list {
            display: flex; flex-direction: column; gap: 4px;
            max-height: 160px; overflow-y: auto;
        }
        .spider-sub-list::-webkit-scrollbar { width: 4px; }
        .spider-sub-list::-webkit-scrollbar-thumb { background: #3b82f6; border-radius: 4px; }
        .spider-sub-chip {
            display: flex; align-items: center; justify-content: space-between; gap: 8px;
            width: 100%; box-sizing: border-box;
            padding: 6px 8px; border-radius: 4px;
            border: 1px solid #334155; background: #1e293b;
            color: #e2e8f0; font-size: 11px; line-height: 1.2;
            text-align: left; cursor: pointer;
            transition: background .12s, border-color .12s;
        }
        .spider-sub-chip-label {
            flex: 1; min-width: 0;
            overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
        }
        .spider-sub-chip-fmt {
            flex-shrink: 0; padding: 1px 5px; border-radius: 3px;
            background: #0f172a; color: #94a3b8;
            font-size: 9px; font-weight: 700; text-transform: uppercase;
        }
        .spider-sub-chip:hover { background: #1d4ed8; border-color: #3b82f6; color: #fff; }
        .spider-sub-chip:hover .spider-sub-chip-fmt { background: #1e40af; color: #dbeafe; }
    `;
    document.head.appendChild(style);
}

// ─── SVG helpers ──────────────────────────────────────────────────────────────
const SVG_DOWNLOAD = `<svg width="15" height="15" viewBox="0 0 24 24" fill="none"
    stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/>
    <polyline points="7 10 12 15 17 10"/>
    <line x1="12" y1="15" x2="12" y2="3"/>
</svg>`;

const SVG_CHEVRON = `<svg width="10" height="10" viewBox="0 0 10 10" fill="none"
    stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <polyline points="2,3 5,7 8,3"/>
</svg>`;

// ─── Dropdown positioning ─────────────────────────────────────────────────────
function positionDropdown(dropdown, anchor) {
    const aRect = anchor.getBoundingClientRect();
    dropdown.style.visibility = "hidden";
    dropdown.style.top  = "-9999px";
    dropdown.style.left = "-9999px";
    if (!dropdown.isConnected) document.body.appendChild(dropdown);

    const dH = dropdown.offsetHeight;
    const dW = dropdown.offsetWidth;
    const vpH = window.innerHeight;
    const vpW = window.innerWidth;

    let top  = aRect.bottom + DROPDOWN_GAP;
    let left = aRect.left;

    if (top + dH > vpH - VP_PAD && aRect.top - dH - DROPDOWN_GAP >= VP_PAD) {
        top = aRect.top - dH - DROPDOWN_GAP;
    }
    left = Math.min(left, vpW - dW - VP_PAD);
    left = Math.max(VP_PAD, left);
    top  = Math.max(VP_PAD, Math.min(top, vpH - dH - VP_PAD));

    dropdown.style.top        = `${top}px`;
    dropdown.style.left       = `${left}px`;
    dropdown.style.visibility = "";
}

function closeExistingDropdown() {
    document.querySelector(`.${DROPDOWN_CLASS}`)?.remove();
}

// ─── Quality row builder ──────────────────────────────────────────────────────
function buildQualityRow(q, isBest) {
    const label      = escapeHTML(q.label || q.resolution || "Auto");
    const url        = escapeAttr(q.url || "");
    const isAudio    = /audio/i.test(q.type || "") || Boolean(q.isAudioOnly);
    const rowClass   = isBest ? " is-best" : isAudio ? " is-audio" : "";

    const tags = [
        q.bandwidthMbps               ? `${q.bandwidthMbps} Mbps`        : null,
        q.fps && q.fps !== "N/A"      ? `${q.fps} fps`                    : null,
        q.codec && q.codec !== "Unknown" ? q.codec                        : null,
        q.type && q.type !== "Unknown"   ? q.type                         : null,
        q.lang                           ? `Lang: ${q.lang}`              : null,
        q.size                           ? formatFileSize(q.size)         : null,
        q.segmentCount > 0               ? `${q.segmentCount} segments`   : null,
    ].filter(Boolean);

    return `
    <div class="spider-quality-item${rowClass}"
         role="option" tabindex="0" aria-selected="${isBest}"
         data-url="${url}"
         data-quality="${escapeAttr(q.resolution || q.label || "")}"
         data-format-id="${escapeAttr(q.formatId || "")}"
         data-manifest="${escapeAttr(q.manifestUrl || url)}"
         data-stream-type="${escapeAttr(q.type || "Direct")}">
        <div class="spider-quality-main">
            <span class="spider-quality-label">${label}</span>
            <span class="spider-badge-row">
                ${q.resolution && q.resolution !== "Source"
                    ? `<span class="spider-badge spider-badge-res">${escapeHTML(q.resolution)}</span>`
                    : ""}
                ${isBest ? '<span class="spider-badge spider-badge-best">Best</span>' : ""}
            </span>
        </div>
        ${tags.length ? `<div class="spider-quality-details">${
            tags.map(t => `<span class="spider-tag">${escapeHTML(t)}</span>`).join("")
        }</div>` : ""}
    </div>`;
}

// ─── Keyboard navigation ──────────────────────────────────────────────────────
function focusItem(dropdown, dir) {
    const items = [...dropdown.querySelectorAll(".spider-quality-item")];
    if (!items.length) return;
    const idx  = items.indexOf(document.activeElement);
    items[(idx + dir + items.length) % items.length]?.focus();
}

// ─── Bounded Chunked Blob Transfer (SM-14) ────────────────────────────────────
function arrayBufferToBase64(uint8) {
    if (!uint8 || !uint8.length) return "";
    let binary = "";
    const step = 8192;
    for (let i = 0; i < uint8.length; i += step) {
        const slice = uint8.subarray(i, Math.min(i + step, uint8.length));
        binary += String.fromCharCode.apply(null, slice);
    }
    return btoa(binary);
}

async function computeSha256Prefixed(buffer) {
    try {
        const subtle = globalThis.crypto?.subtle;
        if (!subtle?.digest) return "";
        const digest = await subtle.digest("SHA-256", buffer);
        const bytes = new Uint8Array(digest);
        let hex = "";
        for (let i = 0; i < bytes.length; i++) {
            hex += bytes[i].toString(16).padStart(2, "0");
        }
        return hex ? `sha256:${hex}` : "";
    } catch {
        return "";
    }
}

function sendRuntimeAsync(msg) {
    return new Promise((resolve) => {
        try {
            chrome.runtime.sendMessage(msg, (resp) => {
                if (chrome.runtime?.lastError) {
                    resolve({ ok: false, error: chrome.runtime.lastError.message || "runtime_error" });
                } else {
                    resolve(resp || { ok: true });
                }
            });
        } catch (err) {
            resolve({ ok: false, error: err?.message || "runtime_send_failed" });
        }
    });
}

function isMediaStreamingBlobContext(blobUrl = "") {
    if (!blobUrl) return false;
    if (blobManifestMap.has(blobUrl)) return true;
    try {
        const mediaEls = document.querySelectorAll?.("video, audio") || [];
        for (const el of mediaEls) {
            if ((el.currentSrc === blobUrl || el.src === blobUrl) && blobManifestMap.size > 0) {
                return true;
            }
        }
    } catch {}
    return false;
}

async function transferBlobInChunks(blobUrl, opts = {}) {
    if (!blobUrl || !String(blobUrl).trim().toLowerCase().startsWith("blob:")) {
        return { ok: false, error: "invalid_blob_url", retryable: false };
    }
    if (isSandboxUrl(blobUrl)) {
        return { ok: false, error: "sandbox_url_unsupported", retryable: false };
    }

    const transferId = opts.transferId || `blob-${Date.now()}-${Math.random().toString(36).slice(2, 9)}`;
    const state = { aborted: false };
    activeBlobTransfers.set(transferId, state);

    let startSent = false;
    try {
        const res = await fetch(blobUrl, { credentials: "same-origin" });
        if (!res.ok) {
            return { ok: false, error: `blob_fetch_http_${res.status}`, retryable: false };
        }
        const blob = await res.blob();
        const totalSize = Number(blob.size || 0);
        if (totalSize > BLOB_MAX_TOTAL_BYTES) {
            return {
                ok: false,
                error: "blob_too_large",
                message: `Blob size (${totalSize} B) exceeds 64 MiB chunked transfer limit.`,
                retryable: false,
            };
        }

        const buffer = await blob.arrayBuffer();
        const bytes = new Uint8Array(buffer);
        const expectedChecksum = await computeSha256Prefixed(buffer);

        if (state.aborted) {
            return { ok: false, error: "blob_transfer_aborted", retryable: false };
        }

        const startResp = await sendRuntimeAsync({
            type: "BLOB_TRANSFER_START",
            transferId,
            blobUrl,
            filename: opts.filename || getSmartFilename(blobUrl, ""),
            mime: opts.mime || blob.type || "application/octet-stream",
            totalSize: bytes.byteLength,
            pageUrl: window.location?.href || "",
            pageTitle: extractPageTitle() || document.title || "",
        });
        if (!startResp?.ok) {
            return { ok: false, error: startResp?.error || "blob_start_rejected", retryable: false };
        }
        startSent = true;

        let seq = 0;
        for (let offset = 0; offset < bytes.byteLength; offset += BLOB_CHUNK_BYTES) {
            if (state.aborted) {
                await sendRuntimeAsync({ type: "BLOB_TRANSFER_ABORT", transferId });
                return { ok: false, error: "blob_transfer_aborted", retryable: false };
            }
            const chunk = bytes.subarray(offset, Math.min(offset + BLOB_CHUNK_BYTES, bytes.byteLength));
            const chunkResp = await sendRuntimeAsync({
                type: "BLOB_TRANSFER_CHUNK",
                transferId,
                seq,
                dataB64: arrayBufferToBase64(chunk),
                byteLength: chunk.byteLength,
            });
            if (!chunkResp?.ok) {
                await sendRuntimeAsync({ type: "BLOB_TRANSFER_ABORT", transferId });
                return { ok: false, error: chunkResp?.error || "blob_chunk_rejected", retryable: false };
            }
            seq++;
        }

        // Handle 0-byte empty blob cleanly
        const finishResp = await sendRuntimeAsync({
            type: "BLOB_TRANSFER_END",
            transferId,
            sha256: expectedChecksum,
            totalSize: bytes.byteLength,
            chunkCount: seq,
        });
        return finishResp;
    } catch (err) {
        if (startSent) {
            await sendRuntimeAsync({ type: "BLOB_TRANSFER_ABORT", transferId }).catch(() => {});
        }
        return { ok: false, error: err?.message || "blob_transfer_failed", retryable: false };
    } finally {
        activeBlobTransfers.delete(transferId);
    }
}

function abortActiveBlobTransfers() {
    for (const [transferId, state] of activeBlobTransfers.entries()) {
        state.aborted = true;
        try {
            chrome.runtime.sendMessage({ type: "BLOB_TRANSFER_ABORT", transferId }, () => {});
        } catch {}
    }
}
try {
    window?.addEventListener?.("pagehide", abortActiveBlobTransfers);
    window?.addEventListener?.("beforeunload", abortActiveBlobTransfers);
} catch {}

// ─── Download helpers ─────────────────────────────────────────────────────────
function downloadUrl(streamUrl, originalUrl, streamType, extra = {}) {
    let url = streamUrl;
    if (isSandboxUrl(url)) {
        console.warn("[Spider] Ignoring sandbox: link (internal container path):", url);
        return;
    }

    // If blob URL and we have a real manifest mapping, use that
    if (url?.startsWith("blob:") && blobManifestMap.has(url)) {
        url = blobManifestMap.get(url);
    }

    // Non-media blob URLs transfer cleanly via bounded chunked IPC rather than yt-dlp(pageUrl)
    if (url && url.startsWith("blob:")) {
        if (isMediaStreamingBlobContext(url)) {
            console.log("[Spider] Streaming media blob — using page URL for yt-dlp");
            url = window.location.href;
        } else {
            transferBlobInChunks(url, { filename: extra.filename || getSmartFilename(url, streamType) });
            return;
        }
    }
    if (!url) {
        url = window.location.href;
    }

    const finalStreamType = detectStreamType(url) || streamType || "";

    // Check if this is a YouTube URL
    const isYouTube = url.includes("youtube.com") || url.includes("youtu.be");

    try {
        const isTorrentLike = finalStreamType === "torrent" || finalStreamType === "magnet";
        const magnetMeta = finalStreamType === "magnet" ? parseMagnetUri(url) : undefined;
        const payload = {
            url,
            filename:    extra.filename || getSmartFilename(url, finalStreamType),
            pageTitle:   extractPageTitle(),
            originalUrl: originalUrl || window.location.href,
            streamType:  finalStreamType,
            downloadMode: isYouTube ? "ytdlp" : (finalStreamType
                    ? (finalStreamType === "hls" ? "stream_hls"
                    : finalStreamType === "dash" ? "stream_dash"
                    : (finalStreamType === "ftp" || finalStreamType === "subtitle") ? "direct"
                    : isTorrentLike ? "torrent"
                    : "blob")
                    : "direct"),
            ...(extra.selectedQuality ? { selectedQuality: extra.selectedQuality } : {}),
            ...(extra.formatId ? { formatId: extra.formatId } : {}),
            ...(extra.manifestUrl ? { manifestUrl: extra.manifestUrl } : {}),
            ...(Array.isArray(extra.subtitles) && extra.subtitles.length ? { subtitles: extra.subtitles } : {}),
            ...(typeof extra.embedSubtitles === "boolean" ? { embedSubtitles: extra.embedSubtitles } : {}),
            ...(extra.subtitleLangs ? { subtitleLangs: extra.subtitleLangs } : {}),
            ...(magnetMeta ? { magnetMeta } : {}),
        };

        // Mark YouTube URLs for yt-dlp
        if (isYouTube) {
            payload.streamType = "youtube";
        }

        chrome.runtime.sendMessage({
            type: isYouTube ? "DOWNLOAD_HIGH" : (finalStreamType ? "DOWNLOAD_HIGH" : "DOWNLOAD"),
            payload,
        }, response => {
            if (chrome.runtime.lastError) {
                console.error("[Spider] Download failed:", chrome.runtime.lastError.message);
            } else {
                console.log("[Spider] Download queued:", response);
            }
        });
    } catch (err) {
        console.error("[Spider] Extension context invalidated. Reload the page:", err);
    }
}

function downloadBestQuality(video) {
    const { url: src, blobUrl } = getVideoSrc(video);
    const videoSources = getAllVideoSources(video);
    const videoSubtitles = getVideoSubtitles(video);
    if (!src && !blobUrl && !videoSources.length) return;

    const urlForQualities = src || window.location.href;

    try {
        chrome.runtime.sendMessage(
            {
                type: "GET_QUALITIES",
                url: urlForQualities,
                pageUrl: window.location.href,
                videoSources,
                videoSubtitles,
            },
            response => {
            if (chrome.runtime.lastError || !response?.qualities?.length) {
                downloadUrl(src || blobUrl, null, detectStreamType(src || blobUrl || ""), {
                    subtitles: videoSubtitles,
                });
                return;
            }

            // Best = highest resolution / bandwidth non-audio track
            const videoTracks = response.qualities.filter(q => !/audio/i.test(q.type || "") && !q.isAudioOnly);
            const pool = videoTracks.length ? videoTracks : response.qualities;
            const best = pool.reduce((a, b) => {
                const aH = parseInt(a.resolution || "0", 10) || 0;
                const bH = parseInt(b.resolution || "0", 10) || 0;
                if (bH !== aH) return bH > aH ? b : a;
                return (parseFloat(b.bandwidthMbps) || 0) > (parseFloat(a.bandwidthMbps) || 0) ? b : a;
            }, pool[0]);
            downloadUrl(best.url || src, src, best.type, {
                selectedQuality: best.resolution || best.label || "",
                formatId: best.formatId || "",
                manifestUrl: best.manifestUrl || "",
                subtitles: response.subtitles || videoSubtitles,
            });
        });
    } catch (err) {
        console.error("[Spider] Extension context invalidated. Reload the page:", err);
        downloadUrl(src || blobUrl, null, "");
    }
}

// ─── Quality dropdown ─────────────────────────────────────────────────────────
async function showQualityDropdown(video, buttonEl, streamType, onClose) {
    const { url: src, blobUrl } = getVideoSrc(video);
    const videoSources = getAllVideoSources(video);
    const videoSubtitles = getVideoSubtitles(video);
    const urlForQualities = src || window.location.href;

    const dropdown = document.createElement("div");
    dropdown.className = DROPDOWN_CLASS;
    dropdown.setAttribute("role", "listbox");
    dropdown.setAttribute("aria-label", "Available video formats");

    const streamTag  = streamType
        ? `<span class="spider-stream-type-tag ${escapeHTML(streamType)}">${escapeHTML(streamType.toUpperCase())}</span>`
        : `<span class="spider-stream-type-tag direct">DIRECT</span>`;

    dropdown.innerHTML = `
        <div class="spider-quality-header">
            <span>Format / Quality</span>
            ${streamTag}
        </div>
        <div class="spider-dropdown-state">
            <div class="spider-spinner" aria-hidden="true"></div>
            Detecting available formats…
        </div>`;

    positionDropdown(dropdown, buttonEl);

    const onKey = e => {
        if (e.key === "Escape")    { e.stopPropagation(); close(); }
        if (e.key === "ArrowDown") { e.preventDefault(); focusItem(dropdown, 1); }
        if (e.key === "ArrowUp")   { e.preventDefault(); focusItem(dropdown, -1); }
    };
    document.addEventListener("keydown", onKey, true);

    const onOutside = e => {
        if (!dropdown.contains(e.target) && !buttonEl.contains(e.target)) close();
    };
    setTimeout(() => document.addEventListener("click", onOutside), 0);

    const close = () => {
        dropdown.remove();
        document.removeEventListener("keydown", onKey, true);
        document.removeEventListener("click", onOutside);
        onClose?.();
    };

    // Fetch quality list
    try {
        chrome.runtime.sendMessage(
            {
                type: "GET_QUALITIES",
                url: urlForQualities,
                pageUrl: window.location.href,
                videoSources,
                videoSubtitles,
            },
            response => {
            const mergedSubs = (response?.subtitles?.length ? response.subtitles : videoSubtitles) || [];
            if (chrome.runtime.lastError || !response?.qualities?.length) {
                dropdown.innerHTML = `
                    <div class="spider-quality-header"><span>Format / Quality</span>${streamTag}</div>
                    <div class="spider-dropdown-state">
                        ${chrome.runtime.lastError ? "⚠ Could not load formats." : "No alternative formats found."}
                        Downloading source…
                    </div>`;
                setTimeout(() => {
                    close();
                    downloadUrl(src || blobUrl, null, streamType, { subtitles: mergedSubs });
                }, 1800);
                return;
            }

            const qualities = response.qualities;
            const bestIdx   = qualities.findIndex(q => !/audio/i.test(q.type || "") && !q.isAudioOnly);

            const subsSectionHtml = mergedSubs.length
                ? `<div class="spider-sub-section">
                    <div class="spider-sub-header">
                        <span>Subtitles (${mergedSubs.length})</span>
                        <label class="spider-sub-toggle">
                            <input type="checkbox" id="spider-include-subs-cb" checked />
                            Include with video
                        </label>
                    </div>
                    <div class="spider-sub-list">
                        ${mergedSubs.slice(0, 12).map((sub, idx) => {
                            const subLabel = String(sub.label || sub.lang || "SUB");
                            const subFmt = String(sub.format || "vtt").toUpperCase();
                            return `
                            <button type="button" class="spider-sub-chip" data-sub-idx="${idx}"
                                title="Download ${escapeAttr(subLabel)}.${escapeAttr(sub.format || "vtt")}">
                                <span class="spider-sub-chip-label">⬇ ${escapeHTML(subLabel)}</span>
                                <span class="spider-sub-chip-fmt">${escapeHTML(subFmt)}</span>
                            </button>`;
                        }).join("")}
                    </div>
                   </div>`
                : "";

            dropdown.innerHTML = `
                <div class="spider-quality-header">
                    <span>Format / Quality</span>
                    ${streamTag}
                </div>
                ${qualities.map((q, i) => buildQualityRow(q, i === bestIdx)).join("")}
                ${subsSectionHtml}
                <div class="spider-dropdown-footer">
                    <span>${qualities.length} format${qualities.length !== 1 ? "s" : ""} detected</span>
                    <span>↑↓ · Esc to close</span>
                </div>`;

            positionDropdown(dropdown, buttonEl);

            dropdown.querySelectorAll(".spider-quality-item").forEach(item => {
                const activate = () => {
                    const includeSubs = Boolean(dropdown.querySelector("#spider-include-subs-cb")?.checked);
                    downloadUrl(item.dataset.url, src, item.dataset.streamType, {
                        selectedQuality: item.dataset.quality || "",
                        formatId: item.dataset.formatId || "",
                        manifestUrl: item.dataset.manifest || "",
                        subtitles: includeSubs ? mergedSubs : undefined,
                        embedSubtitles: includeSubs,
                    });
                    close();
                };
                item.addEventListener("click",   e => { e.stopPropagation(); activate(); });
                item.addEventListener("keydown",  e => {
                    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); activate(); }
                });
            });

            dropdown.querySelectorAll(".spider-sub-chip").forEach(chip => {
                chip.addEventListener("click", e => {
                    e.stopPropagation();
                    const sub = mergedSubs[Number(chip.dataset.subIdx)];
                    if (!sub?.url) return;
                    const base = sanitizeFilename(extractPageTitle() || pageTitle || "subtitle");
                    const langTag = sanitizeFilename(sub.lang || "und");
                    const ext = (sub.format || "vtt").replace(/^\./, "");
                    downloadUrl(sub.url, window.location.href, "subtitle", {
                        filename: `${base}.${langTag}.${ext}`,
                    });
                    close();
                });
            });

            dropdown.querySelectorAll(".spider-quality-item")[Math.max(0, bestIdx)]?.focus();
        });
    } catch (err) {
        console.error("[Spider] Extension context invalidated. Reload the page:", err);
        dropdown.innerHTML = `
            <div class="spider-quality-header"><span>Format / Quality</span>${streamTag}</div>
            <div class="spider-dropdown-state">⚠ Extension reloaded. Please refresh the page.</div>`;
        setTimeout(() => close(), 2000);
    }
}

// ─── Overlay button ───────────────────────────────────────────────────────────
function createOverlayButton(video) {
    if (video.dataset.spiderButton) return;
    if (video.offsetWidth < 80 || video.offsetHeight < 50) return; // skip tiny thumbnails

    addOverlayButtonStyles();

    const { url: src, blobUrl } = getVideoSrc(video);
    const streamType = detectStreamType(src || blobUrl || "") ||
                       (blobUrl ? "blob" : "");

    const streamBadge = streamType
        ? `<span class="spider-stream-badge">${streamType.toUpperCase()}</span>`
        : "";

    const button = document.createElement("div");
    button.className = BTN_CLASS;
    button.setAttribute("role", "group");
    button.setAttribute("aria-label", "Spider video downloader");
    button.setAttribute("data-stream-type", streamType || "direct");
    button.innerHTML = `
        <button class="spider-btn-main" title="Download best quality" aria-label="Download best quality">
            ${SVG_DOWNLOAD}<span>Download</span>${streamBadge}
        </button>
        <button class="spider-btn-caret"
            title="Choose format / quality"
            aria-label="Choose format"
            aria-haspopup="listbox"
            aria-expanded="false">
            ${SVG_CHEVRON}
        </button>
        <button class="spider-close-btn" title="Dismiss" aria-label="Dismiss">×</button>`;

    const mainBtn  = button.querySelector(".spider-btn-main");
    const caretBtn = button.querySelector(".spider-btn-caret");
    const closeBtn = button.querySelector(".spider-close-btn");

    // Primary download button
    mainBtn.addEventListener("click", e => {
        e.stopPropagation();
        const origContent = mainBtn.innerHTML;
        mainBtn.innerHTML = `<div class="spider-btn-spinner" aria-hidden="true"></div>`;
        downloadBestQuality(video);
        setTimeout(() => {
            mainBtn.innerHTML = `${SVG_DOWNLOAD}<span>Queued!</span>${streamBadge}`;
            setTimeout(() => { mainBtn.innerHTML = origContent; }, 1800);
        }, 600);
        closeExistingDropdown();
    });

    // Caret — quality picker
    caretBtn.addEventListener("click", async e => {
        e.stopPropagation();
        const isOpen = caretBtn.getAttribute("aria-expanded") === "true";
        closeExistingDropdown();
        if (!isOpen) {
            caretBtn.setAttribute("aria-expanded", "true");
            caretBtn.classList.add("open");
            await showQualityDropdown(video, button, streamType, () => {
                caretBtn.setAttribute("aria-expanded", "false");
                caretBtn.classList.remove("open");
            });
        }
    });

    // Close
    closeBtn.addEventListener("click", e => {
        e.stopPropagation();
        closeExistingDropdown();
        button.remove();
        delete video.dataset.spiderButton;
        const idx = overlayButtons.findIndex(o => o.button === button);
        if (idx >= 0) { overlayButtons[idx].cleanup?.(); overlayButtons.splice(idx, 1); }
    });

    // Position tracking
    const updatePosition = () => {
        const r = video.getBoundingClientRect();
        button.style.top  = `${Math.max(VP_PAD, r.top  + 10)}px`;
        button.style.left = `${Math.max(VP_PAD, r.left + 10)}px`;
    };
    updatePosition();

    const onResize = () => {
        updatePosition();
        const dd = document.querySelector(`.${DROPDOWN_CLASS}`);
        if (dd) positionDropdown(dd, button);
    };
    window.addEventListener("resize", onResize);
    window.addEventListener("scroll", updatePosition, { passive: true });

    // Reposition when video element moves (e.g. sticky player)
    const positionObserver = new IntersectionObserver(() => updatePosition(), { threshold: 0 });
    positionObserver.observe(video);

    // Show on hover
    let hideTimer;
    const reveal = () => {
        button.classList.add("visible");
        clearTimeout(hideTimer);
        hideTimer = setTimeout(() => {
            if (!document.querySelector(`.${DROPDOWN_CLASS}`))
                button.classList.remove("visible");
        }, HIDE_DELAY);
    };
    const onBtnLeave = () => {
        if (!document.querySelector(`.${DROPDOWN_CLASS}`))
            hideTimer = setTimeout(() => button.classList.remove("visible"), 600);
    };

    video.addEventListener("mousemove",  reveal);
    video.addEventListener("mouseenter", reveal);
    button.addEventListener("mouseenter", () => { clearTimeout(hideTimer); button.classList.add("visible"); });
    button.addEventListener("mouseleave", onBtnLeave);

    // Update stream type if src changes (e.g. MSE loads a new manifest)
    const srcObserver = new MutationObserver(() => {
        const { url: newSrc } = getVideoSrc(video);
        const newType = detectStreamType(newSrc || "");
        if (newType && button.getAttribute("data-stream-type") !== newType) {
            button.setAttribute("data-stream-type", newType);
        }
    });
    srcObserver.observe(video, { attributes: true, attributeFilter: ["src"] });

    document.body.appendChild(button);
    video.dataset.spiderButton = "true";

    overlayButtons.push({
        button, video,
        cleanup: () => {
            window.removeEventListener("resize", onResize);
            window.removeEventListener("scroll", updatePosition);
            positionObserver.disconnect();
            srcObserver.disconnect();
        },
    });
}

// ─── Video scanner ────────────────────────────────────────────────────────────
function detectVideos() {
    addOverlayButtonStyles();
    pageTitle = extractPageTitle();

    // Standard <video> elements
    document.querySelectorAll("video").forEach(createOverlayButton);

    // Also look in shadow roots (some players use web components)
    document.querySelectorAll("*").forEach(el => {
        if (el.shadowRoot) {
            el.shadowRoot.querySelectorAll("video").forEach(createOverlayButton);
        }
    });

    // Look for <audio> elements as well (for audio-only streaming)
    document.querySelectorAll("audio").forEach(createOverlayButton);

    // Look for iframes that might contain video players
    document.querySelectorAll("iframe").forEach(iframe => {
        try {
            // Try to access iframe content if same-origin
            if (iframe.contentDocument) {
                iframe.contentDocument.querySelectorAll("video").forEach(createOverlayButton);
                iframe.contentDocument.querySelectorAll("audio").forEach(createOverlayButton);
            }
        } catch (e) {
            // Cross-origin iframe - can't access content, but we can still mark it
            console.log("[Spider] Cross-origin iframe detected, skipping content access");
        }
    });

    // Look for common video player container classes
    const playerSelectors = [
        ".video-player",
        ".player-container",
        ".video-container",
        ".player-wrapper",
        "[data-player]",
        ".html5-video-player",
        ".player",
        ".jw-player",
        ".video-js",
        ".plyr",
        ".videojs",
        ".video-player-container",
        ".main-video",
        ".video-element",
        "[role='region'][aria-label*='video']",
        "[aria-label*='Video player']",
        "[data-video]",
        ".hls-player",
        ".dash-player",
        // Anime site specific
        ".video-wrapper",
        ".video-wrapper-1",
        ".video-container-fluid",
        "#hls-player",
        "#video-player",
        ".vjs-tech",
        ".jwplayer",
        ".video-player-hls",
        // Hanime.tv specific
        ".player-wrapper-1",
        ".player-wrapper-2",
        "[id*='player']",
        "[class*='player']"
    ];

    playerSelectors.forEach(selector => {
        document.querySelectorAll(selector).forEach(container => {
            // Check if container has video/audio elements
            container.querySelectorAll("video, audio").forEach(createOverlayButton);
            // If container exists but no video/audio found, add overlay to container itself
            if (!container.querySelector("video, audio")) {
                createOverlayButtonForContainer(container);
            }
        });
    });

    // Look for object/embed elements (legacy players)
    document.querySelectorAll("object[type*='video'], embed[type*='video']").forEach(createOverlayButton);

    // Look for canvas elements (some players use canvas for rendering)
    document.querySelectorAll("canvas").forEach(canvas => {
        const parent = canvas.closest('[class*="video"], [class*="player"], [id*="video"], [id*="player"]');
        if (parent) {
            createOverlayButtonForContainer(parent);
        }
    });
}

// ─── Create overlay for container when video element not found ───────────────
function createOverlayButtonForContainer(container) {
    // Skip if already has overlay
    if (container.querySelector(`.${BTN_CLASS}`)) return;
    
    const rect = container.getBoundingClientRect();
    if (rect.width === 0 || rect.height === 0) return; // Hidden container

    const streamType = detectStreamType(window.location.href);
    const btn = document.createElement("div");
    btn.className = BTN_CLASS;
    btn.innerHTML = `<span>⬇</span>`;
    btn.style.cssText = `
        position: absolute;
        top: 10px;
        right: 10px;
        z-index: 999999;
        background: rgba(0, 0, 0, 0.7);
        color: white;
        width: 40px;
        height: 40px;
        border-radius: 50%;
        display: flex;
        align-items: center;
        justify-content: center;
        cursor: pointer;
        font-size: 18px;
        font-weight: bold;
        border: 2px solid rgba(255, 255, 255, 0.3);
        transition: all 0.2s ease;
    `;

    btn.addEventListener("mouseenter", () => {
        btn.style.background = "rgba(0, 0, 0, 0.9)";
        btn.style.transform = "scale(1.1)";
    });

    btn.addEventListener("mouseleave", () => {
        btn.style.background = "rgba(0, 0, 0, 0.7)";
        btn.style.transform = "scale(1)";
    });

    btn.addEventListener("click", (e) => {
        e.preventDefault();
        e.stopPropagation();
        downloadUrl(window.location.href, window.location.href, streamType || "hls");
    });

    // Ensure container has position for absolute positioning
    const computedStyle = window.getComputedStyle(container);
    if (computedStyle.position === "static") {
        container.style.position = "relative";
    }

    container.appendChild(btn);
    
    // Store for cleanup
    overlayButtons.push({
        button: btn,
        video: container,
        cleanup: () => btn.remove()
    });
    
    console.log("[Spider] Added overlay to video container:", container);
}

// ─── Progressive video detection with automatic retry logic ───────────────────
let detectionAttempts = 0;
const MAX_DETECTION_ATTEMPTS = 8;

function progressiveVideoDetection() {
    detectionAttempts++;
    
    // Always run detection
    detectVideos();

    // If we found videos, stop retrying
    if (document.querySelector("video, audio")) {
        console.log(`[Spider] Videos detected on attempt ${detectionAttempts}`);
        return;
    }

    // If no videos found and we haven't exceeded max attempts, retry
    if (detectionAttempts < MAX_DETECTION_ATTEMPTS) {
        console.log(`[Spider] No videos found yet, retrying... (${detectionAttempts}/${MAX_DETECTION_ATTEMPTS})`);
        setTimeout(progressiveVideoDetection, 1500); // Fixed 1.5s interval for consistent detection
    } else {
        console.log("[Spider] Max automatic detection attempts reached");
    }
}

// ─── Active page media collector (for extension popup & background) ──────────
function extractAttrResolution(el) {
    if (!el || typeof el.getAttribute !== "function") return { resolution: "", qualityLabel: "" };
    const candidates = [
        el.getAttribute("label"),
        el.getAttribute("res"),
        el.getAttribute("size"),
        el.getAttribute("data-quality"),
        el.getAttribute("data-res"),
        el.getAttribute("data-resolution"),
        el.getAttribute("title"),
    ].filter(Boolean);
    for (const raw of candidates) {
        const m = String(raw).match(/(4320|2160|1440|1080|720|540|480|360|240|144)p?/i);
        if (m) {
            return { resolution: `${m[1]}p`, qualityLabel: String(raw).trim() };
        }
    }
    return { resolution: "", qualityLabel: candidates[0] ? String(candidates[0]).trim() : "" };
}

function collectPageMedia() {
    const items = [];
    const seen = new Set();
    const title = extractPageTitle() || document.title || "video";

    const pushItem = (rawUrl, extra = {}) => {
        if (!rawUrl || typeof rawUrl !== "string") return;
        let url = rawUrl.trim();
        if (!url || url.startsWith("data:") || url.startsWith("javascript:")) return;
        try {
            if (!/^(https?|blob|magnet|torrent|ftps?):/i.test(url)) {
                url = new URL(url, window.location.href).toString();
            }
        } catch {}
        if (url.startsWith("blob:") && blobManifestMap.has(url)) {
            const mapped = blobManifestMap.get(url);
            extra.blobUrl = url;
            url = mapped;
        }
        if (seen.has(url)) return;
        seen.add(url);
        const st = extra.streamType || detectStreamType(url);
        const magnetMeta = st === "magnet" ? (extra.magnetMeta || parseMagnetUri(url)) : null;
        items.push({
            url,
            type: extra.type || (st === "magnet" || st === "torrent" ? "torrent" : (st ? "stream" : "media")),
            streamType: st,
            contentType: extra.contentType || (st === "torrent" ? "application/x-bittorrent" : ""),
            title: extra.title || (magnetMeta?.dn || title),
            resolution: extra.resolution || "",
            qualityLabel: extra.qualityLabel || "",
            width: extra.width || 0,
            height: extra.height || 0,
            blobUrl: extra.blobUrl || "",
            ...(magnetMeta ? { magnetMeta } : {}),
        });
    };

    const scanDoc = (doc) => {
        if (!doc) return;
        doc.querySelectorAll("video").forEach(v => {
            const vWidth = Number(v.videoWidth) || 0;
            const vHeight = Number(v.videoHeight) || 0;
            const vDimRes = vHeight > 0 ? `${vHeight > vWidth && vWidth > 0 ? vWidth : vHeight}p` : "";
            const vMeta = extractAttrResolution(v);
            const src = v.currentSrc || v.src || "";
            if (src) {
                pushItem(src, {
                    contentType: "video/mp4",
                    width: vWidth,
                    height: vHeight,
                    resolution: vMeta.resolution || vDimRes,
                    qualityLabel: vMeta.qualityLabel || vDimRes,
                });
            }
            for (const attr of ["data-src", "data-hls", "data-stream", "data-video-src", "data-url"]) {
                const attrVal = v.getAttribute(attr);
                if (attrVal) {
                    pushItem(attrVal, {
                        contentType: detectStreamType(attrVal) === "hls" ? "application/vnd.apple.mpegurl" : "video/mp4",
                        resolution: vMeta.resolution || vDimRes,
                        qualityLabel: vMeta.qualityLabel || vDimRes,
                    });
                }
            }
            v.querySelectorAll("source").forEach(s => {
                const sUrl = s.src || s.getAttribute("src") || s.getAttribute("data-src") || "";
                if (!sUrl) return;
                const sMeta = extractAttrResolution(s);
                pushItem(sUrl, {
                    contentType: s.type || "video/mp4",
                    resolution: sMeta.resolution,
                    qualityLabel: sMeta.qualityLabel,
                });
            });
            v.querySelectorAll("track").forEach(tr => {
                const kind = (tr.getAttribute("kind") || tr.kind || "subtitles").toLowerCase();
                if (kind && !["subtitles", "captions", "descriptions"].includes(kind)) return;
                const tUrl = tr.src || tr.getAttribute("src") || tr.getAttribute("data-src") || "";
                if (!tUrl) return;
                const lang = (tr.srclang || tr.getAttribute("srclang") || "und").trim();
                const label = (tr.label || tr.getAttribute("label") || lang || "Subtitle").trim();
                const abs = resolveAbsoluteUrl(tUrl);
                detectedSubtitles.set(abs, {
                    url: abs,
                    lang,
                    label,
                    format: (abs.toLowerCase().split("?")[0].match(/\.(vtt|srt|ass|ssa|ttml)$/) || [])[1] || "vtt",
                });
                pushItem(abs, {
                    type: "subtitle",
                    streamType: "subtitle",
                    contentType: "text/vtt",
                    title: `${title} [${label}]`,
                    qualityLabel: label,
                });
            });
        });
        doc.querySelectorAll("audio").forEach(a => {
            const src = a.currentSrc || a.src || "";
            if (src) pushItem(src, { contentType: "audio/mpeg" });
            a.querySelectorAll("source").forEach(s => {
                const sUrl = s.src || s.getAttribute("src") || "";
                if (sUrl) pushItem(sUrl, { contentType: s.type || "audio/mpeg" });
            });
        });
        doc.querySelectorAll("[data-hls], [data-stream], [data-video-src]").forEach(el => {
            for (const attr of ["data-hls", "data-stream", "data-video-src"]) {
                const val = el.getAttribute(attr);
                if (val && /^(https?:|\/)/i.test(val.trim())) {
                    const meta = extractAttrResolution(el);
                    pushItem(val, { resolution: meta.resolution, qualityLabel: meta.qualityLabel });
                }
            }
        });
    };

    scanDoc(document);
    document.querySelectorAll("*").forEach(el => {
        if (el.shadowRoot) scanDoc(el.shadowRoot);
    });
    document.querySelectorAll("iframe").forEach(iframe => {
        try {
            if (iframe.contentDocument) scanDoc(iframe.contentDocument);
        } catch {}
        const isrc = iframe.src || "";
        if (/youtube\.com\/embed|player\.vimeo\.com|dailymotion\.com\/embed|twitch\.tv|rumble\.com\/embed|odysee\.com/i.test(isrc)) {
            pushItem(isrc, { type: "stream", streamType: "ytdlp", contentType: "video/mp4" });
        }
    });

    // OpenGraph / Twitter stream meta tags & <link> manifests
    document.querySelectorAll(
        'meta[property="og:video"], meta[property="og:video:url"], meta[property="og:video:secure_url"], meta[name="twitter:player:stream"]'
    ).forEach(m => {
        if (m.content) pushItem(m.content, { contentType: "video/mp4" });
    });

    // Inline JSON-LD & player config scripts (bounded scan for direct streams/subtitles)
    try {
        document.querySelectorAll('script[type="application/ld+json"], script:not([src])').forEach(sc => {
            const raw = sc.textContent || "";
            if (!raw || raw.length > 350_000) return;
            if (!/(?:\.m3u8|\.mpd|\.vtt|\.srt|\.mp4|contentUrl)/i.test(raw)) return;
            const norm = raw.replace(/\\\//g, "/").replace(/\\u0026/g, "&");
            const re = /https?:\/\/[^\s"'<>\\`]+?\.(?:m3u8|mpd|mp4|webm|vtt|srt|ass|ttml)(?:\?[^\s"'<>\\`]*)?/gi;
            let m;
            let count = 0;
            while ((m = re.exec(norm)) !== null && count < 20) {
                count++;
                const st = detectStreamType(m[0]);
                if (st === "subtitle") {
                    const abs = resolveAbsoluteUrl(m[0]);
                    detectedSubtitles.set(abs, { url: abs, lang: "und", label: "Subtitle", format: "vtt" });
                    pushItem(abs, { type: "subtitle", streamType: "subtitle", contentType: "text/vtt" });
                } else {
                    pushItem(m[0]);
                }
            }
        });
    } catch {}

    // Anchors: streaming media + subtitles + magnet links + .torrent links + downloadable files
    const FILE_LINK_EXT_RE = /\.(pdf|doc|docx|xls|xlsx|ppt|pptx|odt|ods|zip|rar|7z|tar|gz|tgz|bz2|xz|zst|iso|img|exe|msi|dmg|pkg|deb|rpm|apk|appimage|epub|csv)(\?|$|#)/i;

    document.querySelectorAll('a[href]').forEach(a => {
        const href = (a.href || "").trim();
        if (!href || isSandboxUrl(href)) return;
        const st = detectStreamType(href);
        if (st === "magnet" || st === "torrent") {
            const linkLabel = (a.getAttribute("title") || a.textContent || "").replace(/\s*\[(MAGNET|TORRENT)\]\s*$/i, "").trim();
            pushItem(href, {
                type: "torrent",
                streamType: st,
                title: linkLabel || undefined,
            });
        } else if (st === "subtitle") {
            const linkLabel = (a.getAttribute("title") || a.textContent || "").trim();
            const abs = resolveAbsoluteUrl(href);
            detectedSubtitles.set(abs, { url: abs, lang: "und", label: linkLabel || "Subtitle", format: "vtt" });
            pushItem(abs, {
                type: "subtitle",
                streamType: "subtitle",
                contentType: "text/vtt",
                title: linkLabel || undefined,
            });
        } else if (/\.(m3u8|mpd|mp4|webm|mkv|mov|mp3|m4a)(\?|$)/i.test(href)) {
            pushItem(href);
        } else if (FILE_LINK_EXT_RE.test(href) || (a.hasAttribute("download") && /^https?:/i.test(href))) {
            const dlName = (a.getAttribute("download") || "").trim();
            const linkLabel = dlName || (a.getAttribute("title") || a.textContent || "").trim();
            pushItem(href, {
                type: "file",
                title: linkLabel && linkLabel.length <= 120 ? linkLabel : undefined,
            });
        }
    });

    // Common data-attribute magnet buttons on torrent indexers
    document.querySelectorAll('[data-magnet], [data-clipboard-text^="magnet:"]').forEach(el => {
        const mag = (el.getAttribute("data-magnet") || el.getAttribute("data-clipboard-text") || "").trim();
        if (mag && mag.toLowerCase().startsWith("magnet:")) {
            const label = (el.getAttribute("title") || el.textContent || "").trim();
            pushItem(mag, {
                type: "torrent",
                streamType: "magnet",
                title: label || undefined,
            });
        }
    });

    // Performance resource timing entries (catches manifests/media/subtitles fetched before hook or inside workers)
    try {
        if (typeof performance !== "undefined" && typeof performance.getEntriesByType === "function") {
            for (const entry of performance.getEntriesByType("resource")) {
                const resUrl = entry?.name || "";
                if (!resUrl || !/^https?:/i.test(resUrl)) continue;
                const pathOnly = resUrl.toLowerCase().split("?")[0].split("#")[0];
                if (/\.(ts|m4s|cmfv|cmfa|js|css|png|jpg|jpeg|gif|webp|svg|woff2?)(\?|$)/i.test(pathOnly)) continue;
                const st = detectStreamType(resUrl);
                if (st === "hls" || st === "dash" || st === "subtitle" || /\.(mp4|webm|mkv|mov|m4v)(\?|$)/i.test(pathOnly) || /videoplayback/i.test(resUrl)) {
                    pushItem(resUrl, { streamType: st });
                }
            }
        }
    } catch {}

    // Any fetch/XHR-discovered manifests & subtitles mapped in this page
    for (const [blobUrl, manifestUrl] of blobManifestMap.entries()) {
        pushItem(manifestUrl, { blobUrl, type: "stream" });
    }
    for (const sub of detectedSubtitles.values()) {
        pushItem(sub.url, {
            type: "subtitle",
            streamType: "subtitle",
            contentType: sub.contentType || "text/vtt",
            title: `${title} [${sub.label || sub.lang || "sub"}]`,
            qualityLabel: sub.label || sub.lang || "",
        });
    }

    return items;
}

function collectDownloadableLinks() {
    const DOWNLOADABLE_EXT_RE = /\.(m3u8|mpd|mp4|webm|mkv|mov|avi|flv|wmv|mp3|m4a|flac|aac|ogg|opus|wav|vtt|srt|ass|ssa|ttml|pdf|doc|docx|xls|xlsx|ppt|pptx|odt|ods|odp|rtf|zip|rar|7z|tar|gz|tgz|bz2|xz|zst|iso|img|exe|msi|dmg|pkg|deb|rpm|apk|appimage|bin|jar|epub|mobi|csv|sql|sqlite|db|torrent)(\?|$|#)/i;
    const links = [];
    const seen = new Set();

    const addUrl = (rawUrl, filename = "", kind = "file") => {
        if (!rawUrl || typeof rawUrl !== "string") return;
        const trimmed = rawUrl.trim();
        if (!trimmed || isSandboxUrl(trimmed)) return;
        const low = trimmed.toLowerCase();
        if (low.startsWith("javascript:") || low.startsWith("data:") || low.startsWith("mailto:") || low.startsWith("tel:") || trimmed.startsWith("#")) {
            return;
        }
        let abs = trimmed;
        try {
            if (!/^(https?|ftps?|magnet|torrent):/i.test(abs)) {
                abs = new URL(abs, window.location.href).toString();
            }
        } catch {
            return;
        }
        const absLow = abs.toLowerCase();
        if (!/^(https?|ftps?|magnet|torrent):/i.test(absLow)) return;
        if (seen.has(abs)) return;
        seen.add(abs);
        links.push({ url: abs, filename: String(filename || "").trim(), kind });
    };

    document.querySelectorAll("a[href]").forEach(a => {
        const rawHref = (a.getAttribute("href") || a.href || "").trim();
        if (!rawHref) return;
        const absHref = a.href || rawHref;
        const st = detectStreamType(absHref);
        const hasDlAttr = a.hasAttribute("download");
        if (st === "magnet" || st === "torrent" || st === "ftp" || st === "subtitle" || hasDlAttr || DOWNLOADABLE_EXT_RE.test(absHref)) {
            const fname = (a.getAttribute("download") || a.getAttribute("title") || a.textContent || "").trim();
            addUrl(absHref, fname, st || "file");
        }
    });

    document.querySelectorAll('[data-magnet], [data-clipboard-text^="magnet:"]').forEach(el => {
        const mag = (el.getAttribute("data-magnet") || el.getAttribute("data-clipboard-text") || "").trim();
        if (mag) addUrl(mag, el.getAttribute("title") || "", "magnet");
    });

    for (const item of collectPageMedia()) {
        if (item?.url && !item.url.startsWith("blob:")) {
            addUrl(item.url, item.title || "", item.streamType || item.type || "media");
        }
    }

    return links;
}

async function reportPageMedia() {
    try {
        const items = collectPageMedia();
        const subtitles = Array.from(detectedSubtitles.values());
        if (items.length > 0 || subtitles.length > 0) {
            await chrome.runtime.sendMessage({
                type: "PAGE_MEDIA_DETECTED",
                items,
                subtitles,
                pageUrl: window.location.href,
                pageTitle: extractPageTitle() || document.title || "",
            }).catch(() => {});
        }
        return items;
    } catch {
        return [];
    }
}

// ─── Message listener ─────────────────────────────────────────────────────────
chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (msg.type === "SHOW_PANEL") detectVideos();
    if (msg.type === "SCAN_MEDIA") {
        (async () => {
            detectVideos();
            const items = await reportPageMedia();
            sendResponse({ items, pageTitle: extractPageTitle() || document.title || "" });
        })();
        return true;
    }
    if (msg.type === "SCAN_PAGE_LINKS") {
        try {
            const links = collectDownloadableLinks();
            sendResponse({
                ok: true,
                links,
                pageUrl: window.location.href,
                pageTitle: extractPageTitle() || document.title || "",
            });
        } catch (err) {
            sendResponse({ ok: false, links: [], error: err?.message || "scan_failed" });
        }
        return false;
    }
    if (msg.type === "FETCH_TEXT" && msg.url) {
        (async () => {
            try {
                const res = await fetch(msg.url, { credentials: "include" });
                if (!res.ok) {
                    sendResponse({ ok: false, status: res.status });
                    return;
                }
                const text = await res.text();
                sendResponse({ ok: true, text });
            } catch (err) {
                sendResponse({ ok: false, error: err?.message || "fetch failed" });
            }
        })();
        return true;
    }
    if (msg.type === "TRANSFER_BLOB_CHUNKED" && msg.blobUrl) {
        (async () => {
            const result = await transferBlobInChunks(msg.blobUrl, msg);
            sendResponse(result);
        })();
        return true;
    }
    if (msg.type === "STREAM_DETECTED") {
        // Background discovered a stream for this page — update any video overlay badges
        detectVideos();
    }
    if (msg.type === "STREAM_MANIFEST_DETECTED") {
        console.log("[Spider] Stream manifest detected:", msg.manifestUrl, msg.streamType);
        detectVideos();
        // Create a floating action button for network-detected streams
        createFloatingDownloadButton(msg.manifestUrl, msg.streamType);
    }
    if (msg.type === "MEDIA_URL_DETECTED") {
        console.log("[Spider] Media URL detected:", msg.mediaUrl, msg.streamType);
        detectVideos();
        // Create a floating action button for network-detected media
        createFloatingDownloadButton(msg.mediaUrl, msg.streamType);
    }
});

// ─── Floating download button (for network-detected media) ────────────────────

function createFloatingDownloadButton(url, streamType) {
    if (floatingButton && floatingButton.parentNode) {
        floatingButton.remove(); // Remove existing button
    }
    
    // Clear any existing auto-hide timeout
    if (floatingButtonTimeout) {
        clearTimeout(floatingButtonTimeout);
        floatingButtonTimeout = null;
    }

    // Create floating button
    floatingButton = document.createElement("div");
    floatingButton.id = "spider-floating-download-btn";
    
    // Check if this is hanime.tv for persistent button
    const isHanime = window.location.hostname.includes("hanime.tv");
    
    floatingButton.innerHTML = `
        <div style="
            position: fixed;
            bottom: 20px;
            right: 20px;
            z-index: 2147483647;
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            color: white;
            padding: 12px 20px;
            border-radius: 8px;
            cursor: pointer;
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            font-size: 14px;
            font-weight: 600;
            box-shadow: 0 4px 15px rgba(0, 0, 0, 0.3);
            display: flex;
            align-items: center;
            gap: 8px;
            transition: all 0.3s ease;
            border: 2px solid rgba(255, 255, 255, 0.2);
        ">
            <span style="font-size: 18px;">⬇</span>
            <span>${isHanime ? "Download (H-anime)" : "Download Video"}</span>
        </div>
    `;

    const button = floatingButton.querySelector("div");
    
    button.addEventListener("mouseenter", () => {
        button.style.transform = "translateY(-2px)";
        button.style.boxShadow = "0 6px 20px rgba(0, 0, 0, 0.4)";
    });

    button.addEventListener("mouseleave", () => {
        button.style.transform = "translateY(0)";
        button.style.boxShadow = "0 4px 15px rgba(0, 0, 0, 0.3)";
    });

    button.addEventListener("click", () => {
        downloadUrl(url, window.location.href, streamType || "hls");
        // Don't remove button for hanime.tv, just hide temporarily
        if (!isHanime) {
            floatingButton.remove();
            floatingButton = null;
        } else {
            // For hanime, show feedback but keep button
            button.innerHTML = `
                <span style="font-size: 18px;">✓</span>
                <span>Download Started</span>
            `;
            setTimeout(() => {
                if (floatingButton && floatingButton.parentNode) {
                    button.innerHTML = `
                        <span style="font-size: 18px;">⬇</span>
                        <span>Download (H-anime)</span>
                    `;
                }
            }, 2000);
        }
    });

    // Auto-hide after 15 seconds (except for hanime.tv)
    if (!isHanime) {
        floatingButtonTimeout = setTimeout(() => {
            if (floatingButton && floatingButton.parentNode) {
                floatingButton.style.transition = "opacity 0.5s ease";
                button.style.opacity = "0";
                setTimeout(() => {
                    if (floatingButton && floatingButton.parentNode) {
                        floatingButton.remove();
                        floatingButton = null;
                    }
                }, 500);
            }
        }, 15000);
    }

    document.body.appendChild(floatingButton);
    console.log("[Spider] Floating download button created for:", url);
}

// ─── Auto-detect on page load ─────────────────────────────────────────────────
setTimeout(() => {
    if (document.querySelector("video, audio")) {
        detectVideos();
    } else {
        // Start progressive detection if no videos found immediately
        progressiveVideoDetection();
    }
    detectStreamingLinks();
    reportPageMedia();
    
    // Also check if current page is a known streaming site and show floating button
    const currentHost = window.location.hostname.toLowerCase();
    const streamingHosts = [
        "youtube.com", "youtu.be", "netflix.com", "hulu.com", "amazon.com",
        "primevideo.com", "disneyplus.com", "hbomax.com", "hbonow.com", "hbo.com",
        "tv.apple.com", "paramountplus.com", "peacocktv.com", "twitch.tv",
        "vimeo.com", "dailymotion.com", "facebook.com", "instagram.com",
        "tiktok.com", "twitter.com", "x.com", "reddit.com", "hanime.tv",
        "anime", "crunchyroll.com", "funimation.com", "viki.com",
        "9anime", "kissanime", "gogoanime", "animeseed",
        "stream", "watch", "video", "tube", "vid"
    ];
    
    if (streamingHosts.some(host => currentHost.includes(host))) {
        console.log("[Spider] Detected known streaming site, showing download button");
        // For hanime.tv specifically, try to extract the video URL from the page
        let videoUrl = window.location.href;
        
        // Try to find video source in the page
        if (currentHost.includes("hanime.tv")) {
            // Look for video elements and get their src
            const videoEl = document.querySelector("video");
            if (videoEl && videoEl.src) {
                videoUrl = videoEl.src;
            } else {
                // Look for source elements
                const sourceEl = document.querySelector("source");
                if (sourceEl && sourceEl.src) {
                    videoUrl = sourceEl.src;
                }
            }
        }
        
        createFloatingDownloadButton(videoUrl, detectStreamType(videoUrl));
    }
}, 500); // Fast initial detection

// ─── Hanime.tv specific detection ───────────────────────────────────────────────
if (window.location.hostname.includes("hanime.tv")) {
    console.log("[Spider] Hanime.tv detected, setting up enhanced detection");
    
    // Hanime.tv often loads video after page load, so check periodically
    setInterval(() => {
        const videoEl = document.querySelector("video");
        if (videoEl && videoEl.src) {
            const streamType = detectStreamType(videoEl.src);
            console.log("[Spider] Hanime.tv video detected:", videoEl.src, streamType);
            
            // Remove existing floating button if any
            if (floatingButton && floatingButton.parentNode) {
                floatingButton.remove();
            }
            
            createFloatingDownloadButton(videoEl.src, streamType);
        }
    }, 2000); // Check every 2 seconds
}

// ─── Additional delayed detection for slow-loading players ────────────────────
setTimeout(() => {
    console.log("[Spider] Running delayed video detection for slow-loading players");
    detectVideos();
    reportPageMedia();
}, 3000); // Additional check after 3 seconds

setTimeout(() => {
    console.log("[Spider] Running final video detection");
    detectVideos();
    reportPageMedia();
}, 7000); // Final check after 7 seconds

// ─── MutationObserver — debounced ─────────────────────────────────────────────
let mutationTimer;
const domObserver = new MutationObserver(() => {
    clearTimeout(mutationTimer);
    mutationTimer = setTimeout(() => {
        if (document.querySelector("video, audio") || detectionAttempts < MAX_DETECTION_ATTEMPTS) {
            detectVideos();
        }
        detectStreamingLinks();
        reportPageMedia();
    }, 200); // Fast response to DOM changes
});

domObserver.observe(document.body || document.documentElement, {
    childList: true,
    subtree:   true,
    attributes: true, // Also watch for attribute changes that might trigger player loading
    attributeFilter: ["src", "data-src"] // Specifically watch for src changes
});

// ─── Visibility change detection ───────────────────────────────────────────────
document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
        console.log("[Spider] Page became visible, re-detecting videos");
        detectVideos();
    }
});