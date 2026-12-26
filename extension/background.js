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

// Recent requests per tab (memory only), to find the headers that the player
// used for segment requests of a captured playlist.
const LOG_MAX = 400;
const reqLog = new Map(); // tabId -> [{url, headers}]

function logRequest(tabId, url, headers) {
  let list = reqLog.get(tabId);
  if (!list) reqLog.set(tabId, (list = []));
  list.push({ url, headers });
  if (list.length > LOG_MAX) list.splice(0, list.length - LOG_MAX);
}

chrome.webRequest.onBeforeSendHeaders.addListener(
  (d) => {
    if (d.tabId < 0 || !/^https?:/.test(d.url)) return;
    const headers = keepHeaders(d.requestHeaders);
    logRequest(d.tabId, d.url, headers);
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
  (d) => { if (d.tabId >= 0) { clearTab(d.tabId); reqLog.delete(d.tabId); } },
  { urls: ["<all_urls>"], types: ["main_frame"] }
);
chrome.tabs.onRemoved.addListener((tabId) => { clearTab(tabId); reqLog.delete(tabId); });

// ---------- playlists captured in the page by hook.js (sites that encrypt playlists)

const MAX_TEXT_PER_TAB = 10;

function addCaptured(tabId, msg) {
  chain = chain.then(async () => {
    const key = `tab:${tabId}`;
    const list = (await chrome.storage.session.get(key))[key] || [];
    const sig = `${msg.text.length}:${msg.text.slice(0, 64)}:${msg.text.slice(-64)}`;
    if (list.some((c) => c.sig === sig)) return;
    let host = "page";
    try { host = new URL(msg.frame).host; } catch (e) {}
    const bases = [...(msg.recent || []).slice().reverse(), msg.frame].filter((u) => /^https?:/.test(u));
    list.push({
      kind: "hls-text", sig, url: `captured playlist #${list.filter((c) => c.kind === "hls-text").length + 1} (${host})`,
      text: msg.text, frame: msg.frame, bases: [...new Set(bases)].slice(0, 10), at: Date.now(),
    });
    const texts = list.filter((c) => c.kind === "hls-text");
    if (texts.length > MAX_TEXT_PER_TAB) list.splice(list.indexOf(texts[0]), 1);
    await chrome.storage.session.set({ [key]: list });
    await chrome.action.setBadgeText({ tabId, text: String(list.length) });
    await chrome.action.setBadgeBackgroundColor({ tabId, color: "#16a34a" });
  }).catch((e) => console.warn("Send to TV: capture store failed", e));
}

function firstUri(text) {
  for (const raw of text.split(/\r?\n/)) {
    const line = raw.trim();
    const map = line.match(/^#EXT-X-MAP:.*URI="([^"]+)"/);
    if (map) return map[1];
    if (line && !line.startsWith("#")) return line;
  }
  return null;
}

// Headers for a captured playlist: the ones the player sent for its first segment.
function headersFor(tabId, c) {
  const log = reqLog.get(tabId) || [];
  const first = firstUri(c.text);
  let abs = null;
  try { abs = first && new URL(first, c.bases[0] || c.frame).href; } catch (e) {}
  for (let i = log.length - 1; i >= 0; i--) if (abs && log[i].url === abs) return log[i].headers;
  let host = null;
  try { host = abs && new URL(abs).host; } catch (e) {}
  for (let i = log.length - 1; i >= 0; i--) {
    try { if (host && new URL(log[i].url).host === host) return log[i].headers; } catch (e) {}
  }
  const h = { "user-agent": navigator.userAgent };
  try { h.referer = c.frame; h.origin = new URL(c.frame).origin; } catch (e) {}
  return h;
}

chrome.runtime.onMessage.addListener((msg, sender, reply) => {
  if (msg && msg.type === "playlist" && sender.tab && sender.tab.id >= 0 && typeof msg.text === "string") {
    addCaptured(sender.tab.id, msg);
    return;
  }
  if (msg && msg.type === "candidates" && typeof msg.tabId === "number") {
    chain.then(async () => {
      const key = `tab:${msg.tabId}`;
      const list = (await chrome.storage.session.get(key))[key] || [];
      reply(list.map((c) => (c.kind === "hls-text" ? { ...c, headers: headersFor(msg.tabId, c) } : c)));
    });
    return true; // reply later
  }
});
