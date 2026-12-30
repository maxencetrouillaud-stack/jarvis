import React, { useEffect, useRef, useState } from "react";
import { api, fmtBytes, fmtDate } from "./api";
import { Icon, Markdown } from "./common";

type Toast = (t: string, k?: string) => void;

const TYPE_LABELS: Record<string, string> = {
  architecture: "Architecture", code: "Code", design: "Graphismes", image: "Images",
  longdoc: "Longs documents", review: "Revue", writing: "Rédaction",
  research: "Recherche", general: "Général",
};
const PROVIDER_LABELS: Record<string, string> = {
  anthropic: "Claude", openai: "GPT", gemini: "Gemini", qwen: "Qwen", ollama: "Local (Ollama)",
};
const money = (n: any) => `${Number(n || 0).toFixed(4)} $`;

/** Barre d'avancement d'un projet (tâches terminées / total). */
function Progress({ p }: { p: any }) {
  const pct = p?.percent ?? 0;
  return (
    <span className="milo-progress" title={`${p?.done ?? 0}/${p?.total ?? 0} tâches terminées`}>
      <span className="milo-progress-bar" style={{ width: `${pct}%` }} />
      <span className="milo-progress-label">{pct} %</span>
    </span>
  );
}

/** Image regroupée dans l'espace du projet, chargée en aperçu depuis Milo. */
function ProjectImage({ pid, file }: { pid: string; file: any }) {
  const [src, setSrc] = useState("");
  const [note, setNote] = useState("");
  useEffect(() => {
    let live = true;
    api<any>("GET", `/api/milo/projects/${pid}/files/${encodeURIComponent(file.path)}`)
      .then((f) => { if (live) { setSrc(f.data_url || ""); setNote(f.note || ""); } })
      .catch(() => { if (live) setNote("Aperçu impossible."); });
    return () => { live = false; };
  }, [pid, file.path]);
  return (
    <figure className="milo-img">
      {src ? <img src={src} alt={file.name} /> : <div className="milo-img-wait">{note || "Chargement…"}</div>}
      <figcaption className="muted small">{file.path} · {fmtBytes(file.bytes)}</figcaption>
    </figure>
  );
}

/** Aperçu vivant d'un site produit par une IA, comme un artefact Claude :
 *  panneau latéral droit, un seul site à la fois, code masqué par défaut.
 *  Sécurité : le site est servi par la route signée /sandbox/milo/… avec sa
 *  propre CSP (scripts inline autorisés, aucune connexion réseau) et chargé
 *  dans une iframe sandbox="allow-scripts" : origine opaque, aucun accès à
 *  l'interface Milo, à son jeton de session, à ses réglages ni à ses clés.
 *  Jamais de srcdoc : il hériterait de la CSP stricte de la page Milo et les
 *  scripts du site (bouton +1 du compteur) seraient bloqués. */
