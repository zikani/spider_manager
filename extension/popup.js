// Helper helpers
function escapeHtml(str) {
    return String(str ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
}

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

function getFileIcon(item) {
    const videoIcon = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
        <rect x="2" y="2" width="20" height="20" rx="2.18" ry="2.18"/>
        <line x1="7" y1="2" x2="7" y2="22"/>
        <line x1="17" y1="2" x2="17" y2="22"/>
        <line x1="2" y1="12" x2="22" y2="12"/>
        <line x1="2" y1="7" x2="7" y2="7"/>
        <line x1="2" y1="17" x2="7" y2="17"/>
        <line x1="17" y1="17" x2="22" y2="17"/>
        <line x1="17" y1="7" x2="22" y2="7"/>
    </svg>`;

    const audioIcon = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
        <path d="M9 18V5l12-2v13"/>
        <circle cx="6" cy="18" r="3"/>
        <circle cx="18" cy="16" r="3"/>
    </svg>`;

    const magnetIcon = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
        <path d="M6 15v-2a6 6 0 1 1 12 0v2"/>
        <path d="M6 15v3a2 2 0 0 0 2 2h1a1 1 0 0 0 1-1v-4H6z"/>
        <path d="M18 15v3a2 2 0 0 1-2 2h-1a1 1 0 0 1-1-1v-4h4z"/>
    </svg>`;

    const torrentIcon = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
        <circle cx="12" cy="12" r="9"/>
        <path d="M12 7v10"/>
        <path d="M8.5 13.5 12 17l3.5-3.5"/>
    </svg>`;

    const otherIcon = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
        <path d="M13 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9z"/>
        <polyline points="13 2 13 9 20 9"/>
    </svg>`;

    const ct = (item.contentType || "").toLowerCase();
    const st = (item.streamType || "").toLowerCase();
    const url = (item.url || "").toLowerCase();
    const pathOnly = url.split("?")[0].split("#")[0];

    if (st === "magnet" || url.startsWith("magnet:")) return magnetIcon;
    if (st === "torrent" || url.startsWith("torrent:") || pathOnly.endsWith(".torrent") || ct.includes("bittorrent")) return torrentIcon;
    if (st === "hls" || st === "dash" || st === "blob" || st === "ytdlp" || ct.includes("video")) return videoIcon;
    if (ct.includes("audio")) return audioIcon;
    if (/\.(mp4|webm|mkv|avi|mov|flv|wmv|m3u8|mpd)(\?|$)/i.test(url)) return videoIcon;
    if (/\.(mp3|wav|ogg|flac|aac|m4a|opus)(\?|$)/i.test(url)) return audioIcon;

    return otherIcon;
}

function getMediaClass(item) {
    const ct = (item.contentType || "").toLowerCase();
    const st = (item.streamType || "").toLowerCase();
    const url = (item.url || "").toLowerCase();
    const pathOnly = url.split("?")[0].split("#")[0];

    if (st === "magnet" || url.startsWith("magnet:")) return "magnet";
    if (st === "torrent" || url.startsWith("torrent:") || pathOnly.endsWith(".torrent") || ct.includes("bittorrent")) return "torrent";
    if (st === "hls" || st === "dash" || st === "blob" || st === "ytdlp" || ct.includes("video")) return "video";
    if (ct.includes("audio")) return "audio";
    if (/\.(mp4|webm|mkv|avi|mov|flv|wmv|m3u8|mpd)(\?|$)/i.test(url)) return "video";
    if (/\.(mp3|wav|ogg|flac|aac|m4a|opus)(\?|$)/i.test(url)) return "audio";
    return "other";
}

function formatBytes(bytes) {
    const num = Number(bytes) || 0;
    if (num <= 0) return "";
    const k = 1024;
    const sizes = ["B", "KB", "MB", "GB"];
    const i = Math.floor(Math.log(num) / Math.log(k));
    return `${(num / Math.pow(k, i)).toFixed(1)} ${sizes[i]}`;
}

function inferResolutionFromUrl(url = "") {
    if (!url) return "";
    const m = String(url).match(/(?:^|[\/_\-=.?,\s\[(\b])(4320|2160|1440|1080|720|540|480|360|240|144)p?(?:[\/_\-=.?&#,\s\])\b]|$)/i);
    return m ? `${m[1]}p` : "";
}

function getDisplayTitle(item) {
    const st = (item.streamType || "").toLowerCase();
    const urlLow = (item.url || "").toLowerCase();

    if (st === "magnet" || urlLow.startsWith("magnet:")) {
        const meta = item.magnetMeta || parseMagnetUri(item.url);
        if (meta.dn) return meta.dn;
        if (item.title && item.title.trim()) return item.title.trim();
        if (meta.infoHash) return `magnet_${meta.infoHash.slice(0, 12)}`;
        return "Magnet Link";
    }

    if (item.title && item.title.trim()) {
        const clean = item.title.trim();
        if (st === "hls" || st === "dash" || st === "torrent") return clean;
    }
    try {
        const urlObj = new URL(item.url);
        const last = urlObj.pathname.split("/").filter(Boolean).pop();
        return decodeURIComponent(last || item.title || "stream");
    } catch {
        return item.title || "media file";
    }
}

function getBadgeText(item) {
    const urlLow = (item.url || "").toLowerCase();
    const pathOnly = urlLow.split("?")[0].split("#")[0];
    const ct = (item.contentType || "").toLowerCase();
    const st = (item.streamType || "").toUpperCase();
    if (st === "MAGNET" || urlLow.startsWith("magnet:")) return "MAGNET";
    if (st === "TORRENT" || urlLow.startsWith("torrent:") || pathOnly.endsWith(".torrent") || ct.includes("bittorrent")) return "TORRENT";
    if (st) return st;
    try {
        const path = new URL(item.url).pathname;
        const dot = path.lastIndexOf(".");
        if (dot >= 0) {
            const ext = path.slice(dot + 1).toUpperCase();
            if (ext && ext.length <= 6) return ext;
        }
    } catch {}
    if (ct.includes("video")) return "VIDEO";
    if (ct.includes("audio")) return "AUDIO";
    if (item.type === "file") return "FILE";
    return "STREAM";
}

function showToast(msg, isError = false) {
    const el = document.getElementById("toast");
    if (!el) return;
    el.textContent = msg;
    el.className = `toast visible ${isError ? "err" : "ok"}`;
    clearTimeout(window.__spiderToastTimer);
    window.__spiderToastTimer = setTimeout(() => {
        el.className = "toast";
    }, 3500);
}

let currentTab = null;

async function getActiveTab() {
    return new Promise(resolve => {
        chrome.tabs.query({ active: true, currentWindow: true }, tabs => {
            resolve(tabs?.[0] || null);
        });
    });
}

async function ensureContentScriptsInjected(tab) {
    if (!tab?.id || !tab.url?.startsWith("http") || !chrome?.scripting?.executeScript) return;
    try {
        await chrome.scripting.executeScript({
            target: { tabId: tab.id, allFrames: true },
            files: ["page_hook.js"],
            world: "MAIN",
        });
    } catch {}
    try {
        await chrome.scripting.executeScript({
            target: { tabId: tab.id, allFrames: true },
            files: ["content.js"],
        });
    } catch {}
}

async function scanActiveTab(tab) {
    if (!tab?.id || !tab.url?.startsWith("http")) return null;
    const sendScan = () =>
        new Promise(resolve => {
            chrome.tabs.sendMessage(tab.id, { type: "SCAN_MEDIA" }, resp => {
                if (chrome.runtime.lastError) {
                    resolve({ __error: chrome.runtime.lastError.message });
                } else {
                    resolve(resp || null);
                }
            });
        });

    let res = await sendScan();
    if (res && res.__error) {
        await ensureContentScriptsInjected(tab);
        res = await sendScan();
    }
    return res && !res.__error ? res : null;
}

let _refreshTimer = null;
chrome.runtime.onMessage?.addListener(msg => {
    if (msg?.type === "MEDIA_UPDATED") {
        clearTimeout(_refreshTimer);
        _refreshTimer = setTimeout(() => loadMedia(false), 150);
    }
});

document.addEventListener("DOMContentLoaded", () => {
    loadMedia(true);
    loadInterceptPolicy();
});

function loadInterceptPolicy() {
    try {
        chrome.runtime.sendMessage({ type: "GET_INTERCEPT_POLICY" }, (resp) => {
            if (chrome.runtime?.lastError || !resp?.policy) return;
            const p = resp.policy;
            const chk = document.getElementById("opt-generic-downloads");
            const domEl = document.getElementById("opt-excluded-domains");
            const extEl = document.getElementById("opt-excluded-exts");
            if (chk) chk.checked = Boolean(p.interceptGenericDownloads);
            if (domEl && Array.isArray(p.excludedDomains)) domEl.value = p.excludedDomains.join(", ");
            if (extEl && Array.isArray(p.excludedExtensions)) extEl.value = p.excludedExtensions.join(", ");
        });
    } catch {}
}

function saveInterceptPolicyFromUi() {
    const chk = document.getElementById("opt-generic-downloads");
    const domEl = document.getElementById("opt-excluded-domains");
    const extEl = document.getElementById("opt-excluded-exts");
    const parseCsv = (val) =>
        String(val || "")
            .split(",")
            .map(s => s.trim().toLowerCase())
            .filter(Boolean);
    const policy = {
        interceptGenericDownloads: Boolean(chk?.checked),
        excludedDomains: parseCsv(domEl?.value),
        excludedExtensions: parseCsv(extEl?.value).map(e => e.replace(/^\./, "")),
    };
    chrome.runtime.sendMessage({ type: "SET_INTERCEPT_POLICY", policy }, (resp) => {
        if (chrome.runtime?.lastError || !resp?.ok) {
            showToast("Failed to save interception rules", true);
        } else {
            showToast(
                policy.interceptGenericDownloads
                    ? "Generic browser interception enabled"
                    : "Generic browser interception disabled"
            );
        }
    });
}

document.getElementById("save-intercept-policy")?.addEventListener?.("click", saveInterceptPolicyFromUi);
document.getElementById("opt-generic-downloads")?.addEventListener?.("change", saveInterceptPolicyFromUi);

async function loadMedia(runScan = false) {
    currentTab = await getActiveTab();
    if (runScan && currentTab) {
        await scanActiveTab(currentTab);
    }

    chrome.runtime.sendMessage(
        {
            type: "GET_MEDIA",
            tabId: currentTab?.id ?? null,
            tabUrl: currentTab?.url || "",
            tabTitle: currentTab?.title || "",
        },
        (resp) => {
            if (chrome.runtime.lastError) {
                renderPageStreamBanner(null, currentTab);
                renderMediaList([]);
                return;
            }
            const media = resp?.media || [];
            const pageStream = resp?.pageStream || null;
            renderPageStreamBanner(pageStream, currentTab);
            renderMediaList(media);
        }
    );
}

function renderPageStreamBanner(pageStream, tab) {
    const card = document.getElementById("page-stream-card");
    const titleEl = document.getElementById("page-stream-title");
    const badgeEl = document.getElementById("page-stream-badge");
    if (!card || !tab?.url?.startsWith("http")) {
        card?.classList.remove("visible");
        return;
    }

    if (pageStream) {
        titleEl.textContent = tab.title || pageStream.platform || "Streaming video";
        badgeEl.textContent = (pageStream.platform || "STREAM").toUpperCase();
        badgeEl.className = "stream-badge ytdlp";
        card.classList.add("visible");
    } else {
        card.classList.remove("visible");
    }
}

function renderMediaList(media) {
    const mediaList = document.getElementById("media-list");
    const mediaCount = document.getElementById("media-count");
    const allMagnetsBtn = document.getElementById("download-all-magnets");

    if (!media || media.length === 0) {
        mediaCount.textContent = "0";
        allMagnetsBtn?.classList.remove("visible");
        mediaList.innerHTML = `
            <div class="status">
                <div class="status-icon">&#128269;</div>
                <div>No media, streams, or magnets captured yet.<br/>Play a video, open a torrent page, or paste a magnet link above.</div>
            </div>
        `;
        return;
    }

    mediaCount.textContent = String(media.length);
    const torrentItems = media.filter(m => {
        const st = (m.streamType || "").toLowerCase();
        const u = (m.url || "").toLowerCase();
        return st === "magnet" || st === "torrent" || u.startsWith("magnet:") || u.split("?")[0].endsWith(".torrent");
    });
    if (allMagnetsBtn) {
        if (torrentItems.length >= 2) {
            allMagnetsBtn.classList.add("visible");
            allMagnetsBtn.textContent = `Queue All (${torrentItems.length})`;
            allMagnetsBtn.onclick = () => {
                torrentItems.forEach(item => {
                    const st = (item.streamType || "").toLowerCase() || (item.url.toLowerCase().startsWith("magnet:") ? "magnet" : "torrent");
                    downloadMedia({
                        url: item.url,
                        filename: getDisplayTitle(item),
                        streamType: st,
                        downloadMode: "torrent",
                        contentType: item.contentType || "",
                        magnetMeta: item.magnetMeta || parseMagnetUri(item.url),
                    });
                });
            };
        } else {
            allMagnetsBtn.classList.remove("visible");
        }
    }

    mediaList.innerHTML = "";

    media.forEach((item) => {
        const div = document.createElement("div");
        div.className = "media-item";

        const icon = getFileIcon(item);
        const mediaClass = getMediaClass(item);
        const size = formatBytes(item.contentLength);
        const title = getDisplayTitle(item);
        const badge = getBadgeText(item);
        const badgeClass = mediaClass === "magnet" || mediaClass === "torrent" ? mediaClass : "";
        const qualities = Array.isArray(item.qualities) ? item.qualities : [];
        const hasMultipleQualities = qualities.length > 1;
        const primaryResolution =
            (qualities[0]?.resolution && qualities[0].resolution !== "Source" && qualities[0].resolution !== "unknown"
                ? qualities[0].resolution
                : "")
            || item.resolution
            || (item.height ? `${item.height}p` : "")
            || inferResolutionFromUrl(item.url);

        const variantCount = qualities.length > 1
            ? qualities.length
            : (item.hlsInfo?.variants?.length || item.videoInfo?.variants?.length || 0);
        const metaParts = [];
        if (primaryResolution && !hasMultipleQualities) {
            metaParts.push(`<span class="media-res-badge">${escapeHtml(primaryResolution)}</span>`);
        }
        if (size) metaParts.push(`<span class="media-size">${escapeHtml(size)}</span>`);
        if (variantCount > 1) metaParts.push(`<span class="media-size">${variantCount} qualities</span>`);
        if (item.hlsInfo?.totalDuration > 0) {
            const mins = Math.floor(item.hlsInfo.totalDuration / 60);
            const secs = Math.floor(item.hlsInfo.totalDuration % 60);
            metaParts.push(`<span>${mins}:${String(secs).padStart(2, "0")}</span>`);
        }
        if (mediaClass === "magnet") {
            const mMeta = item.magnetMeta || parseMagnetUri(item.url);
            if (mMeta.infoHash) metaParts.push(`<span>${escapeHtml(mMeta.infoHash.slice(0, 10))}…</span>`);
            if (mMeta.trackerCount > 0) metaParts.push(`<span class="media-size">${mMeta.trackerCount} tracker${mMeta.trackerCount > 1 ? "s" : ""}</span>`);
        }

        const qualityChipsHtml = hasMultipleQualities
            ? `<div class="quality-chips">
                ${qualities.map((q, i) => {
                    const chipText = (q.resolution && q.resolution !== "Source" && q.resolution !== "unknown" && q.resolution !== "audio")
                        ? q.resolution
                        : (q.label || "Source");
                    const isAudio = /audio/i.test(q.type || "") || q.resolution === "audio";
                    const tip = q.bandwidthMbps ? `${q.label || chipText} (${q.bandwidthMbps} Mbps)` : (q.label || chipText);
                    return `<button type="button"
                                class="quality-chip${i === 0 ? " active" : ""}${isAudio ? " is-audio" : ""}"
                                data-index="${i}"
                                data-url="${escapeHtml(q.url || item.url)}"
                                data-resolution="${escapeHtml(q.resolution || "")}"
                                data-type="${escapeHtml(q.type || "")}"
                                title="Download ${escapeHtml(tip)}">
                                &#11015; ${escapeHtml(chipText)}
                            </button>`;
                }).join("")}
               </div>`
            : "";

        const qualityOptionsHtml = hasMultipleQualities
            ? `<div class="quality-row">
                <select class="quality-select">
                    ${qualities.map((q, i) => `
                        <option value="${escapeHtml(q.url || item.url)}"
                                data-resolution="${escapeHtml(q.resolution || "")}"
                                data-type="${escapeHtml(q.type || "")}"
                                ${i === 0 ? "selected" : ""}>
                            ${escapeHtml(q.label || q.resolution || "Source")}${q.bandwidthMbps ? ` · ${escapeHtml(q.bandwidthMbps)} Mbps` : ""}
                        </option>
                    `).join("")}
                </select>
               </div>`
            : "";

        div.innerHTML = `
            <div class="media-row">
                <div class="media-icon ${mediaClass}">${icon}</div>
                <div class="media-info">
                    <div class="media-title" title="${escapeHtml(item.url)}">${escapeHtml(title)}</div>
                    <div class="media-details">
                        <span class="media-type ${badgeClass}">${escapeHtml(badge)}</span>
                        ${metaParts.join("")}
                    </div>
                </div>
                <div class="media-action">
                    <button class="download-btn" title="Download">
                        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                            <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/>
                            <polyline points="7 10 12 15 17 10"/>
                            <line x1="12" y1="15" x2="12" y2="3"/>
                        </svg>
                    </button>
                </div>
            </div>
            ${qualityChipsHtml}
            ${qualityOptionsHtml}
        `;

        const downloadBtn = div.querySelector(".download-btn");
        const selectEl = div.querySelector(".quality-select");
        const chips = Array.from(div.querySelectorAll(".quality-chip"));

        const triggerItemDownload = (chosenUrl, selectedQuality) => {
            const isTorrentLike = mediaClass === "magnet" || mediaClass === "torrent";
            downloadMedia({
                url: chosenUrl || item.url,
                manifestUrl: item.url,
                filename: title,
                streamType: item.streamType || (isTorrentLike ? mediaClass : ""),
                downloadMode: isTorrentLike ? "torrent" : "",
                contentType: item.contentType || "",
                fileSize: Number(item.contentLength || item.fileSize || 0),
                selectedQuality: selectedQuality || primaryResolution || "",
                magnetMeta: mediaClass === "magnet" ? (item.magnetMeta || parseMagnetUri(item.url)) : undefined,
            });
        };

        if (selectEl && chips.length) {
            selectEl.addEventListener("change", () => {
                const idx = selectEl.selectedIndex;
                chips.forEach((c, ci) => c.classList.toggle("active", ci === idx));
            });
            chips.forEach((chip, ci) => {
                chip.addEventListener("click", (e) => {
                    e.stopPropagation();
                    selectEl.selectedIndex = ci;
                    chips.forEach((c, idx) => c.classList.toggle("active", idx === ci));
                    triggerItemDownload(chip.dataset.url || item.url, chip.dataset.resolution || "");
                });
            });
        }

        downloadBtn.onclick = (e) => {
            e.stopPropagation();
            let chosenUrl = item.url;
            let selectedQuality = primaryResolution || "";
            if (selectEl && selectEl.selectedOptions.length > 0) {
                const opt = selectEl.selectedOptions[0];
                chosenUrl = opt.value || item.url;
                selectedQuality = opt.dataset.resolution || selectedQuality;
            }
            triggerItemDownload(chosenUrl, selectedQuality);
        };

        mediaList.appendChild(div);
    });
}

document.getElementById("download-page").addEventListener("click", async () => {
    const tab = currentTab || await getActiveTab();
    if (tab?.url) {
        downloadMedia({
            url: tab.url,
            pageTitle: tab.title || "",
            filename: tab.title || "video_download",
            streamType: "ytdlp",
            downloadMode: "ytdlp",
        });
    }
});

document.getElementById("download-page-quality")?.addEventListener("click", async () => {
    const tab = currentTab || await getActiveTab();
    const sel = document.getElementById("page-quality-select");
    const selectedQuality = sel ? sel.value : "best";
    if (tab?.url) {
        downloadMedia({
            url: tab.url,
            pageTitle: tab.title || "",
            filename: tab.title || "video_download",
            streamType: "ytdlp",
            downloadMode: "ytdlp",
            selectedQuality,
        });
    }
});

document.getElementById("refresh-media").addEventListener("click", () => {
    loadMedia(true);
});

async function grabPageLinksForBatch() {
    const tab = currentTab || await getActiveTab();
    if (!tab?.id || !tab.url?.startsWith("http")) {
        showToast("Open an HTTP/HTTPS page to grab links", true);
        return;
    }
    const sendScanLinks = () =>
        new Promise(resolve => {
            chrome.tabs.sendMessage(tab.id, { type: "SCAN_PAGE_LINKS" }, resp => {
                if (chrome.runtime?.lastError) resolve({ __error: chrome.runtime.lastError.message });
                else resolve(resp || null);
            });
        });

    let scanResp = await sendScanLinks();
    if (scanResp && scanResp.__error) {
        await ensureContentScriptsInjected(tab);
        scanResp = await sendScanLinks();
    }
    const links = Array.isArray(scanResp?.links) ? scanResp.links : null;
    chrome.runtime.sendMessage(
        {
            type: "GRAB_PAGE_LINKS",
            tabId: tab.id,
            pageUrl: tab.url || "",
            pageTitle: tab.title || "",
            links,
        },
        (resp) => {
            if (chrome.runtime?.lastError || !resp?.ok) {
                const msg = resp?.error === "no_downloadable_links_found"
                    ? "No downloadable links found on this page"
                    : "Failed to send batch links to Spider Manager";
                showToast(msg, true);
            } else {
                showToast(`Sent ${resp.count} link(s) to Batch Download`);
            }
        }
    );
}

document.getElementById("grab-page-links")?.addEventListener("click", grabPageLinksForBatch);

function submitManualUrl() {
    const input = document.getElementById("manual-url-input");
    let raw = (input?.value || "").trim();
    if (!raw) {
        showToast("Enter a magnet link, .torrent URL, or media URL", true);
        return;
    }
    if (/^[0-9a-f]{40}$/i.test(raw)) {
        raw = `magnet:?xt=urn:btih:${raw.toLowerCase()}`;
    } else if (/^(?:[A-Z2-7]{32}|[a-z2-7]{32})$/.test(raw)) {
        raw = `magnet:?xt=urn:btih:${raw.toUpperCase()}`;
    } else {
        const urnMatch = raw.match(/^(?:urn:)?(btih|btmh):([0-9a-zA-Z]{32,64})$/i);
        if (urnMatch) {
            raw = `magnet:?xt=urn:${urnMatch[1].toLowerCase()}:${urnMatch[2]}`;
        }
    }
    const low = raw.toLowerCase();
    if (low.startsWith("sandbox:")) {
        showToast("ChatGPT sandbox: links are internal container paths and cannot be downloaded over HTTP.", true);
        return;
    }
    const pathOnly = low.split("?")[0].split("#")[0];
    const isMagnet = low.startsWith("magnet:");
    const isTorrent = low.startsWith("torrent:") || pathOnly.endsWith(".torrent");

    if (isMagnet) {
        const meta = parseMagnetUri(raw);
        downloadMedia({
            url: raw,
            filename: meta.dn || (meta.infoHash ? `magnet_${meta.infoHash.slice(0, 12)}` : "magnet_download"),
            streamType: "magnet",
            downloadMode: "torrent",
            magnetMeta: meta,
        });
    } else if (isTorrent) {
        downloadMedia({
            url: raw,
            filename: getDisplayTitle({ url: raw, streamType: "torrent" }),
            streamType: "torrent",
            downloadMode: "torrent",
            contentType: "application/x-bittorrent",
        });
    } else if (/^https?:\/\/|^ftp:\/\/|^ftps:\/\//i.test(raw)) {
        downloadMedia({
            url: raw,
            filename: getDisplayTitle({ url: raw }),
        });
    } else {
        showToast("Unsupported URL format", true);
        return;
    }
    if (input) input.value = "";
}

document.getElementById("download-manual-url")?.addEventListener("click", submitManualUrl);
document.getElementById("manual-url-input")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
        e.preventDefault();
        submitManualUrl();
    }
});

function downloadMedia(opts) {
    const url = typeof opts === "string" ? opts : opts.url;
    if (String(url || "").trim().toLowerCase().startsWith("sandbox:")) {
        showToast("ChatGPT sandbox: links are internal container paths and cannot be downloaded over HTTP.", true);
        return;
    }
    const tabUrl = currentTab?.url || "";
    const payload = {
        url,
        filename: opts.filename || getDisplayTitle({ url, streamType: opts.streamType }),
        pageTitle: opts.pageTitle || currentTab?.title || "",
        originalUrl: tabUrl || url,
        referrer: tabUrl || "",
        manifestUrl: opts.manifestUrl || "",
        streamType: opts.streamType || "",
        downloadMode: opts.downloadMode || "",
        contentType: opts.contentType || "",
        fileSize: Number(opts.fileSize || opts.contentLength || 0),
        selectedQuality: opts.selectedQuality || "",
        tabId: currentTab?.id ?? null,
        ...(opts.magnetMeta ? { magnetMeta: opts.magnetMeta } : {}),
    };

    chrome.runtime.sendMessage(
        {
            type: payload.streamType ? "DOWNLOAD_HIGH" : "DOWNLOAD",
            payload,
        },
        (response) => {
            if (chrome.runtime.lastError) {
                showToast(`Extension error: ${chrome.runtime.lastError.message}`, true);
            } else {
                showToast("Sent to Spider Manager queue");
            }
        }
    );
}
