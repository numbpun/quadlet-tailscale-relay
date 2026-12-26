// Isolated content script: passes playlists from hook.js to the extension.
document.addEventListener("sendtv:playlist", (ev) => {
  try {
    const d = JSON.parse(ev.detail);
    if (typeof d.text !== "string") return;
    chrome.runtime.sendMessage({ type: "playlist", text: d.text, frame: d.frame, recent: d.recent || [] });
  } catch (e) {}
});
