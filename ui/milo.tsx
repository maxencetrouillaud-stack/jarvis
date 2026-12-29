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
  const [tab, setTab] = useState("apercu");
  const [width, setWidth] = useState(560);
  const frame = useRef<HTMLDivElement>(null);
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
      {tab === "apercu"
        ? <iframe key={reload + site.name} className="milo-browser-frame" title={`Aperçu du site ${site.name}`}
            sandbox="allow-scripts" src={site.url} />
        : <pre className="milo-side-code">{site.content}</pre>}
    </aside>
  );
}

/** Projet Milo : Milo découpe l'idée en local (sans token), répartit les tâches
 *  entre les IA, choisit le niveau de modèle selon la difficulté et tient le budget.
 *  Vue globale : tous les projets et tout ce que les IA produisent (réponses,
 *  images, fichiers, résumé) sont regroupés ici, au même endroit. */
export function MiloView({ toast, active }: { toast: Toast; active: boolean }) {
  const [idea, setIdea] = useState("");
  const [plan, setPlan] = useState<any>(null);
  const [projects, setProjects] = useState<any[]>([]);
  const [cur, setCur] = useState<any>(null);
  const [preview, setPreview] = useState<any>(null);
  const [siteIdx, setSiteIdx] = useState(0);
  const [panelOpen, setPanelOpen] = useState(true);
  const [fileSite, setFileSite] = useState<any>(null);
  const [busy, setBusy] = useState(false);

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
  const openProject = (id: string) => { setPreview(null); setFileSite(null); setSiteIdx(0); setPanelOpen(true); loadCur(id); };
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

  const giveFeedback = async (t: any, rating: string) => {
    try { setCur(await api("POST", `/api/milo/projects/${cur.id}/feedback`, { task_id: t.id, rating }));
      toast(rating === "bien" ? "Noté, merci : Milo s'en souviendra." : "Noté : Milo évitera ce modèle pour ce type de tâche si ça se répète."); }
    catch (e: any) { toast(e.message, "error"); }
  };
  const taskRow = (t: any, inProject: boolean) => (
    <div key={t.id} className="bitem">
      <b>{t.title}</b>
      <i>{TYPE_LABELS[t.type] || t.type} · {t.difficulty} · niveau {t.tier} ·{" "}
        {t.provider ? `${PROVIDER_LABELS[t.provider] || t.provider} (${t.model})` : "aucune IA disponible"} ·{" "}
        estimé {money(t.estimate_usd)}{inProject && t.cost_usd ? ` · coût ${money(t.cost_usd)}` : ""}</i>
      {t.why && <small className="muted">{t.why}</small>}
      {t.status && <small className="muted">État : {t.status}{t.error ? ` — ${t.error}` : ""}</small>}
      {t.result && <details open={inProject}><summary>Résultat de {PROVIDER_LABELS[t.provider] || t.provider || "l'IA"}</summary>
        <Markdown text={t.result} /></details>}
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
          <textarea className="input" rows={3} value={idea} onChange={(e) => setIdea(e.target.value)}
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
            <b>{money(plan.estimate_usd)}</b>{plan.free_mode ? " (mode gratuit : local + paliers gratuits, Claude et ChatGPT en pause)" : ` (plafond projet : ${plan.budget_usd} $)`}.</p>
          {plan.learning_notes?.length > 0 && <p className="muted small">Appris de l'historique : {plan.learning_notes.join(" ")}</p>}
          <div className="plist">{plan.tasks.map((t: any) => taskRow(t, false))}</div>
        </>}
      </div>

      <div className="card">
        <h3>Vue globale des projets</h3>
        <p className="muted small">Tous vos projets Milo, du plus récent au plus ancien. Cliquez sur un projet
          pour voir son plan, les réponses des IA, ses images, ses fichiers et son résumé, tout au même endroit.</p>
        {projects.length === 0 && <p className="muted small">Aucun projet Milo pour le moment.</p>}
        <div className="plist">{projects.map((p) => (
          <button key={p.id} className="bitem" onClick={() => openProject(p.id)}>
            <b>{p.idea}</b>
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
        {cur.final?.message && <div className="milo-resume">
          <h4>Résultat final assemblé par Milo</h4>
          <p className="small">{cur.final.message}</p>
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
          {["partiel", "en pause", "arrêté (budget)"].includes(cur.status) &&
            <button className="btn" onClick={() => resume()}>Reprendre</button>}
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
