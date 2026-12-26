// Runs in the page (MAIN world) of every frame, before page scripts.
// Some sites encrypt their playlists and decrypt them with their own code.
// Every HLS player must still parse the plain playlist text at the end.
// This hook sees that text when the player calls a string or regex method on
// it, and passes a copy to the extension. It does not change any result.
(() => {
  "use strict";
  if (window.__sendTvHook) return;
  Object.defineProperty(window, "__sendTvHook", { value: true });

  const EVENT = "sendtv:playlist";
  const MAX = 4 * 1024 * 1024;
  const seen = new Set();
  const origIndexOf = String.prototype.indexOf;
  const origSlice = String.prototype.slice;
  const dispatch = document.dispatchEvent.bind(document);
  let busy = false;

  function check(s) {
    if (busy || typeof s !== "string" || s.length < 30 || s.length > MAX) return;
    const c = s.charCodeAt(0);
    if (c !== 35 && c !== 0xfeff && c > 32) return; // must start with "#", BOM or space
    busy = true;
    try {
      const at = origIndexOf.call(s, "#EXTM3U");
      if (at < 0 || at > 8) return;
      if (origIndexOf.call(s, "#EXTINF") < 0 && origIndexOf.call(s, "#EXT-X-STREAM-INF") < 0) return;
      const key = s.length + ":" + origSlice.call(s, 0, 80) + origSlice.call(s, -80);
      if (seen.has(key)) return;
      seen.add(key);
      let recent = [];
      try {
        recent = performance.getEntriesByType("resource").slice(-40).map((e) => e.name);
      } catch (e) {}
      dispatch(new CustomEvent(EVENT, { detail: JSON.stringify({ text: s, frame: location.href, recent }) }));
    } catch (e) {
      // never break the page
    } finally {
      busy = false;
    }
  }

  function wrap(proto, name, pick) {
    const orig = proto[name];
    if (typeof orig !== "function") return;
    const hooked = {
      [name](...args) {
        check(pick(this, args));
        return orig.apply(this, args);
      },
    }[name];
    Object.defineProperty(hooked, "toString", { value: () => orig.toString() });
    Object.defineProperty(proto, name, { value: hooked, writable: true, configurable: true });
  }

  // hls.js: indexOf("#EXTM3U") and RegExp exec; Shaka: split; video.js: indexOf.
  wrap(String.prototype, "indexOf", (self) => self);
  wrap(String.prototype, "split", (self) => self);
  wrap(String.prototype, "match", (self) => self);
  wrap(String.prototype, "matchAll", (self) => self);
  wrap(String.prototype, "replace", (self) => self);
  wrap(RegExp.prototype, "exec", (_self, args) => args[0]);
  wrap(RegExp.prototype, "test", (_self, args) => args[0]);
})();
