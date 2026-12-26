// Records video stream requests per tab, with the headers the player used.
// It only observes requests; it never blocks or changes them.

const KEEP = ["referer", "origin", "user-agent", "cookie"];
const MAX_PER_TAB = 30;
const URL_RE = /\.(m3u8|m3u|mp4|m4v)(\?|#|$)/i;
const TYPE_RE = /mpegurl|^video\/(mp4|x-m4v)/i;
const pending = new Map(); // requestId -> {tabId, url, headers}
let chain = Promise.resolve();

function keepHeaders(list) {
  const out = {};
  for (const h of list || []) {
    const k = h.name.toLowerCase();
    if (KEEP.includes(k) && typeof h.value === "string") out[k] = h.value;
  }
  return out;
}


function add(tabId, url, headers, kind) {
  chain = chain.then(async () => {
    const key = `tab:${tabId}`;
    const got = await chrome.storage.session.get(key);
    const list = got[key] || [];
    if (list.some((c) => c.url === url)) return;
    list.push({ url, headers, kind, at: Date.now() });
    while (list.length > MAX_PER_TAB) list.shift();
    await chrome.storage.session.set({ [key]: list });
    await chrome.action.setBadgeText({ tabId, text: String(list.length) });
    await chrome.action.setBadgeBackgroundColor({ tabId, color: "#2563eb" });
  }).catch((e) => console.warn("Send to TV: store failed", e));
}

function clearTab(tabId) {
  chain = chain.then(async () => {
    await chrome.storage.session.remove(`tab:${tabId}`);
    await chrome.action.setBadgeText({ tabId, text: "" }).catch(() => {});
  });
}

const FILTER = { urls: ["<all_urls>"], types: ["xmlhttprequest", "media", "other"] };

chrome.webRequest.onBeforeSendHeaders.addListener(
  (d) => {
    if (d.tabId < 0 || !/^https?:/.test(d.url)) return;
    const headers = keepHeaders(d.requestHeaders);
    let path;
    try { path = new URL(d.url).pathname; } catch { return; }
    if (URL_RE.test(path)) {
      add(d.tabId, d.url, headers, /\.m3u8?$/i.test(path) ? "hls" : "mp4");
    } else {
      pending.set(d.requestId, { tabId: d.tabId, url: d.url, headers });
    }
  },
  FILTER,
  ["requestHeaders", "extraHeaders"]
);

// Streams with no file extension: decide from the Content-Type.
chrome.webRequest.onHeadersReceived.addListener(
  (d) => {
    const p = pending.get(d.requestId);
    pending.delete(d.requestId);
    if (!p) return;
    const ct = (d.responseHeaders || []).find((h) => h.name.toLowerCase() === "content-type");
    if (ct && TYPE_RE.test(ct.value || "")) {
      add(p.tabId, p.url, p.headers, /mpegurl/i.test(ct.value) ? "hls" : "mp4");
    }
  },
  FILTER,
  ["responseHeaders"]
);

for (const ev of [chrome.webRequest.onCompleted, chrome.webRequest.onErrorOccurred]) {
  ev.addListener((d) => pending.delete(d.requestId), FILTER);
}

// A new page in the tab: forget the old streams.
chrome.webRequest.onBeforeRequest.addListener(
  (d) => { if (d.tabId >= 0) clearTab(d.tabId); },
  { urls: ["<all_urls>"], types: ["main_frame"] }
);
chrome.tabs.onRemoved.addListener((tabId) => clearTab(tabId));
