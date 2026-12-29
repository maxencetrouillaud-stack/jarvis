// Milo — connecteur Edge : script de page, uniquement sur les sites IA connus
// (voir manifest.json). Il ne fait que deux choses, uniquement quand Milo le
// demande après un clic de Maxence dans Milo :
//   1. remplir le prompt préparé dans la zone de saisie (jamais cliquer Envoyer) ;
//   2. lire la dernière réponse visible de l'IA dans cet onglet.
// Aucune lecture d'autres onglets, aucun cookie, aucun mot de passe.
(() => {
  if (window.__miloEdgeContent) return;
  window.__miloEdgeContent = true;

  const SITES = {
    anthropic: {
      composer: ['div[contenteditable="true"].ProseMirror', '[data-testid="chat-input"]',
                 'div[contenteditable="true"][aria-label*="Claude" i]', 'div[contenteditable="true"]'],
      answer: ['[data-testid="assistant-message"]', '.font-claude-message',
               '[data-is-streaming="false"] .font-claude-response', 'div[data-testid*="message"]'],
      stop: ['button[aria-label*="Stop" i]', 'button[aria-label*="Arrêter" i]'],
    },
    openai: {
      composer: ['#prompt-textarea', 'div[contenteditable="true"][data-virtualkeyboard]',
                 'form div[contenteditable="true"]', 'textarea'],
      answer: ['[data-message-author-role="assistant"]', 'article[data-testid^="conversation-turn"]'],
      stop: ['button[data-testid="stop-button"]', 'button[aria-label*="Stop" i]',
             'button[aria-label*="Arrêter" i]', 'button[aria-label*="Interrompre" i]'],
    },
    gemini: {
      composer: ['rich-textarea div[contenteditable="true"]', '.ql-editor[contenteditable="true"]',
                 'div[contenteditable="true"][aria-label*="prompt" i]', 'div[contenteditable="true"]'],
      answer: ['message-content .model-response-text', '.model-response-text',
               'response-container message-content', 'model-response message-content'],
      stop: ['button[aria-label*="Stop" i]', 'button[aria-label*="Arrêter" i]', '.stop-icon'],
    },
    qwen: {
      composer: ['textarea[placeholder]', 'div[contenteditable="true"]', 'textarea'],
      answer: ['[class*="assistant"] [class*="markdown"]', '[class*="chat-message-assistant"]',
               '[data-role="assistant"]', '[class*="assistant-message"]',
               '[class*="message"][class*="assistant"]', '[class*="response"] [class*="markdown"]',
               'div[class*="markdown-body"]'],
      stop: ['button[aria-label*="Stop" i]', 'button[class*="stop"]'],
    },
  };

  const visible = (el) => !!el && el.getClientRects().length > 0;
  const firstVisible = (selectors) => {
    for (const sel of selectors || []) {
      for (const el of document.querySelectorAll(sel)) if (visible(el)) return el;
    }
    return null;
  };
  const lastVisibleText = (selectors) => {
    // Bloc assistant complet : parmi les derniers blocs, le plus long.
    // (ChatGPT peut afficher un fragment court après le vrai bloc, ou
    // découper sa réponse : prendre aveuglément le dernier donnait un
    // bout de 278 caractères au lieu de la proposition complète.)
    for (const sel of selectors || []) {
      const els = [...document.querySelectorAll(sel)].filter(visible);
      if (!els.length) continue;
      const texts = els.slice(-3)
        .map((e) => (e.innerText || "").trim()).filter(Boolean);
      if (texts.length) return texts.reduce((a, b) => (b.length > a.length ? b : a));
    }
    return "";
  };
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  function fillComposer(provider, prompt) {
    const site = SITES[provider] || {};
    const el = firstVisible(site.composer);
    if (!el) return { ok: false, message: "Zone de saisie introuvable dans la page de l'IA : " +
      "vérifiez que vous êtes connecté et sur une conversation, ou utilisez « Copier le prompt »." };
    const current = (el.value !== undefined ? el.value : el.innerText || "").trim();
    if (current && current !== prompt.trim()) {
      return { ok: false, message: "La zone de saisie contient déjà un texte : Milo ne l'écrase pas. " +
        "Envoyez-le ou effacez-le, puis réessayez, ou collez le prompt vous-même." };
    }
    el.focus();
    el.scrollIntoView({ block: "center", behavior: "smooth" });
    if (el.tagName === "TEXTAREA" || el.tagName === "INPUT") {
      const setter = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), "value")?.set;
      if (setter) setter.call(el, prompt); else el.value = prompt;
      el.dispatchEvent(new Event("input", { bubbles: true }));
      el.dispatchEvent(new Event("change", { bubbles: true }));
    } else {
      document.execCommand("selectAll", false, null);
      if (!document.execCommand("insertText", false, prompt)) {
        el.textContent = prompt;
        el.dispatchEvent(new InputEvent("input", { bubbles: true, inputType: "insertText", data: prompt }));
      }
    }
    el.style.outline = "2px solid #7c5cff";
    setTimeout(() => { el.style.outline = ""; }, 4000);
    const after = (el.value !== undefined ? el.value : el.innerText || "").trim();
    if (!after) return { ok: false, message: "Le prompt n'a pas pu être rempli dans la page : " +
      "utilisez « Copier le prompt » et collez-le vous-même." };
    return { ok: true, message: "Prompt rempli dans Edge : relisez-le, puis cliquez vous-même " +
      "Envoyer dans la page de l'IA. Milo n'envoie rien tout seul." };
  }

  async function readAnswer(provider, prompt) {
    const site = SITES[provider] || {};
    // Attendre la vraie fin de génération : bouton Stop disparu ET texte
    // stable entre deux lectures. Sinon on capture un fragment en cours.
    let text = "", stable = 0;
    const deadline = Date.now() + 12000;
    while (Date.now() < deadline) {
      if (firstVisible(site.stop)) { stable = 0; await sleep(600); continue; }
      const now = lastVisibleText(site.answer);
      if (now && now === text) { stable += 1; if (stable >= 2) break; }
      else { text = now; stable = 0; }
      await sleep(600);
    }
    if (firstVisible(site.stop)) {
      return { ok: false, message: "Réponse pas encore prête : l'IA est encore en train de répondre. " +
        "Attends la fin, puis clique à nouveau « Récupérer le résultat dans Edge »." };
    }
    if (!text) {
      // Repli prudent : dernier bloc de texte substantiel de la zone principale,
      // jamais tout l'historique ni les autres onglets.
      const main = document.querySelector("main") || document.body;
      const blocks = [...main.querySelectorAll("p, pre, li")]
        .filter(visible).filter((e) => !e.closest('[contenteditable="true"], textarea, form'))
        .map((e) => (e.innerText || "").trim())
        .filter((t) => t.length > 40 && (!prompt || t !== prompt.trim()));
      text = blocks.length ? blocks[blocks.length - 1] : "";
    }
    text = (text || "").trim();
    if (!text || (prompt && text === prompt.trim())) {
      return { ok: false, message: "Réponse pas encore prête ou introuvable dans cet onglet : " +
        "vérifiez que la réponse est affichée, ou collez-la vous-même dans Milo." };
    }
    // Plafond énorme aligné sur Milo (1 000 000 de caractères, jamais
    // atteint en usage normal) : au-delà, on le dit (truncated) au lieu
    // de couper en silence un code complet.
    const MAX = 1000000;
    return { ok: true, result: text.slice(0, MAX),
             result_chars: text.length, truncated: text.length > MAX,
             message: text.length > MAX
               ? "Réponse trop longue, coupée : demande à l'IA une version plus courte ou en plusieurs morceaux."
               : "Dernière réponse visible récupérée dans Edge." };
  }

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    try {
      if (msg?.type === "milo-fill") sendResponse(fillComposer(msg.provider, String(msg.prompt || "")));
      else if (msg?.type === "milo-fetch") {
        readAnswer(msg.provider, String(msg.prompt || "")).then(sendResponse);
        return true; // réponse asynchrone : on attend la fin de génération
      }
      else sendResponse({ ok: false, message: "Commande inconnue." });
    } catch (e) {
      sendResponse({ ok: false, message: "Erreur dans la page de l'IA : " + (e?.message || e) +
        " — utilisez le copier/coller en secours." });
    }
    return false;
  });
})();
