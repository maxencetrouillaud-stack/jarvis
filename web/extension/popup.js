// Fenêtre d'appairage de l'extension Milo : jeton + adresse locale de Milo.
const $ = (id) => document.getElementById(id);
chrome.storage.local.get(["miloToken", "miloBase", "miloProfileLabel"]).then((c) => {
  if (c.miloToken) $("token").value = c.miloToken;
  if (c.miloBase) $("base").value = c.miloBase;
  $("profile").value = c.miloProfileLabel || "Profil principal";
});
$("save").addEventListener("click", async () => {
  const token = $("token").value.trim();
  const base = ($("base").value.trim() || "http://127.0.0.1:8765").replace(/\/+$/, "");
  if (!/^http:\/\/127\.0\.0\.1(:\d+)?$/.test(base)) {
    $("status").textContent = "Adresse refusée : Milo doit rester sur ce PC (http://127.0.0.1:8765).";
    return;
  }
  const profile = ($("profile").value.trim() || "Profil principal").slice(0, 60);
  await chrome.storage.local.set({ miloToken: token, miloBase: base, miloProfileLabel: profile });
  await chrome.runtime.sendMessage({ type: "milo-config-updated" }).catch(() => {});
  const out = await chrome.runtime.sendMessage({ type: "milo-test" }).catch((e) => ({ ok: false, message: String(e) }));
  $("status").textContent = out?.message || "Enregistré.";
});
