import React, { useEffect, useState } from "react";
import { api, AppState } from "./api";
import { Icon } from "./common";
import { useEvents } from "./studio";

type Patch = (p: any, msg?: string) => void;

/** Réglages du navigateur intégré : moteur, installation et test.
 *  (Les anciens réglages missions/outils/images autonomes ont été retirés en 0.9.0.) */
export function BrowserSettings({ state, patch, toast, active }: { state: AppState; patch: Patch; toast: (t: string, k?: string) => void; active: boolean }) {
  const s = state.settings as any;
  const [browser, setBrowser] = useState<any>(null);
  const [testing, setTesting] = useState(false);
  const load = async () => {
    try { setBrowser(await api("GET", "/api/browser")); } catch { /* moteur en cours de démarrage */ }
  };
  useEffect(() => { if (active) load(); }, [active]);
  useEvents((e) => { if (e.topic === "browser" && e.action === "installation") load(); });

  const install = async () => {
    if (!window.confirm("Installer le moteur Chromium ?\n\nMilo va exécuter « pip install playwright » (environ 40 Mo depuis pypi.org). Sous Windows, il utilisera ensuite Microsoft Edge déjà présent sur votre PC ; sinon, il téléchargera Chromium (environ 150 Mo).")) return;
    try { await api("POST", "/api/browser/install", {}); toast("Installation lancée : suivez la progression ci-dessous."); load(); } catch (e: any) { toast(e.message, "error"); }
  };
  const testBrowser = async () => {
    setTesting(true);
    try { const r = await api<any>("POST", "/api/browser/test", {}); toast(r.message, r.ok ? undefined : "error"); }
    catch (e: any) { toast(e.message, "error"); }
    setTesting(false); load();
  };

  const ch = browser?.engines?.chromium;
  const ins = browser?.install;
  return (
    <div className="card">
      <h3>Navigateur</h3>
      <p className="muted small">Le navigateur intégré ouvre de vraies pages, dont vos Pages IA (Claude, ChatGPT, Gemini, Qwen) : connectez-vous une fois, la session reste sur ce PC.</p>
      <div className="form three">
        <label>Moteur des nouveaux onglets
          <select className="select" value={s.browser_engine} onChange={(e) => patch({ browser_engine: e.target.value })}>
            <option value="auto">Automatique (Chromium s'il est installé)</option><option value="lecture">Mode lecture</option><option value="chromium">Chromium</option></select></label>
        <label>Navigateur piloté
          <select className="select" value={s.browser_chromium_channel} onChange={(e) => patch({ browser_chromium_channel: e.target.value })}>
            <option value="auto">Automatique (Edge sous Windows)</option><option value="msedge">Microsoft Edge</option><option value="chrome">Google Chrome</option><option value="chromium">Chromium de Playwright</option></select></label>
        <label>Moteur de recherche
          <select className="select" value={s.browser_search_engine || "google"} onChange={(e) => patch({ browser_search_engine: e.target.value })}>
            <option value="google">Google (par défaut)</option><option value="duckduckgo">DuckDuckGo</option><option value="qwant">Qwant</option><option value="bing">Bing</option><option value="ecosia">Ecosia</option></select></label>
      </div>
      <p className="muted small">Les recherches tapées dans la barre d'adresse du Navigateur (mode Chromium) partent sur ce moteur : Google par défaut. En mode lecture, la recherche se limite à Wikipédia.</p>
      <div className={`notice ${ch?.state === "pret" ? "info" : "warn"} slim`}><Icon name="globe" size={15} />
        <span>{ch?.state === "pret" ? `Navigateur internet prêt et vérifié${ch.channel_label ? ` (${ch.channel_label})` : ""} : il ouvre de vraies pages dans le Navigateur.`
          : ch?.state === "a_verifier" ? "Playwright est installé, mais le navigateur n'a pas encore été lancé sur ce PC : cliquez « Tester » pour vérifier qu'il ouvre une vraie page."
          : ch?.state === "erreur" ? `Le navigateur Chromium n'a pas démarré : ${ch.reason} Vous pouvez réessayer avec « Tester ».`
          : `Moteur Chromium indisponible : ${ch?.reason || "…"}`}
          {" "}Le mode lecture fonctionne toujours, sans installation.</span>
        {!ch?.installed && <button className="btn" onClick={install} disabled={ins?.state === "en cours"}><Icon name="download" size={14} /> Installer le moteur Chromium</button>}
        {ch?.installed && <button className="btn" onClick={testBrowser} disabled={testing}>{testing ? "Test en cours…" : "Tester le navigateur"}</button>}
      </div>
      {ins && ins.state !== "idle" && <pre className="install-log">{`Installation : ${ins.state}\n` + ins.log.join("\n")}</pre>}
    </div>
  );
}
