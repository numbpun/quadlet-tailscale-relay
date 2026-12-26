const $ = (id) => document.getElementById(id);
let cfg = {}, tab = null, candidates = [];

function say(text, cls = "") { $("msg").textContent = text; $("msg").className = cls; }

async function api(path, body) {
  const r = await fetch(`${cfg.relay}${path}`, {
    method: body === undefined ? "GET" : "POST",
    headers: { Authorization: `Bearer ${cfg.token}`, "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || `relay answered HTTP ${r.status}`);
  return data;
}

function forRelay(c) {
  return c.kind === "hls-text"
    ? { url: c.url, playlist: c.text, bases: c.bases, headers: c.headers || {} }
    : { url: c.url, headers: c.headers || {} };
}

function describe(r) {
  if (r.error) return `error: ${r.error}`;
  if (r.raw) return r.kind === "hls-text" ? "HLS captured in the page (not checked yet)" : `${r.kind.toUpperCase()} (not checked yet)`;
  if (r.kind === "mp4") return r.size ? `MP4, ${(r.size / 1e6).toFixed(0)} MB` : "MP4";
  const d = r.live ? "live" : `${Math.round(r.duration / 60)} min`;
  const res = r.variant && r.variant.resolution ? `, ${r.variant.resolution}` : "";
  const tr = r.tracks === "a" ? "audio only"
    : r.pair !== undefined ? `video + audio from #${r.pair + 1}`
    : r.audio_url ? "video + separate audio"
    : r.tracks === "v" ? "video only (no sound)"
    : r.tracks === "av" ? "video + audio" : "tracks unknown";
  return `#${r.index + 1} HLS${r.captured ? " captured in the page" : ""}, ${d}${res}, ${tr}`;
}

// Pause and mute the page video so it does not play together with the TV.
function quietPage() {
  for (const v of document.querySelectorAll("video, audio")) { try { v.pause(); v.muted = true; } catch (e) {} }
}

async function send(c, audio) {
  say("Sending to the TV. The relay checks the video first...");
  $("send").disabled = true;
  try {
    const body = { ...forRelay(c), title: tab.title || "Send to TV" };
    if (audio) body.audio = forRelay(audio);
    const res = await api("/api/play", body);
    let note = "Playing on the TV.";
    if (!audio && res.probe && res.probe.tracks === "v" && !res.probe.audio_url) note += " This stream has no sound track.";
    say(note, "ok");
    chrome.scripting.executeScript({ target: { tabId: tab.id, allFrames: true }, func: quietPage }).catch(() => {});
  } catch (e) {
    say(e.message, "err");
  } finally {
    $("send").disabled = false;
  }
}

function render(results) {
  const ol = $("list");
  ol.textContent = "";
  for (const r of results) {
    const li = document.createElement("li");
    const meta = document.createElement("div");
    meta.className = "meta";
    meta.textContent = describe(r);
    const u = document.createElement("div");
    u.textContent = r.url.length > 90 ? r.url.slice(0, 90) + "..." : r.url;
    const b = document.createElement("button");
    b.textContent = "Send this";
    b.disabled = !!r.error || r.tracks === "a";
    b.addEventListener("click", () => send(candidates[r.index], r.pair !== undefined ? candidates[r.pair] : null));
    li.append(meta, u, b);
    ol.append(li);
  }
}

async function sendBest() {
  say("Checking the streams...");
  $("send").disabled = true;
  try {
    candidates = await loadCandidates();  // fresh headers from the request log
    const { results } = await api("/api/probe", { candidates: candidates.map(forRelay) });
    render(results);
    const best = results.find((r) => !r.error && r.tracks !== "a");
    if (!best) { say("No stream can play. Open 'More streams' for the reasons.", "err"); $("more").open = true; return; }
    await send(candidates[best.index], best.pair !== undefined ? candidates[best.pair] : null);
  } catch (e) {
    say(e.message, "err");
  } finally {
    $("send").disabled = candidates.length === 0;
  }
}

async function control(action) {
  try { await api(`/api/${action}`, {}); say(""); refresh(); } catch (e) { say(e.message, "err"); }
}

async function refresh() {
  try {
    const s = await api("/api/status");
    const t = s.tv || {};
    if (t.error) { $("tv").textContent = "TV: no answer (is it on?)"; return; }
    const pos = (x) => `${Math.floor(x / 60)}:${String(Math.floor(x % 60)).padStart(2, "0")}`;
    const title = s.session ? s.session.title : "nothing from the relay";
    $("tv").textContent = `TV: ${t.state || "?"} ${t.duration ? pos(t.position) + " / " + pos(t.duration) : ""} - ${title}`;
  } catch (e) {
    $("tv").textContent = `Relay: ${e.message}`;
  }
}

function loadCandidates() {
  return chrome.runtime.sendMessage({ type: "candidates", tabId: tab.id }).then((x) => x || []);
}

async function init() {
  cfg = await chrome.storage.local.get(["relay", "token"]);
  if (!cfg.relay || !cfg.token) {
    $("setup").hidden = false; $("main").hidden = true;
    $("openOptions").addEventListener("click", () => chrome.runtime.openOptionsPage());
    return;
  }
  [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  candidates = await loadCandidates();
  $("count").textContent = candidates.length ? `${candidates.length} stream(s) found` : "no stream found yet - press play on the page";
  $("send").disabled = candidates.length === 0;
  render(candidates.map((c, index) => ({ url: c.url, kind: c.kind, raw: true, index })));
  $("send").addEventListener("click", sendBest);
  for (const a of ["pause", "resume", "stop"]) $(a).addEventListener("click", () => control(a));
  refresh();
  setInterval(refresh, 3000);
}

init();