function SitePanel({ sites, idx, setIdx, onClose }: any) {
  const [reload, setReload] = useState(0);
  const [previewError, setPreviewError] = useState("");
  const [tab, setTab] = useState("apercu");
  const [width, setWidth] = useState(560);
  const frame = useRef<HTMLDivElement>(null);
  const game = useRef<HTMLIFrameElement>(null);
  // Jouer directement dans Milo, comme un artefact Claude : le bouton
  // « Jouer » donne le focus clavier à l'iframe (flèches, espace, touches
  // du jeu). Cliquer dans le jeu fait la même chose. Aucun overlay sur
  // l'aperçu, sandbox allow-scripts conservée (aucun accès au jeton).
  const play = () => { setTab("apercu"); setTimeout(() => game.current?.focus(), 50); };
  // 1.9.10 : l'aperçu sandboxé remonte ses erreurs JavaScript à Milo
  // (postMessage, source vérifiée = notre iframe) pour les afficher en
  // français simple au lieu d'un écran bleu silencieux.
  useEffect(() => {
    const onMsg = (e: MessageEvent) => {
      if (e.source !== game.current?.contentWindow) return;
      if (e.data?.type === "milo-preview-error")
        setPreviewError(String(e.data.message || "erreur inconnue"));
    };
    addEventListener("message", onMsg);
    return () => removeEventListener("message", onMsg);
  }, []);
  useEffect(() => { setPreviewError(""); }, [reload, idx]);
  const site = sites[Math.min(idx, sites.length - 1)];
  if (!site) return null;
  const download = () => {
    const url = URL.createObjectURL(new Blob([site.content], { type: "text/html" }));
    const a = document.createElement("a");
    a.href = url; a.download = site.name.split("/").pop() || "index.html"; a.click();
    setTimeout(() => URL.revokeObjectURL(url), 5000);
  };
  const drag = (e: any) => {
    e.preventDefault();
    const x0 = e.clientX, w0 = width;
    const move = (ev: any) => setWidth(Math.max(320, Math.min(window.innerWidth - 320, w0 + x0 - ev.clientX)));
    const up = () => { window.removeEventListener("pointermove", move); window.removeEventListener("pointerup", up); };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
  };
  return (
    <aside className="milo-side" ref={frame} style={{ width }}>
      <div className="milo-side-grip" onPointerDown={drag} title="Glisser pour redimensionner" />
      <div className="milo-browser-bar">
        <span className="milo-browser-dots" aria-hidden="true"><i /><i /><i /></span>
        <span className="milo-browser-addr" title={site.source}>{site.name}</span>
        <button className="link" onClick={play} title="Donner le clavier au jeu">▶ Jouer</button>
        <button className="link" onClick={() => setReload(reload + 1)}>Recharger</button>
        <button className="link" onClick={() => frame.current?.requestFullscreen?.()}>Plein écran</button>
        <button className="link" onClick={download}>Télécharger</button>
        <button className="link" onClick={onClose} title="Fermer le panneau">✕</button>
      </div>
      <div className="milo-side-tabs">
        <button className={tab === "apercu" ? "on" : ""} onClick={() => setTab("apercu")}>Aperçu</button>
        <button className={tab === "code" ? "on" : ""} onClick={() => setTab("code")}>Code</button>
        {sites.length > 1 && <select className="select" value={idx} onChange={(e) => setIdx(Number(e.target.value))}
          title="Résultat final assemblé par Milo, ou un morceau d'une IA">
          {sites.map((x: any, i: number) => <option key={i} value={i}>{x.final ? "★ Résultat final" : x.name} · {x.source}</option>)}
        </select>}
      </div>
      {tab === "apercu" && <div className="muted small" style={{ padding: "4px 10px" }}>
        Clique dans le jeu pour jouer — flèches, espace et touches du jeu marchent directement ici, comme un artefact Claude.
        {previewError && <div>⚠ Erreur dans le jeu : {previewError} — clique « Réparer » dans le projet, Milo essaiera d'abord de corriger tout seul en local.</div>}
      </div>}
      {tab === "apercu"
        ? <iframe key={reload + site.name + (site.version || "")} ref={game} tabIndex={0}
            className="milo-browser-frame" title={`Aperçu du site ${site.name}`}
            sandbox="allow-scripts" src={site.url} />
        : <div>{site.truncated && <div className="muted small" style={{ padding: "4px 10px" }}>⚠ Code très long : affichage coupé ici, l'aperçu et le fichier gardent tout.</div>}<pre className="milo-side-code">{site.content}</pre></div>}
    </aside>
  );
}

/** Projet Milo : Milo découpe l'idée en local (sans token), répartit les tâches
 *  entre les IA, choisit le niveau de modèle selon la difficulté et tient le budget.
 *  Vue globale : tous les projets et tout ce que les IA produisent (réponses,
 *  images, fichiers, résumé) sont regroupés ici, au même endroit. */
export function MiloView({ toast, active, openUrl, openProjectId }: { toast: Toast; active: boolean; openUrl?: (url: string) => void; openProjectId?: { id: string; n: number } | null }) {
  const [idea, setIdea] = useState("");
  const [plan, setPlan] = useState<any>(null);
  const [projects, setProjects] = useState<any[]>([]);
  const [cur, setCur] = useState<any>(null);
  const [preview, setPreview] = useState<any>(null);
  const [siteIdx, setSiteIdx] = useState(0);
  const [panelOpen, setPanelOpen] = useState(true);
  const [fileSite, setFileSite] = useState<any>(null);
  const [busy, setBusy] = useState(false);
  const [chatText, setChatText] = useState("");
  const [prompts, setPrompts] = useState<Record<string, string>>({});
  const [pastes, setPastes] = useState<Record<string, string>>({});
  const [imp, setImp] = useState({ title: "", content: "", github_url: "" });
  const [impFile, setImpFile] = useState<any>(null);
  const [agents, setAgents] = useState<any>(null);
  const [agentForm, setAgentForm] = useState({ name: "", kind: "daily", time: "18:30",
    interval_minutes: 60, type: "game_packs", url: "", text: "" });
  const loadAgents = () => api<any>("GET", "/api/milo/agents").then(setAgents).catch(() => {});
  useEffect(() => { if (active) loadAgents(); }, [active]);
  const agentAction = async (id: string, action: string, body: any = {}) => {
    try {
      const out: any = await api("POST", `/api/milo/agents/${id}/${action}`, body);
      if (action === "run") {
        if (out.open_url && openUrl) openUrl(out.open_url);
        toast(out.message || "Agent exécuté.");
        loadAgents(); loadList();
      } else setAgents(out);
    } catch (e: any) { toast(e.message, "error"); }
  };
  const createAgent = async () => {
    const f = agentForm;
    const action: any = { type: f.type, url: f.url, irreversible: f.type === "game_packs" };
    if (f.type === "prepare_prompt") action.prompt = f.text;
    if (f.type === "launch_project") action.project_idea = f.text;
    if (f.type === "remind") action.message = f.text;
    try {
      setAgents(await api("POST", "/api/milo/agents", {
        name: f.name,
        schedule: { kind: f.kind, time: f.time, interval_minutes: Number(f.interval_minutes) },
        action }));
      toast("Agent planifié créé.");
    } catch (e: any) { toast(e.message, "error"); }
  };

  const loadList = () => api<any[]>("GET", "/api/milo/projects").then(setProjects).catch(() => {});
  const loadCur = (id: string) => api<any>("GET", `/api/milo/projects/${id}`).then(setCur).catch(() => {});
  useEffect(() => { if (active) loadList(); }, [active]);
  const anyRunning = projects.some((p) => ["en cours", "planifié"].includes(p.status));
  useEffect(() => {
    if (!anyRunning && !["en cours", "planifié"].includes(cur?.status)) return;
    const t = setInterval(() => { loadList(); if (cur) loadCur(cur.id); }, 3000);
    return () => clearInterval(t);
  }, [anyRunning, cur?.id, cur?.status]);

  const makePlan = async () => {
    setBusy(true);
    try { setPlan(await api("POST", "/api/milo/plan", { idea })); }
    catch (e: any) { toast(e.message, "error"); }
    setBusy(false);
  };
  const launch = async (approve = false) => {
    setBusy(true);
    try {
      const p = await api<any>("POST", "/api/milo/projects", { idea, approve_expensive: approve });
      setPlan(null); setCur(p); setPreview(null); loadList();
      toast("Projet lancé : Milo répartit le travail entre les IA.");
    } catch (e: any) { toast(e.message, "error"); }
    setBusy(false);
  };
  const resume = async (approve?: boolean) => {
    try {
      setCur(await api("POST", `/api/milo/projects/${cur.id}/run`, { approve_expensive: approve }));
      loadList();
    } catch (e: any) { toast(e.message, "error"); }
  };
  const openProject = (id: string) => { setPreview(null); setFileSite(null); setSiteIdx(0); setPanelOpen(true); loadCur(id);
    setTimeout(() => document.querySelector(".milo-detail")?.scrollIntoView({ behavior: "smooth", block: "start" }), 350); };
  useEffect(() => {
    const onNew = () => { setCur(null); setPlan(null); setPreview(null); setFileSite(null); setIdea("");
      setTimeout(() => document.querySelector<HTMLTextAreaElement>(".milo-idea")?.focus(), 50); };
    window.addEventListener("milo:new-project", onNew);
    return () => window.removeEventListener("milo:new-project", onNew);
  }, []);
  useEffect(() => { if (openProjectId?.id) openProject(openProjectId.id); }, [openProjectId?.n]);
  const sendChat = async () => {
    if (!cur || !chatText.trim()) return;
    try {
      setCur(await api("POST", `/api/milo/projects/${cur.id}/chat`, { text: chatText }));
      setChatText(""); setPanelOpen(true); loadList();
      toast("Modification notée : Milo répartit les tâches, le résultat final se mettra à jour à droite.");
    } catch (e: any) { toast(e.message, "error"); }
  };
  const openFile = async (f: any) => {
    try {
      const got = await api<any>("GET", `/api/milo/projects/${cur.id}/files/${encodeURIComponent(f.path)}`);
      if (/\.html?$/.test(f.path) && got.preview_url) {
        setFileSite({ name: f.path, source: "fichier du projet", content: got.content, url: got.preview_url });
        setPanelOpen(true);
      } else setPreview(got);
    }
    catch (e: any) { toast(e.message, "error"); }
  };

  const readFile = (f: File) => new Promise<any>((resolve) => {
    const r = new FileReader();
    r.onload = () => resolve({ filename: f.name, data_url: String(r.result || "") });
    r.onerror = () => resolve(null);
    r.readAsDataURL(f);
  });
  const taskAction = async (t: any, action: string, body: any = {}) => {
    try {
      const out: any = await api("POST", `/api/milo/projects/${cur.id}/tasks/${t.id}/${action}`, body);
      if (action === "edge-send") {
        setPrompts((x) => ({ ...x, [t.id]: out.prompt || "" }));
        toast(out.message || "Prompt rempli dans Edge : cliquez vous-même Envoyer dans la page de l'IA.");
        loadCur(cur.id);
      } else if (action === "edge-fetch") {
        setCur(out); loadList();
        toast(out.edge_message || "Résultat récupéré depuis Edge : tâche terminée, assemblage mis à jour.");
      } else if (action === "sent") {
        setCur(out); loadList();
        toast("Noté : tu as envoyé le prompt toi-même. Quand la réponse est affichée dans Edge, clique « Récupérer le résultat dans Edge ».");
      } else if (action === "prepare" || action === "fetch") {
        setPrompts((x) => ({ ...x, [t.id]: out.prompt || "" }));
        if (out.page_url && openUrl) openUrl(out.page_url);
        toast(out.message || "Prompt préparé.");
        if (action === "fetch") setTimeout(() => document.getElementById(`paste-${t.id}`)?.focus(), 300);
        loadCur(cur.id);
      } else { setCur(out); loadList(); }
      return out;
    } catch (e: any) { toast(e.message, "error"); return null; }
  };
  const copyPrompt = async (t: any) => {
    const text = prompts[t.id] || t.prompt || "";
    try { await navigator.clipboard.writeText(text); toast("Prompt copié : collez-le dans la page de l'IA, puis envoyez vous-même."); }
    catch { toast("Copie impossible ici : sélectionnez le texte du prompt et copiez-le.", "error"); }
  };
  const importProject = async () => {
    setBusy(true);
    try {
      const body: any = { ...imp };
      if (impFile) { body.filename = impFile.filename; body.data_url = impFile.data_url; }
      const p: any = await api("POST", "/api/milo/import", body);
      setCur(p); setPreview(null); setSiteIdx(0); setPanelOpen(true); loadList();
      if ((p.import_warnings || []).length)
        toast("Projet importé, avec des points à savoir : " + p.import_warnings.join(" "));
      else
        toast("Projet importé : Milo a résumé son état et proposé les prochaines tâches.");
    } catch (e: any) { toast(e.message, "error"); }
    setBusy(false);
  };

  const giveFeedback = async (t: any, rating: string) => {
    try { setCur(await api("POST", `/api/milo/projects/${cur.id}/feedback`, { task_id: t.id, rating }));
      toast(rating === "bien" ? "Noté, merci : Milo s'en souviendra." : "Noté : Milo évitera ce modèle pour ce type de tâche si ça se répète."); }
    catch (e: any) { toast(e.message, "error"); }
  };
  // Edge connecté pour cette tâche ? Alors UN seul chemin principal :
  // Envoyer dans Edge / Récupérer le résultat dans Edge. L'ancien flux
  // navigateur interne (« Va chercher le résultat ») ouvrait le navigateur
  // de Milo, où la conversation n'est pas : il passe en secours replié.
  const edgeConnected = (t: any) => {
    const acc = (t.accounts || []).find((a: any) => a.id === t.account_id);
    return acc ? !!acc.connected : (t.accounts || []).some((a: any) => a.connected);
  };
  // Un seul bouton principal selon l'état : remplir, confirmer l'envoi
  // manuel, puis seulement récupérer. Avant la confirmation d'envoi,
  // aucun bouton de récupération (pas d'ancienne réponse validée).
  const edgeStep = (t: any) =>
    t.manual_status === "en attente de ton clic Envoyer dans Edge" ? "confirm-sent"
    : (t.manual_status === "envoyée, en attente du résultat"
       || t.manual_status === "clique Récupérer le résultat") && t.edge_sent_confirmed_at
      ? "fetch"
    : (t.manual_status === "envoyée, en attente du résultat"
       || t.manual_status === "clique Récupérer le résultat") ? "confirm-sent"
    : "fill";
  const taskRow = (t: any, inProject: boolean) => (
    <div key={t.id} className="bitem">
      <b>{t.title}</b>
      <i>{TYPE_LABELS[t.type] || t.type} · {t.difficulty} · niveau {t.tier} ·{" "}
        {t.provider ? `${PROVIDER_LABELS[t.provider] || t.provider} (${t.model})` : "aucune IA disponible"} ·{" "}
        canal {t.channel_label || (t.channel === "page" ? "Page Edge" : "API")} ·{" "}
        estimé {money(t.estimate_usd)}{inProject && t.cost_usd ? ` · coût ${money(t.cost_usd)}` : ""}</i>
      {t.why && <small className="muted">{t.why}</small>}
      {inProject && cur && !String(t.status || "").startsWith("terminée") &&
        (t.candidates || []).some((c: any) => c.channel === "page") &&
        (t.candidates || []).some((c: any) => (c.channel || "api") === "api") && (
        <span className="row small"><span className="muted">Canal :</span>
          <select className="select" value={t.channel || "api"} aria-label="Canal de la tâche : API ou page IA"
            onChange={(e) => taskAction(t, "channel", { channel: e.target.value })}>
            <option value="api">API (automatique)</option>
            <option value="page">Page Edge (ton clic Envoyer, coût API 0)</option>
          </select></span>)}
      {inProject && cur && t.channel === "page" && !String(t.status || "").startsWith("terminée") && (
        <div className="milo-manual">
          <small className="muted">Page Edge {t.account_label || PROVIDER_LABELS[t.provider] || t.provider} · état : {t.manual_status || t.status}.
            {edgeStep(t) === "confirm-sent"
              ? " Le prompt est rempli dans Edge : clique Envoyer dans la page de l'IA, puis reviens ici cliquer « J'ai cliqué Envoyer dans Edge ». Avant ça, Milo ne récupère rien (pas d'ancienne réponse)."
              : edgeStep(t) === "fetch"
              ? " Envoi confirmé : quand la réponse est affichée dans Edge, clique « Récupérer le résultat dans Edge » ici."
              : " Clique « Envoyer dans Edge » : Milo remplit le prompt, tu cliques Envoyer dans la page de l'IA."}
            {" "}Aucun envoi automatique, aucun mot de passe ni cookie pris.</small>
          {edgeStep(t) === "fill" && (t.accounts || []).length > 1 && (
            <small className="muted">Quel compte ? C'est ton choix, en un clic — aucune bascule automatique.
              Si ton compte principal n'a plus de tokens, clique le compte secondaire : Milo remplit
              le prompt dans son profil Edge, tu cliques Envoyer toi-même.</small>)}
          {edgeStep(t) !== "confirm-sent" && !edgeConnected(t) && (
            <small className="muted">Connecteur Edge pas connecté : ouvre ton Edge avec l'extension Milo
              appairée, puis réessaie. En attendant, le copier/coller ci-dessous marche toujours.
              Milo n'ouvrira pas son navigateur interne tout seul.</small>)}
          <span className="row small">
            {edgeStep(t) === "fill" &&
              (t.accounts && t.accounts.length ? t.accounts : [{ id: "", label: "Envoyer dans Edge", connected: edgeConnected(t) }]).map((acc: any) => (
              <button key={acc.id || "defaut"} className="btn primary"
                disabled={!acc.connected}
                title={acc.state_label || ""}
                onClick={() => taskAction(t, "edge-send", { account_id: acc.id || "" })}>
                {(t.accounts || []).length > 1 ? acc.label : "Envoyer dans Edge"}</button>))}
            {edgeStep(t) === "confirm-sent" &&
              <button className="btn primary"
                onClick={() => taskAction(t, "sent")}>J'ai cliqué Envoyer dans Edge</button>}
            {edgeStep(t) === "fetch" &&
            <button className="btn primary" disabled={!edgeConnected(t)}
              onClick={() => taskAction(t, "edge-fetch", { account_id: t.account_id || "" })}>Récupérer le résultat dans Edge</button>}
          </span>
          {(t.accounts || []).length > 1 && (
            <small className="muted">{(t.accounts || []).map((acc: any) =>
              `${acc.label} : ${acc.state_label || ""}`).join(" · ")}</small>)}
          <small className="muted">Connecteur Edge : « Envoyer dans Edge » remplit le prompt dans ton Edge déjà connecté (tu cliques toi-même Envoyer dans la page de l'IA) ; « Récupérer le résultat dans Edge » relit le même onglet Edge, là où la conversation a eu lieu.</small>
          <details open={!edgeConnected(t)}>
            <summary className="muted small">Secours : navigateur interne de Milo / copier-coller</summary>
            <small className="muted">Secours seulement, si Edge ne marche pas : ces boutons ouvrent le
              navigateur interne de Milo, où tu n'es pas forcément connecté et où la conversation
              Edge n'est pas. Le chemin normal, c'est Edge ci-dessus.</small>
            <span className="row small">
              <button className="btn" onClick={() => copyPrompt(t)}>Copier le prompt</button>
              <button className="btn" onClick={() => taskAction(t, "prepare")}>Secours : préparer l'envoi (navigateur interne)</button>
              <button className="btn" onClick={() => taskAction(t, "sent")}>J'ai envoyé</button>
              <button className="btn" onClick={() => taskAction(t, "fetch")}>Secours : va chercher le résultat (navigateur interne)</button>
            </span>
          </details>
          <label>Prompt exact préparé par Milo
            <textarea className="input" rows={5} readOnly value={prompts[t.id] ?? t.prompt ?? ""}
              placeholder="Cliquez « Préparer l'envoi » pour voir le prompt exact." /></label>
          <label>Coller le résultat de l'IA
            <textarea id={`paste-${t.id}`} className="input" rows={5} value={pastes[t.id] || ""}
              onChange={(e) => setPastes((x) => ({ ...x, [t.id]: e.target.value }))}
              placeholder="Collez ici le texte ou le code reçu dans la page de l'IA…" /></label>
          <span className="row small">
            <label className="btn">Importer un fichier résultat
              <input type="file" hidden onChange={async (e) => {
                const f = e.target.files?.[0]; if (!f) return;
                const got = await readFile(f);
                if (got) taskAction(t, "result", { result: pastes[t.id] || "", ...got });
              }} /></label>
            <button className="btn primary" disabled={!(pastes[t.id] || "").trim()}
              onClick={() => taskAction(t, "result", { result: pastes[t.id] || "" })}>
              Donner le résultat à Milo</button>
          </span>
        </div>)}
      {t.status && <small className="muted">État : {t.status}{t.error ? ` — ${t.error}` : ""}</small>}
      {t.result && <details open={inProject}><summary>Résultat de {PROVIDER_LABELS[t.provider] || t.provider || "l'IA"}</summary>
        <Markdown text={t.result} /></details>}
      {inProject && cur && t.result && <span className="row small">
        <button className="btn" onClick={() => {
          if (window.confirm("Supprimer ce résultat et recommencer cette tâche ? Le résultat final sera réassemblé sans ce morceau."))
            taskAction(t, "delete-result");
        }}>Supprimer ce résultat et recommencer</button>
      </span>}
      {inProject && cur && t.result && <span className="row small">
        <span className="muted">C'était bien ?</span>
        <button className="link" onClick={() => giveFeedback(t, "bien")}>Bien{t.feedback === "bien" ? " ✓" : ""}</button>
        <button className="link" onClick={() => giveFeedback(t, "pas bien")}>Pas bien{t.feedback === "pas bien" ? " ✓" : ""}</button>
      </span>}
    </div>
  );

  const images = (cur?.files || []).filter((f: any) => f.kind === "image");
  const otherFiles = (cur?.files || []).filter((f: any) => f.kind !== "image");

  return (
    <div className="panel">
      <header className="panel-head"><div>
        <h2>Projet Milo</h2>
        <p className="muted">Donnez une idée : Milo la découpe sur ce PC, sans consommer de token,
          répartit les tâches selon les points forts de chaque IA (code → Qwen, graphismes → ChatGPT,
          images et longs documents → Gemini, architecture et revue → Claude, cadrage et revue
          en local en mode gratuit) : chaque IA fait son point fort, jamais la même tâche pour toutes.
          Le plan explique chaque choix en une phrase, et les fiches points forts/faiblesses
          sont visibles et modifiables dans l'onglet Modèles.
          Ensuite Milo récupère tout ce que les IA produisent, l'assemble et vous montre le
          résultat final à droite de l'écran : vous n'avez pas à chercher les morceaux dans chaque IA.</p>
      </div></header>
      <div className="card">
        <label>Idée de projet
          <textarea className="input milo-idea" rows={3} value={idea} onChange={(e) => setIdea(e.target.value)}
            placeholder="Ex. « crée une application de suivi de chantier avec une belle interface et un logo »" />
        </label>
        <div className="row">
          <button className="btn" disabled={busy || idea.trim().length < 4} onClick={makePlan}>
            <Icon name="sparkle" size={14} /> Voir le plan et l'estimation</button>
          <button className="btn primary" disabled={busy || idea.trim().length < 4} onClick={() => launch(false)}>
            <Icon name="sparkle" size={14} /> Lancer le projet</button>
        </div>
        {plan && <>
          <p className="muted small">Plan calculé par : {plan.planner}. Estimation totale :{" "}
            <b>{money(plan.estimate_usd)}</b>{plan.free_mode ? (plan.edge_pages_active ? " (mode gratuit + pages Edge connectées : Claude, ChatGPT, Gemini et Qwen via Edge selon leurs points forts, coût API 0)" : " (mode gratuit : local + paliers gratuits ; connecte le connecteur Edge pour utiliser aussi Claude et ChatGPT via leurs pages, coût API 0)") : ` (plafond projet : ${plan.budget_usd} $)`}.</p>
          {plan.learning_notes?.length > 0 && <p className="muted small">Appris de l'historique : {plan.learning_notes.join(" ")}</p>}
          <div className="plist">{plan.tasks.map((t: any) => taskRow(t, false))}</div>
        </>}
      </div>

      <div className="card">
        <h3>Importer un projet commencé</h3>
        <p className="muted small">Un projet Claude commencé et plus assez de tokens Claude pour le finir ?
          Apportez-le à Milo : collez le code ou le texte d'un artefact, importez un fichier ou un ZIP,
          ou donnez l'adresse d'un dépôt GitHub. Milo analyse ce qui existe sur ce PC, résume l'état du
          projet en français simple, propose les prochaines tâches réparties selon les points forts
          (API gratuites ou pages IA en envoi manuel), puis assemble le résultat final à droite.
          Aucune lecture automatique de votre compte Claude : c'est vous qui apportez le projet.</p>
        <label>Titre du projet<input className="input" value={imp.title}
          onChange={(e) => setImp({ ...imp, title: e.target.value })} placeholder="Ex. Mon jeu de vélo" /></label>
        <label>Coller le code ou le texte du projet
          <textarea className="input" rows={5} value={imp.content}
            onChange={(e) => setImp({ ...imp, content: e.target.value })}
            placeholder="Collez ici l'artefact Claude ou le code commencé…" /></label>
        <div className="row">
          <label className="btn">Choisir un fichier ou un ZIP
            <input type="file" hidden onChange={async (e) => {
              const f = e.target.files?.[0]; if (!f) return;
              setImpFile(await readFile(f)); toast(`Fichier prêt à importer : ${f.name}`);
            }} /></label>
          {impFile && <span className="muted small">{impFile.filename}</span>}
        </div>
        <label>Ou adresse GitHub du dépôt<input className="input" value={imp.github_url}
          onChange={(e) => setImp({ ...imp, github_url: e.target.value })}
          placeholder="https://github.com/compte/depot" /></label>
        <div className="row">
          <button className="btn primary" disabled={busy || !(imp.content.trim() || impFile || imp.github_url.trim())}
            onClick={importProject}>Importer et proposer les prochaines tâches</button>
        </div>
      </div>


      <div className="card">
        <h3>Agents planifiés</h3>
        <p className="muted small">Comme des tâches planifiées : donnez un nom, un horaire et une action.
          Milo peut préparer un prompt, lancer un projet ou vous rappeler tout seul.
          Pour un jeu, par exemple vos packs WAX : Milo n'ouvre jamais les packs tout seul et ne
          dépense jamais de diamants. À l'heure prévue, il vous demande de confirmer ; seulement
          après votre clic il ouvre la page du jeu, et c'est vous qui cliquez dans le jeu.
          Si le jeu interdit l'automatisation, respectez ses règles.</p>
        <label>Nom de l'agent<input className="input" value={agentForm.name}
          onChange={(e) => setAgentForm({ ...agentForm, name: e.target.value })}
          placeholder="Ex. Ouvrir mes packs du soir" /></label>
        <div className="row">
          <label>Fréquence<select className="select" value={agentForm.kind}
            onChange={(e) => setAgentForm({ ...agentForm, kind: e.target.value })}>
            <option value="daily">Tous les jours</option>
            <option value="weekly">Toutes les semaines</option>
            <option value="interval">Toutes les X minutes</option>
            <option value="manual">Seulement quand je clique</option>
          </select></label>
          {(agentForm.kind === "daily" || agentForm.kind === "weekly") &&
            <label>Heure<input className="input" type="time" value={agentForm.time}
              onChange={(e) => setAgentForm({ ...agentForm, time: e.target.value })} /></label>}
          {agentForm.kind === "interval" &&
            <label>Minutes<input className="input" type="number" min={5} value={agentForm.interval_minutes}
              onChange={(e) => setAgentForm({ ...agentForm, interval_minutes: Number(e.target.value) })} /></label>}
          <label>Action<select className="select" value={agentForm.type}
            onChange={(e) => setAgentForm({ ...agentForm, type: e.target.value })}>
            <option value="game_packs">Jeu : préparer l'ouverture des packs (confirmation demandée)</option>
            <option value="open_page">Ouvrir une page</option>
            <option value="prepare_prompt">Préparer un prompt</option>
            <option value="launch_project">Lancer un projet Milo</option>
            <option value="remind">Me rappeler</option>
          </select></label>
        </div>
        {(agentForm.type === "game_packs" || agentForm.type === "open_page") &&
          <label>Adresse de la page (https, obligatoire pour les packs)<input className="input" value={agentForm.url}
            onChange={(e) => setAgentForm({ ...agentForm, url: e.target.value })}
            placeholder="https://le-site-du-jeu.example/packs" /></label>}
        {agentForm.type !== "game_packs" && agentForm.type !== "open_page" &&
          <label>{agentForm.type === "launch_project" ? "Idée du projet à lancer" :
                  agentForm.type === "prepare_prompt" ? "Prompt à préparer" : "Message du rappel"}
            <textarea className="input" rows={3} value={agentForm.text}
              onChange={(e) => setAgentForm({ ...agentForm, text: e.target.value })} /></label>}
        <div className="row">
          <button className="btn primary"
            disabled={!agentForm.name.trim()
              || ((agentForm.type === "game_packs" || agentForm.type === "open_page")
                  && !agentForm.url.trim().startsWith("https://"))}
            onClick={createAgent}>
            Créer l'agent planifié</button>
        </div>
        {(agents?.agents || []).length === 0 && <p className="muted small">Aucun agent planifié pour le moment.</p>}
        <div className="plist">{(agents?.agents || []).map((a: any) => (
          <div key={a.id} className="bitem">
            <b>{a.name}</b>
            <i>{a.enabled ? "actif" : "en pause"} · {a.schedule.kind}
              {a.schedule.time ? ` à ${a.schedule.time}` : ""}
              {a.next_run ? ` · prochaine fois : ${fmtDate(a.next_run)}` : ""}
              {a.last_run ? ` · dernière fois : ${fmtDate(a.last_run)}` : ""}</i>
            {a.awaiting_confirmation && <small className="muted">
              En attente de votre confirmation : Milo n'a rien ouvert et n'a dépensé aucun diamant.
              Confirmez seulement si vous voulez ouvrir la page du jeu maintenant.</small>}
            {(a.log || []).slice(-3).map((l: any, i: number) => (
              <small key={i} className="muted">{fmtDate(l.at)} — {l.status} : {l.message}</small>))}
            <span className="row small">
              {!a.awaiting_confirmation &&
                <button className="btn" onClick={() => agentAction(a.id, "run")}>Lancer maintenant</button>}
              {a.awaiting_confirmation &&
                <button className="btn primary"
                  onClick={() => agentAction(a.id, "run", { confirm: true, confirmation_id: a.confirmation_id || "" })}>
                  Confirmer et ouvrir la page</button>}
              {a.enabled
                ? <button className="btn" onClick={() => agentAction(a.id, "pause")}>Pause</button>
                : <button className="btn" onClick={() => agentAction(a.id, "resume")}>Reprendre</button>}
              <button className="btn" onClick={() => agentAction(a.id, "delete")}>Supprimer</button>
            </span>
          </div>))}</div>
      </div>

      <div className="card">
        <h3>Vue globale des projets</h3>
        <p className="muted small">Tous vos projets Milo, du plus récent au plus ancien. Cliquez sur un projet
          pour voir son plan, les réponses des IA, ses images, ses fichiers et son résumé, tout au même endroit.</p>
        {projects.length === 0 && <p className="muted small">Aucun projet Milo pour le moment.</p>}
        <div className="plist">{projects.map((p) => (
          <button key={p.id} className="bitem" onClick={() => openProject(p.id)}>
            <b>{p.title || p.idea}</b>
            <i>{p.status} · créé le {fmtDate(p.created)} · mis à jour le {fmtDate(p.updated)} ·{" "}
              {p.progress ? `${p.progress.done}/${p.progress.total} tâches` : ""} ·{" "}
              coût {money(p.spent_usd)} / estimé {money(p.estimate_usd)}</i>
            <Progress p={p.progress} />
          </button>))}</div>
      </div>

      {cur && <div className="card milo-detail">
        <div className="milo-layout">
        <div className="milo-main">
        <h3>{cur.idea}</h3>
        <p className="muted small">État : {cur.status} · estimé {money(cur.estimate_usd)} ·
          dépensé {money(cur.spent_usd)} · créé le {fmtDate(cur.created)} · mis à jour le {fmtDate(cur.updated)}</p>
        <Progress p={cur.progress} />
        <div className="milo-chat" aria-label="Chat du projet">
          <h4>Chat du projet</h4>
          <p className="muted small">Comme dans Claude : écris ici les modifications que tu veux,
            Milo répartit les tâches entre les IA et le résultat final se met à jour à droite.</p>
          <div className="milo-chat-msgs">
            {(cur.chat || []).map((m: any, i: number) => (
              <div key={i} className={`milo-msg ${m.role === "user" ? "me" : "milo"}`}>
                <b>{m.role === "user" ? "Toi" : "Milo"}</b>
                <Markdown text={m.text} />
              </div>))}
            {["en cours", "planifié"].includes(cur.status) &&
              <p className="muted small">Milo travaille : les IA font chacune leur point fort…</p>}
          </div>
          <div className="row">
            <textarea className="input" rows={2} value={chatText}
              onChange={(e) => setChatText(e.target.value)}
              onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendChat(); } }}
              placeholder="Ex. « mets le bouton en vert et ajoute un niveau 2 »" />
            <button className="btn primary" disabled={!chatText.trim()} onClick={sendChat}>Envoyer</button>
          </div>
        </div>
        {cur.import_summary && <div className="milo-resume">
          <h4>État du projet importé{cur.import_source ? ` (${cur.import_source})` : ""}</h4>
          <p className="small">{cur.import_summary}</p>
          {(cur.import_warnings || []).length > 0 && <>
            <p className="small"><b>À savoir sur l'import :</b></p>
            {(cur.import_warnings || []).map((w: string, i: number) =>
              <p key={i} className="small muted">• {w}</p>)}
          </>}
          <p className="muted small">Prochaines tâches proposées ci-dessous, réparties selon les points forts.
            Lancez les tâches automatiques, ou basculez une tâche en page IA pour l'envoyer vous-même.</p>
        </div>}
        {cur.final?.message && <div className="milo-resume">
          <h4>Résultat final assemblé par Milo</h4>
          <p className="small">{cur.final.message}</p>
          {cur.final.broken_html?.length > 0 && <button className="btn primary"
            onClick={async () => {
              try {
                setCur(await api("POST", `/api/milo/projects/${cur.id}/repair-final`, {}));
                loadList();
                toast("Milo a essayé de réparer tout seul en local ; si une tâche « Réparation du code » est créée, envoie-la dans Edge puis récupère le résultat.");
              } catch (e: any) { toast(e.message, "error"); }
            }}>Réparer</button>}
          {cur.final.path && <p className="muted small">Fichier : {cur.final.path} ·
            les morceaux des IA restent consultables ci-dessous.</p>}
        </div>}
        {cur.resume && <div className="milo-resume">
          <h4>Résumé du projet</h4>
          <Markdown text={cur.resume} />
        </div>}
        {cur.html_previews?.length > 0 && !panelOpen && <div className="row">
          <button className="btn" onClick={() => setPanelOpen(true)}>Ouvrir le résultat final à droite</button>
        </div>}
        {cur.tasks?.length > 0 && <>
          <h4>Plan et résultats des IA</h4>
          <div className="plist">{cur.tasks.map((t: any) => taskRow(t, true))}</div>
        </>}
        {images.length > 0 && <>
          <h4>Images du projet</h4>
          <div className="milo-imgs">{images.map((f: any) => <ProjectImage key={f.path} pid={cur.id} file={f} />)}</div>
        </>}
        {otherFiles.length > 0 && <>
          <h4>Fichiers et artefacts regroupés dans Milo</h4>
          <div className="plist">{otherFiles.map((f: any) => (
            <div key={f.path} className="bitem">
              <b>{f.path}</b>
              <i>{f.kind} · {fmtBytes(f.bytes)} · {fmtDate(f.modified)}</i>
              {(f.kind === "texte" || f.kind === "site") && <span><button className="link" onClick={() => openFile(f)}>Aperçu</button></span>}
            </div>))}</div>
        </>}
        {preview && <div className="milo-resume">
          <h4>Aperçu : {preview.path}</h4>
          {preview.content !== undefined
            ? (preview.path.endsWith(".md") ? <Markdown text={preview.content} /> : <pre className="wrap">{preview.content}</pre>)
            : <p className="muted small">{preview.note || "Aperçu non disponible."}</p>}
          <button className="link" onClick={() => setPreview(null)}>Fermer l'aperçu</button>
        </div>}
        <div className="row">
          {cur.status === "en attente de validation" &&
            <button className="btn primary" onClick={() => resume(true)}>Valider l'étape coûteuse et continuer</button>}
          {["partiel", "en pause", "arrêté (budget)", "planifié", "en attente d'envoi manuel"].includes(cur.status) &&
            <button className="btn" onClick={() => resume()}>Lancer / reprendre les tâches automatiques</button>}
        </div>
        </div>
        {panelOpen && (fileSite || cur.html_previews?.length > 0) &&
          <SitePanel sites={fileSite ? [fileSite] : cur.html_previews} idx={siteIdx} setIdx={setSiteIdx}
            onClose={() => { setPanelOpen(false); setFileSite(null); }} />}
        </div>
      </div>}
    </div>
  );
}
