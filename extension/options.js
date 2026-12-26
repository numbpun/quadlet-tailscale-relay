const $ = (id) => document.getElementById(id);

chrome.storage.local.get(["relay", "token"]).then((s) => {
  $("relay").value = s.relay || "";
  $("token").value = s.token || "";
});

$("save").addEventListener("click", async () => {
  const relay = $("relay").value.trim().replace(/\/+$/, "");
  const token = $("token").value.trim();
  await chrome.storage.local.set({ relay, token });
  $("msg").textContent = "Saved. Testing...";
  try {
    const r = await fetch(`${relay}/api/status`, { headers: { Authorization: `Bearer ${token}` } });
    $("msg").textContent = r.ok ? "Saved. The relay answered." : `Saved, but the relay answered HTTP ${r.status}.`;
  } catch (e) {
    $("msg").textContent = `Saved, but the relay cannot be reached: ${e.message}. Is Tailscale on?`;
  }
});
