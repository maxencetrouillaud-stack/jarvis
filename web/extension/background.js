// Milo — connecteur Edge : arrière-plan.
// Pont local uniquement : interroge Milo sur 127.0.0.1 avec le jeton
// d'appairage collé par Maxence. Il n'agit que sur une commande née d'un
// clic explicite dans Milo (« Envoyer dans Edge » / « Récupérer le
// résultat ») : ouvrir/activer l'onglet de l'IA demandée, remplir le
// prompt (jamais envoyer), ou lire la dernière réponse visible.
// Aucun autre onglet lu, aucun cookie, aucun mot de passe.
const DEFAULT_BASE = "http://127.0.0.1:8765";
const HOSTS = {
  anthropic: ["claude.ai"],
  openai: ["chatgpt.com", "chat.openai.com"],
  gemini: ["gemini.google.com"],
  qwen: ["chat.qwen.ai"],
};
let polling = false;

async function config() {
  const c = await chrome.storage.local.get(
    ["miloToken", "miloBase", "miloProfileId", "miloProfileLabel"]);
  // 1.9.6 : chaque profil Edge a son identité (id stable + nom choisi,
  // ex. « Claude secondaire »). Milo adresse chaque commande au bon
  // profil : le principal ne peut jamais prendre celle du secondaire.
  let profileId = (c.miloProfileId || "").trim();
  if (!profileId) {
    profileId = (crypto.randomUUID ? crypto.randomUUID()
      : "profil-" + Date.now() + "-" + Math.random().toString(16).slice(2));
    await chrome.storage.local.set({ miloProfileId: profileId });
  }
  return { token: (c.miloToken || "").trim(),
           base: (c.miloBase || DEFAULT_BASE).replace(/\/+$/, ""),
           profileId,
           profileLabel: (c.miloProfileLabel || "Profil principal").trim() || "Profil principal" };
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function miloFetch(path, options = {}) {
  const { token, base } = await config();
  if (!token) throw new Error("non appairé");
  const res = await fetch(base + path, {
    ...options,
    headers: { "Content-Type": "application/json", "X-Milo-Edge-Token": token,
               ...(options.headers || {}) },
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || ("Milo a répondu " + res.status));
  return data;
}

function tabMatches(tab, provider) {
  try {
    const host = new URL(tab.url || "").hostname;
    return (HOSTS[provider] || []).includes(host);
  } catch { return false; }
}

async function waitTabReady(tabId) {
  for (let i = 0; i < 40; i++) {
    const tab = await chrome.tabs.get(tabId).catch(() => null);
    if (!tab) return null;
    if (tab.status === "complete") return tab;
    await sleep(500);
  }
  return chrome.tabs.get(tabId).catch(() => null);
}

async function findOrOpenTab(command) {
  const tabs = await chrome.tabs.query({});
  // Onglet mémorisé (celui où le prompt a été rempli) d'abord : on relit
  // exactement la même conversation, jamais un autre onglet du même site.
  let tab = null;
  if (command.tab_id) tab = tabs.find((t) => t.id === command.tab_id && tabMatches(t, command.provider));
  if (!tab && command.tab_url) tab = tabs.find((t) => t.url === command.tab_url && tabMatches(t, command.provider));
  if (!tab && command.action === "fetch") {
    // Récupération : uniquement l'onglet où le prompt a été rempli.
    // Fermé ou inconnu = erreur claire, jamais un autre onglet du même
    // site (ancienne réponse) ni un nouvel onglet vide.
    return { closed: true };
  }
  if (!tab) tab = tabs.find((t) => tabMatches(t, command.provider));
  if (!tab) {
    tab = await chrome.tabs.create({ url: command.page_url, active: true });
    tab = await waitTabReady(tab.id);
    await sleep(1200); // laisser la page de l'IA afficher sa zone de saisie
  } else {
    tab = await chrome.tabs.update(tab.id, { active: true });
    if (tab.windowId) await chrome.windows.update(tab.windowId, { focused: true }).catch(() => {});
    tab = await waitTabReady(tab.id);
  }
  return tab;
}

async function askPage(tabId, message) {
  try {
    return await chrome.tabs.sendMessage(tabId, message);
  } catch {
    // Onglet ouvert avant l'installation de l'extension : injecter le script
    // de page (sites IA connus seulement, voir manifest.json), puis réessayer.
    await chrome.scripting.executeScript({ target: { tabId }, files: ["content.js"] });
    await sleep(300);
    return chrome.tabs.sendMessage(tabId, message);
  }
}

async function execute(command) {
  const label = command.label || "l'IA";
  try {
    const tab = await findOrOpenTab(command);
    if (tab?.closed) return { ok: false, message: `L'onglet ${label} où le prompt avait été rempli ` +
      "a été fermé dans Edge (ou Milo ne sait pas lequel c'est) : rouvre la conversation, " +
      "ou clique « Envoyer dans Edge » pour recommencer, ou colle la réponse toi-même dans Milo." };
    if (!tab) return { ok: false, message: `Onglet ${label} introuvable dans Edge : ` +
      `ouvrez ${label} dans Edge (connecté), puis réessayez.` };
    const out = await askPage(tab.id, {
      type: command.action === "fill" ? "milo-fill" : "milo-fetch",
      provider: command.provider, prompt: command.prompt || "",
    });
    return { ...(out || { ok: false, message: "Pas de réponse de la page de l'IA." }),
             tab_url: tab.url || "", tab_id: tab.id };
  } catch (e) {
    return { ok: false, message: `Onglet ${label} injoignable dans Edge (${e?.message || e}) : ` +
      "vérifiez que la page est ouverte et connectée, ou utilisez le copier/coller." };
  }
}

async function pollLoop() {
  if (polling) return;
  polling = true;
  try {
    for (;;) {
      const { token } = await config();
      if (!token) { await sleep(5000); continue; }
      try {
        const cfg = await config();
        const q = "?wait=20&profile=" + encodeURIComponent(cfg.profileId)
          + "&label=" + encodeURIComponent(cfg.profileLabel);
        const data = await miloFetch("/api/edge/poll" + q);
        if (data.command) {
          // Défense en profondeur : une commande adressée à un autre
          // profil Edge (principal vs secondaire) n'est jamais exécutée ici.
          const out = data.command.target_profile_id
              && data.command.target_profile_id !== cfg.profileId
            ? { ok: false, message: "Commande adressée à un autre profil Edge : " +
                "elle n'a pas été exécutée dans ce profil." }
            : await execute(data.command);
          await miloFetch("/api/edge/result", {
            method: "POST",
            body: JSON.stringify({ command_id: data.command.id,
              profile_id: cfg.profileId, profile_label: cfg.profileLabel, ...out }),
          }).catch(() => {});
        }
      } catch {
        await sleep(5000); // Milo fermé ou jeton à recoller : on réessaiera
      }
    }
  } finally {
    polling = false;
  }
}

chrome.runtime.onInstalled.addListener(() => { pollLoop(); });
chrome.runtime.onStartup.addListener(() => { pollLoop(); });
chrome.alarms.create("milo-edge", { periodInMinutes: 0.5 });
chrome.alarms.onAlarm.addListener(() => { pollLoop(); });
chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg?.type === "milo-config-updated") { pollLoop(); sendResponse({ ok: true }); }
  if (msg?.type === "milo-test") {
    config().then((cfg) => miloFetch("/api/edge/poll?wait=0&profile="
      + encodeURIComponent(cfg.profileId) + "&label=" + encodeURIComponent(cfg.profileLabel))
      .then(() => sendResponse({ ok: true, message: "Connecté à Milo sur ce PC (profil « "
        + cfg.profileLabel + " »). Dans Milo, Pages IA, relie ton compte à ce profil." })))
      .catch((e) => sendResponse({ ok: false, message: "Pas de connexion à Milo : " +
        (e?.message || e) + " — vérifiez que Milo est lancé et le jeton bien collé." }));
    return true;
  }
  return false;
});
pollLoop();
