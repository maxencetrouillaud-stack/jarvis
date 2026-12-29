import React, { useEffect, useRef, useState } from "react";
import { api, fmtBytes, fmtDate, TOKEN } from "./api";
import { Icon } from "./common";
import { Resource, useEvents } from "./studio";

type Toast = (t: string, k?: string) => void;
interface Tab {
  id: string; engine: string; owner: string; mission_id: number | null; url: string; title: string; kind: string;
  loading: boolean; error: string; seq: number; can_back: boolean; can_forward: boolean;
  doc?: { html?: string; description?: string; results?: { title: string; url: string; snippet: string; provider: string }[];
    query?: string; note?: string; file?: { name: string; mime: string; bytes: number; blocked?: boolean }; images?: number };
}
interface BState {
  tabs: Tab[]; favorites: { id: number; url: string; title: string }[]; search_engine: string; web_search: boolean;
  engines: { lecture: { available: boolean }; chromium: { available: boolean; reason: string; installed: boolean; channel: string; state: string; verified: boolean; channel_label: string; headed?: boolean } };
  install: { state: string; log: string[] };
}
const KEYS = new Set(["Enter", "Backspace", "Tab", "Escape", "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Delete",
  "Home", "End", "PageUp", "PageDown"]);

/** Navigateur intégré : onglets (les vôtres et ceux de l'agent), mode lecture ou vrai Chromium affiché en direct. */
export function BrowserView({ toast, active, openUrl, openSide, askJarvis, goSettings }: {
  toast: Toast; active: boolean; openUrl: { url: string; n: number } | null;
  /** accès « Pages IA » de la colonne de gauche : ouvre directement le panneau des pages IA */
  openSide?: { side: "pagesia" | ""; n: number } | null;
  askJarvis: (text: string, tabId: string) => void; goSettings: () => void;
}) {
  const [st, setSt] = useState<BState | null>(null);
  const [cur, setCur] = useState<string | null>(null);
  const [tab, setTab] = useState<Tab | null>(null);
  const [addr, setAddr] = useState("");
  const [side, setSide] = useState<"" | "historique" | "favoris" | "telechargements" | "pagesia">("");
  const [aiPages, setAiPages] = useState<any>(null);
  const [newPage, setNewPage] = useState({ label: "", url: "" });
  const [newAccount, setNewAccount] = useState({ provider: "anthropic", label: "Claude secondaire", profile_id: "" });
  const [edgeToken, setEdgeToken] = useState("");
  const [history, setHistory] = useState<any[]>([]);
  const [downloads, setDownloads] = useState<Resource[]>([]);
  const [frame, setFrame] = useState<string>("");
  const [follow, setFollow] = useState(true);   // suivre automatiquement l'onglet de l'agent qui travaille
  const box = useRef<HTMLDivElement>(null);
  const keys = useRef<HTMLInputElement>(null);
  const busyFrame = useRef(false);

  const loadState = async () => {
    try { const s = await api<BState>("GET", "/api/browser"); setSt(s); return s; } catch (e: any) { toast(e.message, "error"); return null; }
  };
  const loadTab = async (id: string | null) => {
    if (!id) { setTab(null); return; }
    try { const t = await api<Tab>("GET", `/api/browser/tabs/${id}`); setTab(t); setAddr(t.url.startsWith("jarvis:") ? (t.doc?.query || "") : t.url); }
    catch { setTab(null); }
  };
  useEffect(() => {
    if (!active) return;
    loadState().then((s) => { if (s && !cur && s.tabs.length) setCur(s.tabs[s.tabs.length - 1].id); });
  }, [active]);
  useEffect(() => { loadTab(cur); setFrame(""); }, [cur]);
  useEffect(() => { if (openUrl && active) newTab(openUrl.url); }, [openUrl]);
  useEffect(() => {   // entrée « Pages IA » de la colonne de gauche
    if (!openSide || !active) return;
    if (openSide.side === "pagesia") { setSide("pagesia"); api("GET", "/api/milo/ai-pages").then(setAiPages).catch(() => setAiPages(null)); }
  }, [openSide]);

  useEvents((e) => {
    if (!active || e.topic !== "browser") return;
    if (e.action === "installation") { loadState(); return; }
    if (e.action === "ouvert" || e.action === "fermé") loadState();
    if (e.owner === "agent" && follow && e.action === "ouvert") setCur(e.tab_id);
    if (e.tab_id === cur && e.action !== "chargement") loadTab(cur);
    if (e.tab_id === cur && e.action === "chargement") setTab((t) => t && { ...t, loading: true, url: e.url });
    if (e.action === "téléchargé") toast(`Téléchargé : ${e.file}`);
    if (e.action !== "chargement") setSt((s) => s && { ...s, tabs: s.tabs.map((t) => t.id === e.tab_id ? { ...t, title: e.title, url: e.url, owner: e.owner } : t) });
  });

  // rendu en direct du moteur Chromium (images JPEG du vrai navigateur)
  const grab = async () => {
    if (!tab || tab.engine !== "chromium" || busyFrame.current) return;
    busyFrame.current = true;
    try {
      const r = await fetch(`/api/browser/tabs/${tab.id}/frame`, { headers: { "X-Milo-Token": TOKEN } });
      if (r.ok) { const u = URL.createObjectURL(await r.blob()); setFrame((old) => { if (old) URL.revokeObjectURL(old); return u; }); }
    } catch { /* image suivante */ }
    busyFrame.current = false;
  };
  useEffect(() => {
    if (!active || !tab || tab.engine !== "chromium" || tab.kind === "accueil") return;
    grab();
    const t = setInterval(() => { if (!document.hidden) grab(); }, 600);
    return () => clearInterval(t);
  }, [active, tab?.id, tab?.engine, tab?.kind]);

  const call = async (path: string, body: any = {}) => {
    if (!cur) return;
    try { const t = await api<Tab>("POST", `/api/browser/tabs/${cur}${path}`, body); setTab(t); setAddr(t.url.startsWith("jarvis:") ? (t.doc?.query || "") : t.url); }
    catch (e: any) { toast(e.message, "error"); }
  };
  const newTab = async (target = "", engine?: string) => {
    try { const t = await api<Tab>("POST", "/api/browser/tabs", { target, engine }); await loadState(); setCur(t.id); setTab(t); }
    catch (e: any) { toast(e.message, "error"); }
  };
  const close = async (id: string) => {
    try { await api("DELETE", `/api/browser/tabs/${id}`); const s = await loadState(); if (id === cur) setCur(s?.tabs.length ? s.tabs[s.tabs.length - 1].id : null); }
    catch (e: any) { toast(e.message, "error"); }
  };
  const go = (target: string) => { if (!cur) newTab(target); else call("/navigate", { target }); };

  const input = async (action: string, extra: any) => {
    if (!tab) return;
    try { await api("POST", `/api/browser/tabs/${tab.id}/input`, { action, ...extra }); setTimeout(grab, 150); setTimeout(grab, 700); }
    catch (e: any) { toast(e.message, "error"); }
  };
  const coords = (e: React.MouseEvent<HTMLImageElement>) => {
    const r = (e.target as HTMLImageElement).getBoundingClientRect();
    return { x: ((e.clientX - r.left) / r.width) * 1280, y: ((e.clientY - r.top) / r.height) * 800 };
  };

  const fav = st?.favorites.find((f) => tab && f.url === tab.url);
  const toggleFav = async () => {
    if (!tab || !/^https?:/.test(tab.url)) return;
    try {
      const favs = fav ? await api("DELETE", `/api/browser/favorites/${fav.id}`) : await api("POST", "/api/browser/favorites", { url: tab.url, title: tab.title });
      setSt((s) => s && { ...s, favorites: favs });
    } catch (e: any) { toast(e.message, "error"); }
  };
  const toggleSide = async (s: typeof side) => {
    const next = side === s ? "" : s;
    setSide(next);
    if (next === "historique") setHistory(await api("GET", "/api/browser/history").catch(() => []));
    if (next === "telechargements") setDownloads(await api("GET", "/api/resources?kind=telechargement").catch(() => []));
    if (next === "pagesia") setAiPages(await api("GET", "/api/milo/ai-pages").catch(() => null));
  };
  const connectInMilo = async (url: string) => {
    try {
      const out: any = await api("POST", "/api/browser/connect-window", { url });
      await loadState(); if (out.tab?.id) { setCur(out.tab.id); setTab(out.tab); }
      toast(out.message || "Fenêtre de connexion ouverte sur votre PC.");
    } catch (e: any) { toast(e.message, "error"); }
  };
  const refreshAiPages = async () => setAiPages(await api("GET", "/api/milo/ai-pages").catch(() => null));
  const makeEdgeToken = async (regenerate: boolean) => {
    try {
      const out: any = await api("POST", "/api/milo/edge/token", { regenerate });
      setEdgeToken(out.token || ""); await refreshAiPages();
      toast("Jeton d'appairage Edge affiché une seule fois : collez-le dans l'extension Milo d'Edge.");
    } catch (e: any) { toast(e.message, "error"); }
  };
  const closeConnectWindow = async () => {
    try {
      const out: any = await api("POST", "/api/browser/connect-window/close", {});
      await loadState(); if (cur) loadTab(cur);
      toast(out.message || "Retour dans Milo, session gardée.");
    } catch (e: any) { toast(e.message, "error"); }
  };
  const dl = async (url: string) => {
    try { const r = await api<Resource>("POST", "/api/browser/download", { url }); toast(`Téléchargé dans le dossier de Milo : ${r.title}`); }
    catch (e: any) { toast(e.message, "error"); }
  };

  const readerClick = (e: React.MouseEvent) => {
    const a = (e.target as HTMLElement).closest("a[data-href]") as HTMLAnchorElement | null;
    if (!a) { if ((e.target as HTMLElement).closest("a")) e.preventDefault(); return; }
    e.preventDefault();
    const url = a.getAttribute("data-href")!;
    if (e.ctrlKey || e.metaKey || e.button === 1) newTab(url); else go(url);
  };

  const chromium = st?.engines.chromium;
  return (
    <div className="browser" ref={box}>
      <div className="btabs" role="tablist">
        {(st?.tabs || []).map((t) => (
          <div key={t.id} className={`btab ${t.id === cur ? "on" : ""} ${t.owner === "agent" ? "agent" : ""}`}>
            <button role="tab" aria-selected={t.id === cur} onClick={() => setCur(t.id)} title={t.url}>
              {t.owner === "agent" && <span className="agent-dot" title="Onglet ouvert par Milo">IA</span>}
              {t.engine === "chromium" && <Icon name="globe" size={12} />}
              <span>{t.title || "Nouvel onglet"}</span>
            </button>
            <button className="icon-btn" aria-label="Fermer l'onglet" onClick={() => close(t.id)}><Icon name="x" size={12} /></button>
          </div>
        ))}
        <button className="icon-btn" title="Nouvel onglet" aria-label="Nouvel onglet" onClick={() => newTab()}><Icon name="plus" size={16} /></button>
        <span className="grow" />
        <label className="follow" title="Afficher automatiquement les pages ouvertes par Milo">
          <input type="checkbox" checked={follow} onChange={(e) => setFollow(e.target.checked)} /> Suivre Milo</label>
      </div>
      <div className="btool">
        <button className="icon-btn" aria-label="Précédente" disabled={!tab?.can_back} onClick={() => call("/back")}><Icon name="back" /></button>
        <button className="icon-btn" aria-label="Suivante" disabled={!tab?.can_forward} onClick={() => call("/forward")}><Icon name="forward" /></button>
        <button className="icon-btn" aria-label="Actualiser" disabled={!tab} onClick={() => call("/reload")}><Icon name="refresh" /></button>
        <button className="icon-btn" aria-label="Accueil" onClick={() => (cur ? call("/home") : newTab())}><Icon name="home" /></button>
        <form className="addr" onSubmit={(e) => { e.preventDefault(); if (addr.trim()) go(addr.trim()); }}>
          {tab?.loading ? <span className="dots"><i /><i /><i /></span> : <Icon name={tab && /^https:/.test(tab.url) ? "shield" : "search"} size={14} />}
          <input value={addr} onChange={(e) => setAddr(e.target.value)} placeholder="Adresse ou recherche" aria-label="Adresse ou recherche" spellCheck={false} />
        </form>
        <button className={`icon-btn ${fav ? "on" : ""}`} aria-label={fav ? "Retirer des favoris" : "Ajouter aux favoris"} title={fav ? "Retirer des favoris" : "Ajouter aux favoris"} disabled={!tab || !/^https?:/.test(tab.url)} onClick={toggleFav}><Icon name="star" /></button>
        <div className="seg two small-seg" aria-label="Moteur d'affichage">
          <button className={tab?.engine !== "chromium" ? "on" : ""} disabled={!tab} onClick={() => call("/engine", { engine: "lecture" })} title="Page nettoyée, sans scripts">Lecture</button>
          <button className={tab?.engine === "chromium" ? "on" : ""} disabled={!tab || !chromium?.available} title={chromium?.state === "pret" ? `Vrai navigateur vérifié (${chromium.channel_label || "Chromium"})` : chromium?.available ? "Vrai navigateur (pas encore vérifié sur ce PC)" : chromium?.reason}
            onClick={() => call("/engine", { engine: "chromium" })}>Chromium</button>
        </div>
        <button className="icon-btn" aria-label="Demander à Milo sur cette page" title="Demander à Milo à propos de cette page" disabled={!tab || tab.kind === "accueil"}
          onClick={() => { const q = window.prompt("Que voulez-vous savoir sur cette page ?", "Résume cette page et donne les points essentiels."); if (q && tab) askJarvis(q, tab.id); }}><Icon name="sparkle" /></button>
        <button className="icon-btn" aria-label="Ouvrir dans le navigateur du PC" title="Ouvrir dans votre navigateur habituel" disabled={!tab || !/^https?:/.test(tab.url)} onClick={() => tab && window.open(tab.url, "_blank", "noopener")}><Icon name="external" /></button>
        <button className="icon-btn" aria-label="Plein écran" onClick={() => box.current?.requestFullscreen?.()}><Icon name="expand" /></button>
        <span className="sep" />
        <button className={`btn ${side === "pagesia" ? "primary" : ""}`} aria-pressed={side === "pagesia"}
          title="Pages IA : Claude, ChatGPT, Gemini, Qwen — connectez-vous une fois, la session reste"
          onClick={() => toggleSide("pagesia")}>Pages IA</button>
        {(["historique", "favoris", "telechargements"] as const).map((s) => (
          <button key={s} className={`icon-btn ${side === s ? "on" : ""}`} aria-pressed={side === s}
            aria-label={{ historique: "Historique", favoris: "Liste des favoris", telechargements: "Téléchargements" }[s]}
            title={{ historique: "Historique", favoris: "Liste des favoris", telechargements: "Téléchargements" }[s]}
            onClick={() => toggleSide(s)}><Icon name={{ historique: "history", favoris: "star", telechargements: "download" }[s]} /></button>))}
      </div>

      {chromium?.headed && <div className="notice info slim"><Icon name="shield" size={15} />
        <span>Fenêtre de connexion visible ouverte sur votre PC (profil de Milo) : connectez-vous vous-même dans cette fenêtre, Milo ne voit pas votre mot de passe. La session restera ensuite dans Milo.</span>
        <button className="btn primary" onClick={closeConnectWindow}>J'ai fini : revenir dans Milo</button></div>}
      <div className="bbody">
        <div className="bpage">
          {!tab && <Home st={st} go={(u) => newTab(u)} goSettings={goSettings} />}
          {tab?.error && <div className="notice error slim"><Icon name="warn" size={15} /><span>{tab.error}</span></div>}
          {tab && tab.kind === "accueil" && <Home st={st} go={go} goSettings={goSettings} />}
          {tab && tab.engine === "chromium" && tab.kind !== "accueil" && (
            <div className="live" onClick={() => keys.current?.focus()}>
              {frame ? <img src={frame} alt={`Rendu de ${tab.title}`} draggable={false}
                onClick={(e) => input("click", coords(e))} onDoubleClick={(e) => input("click", { ...coords(e), double: true })}
                onWheel={(e) => input("scroll", { ...coords(e as any), dy: e.deltaY, dx: e.deltaX })} />
                : <p className="muted pad">Rendu en cours…</p>}
              <input ref={keys} className="keysink" aria-label="Clavier transmis à la page"
                onKeyDown={(e) => {
                  if (KEYS.has(e.key)) { e.preventDefault(); input("key", { key: e.key }); }
                  else if ((e.ctrlKey || e.metaKey) && e.key.length === 1) { e.preventDefault(); input("key", { key: `Control+${e.key}` }); }
                }}
                onChange={(e) => { const v = e.target.value; e.target.value = ""; if (v) input("type", { text: v }); }} />
              <p className="live-hint muted small">Cliquez dans la page puis tapez au clavier : vos actions sont transmises au vrai navigateur. Milo ne saisit jamais de mot de passe à votre place.</p>
            </div>
          )}
          {tab && tab.engine !== "chromium" && tab.kind === "page" && tab.doc && (
            <article className="reader" onClick={readerClick} onAuxClick={readerClick}>
              <h1>{tab.title}</h1>
              {tab.doc.description && <p className="muted">{tab.doc.description}</p>}
              <div dangerouslySetInnerHTML={{ __html: tab.doc.html || "" }} />
            </article>
          )}
          {tab && tab.kind === "recherche" && tab.doc && (
            <div className="results">
              <h2>Résultats pour « {tab.doc.query} »</h2>
              {tab.doc.note && <div className="notice info slim"><Icon name="search" size={15} /><span>{tab.doc.note}</span></div>}
              {(tab.doc.results || []).map((r) => (
                <div key={r.url} className="result">
                  <button className="link big" onClick={(e) => (e.ctrlKey ? newTab(r.url) : go(r.url))}>{r.title}</button>
                  <i>{r.url.replace(/^https?:\/\//, "").slice(0, 80)} · {r.provider}</i>
                  <p>{r.snippet}</p>
                </div>))}
            </div>
          )}
          {tab && tab.kind === "fichier" && tab.doc?.file && (
            <div className="file-view">
              <Icon name="download" size={30} />
              <h3>{tab.doc.file.name}</h3>
              <p className="muted">{tab.doc.file.mime} · {fmtBytes(tab.doc.file.bytes)}</p>
              {tab.doc.file.blocked ? <div className="notice warn slim"><Icon name="warn" size={15} /><span>Ce type de fichier peut exécuter du code : Milo ne le télécharge pas.</span></div>
                : <button className="btn primary" onClick={() => dl(tab.url)}><Icon name="download" size={14} /> Télécharger</button>}
              {tab.doc.html && <article className="reader" dangerouslySetInnerHTML={{ __html: tab.doc.html }} />}
            </div>
          )}
        </div>
        {side && (
          <aside className="bside">
            {side === "historique" && <><h4>Historique</h4>
              <button className="link" onClick={async () => { if (window.confirm("Effacer tout l'historique de navigation ?")) { await api("DELETE", "/api/browser/history"); setHistory([]); } }}>Effacer l'historique</button>
              {history.map((h) => <button key={h.id} className="bitem" onClick={() => go(h.url)} title={h.url}><b>{h.agent ? "🤖 " : ""}{h.title || h.url}</b><i>{fmtDate(h.at)}</i></button>)}</>}
            {side === "favoris" && <><h4>Favoris</h4>{(st?.favorites || []).length === 0 && <p className="muted small">Aucun favori : étoile dans la barre d'adresse.</p>}
              {(st?.favorites || []).map((f) => <button key={f.id} className="bitem" onClick={() => go(f.url)} title={f.url}><b>{f.title}</b><i>{f.url.replace(/^https?:\/\//, "")}</i></button>)}</>}
            {side === "telechargements" && <><h4>Téléchargements</h4>{downloads.length === 0 && <p className="muted small">Aucun fichier téléchargé.</p>}
              {downloads.map((d) => <div key={d.id} className="bitem"><b>{d.title}</b><i>{fmtBytes(d.bytes)} · {fmtDate(d.created)} · {d.meta?.saved_to}</i></div>)}</>}
            {side === "pagesia" && <><h4>Pages IA</h4>
              <p className="muted small">{aiPages?.note || "Une page par IA. Connectez-vous une fois à chaque compte : la session reste sur ce PC. Milo ne voit ni ne stocke aucun mot de passe et n'envoie jamais rien tout seul."}</p>
              <div className="notice info slim"><Icon name="shield" size={15} /><span>Le plus simple : « Ouvrir dans mon navigateur » ouvre la page dans votre Edge habituel, là où vous êtes déjà connecté à vos IA (gardez votre onglet Edge pour ça). Milo ne prend ni vos cookies ni vos mots de passe et ne pilote pas votre Edge en cachette : il prépare le prompt, vous l'envoyez vous-même dans Edge, puis vous collez le résultat dans Milo. « Se connecter dans Milo » reste possible : une vraie fenêtre s'ouvre avec le profil séparé de Milo.</span></div>
              <h4>Connecteur Edge</h4>
              <p className="muted small"><b>{aiPages?.edge?.label || "Connecteur Edge non installé"}</b> — {aiPages?.edge?.note || "Extension Milo dans votre Microsoft Edge : Milo remplit le prompt préparé dans vos IA déjà connectées, vous cliquez vous-même Envoyer, puis Milo récupère la réponse sur votre demande."}</p>
              <ol className="muted small">
                <li>Dans Edge, ouvrez <b>edge://extensions</b> et activez <b>Mode développeur</b> (en bas à gauche).</li>
                <li>Cliquez <b>Charger l'extension décompressée</b> et choisissez le dossier <b>web\extension</b> dans le dossier de Milo{aiPages?.edge?.extension_folder ? <> : <code>{aiPages.edge.extension_folder}</code></> : ""}.</li>
                <li>Générez le jeton ci-dessous, cliquez l'icône <b>Milo — connecteur Edge</b> dans Edge, collez le jeton, puis <b>Enregistrer et tester</b>.</li>
                <li>Revenez ici : l'état doit passer à « Connecteur Edge connecté ». Ensuite, Milo répartira tout seul vers Claude, ChatGPT, Gemini et Qwen via Edge, selon leurs points forts (réglage « Utiliser les pages Edge en mode gratuit », activé par défaut).</li>
                <li>Après une mise à jour de Milo, si Milo le demande : sur cette page, cliquez le bouton recharger de l'extension « Milo — connecteur Edge ».</li>
              </ol>
              <span className="row small">
                <button className="btn" onClick={refreshAiPages}>Vérifier l'état</button>
                {!aiPages?.edge?.has_token
                  ? <button className="btn primary" onClick={() => makeEdgeToken(false)}>Générer le jeton d'appairage</button>
                  : <button className="btn" onClick={() => { if (window.confirm("Régénérer le jeton Edge ? L'ancien cessera de fonctionner : il faudra recoller le nouveau dans l'extension.")) makeEdgeToken(true); }}>Régénérer le jeton</button>}
              </span>
              {edgeToken && <label>Jeton d'appairage Edge (affiché une seule fois, à coller dans l'extension)
                <input className="input" readOnly value={edgeToken} onFocus={(e) => e.target.select()} /></label>}
              <h4>Comptes par IA (principal / secondaire)</h4>
              <p className="muted small">Plus de tokens sur ton compte principal ? Ajoute un deuxième compte
                pour la même IA, par exemple « Claude secondaire ». Milo répartit selon les points forts,
                et le compte reste ton choix en un clic sur la tâche : aucune bascule automatique cachée.</p>
              <ol className="muted small">
                <li>Dans Edge, clique l'<b>icône profil</b> en haut, puis <b>Ajouter un profil</b>. Donne-lui un nom clair.</li>
                <li>Dans ce nouveau profil, connecte-toi à ton <b>compte secondaire</b> (ex. Claude gratuit).</li>
                <li>Toujours dans ce profil, installe l'extension Milo : <b>edge://extensions</b> → Mode développeur → Charger l'extension décompressée → dossier web\extension.</li>
                <li>Clique l'icône Milo de ce profil, écris le nom du profil (ex. « Claude secondaire »), colle le <b>même jeton d'appairage</b>, puis Enregistrer et tester.</li>
                <li>Reviens ici, ajoute le compte ci-dessous et relie-le à ce profil Edge. Sur une tâche Claude, tu verras deux boutons : « Claude principal » et « Claude secondaire ».</li>
              </ol>
              {(aiPages?.accounts || []).map((acc: any) => (
                <div key={acc.id} className="bitem">
                  <b>{acc.label}</b><i>{acc.state_label}</i>
                  <span className="row small">
                    <label>Profil Edge
                      <select className="select" value={acc.profile_id || ""}
                        aria-label={`Profil Edge de ${acc.label}`}
                        onChange={async (e) => {
                          try { setAiPages(await api("POST", `/api/milo/ai-accounts/${acc.id}`, { profile_id: e.target.value })); toast("Compte relié à ce profil Edge."); }
                          catch (err: any) { toast(err.message, "error"); }
                        }}>
                        <option value="">{acc.is_default ? "Profil Edge habituel" : "Pas encore relié"}</option>
                        {(aiPages?.edge?.profiles || []).map((prof: any) => (
                          <option key={prof.id} value={prof.id}>
                            {prof.label}{prof.connected ? " (connecté)" : " (fermé)"}</option>))}
                      </select></label>
                    <button className="btn" onClick={async () => {
                      const label = window.prompt("Nom de ce compte", acc.label);
                      if (!label || label === acc.label) return;
                      try { setAiPages(await api("POST", `/api/milo/ai-accounts/${acc.id}`, { label })); toast("Compte renommé."); }
                      catch (err: any) { toast(err.message, "error"); }
                    }}>Renommer</button>
                    {!acc.is_default && <button className="btn" onClick={async () => {
                      if (!window.confirm(`Supprimer le compte « ${acc.label} » de Milo ? Ton compte Edge n'est pas touché.`)) return;
                      try { setAiPages(await api("DELETE", `/api/milo/ai-accounts/${acc.id}`)); toast("Compte supprimé de Milo."); }
                      catch (err: any) { toast(err.message, "error"); }
                    }}>Supprimer</button>}
                  </span>
                </div>))}
              <h4>Ajouter un deuxième compte</h4>
              <label>IA
                <select className="select" value={newAccount.provider}
                  onChange={(e) => setNewAccount({ ...newAccount, provider: e.target.value,
                    label: ({ anthropic: "Claude secondaire", openai: "ChatGPT secondaire",
                              gemini: "Gemini secondaire", qwen: "Qwen secondaire" } as any)[e.target.value] || newAccount.label })}>
                  <option value="anthropic">Claude</option>
                  <option value="openai">ChatGPT</option>
                  <option value="gemini">Gemini</option>
                  <option value="qwen">Qwen</option>
                </select></label>
              <label>Nom du compte<input className="input" value={newAccount.label}
                placeholder="Ex. Claude secondaire"
                onChange={(e) => setNewAccount({ ...newAccount, label: e.target.value })} /></label>
              <label>Profil Edge de ce compte
                <select className="select" value={newAccount.profile_id}
                  onChange={(e) => setNewAccount({ ...newAccount, profile_id: e.target.value })}>
                  <option value="">Pas encore relié (à relier après)</option>
                  {(aiPages?.edge?.profiles || []).map((prof: any) => (
                    <option key={prof.id} value={prof.id}>
                      {prof.label}{prof.connected ? " (connecté)" : " (fermé)"}</option>))}
                </select></label>
              <button className="btn primary" disabled={!newAccount.label.trim()} onClick={async () => {
                try { setAiPages(await api("POST", "/api/milo/ai-accounts", newAccount)); toast("Compte ajouté : sur une tâche, tu pourras choisir ce compte en un clic."); }
                catch (e: any) { toast(e.message, "error"); }
              }}>Ajouter ce compte</button>
              {(aiPages?.pages || []).map((pg: any) => (
                <div key={pg.id} className="bitem" title={pg.url}>
                  <b>{pg.label}</b><i>{pg.url.replace(/^https:\/\//, "")}</i>
                  <span className="row small">
                    <button className="btn primary" onClick={() => window.open(pg.url, "_blank", "noopener")}>Ouvrir dans mon navigateur (déjà connecté)</button>
                    <button className="btn" onClick={() => connectInMilo(pg.url)}>Se connecter dans Milo</button>
                    <button className="btn" onClick={() => newTab(pg.url, "chromium")}>Ouvrir dans Milo</button>
                  </span>
                  {pg.prefer_system_browser && <i>Google bloque souvent la connexion dans un navigateur piloté (« pas assez sécurisé ») : utilisez votre Edge habituel, déjà connecté.</i>}
                </div>))}
              <h4>Ajouter une autre IA</h4>
              <label>Nom<input className="input" value={newPage.label} placeholder="Ex. Mistral"
                onChange={(e) => setNewPage({ ...newPage, label: e.target.value })} /></label>
              <label>Adresse https<input className="input" value={newPage.url} placeholder="https://…"
                onChange={(e) => setNewPage({ ...newPage, url: e.target.value })} /></label>
              <button className="btn" disabled={!newPage.label.trim() || !newPage.url.trim()} onClick={async () => {
                try { setAiPages(await api("POST", "/api/milo/ai-pages", newPage)); setNewPage({ label: "", url: "" }); toast("Page IA ajoutée."); }
                catch (e: any) { toast(e.message, "error"); }
              }}>Ajouter cette page IA</button></>}
          </aside>
        )}
      </div>
    </div>
  );
}

function Home({ st, go, goSettings }: { st: BState | null; go: (u: string) => void; goSettings: () => void }) {
  const ch = st?.engines.chromium;
  const engineLabel = ({ google: "Google", duckduckgo: "DuckDuckGo", qwant: "Qwant", bing: "Bing", ecosia: "Ecosia" } as Record<string, string>)[st?.search_engine || "google"] || "Google";
  return (
    <div className="bhome">
      <Icon name="globe" size={40} />
      <h2>Navigateur de Milo</h2>
      <p className="muted">Tapez une adresse ou une recherche ({engineLabel}). Les pages ouvertes par Milo apparaissent en onglets marqués « IA ».</p>
      {!st?.web_search && <div className="notice info slim"><Icon name="search" size={15} /><span>Sans clé de recherche web, les recherches en mode lecture se limitent à Wikipédia et aux sources scientifiques. Le mode Chromium ouvre n'importe quelle adresse.</span></div>}
      {ch && ch.state !== "pret" && <div className="notice info slim"><Icon name="bolt" size={15} />
        <span>{ch.state === "a_verifier" ? "Le navigateur internet est installé mais pas encore vérifié sur ce PC : tapez une adresse, ou testez-le dans les Réglages."
          : ch.state === "erreur" ? `Le navigateur Chromium n'a pas démarré : ${ch.reason}`
          : `Moteur Chromium indisponible : ${ch.reason}. Le mode lecture fonctionne sans installation.`}</span>
        <button className="btn" onClick={goSettings}>{ch.installed ? "Tester" : "Installer"}</button></div>}
      {ch?.state === "pret" && <div className="notice info slim"><Icon name="globe" size={15} />
        <span>Navigateur internet prêt et vérifié{ch.channel_label ? ` (${ch.channel_label})` : ""} : tapez une adresse pour ouvrir une vraie page.</span></div>}
      {(st?.favorites || []).length > 0 && <div className="favgrid">{st!.favorites.map((f) => (
        <button key={f.id} onClick={() => go(f.url)} title={f.url}><b>{f.title}</b><i>{f.url.replace(/^https?:\/\//, "").split("/")[0]}</i></button>))}</div>}
    </div>
  );
}
