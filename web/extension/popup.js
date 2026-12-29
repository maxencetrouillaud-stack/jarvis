// Fenêtre d'appairage de l'extension Milo : jeton + adresse locale de Milo.
const $ = (id) => document.getElementById(id);
chrome.storage.local.get(["miloToken", "miloBase"]).then((c) => {
  if (c.miloToken) $("token").value = c.miloToken;
  if (c.miloBase) $("base").value = c.miloBase;
});
$("save").addEventListener("click", async () => {
  const token = $("token").value.trim();
  const base = ($("base").value.trim() || "http://127.0.0.1:8765").replace(/\/+$/, "");
  if (!/^http:\/\/127\.0\.0\.1(:\d+)?$/.test(base)) {
    $("status").textContent = "Adresse refusée : Milo doit rester sur ce PC (http://127.0.0.1:8765).";
    return;
  }
  await chrome.storage.local.set({ miloToken: token, miloBase: base });
  await chrome.runtime.sendMessage({ type: "milo-config-updated" }).catch(() => {});
  const out = await chrome.runtime.sendMessage({ type: "milo-test" }).catch((e) => ({ ok: false, message: String(e) }));
  $("status").textContent = out?.message || "Enregistré.";
});
