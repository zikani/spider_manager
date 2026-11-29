// Helper helpers
function escapeHtml(str) {
    return String(str ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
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

    const otherIcon = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
        <path d="M13 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9z"/>
        <polyline points="13 2 13 9 20 9"/>
    </svg>`;

    const ct = (item.contentType || "").toLowerCase();
    const st = (item.streamType || "").toLowerCase();
    const url = (item.url || "").toLowerCase();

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

function getDisplayTitle(item) {
    if (item.title && item.title.trim()) {
        const clean = item.title.trim();
        const st = (item.streamType || "").toLowerCase();
        if (st === "hls" || st === "dash") return clean;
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
    const st = (item.streamType || "").toUpperCase();
    if (st) return st;
    try {
        const path = new URL(item.url).pathname;
        const dot = path.lastIndexOf(".");
        if (dot >= 0) {
            const ext = path.slice(dot + 1).toUpperCase();
            if (ext && ext.length <= 6) return ext;
        }
    } catch {}
    const ct = (item.contentType || "").toLowerCase();
    if (ct.includes("video")) return "VIDEO";
    if (ct.includes("audio")) return "AUDIO";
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

async function scanActiveTab(tab) {
    if (!tab?.id || !tab.url?.startsWith("http")) return null;
    return new Promise(resolve => {
        chrome.tabs.sendMessage(tab.id, { type: "SCAN_MEDIA" }, resp => {
            if (chrome.runtime.lastError) {
                resolve(null);
            } else {
                resolve(resp || null);
            }
        });
    });
}

document.addEventListener("DOMContentLoaded", () => {
    loadMedia(true);
});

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

    if (!media || media.length === 0) {
        mediaCount.textContent = "0";
        mediaList.innerHTML = `
            <div class="status">
                <div class="status-icon">&#128269;</div>
                <div>No streaming media captured yet.<br/>Play the video or click <b>Download Page Video</b>.</div>
            </div>
        `;
        return;
    }

    mediaCount.textContent = String(media.length);
    mediaList.innerHTML = "";

    media.forEach((item) => {
        const div = document.createElement("div");
        div.className = "media-item";

        const icon = getFileIcon(item);
        const mediaClass = getMediaClass(item);
        const size = formatBytes(item.contentLength);
        const title = getDisplayTitle(item);
        const badge = getBadgeText(item);
        const qualities = Array.isArray(item.qualities) ? item.qualities : [];
        const hasMultipleQualities = qualities.length > 1;

        const variantCount = item.hlsInfo?.variants?.length || item.videoInfo?.variants?.length || 0;
        const metaParts = [];
        if (size) metaParts.push(`<span class="media-size">${escapeHtml(size)}</span>`);
        if (variantCount > 0) metaParts.push(`<span class="media-size">${variantCount} qualities</span>`);
        if (item.hlsInfo?.totalDuration > 0) {
            const mins = Math.floor(item.hlsInfo.totalDuration / 60);
            const secs = Math.floor(item.hlsInfo.totalDuration % 60);
            metaParts.push(`<span>${mins}:${String(secs).padStart(2, "0")}</span>`);
        }

        const qualityOptionsHtml = hasMultipleQualities
            ? `<div class="quality-row">
                <select class="quality-select">
                    ${qualities.map((q, i) => `
                        <option value="${escapeHtml(q.url || item.url)}"
                                data-resolution="${escapeHtml(q.resolution || "")}"
                                data-type="${escapeHtml(q.type || "")}"
                                ${i === 0 ? "selected" : ""}>
                            ${escapeHtml(q.label || q.resolution || "Source")}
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
                        <span class="media-type">${escapeHtml(badge)}</span>
                        ${metaParts.join("")}
                    </div>
                </div>
                <div class="media-action">
                    <button class="download-btn" title="Download this stream">
                        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                            <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/>
                            <polyline points="7 10 12 15 17 10"/>
                            <line x1="12" y1="15" x2="12" y2="3"/>
                        </svg>
                    </button>
                </div>
            </div>
            ${qualityOptionsHtml}
        `;

        const downloadBtn = div.querySelector(".download-btn");
        const selectEl = div.querySelector(".quality-select");

        downloadBtn.onclick = (e) => {
            e.stopPropagation();
            let chosenUrl = item.url;
            let selectedQuality = "";
            if (selectEl && selectEl.selectedOptions.length > 0) {
                const opt = selectEl.selectedOptions[0];
                chosenUrl = opt.value || item.url;
                selectedQuality = opt.dataset.resolution || "";
            }
            downloadMedia({
                url: chosenUrl,
                manifestUrl: item.url,
                filename: title,
                streamType: item.streamType || "",
                contentType: item.contentType || "",
                selectedQuality,
            });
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

function downloadMedia(opts) {
    const url = typeof opts === "string" ? opts : opts.url;
    const tabUrl = currentTab?.url || "";
    const payload = {
        url,
        filename: opts.filename || getDisplayTitle({ url }),
        pageTitle: opts.pageTitle || currentTab?.title || "",
        originalUrl: tabUrl || url,
        referrer: tabUrl || "",
        manifestUrl: opts.manifestUrl || "",
        streamType: opts.streamType || "",
        downloadMode: opts.downloadMode || "",
        contentType: opts.contentType || "",
        selectedQuality: opts.selectedQuality || "",
        tabId: currentTab?.id ?? null,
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
